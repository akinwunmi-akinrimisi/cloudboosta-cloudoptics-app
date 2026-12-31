"""The AWS guardrail collector (PRD v2 GRD AC1, AC2 and AC6; ADR-026).

Does the connected account have a guardrail against runaway spend: a cost or usage budget with
a rising alert that has a subscriber (an email address or an SNS topic), or a budget action?

What it cannot see: AWS Budgets emails only addresses that someone has verified by signing in
to that AWS account, and an SNS topic's email or HTTP(S) subscriber gets nothing until it
confirms the subscription (AWS Budgets user guide, budgets-email-recipients; Amazon SNS
developer guide, sns-create-subscribe-endpoint-to-topic; both read 24 Dec 2026). The Subscriber
type in the Budgets API holds only the address and the subscription type, so a found alert is
"an alert with a subscriber", never "an alert that reaches someone". Reading verification
status (AWS User Notifications contacts) would need a new permission; ADR-026 leaves it as a
later decision.

Read-only, with the billing role. Budgets is a global service: the client signs for us-east-1
and calls the global Budgets endpoint (AWS General Reference, Billing and Cost Management
endpoints). The calls and the IAM action each needs (Service Authorization Reference for AWS
Budgets and for AWS Organizations, both pinned in tests/data; read 24 Dec 2026):

- ``DescribeBudgets``, ``DescribeNotificationsForBudget`` and
  ``DescribeSubscribersForNotification``: ``budgets:ViewBudget``, granted by every access
  template version and by the older billing-role.yaml;
- ``DescribeBudgetActionsForAccount``: ``budgets:DescribeBudgetActionsForAccount``, added in
  access template 2.4.0. Older stacks are not asked; their budget actions stay unknown;
- ``DescribeOrganization`` and ``ListAccounts``: ``organizations:DescribeOrganization`` and
  ``organizations:ListAccounts``, already on every billing role. Asked only before a
  "missing": a member account cannot see a budget that its management account set on it (AWS
  Budgets user guide, budgets-managing-costs), so there the answer is "couldn't check"; when
  DescribeOrganization fails, it is "couldn't check" too (``org_unreadable``).

Fail-closed (ADR-026, ASVS 5.0 V16.5.3): ``missing`` only when every read it rests on
succeeded. Access denied, throttling (after botocore's retries), an unread page, an old
template, a member account or any other error is ``couldnt_check``. ``NotFoundException`` for a
budget or an alert this run has just listed means it was deleted in between, so it guards
nothing; the same error from the first page of the budget list is not documented as "no
budgets" (ADR-026, U1) and has its own reason, ``budget_list_not_found``.

What counts (ADR-026, second review): an alert or an action on a budget AWS marks
``UNHEALTHY`` (API reference, HealthStatus: "The budget is not being updated", and the other
documented reasons) does not count; if that is all there is, the answer is "couldn't check"
(``budget_unhealthy``), with AWS's reason kept in memory for the log. A budget that watches only
part of the spending (a filter, an AI cost budget, spend counted per person, or a billing view
other than the account's own primary one) still counts, with a note from the budget the answer
rests on; an actual alert is preferred over a forecast one, then a whole-account budget over a
partial one; between two partial budgets, the one that leaves out fewer kinds of spending, and
then the first AWS lists (final review, nit 1). An action on a whole-account budget is preferred
over a partial or forecast alert (nit 4). A budget's metric counts as whole-account only when it
is one of the documented cost or usage metrics (``WHOLE_METRICS``); an AI cost metric, or one this
code does not know, makes the budget partial (nit 2). A budget action that only blocks a service
(``BLOCK_SERVICE``, the Bedrock block of an AI cost budget, whose SCP does not apply to the
management account; user guide, budgets-action-block-bedrock) is not counted on its own. An
action of a type this code does not know is not read as "no action": with nothing else counted,
the answer is "couldn't check" (``action_type_unknown``, nit 3).

Only counts and flags leave this module: budget names, alert addresses, action details (which
can hold people's email addresses, IAM user names and instance IDs) and organization account
IDs are never stored or logged.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Literal, get_args

from botocore.exceptions import BotoCoreError, ClientError

from cloudoptics.connectors import aws as connectors_aws

Status = Literal["ok", "missing", "couldnt_check"]
OkReason = Literal["alert", "action"]
MissingReason = Literal["no_budget", "no_alert"]
CouldntCheckReason = Literal[
    "access_denied",
    "throttled",
    "template_too_old",
    "too_many_budgets",
    "budgets_elsewhere",
    "org_unreadable",
    "budget_unhealthy",
    "budget_list_not_found",
    "action_type_unknown",
    "not_connected",
    "error",
]
Reason = Literal[OkReason, MissingReason, CouldntCheckReason]
# Notes that go with an answer:
# - org_members: a management account with members; budgets members set for themselves are
#   not visible from it;
# - forecast_alert: the alert the answer rests on is a forecast alert, which cannot fire until
#   AWS has about 5 weeks of usage data (AWS Budgets user guide, budgets-best-practices). An
#   actual alert on any budget is preferred and drops the note;
# - partial_*: the budget the answer rests on watches only part of the spending (``Partial``).
Partial = Literal[
    "partial_filter", "partial_ai", "partial_metric", "partial_people", "partial_view"
]
Caveat = Literal[
    "org_members",
    "forecast_alert",
    "partial_filter",
    "partial_ai",
    "partial_metric",
    "partial_people",
    "partial_view",
]

STATUSES: tuple[Status, ...] = get_args(Status)
OK_REASONS: tuple[OkReason, ...] = get_args(OkReason)
MISSING_REASONS: tuple[MissingReason, ...] = get_args(MissingReason)
COULDNT_CHECK_REASONS: tuple[CouldntCheckReason, ...] = get_args(CouldntCheckReason)
REASONS: tuple[str, ...] = OK_REASONS + MISSING_REASONS + COULDNT_CHECK_REASONS
CAVEATS: tuple[Caveat, ...] = get_args(Caveat)
PARTIALS: tuple[Partial, ...] = get_args(Partial)

# Each API operation called, and the IAM action it needs (tests check the billing role grants
# each one and that the Service Authorization Reference lists it as a read).
OPERATION_ACTION: dict[str, str] = {
    "DescribeBudgets": "budgets:ViewBudget",
    "DescribeNotificationsForBudget": "budgets:ViewBudget",
    "DescribeSubscribersForNotification": "budgets:ViewBudget",
    "DescribeBudgetActionsForAccount": "budgets:DescribeBudgetActionsForAccount",
    "DescribeOrganization": "organizations:DescribeOrganization",
    "ListAccounts": "organizations:ListAccounts",
}

# Budgets that watch spend. Reservation and Savings Plans budgets watch utilisation or
# coverage, which does not warn of overspend (API reference, Budget.BudgetType).
WATCHED_TYPES = frozenset({"COST", "USAGE"})
# Alerts that fire as spend rises. LESS_THAN fires while spend stays below the line.
RISING = frozenset({"GREATER_THAN", "EQUAL_TO"})
FORECASTED = "FORECASTED"
# One DescribeNotificationsForBudget call per budget at least: past this many cost and usage
# budgets without an alert, the check stops and says it could not finish.
MAX_BUDGETS_INSPECTED = 100
# Page sizes (API reference, MaxResults). Budgets and alerts: the documented maximum. Budget
# actions: 1, since only the type and budget of each matter and the records hold personal data.
BUDGETS_PAGE = 1000
NOTIFICATIONS_PAGE = 100
ACTIONS_PAGE = 1
# Pages read before an answer counts as unknown. List calls can return an empty page with a
# NextToken while more results exist (Organizations API reference, ListAccounts note). Actions
# are read one record a page until one on a healthy whole-account budget is found.
ACTION_PAGES = 10
ACCOUNTS_PAGE = 2
ACCOUNT_PAGES = 5

# HealthStatus (API reference, HealthStatus; botocore 1.45.3): a budget whose Status is anything
# but HEALTHY is not counted (an unknown value too: fail closed). The documented reasons, kept
# in memory for the log only; anything else is logged as "UNHEALTHY".
HEALTHY = "HEALTHY"
HEALTH_REASONS = frozenset(
    {
        "BILLING_VIEW_NO_ACCESS",
        "BILLING_VIEW_UNHEALTHY",
        "FILTER_INVALID",
        "MULTI_YEAR_HISTORICAL_DATA_DISABLED",
        "IDENTITY_CENTER_PREFERENCE_CHANGED",
    }
)
# Budget.Metrics (API reference, Budget, read 24 Dec 2026; botocore 1.45.3's Metric enum is the
# same): "BlendedCost | UnblendedCost | AmortizedCost | NetUnblendedCost | NetAmortizedCost |
# UsageQuantity | NormalizedUsageAmount | Hours | PublicOnDemandCost | EstimatedContractedCost".
# An allow-list (final review, nit 2): only these aggregate everything the budget's type and
# filters cover. The AI cost metrics count only Amazon Bedrock, Kiro and AWS Quick spend: "call
# CreateBudget with a COST budget, and set the metric to PublicOnDemandCost or
# EstimatedContractedCost" (user guide, create-ai-cost-budget). Any other value is a metric this
# code has not read up, so the budget is treated as partial (``partial_metric``), never as whole.
WHOLE_METRICS = frozenset(
    {
        "BlendedCost",
        "UnblendedCost",
        "AmortizedCost",
        "NetUnblendedCost",
        "NetAmortizedCost",
        "UsageQuantity",
        "NormalizedUsageAmount",
        "Hours",
    }
)
AI_METRICS = frozenset({"PublicOnDemandCost", "EstimatedContractedCost"})
# The account's own primary billing view: "Every AWS account has a unique PRIMARY billing view
# that represents the billing data available by default" (Billing API reference,
# ListBillingViews). Its ARN form, arn:aws:billing::<account>:billingview/primary, is the one in
# the Billing API's examples (AWS SDK for PHP reference, CreateBillingView and
# AssociateSourceViews); any other view (custom, billing group, billing transfer, another
# account's) watches a part, or another set, of the spending.
PRIMARY_VIEW = re.compile(r"arn:aws[a-z-]*:billing::(\d{12}):billingview/primary")
# Budget actions that count (API reference, Action.ActionType): an IAM policy, an SCP, or
# stopping EC2 or RDS instances. Not BLOCK_SERVICE, the Bedrock block of an AI cost budget: it
# stops only new Bedrock requests, and its SCP does not apply to the management account (user
# guide, budgets-action-block-bedrock). A type added later is not counted until it is read up,
# and is not read as "no action" either: it makes the answer "couldn't check" (nit 3).
COUNTED_ACTIONS = frozenset({"APPLY_IAM_POLICY", "APPLY_SCP_POLICY", "RUN_SSM_DOCUMENTS"})
NOT_COUNTED_ACTIONS = frozenset({"BLOCK_SERVICE"})
# An action type is logged only when it looks like an AWS enum value.
ENUM_VALUE = re.compile(r"[A-Z][A-Z0-9_]{0,63}")

ACCESS_CODES = frozenset({"AccessDeniedException", "AccessDenied", "UnauthorizedOperation"})
THROTTLE_CODES = frozenset(
    {"ThrottlingException", "Throttling", "TooManyRequestsException", "RequestLimitExceeded"}
)
NOT_FOUND = "NotFoundException"
# DescribeOrganization from an account that is not in an organization (API reference).
NOT_IN_ORG = "AWSOrganizationsNotInUseException"


class PagesUnfinishedError(Exception):
    """Pages kept promising more past the page limit: the answer is unknown."""


class BudgetListNotFoundError(Exception):
    """The first DescribeBudgets page answered NotFoundException, which AWS does not document
    as "no budgets" (ADR-026, U1)."""


@dataclass(frozen=True)
class Result:
    """``budget_count``: cost and usage budgets (None when the list was not read).
    ``alerting``: True when a healthy one has a rising alert with a subscriber, False when every
    one was read and none has, None when the search did not finish. ``has_action``: whether a
    budget action that counts exists (on a healthy cost or usage budget, and not only blocking
    a service; None when not read). ``caveats``: notes on the answer (see ``Caveat``).
    ``error_code`` is AWS's error code, the exception's class name, for ``budget_unhealthy``
    AWS's health reason, or for ``action_type_unknown`` the action type: for the log only,
    never stored."""

    status: Status
    reason: Reason
    budget_count: int | None = None
    alerting: bool | None = None
    has_action: bool | None = None
    error_code: str | None = None
    caveats: tuple[Caveat, ...] = ()


@dataclass(frozen=True)
class Failure:
    """A read that did not succeed, classified."""

    reason: CouldntCheckReason
    code: str


READ_ERRORS = (ClientError, BotoCoreError, PagesUnfinishedError, BudgetListNotFoundError)


def error_code(exc: BaseException) -> str:
    if isinstance(exc, ClientError):
        return str(exc.response.get("Error", {}).get("Code") or "ClientError")
    return type(exc).__name__


def classify(exc: BaseException) -> Failure:
    code = error_code(exc)
    if isinstance(exc, BudgetListNotFoundError):
        return Failure("budget_list_not_found", NOT_FOUND)
    # A denial about our own credentials (``aws.about_us``: the broker's renewal refused keeps
    # AWS's AccessDenied) is not the customer's role refusing us (ADR-029 §8).
    if isinstance(exc, ClientError) and code in ACCESS_CODES and not connectors_aws.about_us(exc):
        return Failure("access_denied", code)
    if isinstance(exc, ClientError) and code in THROTTLE_CODES:
        return Failure("throttled", code)
    return Failure("error", code)


def reads_actions(stack_name: str | None, stack_version: str | None) -> bool:
    """Whether the connection's billing role may call DescribeBudgetActionsForAccount: only an
    access stack (cloudoptics-access.yaml) at 2.4.0 or later grants it."""
    if stack_name != connectors_aws.ACCESS_STACK_NAME:
        return False
    return connectors_aws.version_tuple(stack_version) >= connectors_aws.version_tuple(
        connectors_aws.GUARDRAIL_TEMPLATE_VERSION
    )


def _not_found(exc: ClientError) -> bool:
    return error_code(exc) == NOT_FOUND


@dataclass(frozen=True)
class Budget:
    """A cost or usage budget, in memory only: its name (for the next calls), what part of the
    spending it leaves out (``partial``, empty for a whole-account budget) and, when AWS does
    not mark it healthy, AWS's reason (``unhealthy``, for the log)."""

    name: str
    partial: tuple[Partial, ...]
    unhealthy: str | None


def _partial(b: dict[str, Any], account_id: str) -> tuple[Partial, ...]:
    """What the budget leaves out (API reference, Budget): a filter (``FilterExpression``, or
    the deprecated ``CostFilters``); an AI cost budget's metric, or a metric not in
    ``WHOLE_METRICS``; spend counted per person (``SpendAttributions``,
    ``BudgetLimitDimensions``); a billing view other than this account's primary one."""
    notes: list[Partial] = []
    if b.get("FilterExpression") or b.get("CostFilters"):
        notes.append("partial_filter")
    metrics = {str(m) for m in b.get("Metrics") or ()}
    if metrics & AI_METRICS:
        notes.append("partial_ai")
    if metrics - WHOLE_METRICS - AI_METRICS:
        notes.append("partial_metric")
    if b.get("SpendAttributions") or b.get("BudgetLimitDimensions"):
        notes.append("partial_people")
    view = b.get("BillingViewArn")
    if view:
        primary = PRIMARY_VIEW.fullmatch(str(view))
        if primary is None or primary.group(1) != account_id:
            notes.append("partial_view")
    return tuple(notes)


def _unhealthy(b: dict[str, Any]) -> str | None:
    """None when the budget is healthy, or has no health status at all; else AWS's reason."""
    health = b.get("HealthStatus") or {}
    status, reason = health.get("Status"), health.get("StatusReason")
    if status == HEALTHY or (status is None and reason is None):
        return None
    return str(reason) if reason in HEALTH_REASONS else "UNHEALTHY"


def _watched_budgets(client: Any, account_id: str) -> list[Budget]:
    """Cost and usage budgets. With ShowFilterExpression the response carries each budget's
    FilterExpression (API reference, DescribeBudgets). A NotFoundException on the first page is
    ``BudgetListNotFoundError``; on a later page it is an ordinary failure."""
    found: list[Budget] = []
    pages = client.get_paginator("describe_budgets").paginate(
        AccountId=account_id,
        ShowFilterExpression=True,
        PaginationConfig={"PageSize": BUDGETS_PAGE},
    )
    read = 0
    try:
        for page in pages:
            read += 1
            for b in page.get("Budgets") or []:
                if b.get("BudgetType") in WATCHED_TYPES:
                    found.append(
                        Budget(str(b["BudgetName"]), _partial(b, account_id), _unhealthy(b))
                    )
    except ClientError as exc:
        if read == 0 and _not_found(exc):
            raise BudgetListNotFoundError from exc
        raise
    return found


def narrower(b: Budget, than: Budget | None) -> bool:
    """Whether ``b`` is a better budget to rest an answer on than ``than`` (final review,
    nit 1): a whole-account budget, else the one that leaves out fewer kinds of spending. On a
    tie the one already kept stays, so the first AWS lists wins: the order is AWS's, and the
    note then names exactly what the kept budget leaves out."""
    return than is None or len(b.partial) < len(than.partial)


@dataclass(frozen=True)
class Actions:
    """What the action read found: ``best`` is the budget of the best action that counts (a
    whole-account one ends the read; between partial ones, ``narrower``), None when none counts;
    ``unhealthy`` is AWS's reason for the first unhealthy budget an action was not counted for;
    ``unknown`` is the first action type this code does not know, on a listed healthy budget."""

    best: Budget | None
    unhealthy: str | None
    unknown: str | None = None


def _actions(client: Any, account_id: str, budgets: dict[str, Budget]) -> Actions:
    """Budget actions, one record a page; only each record's type and budget name are read, in
    memory. An action counts when its type is in ``COUNTED_ACTIONS`` and its budget is a listed
    cost or usage budget that AWS marks healthy. A Bedrock block (``NOT_COUNTED_ACTIONS``) is
    passed over; a type this code does not know is remembered (``unknown``), never read as "no
    action". An empty page with a NextToken says nothing yet. Past ACTION_PAGES with more to
    read, an action already found stands; with none found the answer is unknown."""
    kwargs: dict[str, Any] = {"AccountId": account_id, "MaxResults": ACTIONS_PAGE}
    best: Budget | None = None
    unhealthy: str | None = None
    unknown: str | None = None
    for _ in range(ACTION_PAGES):
        got = client.describe_budget_actions_for_account(**kwargs)
        for record in got.get("Actions") or []:
            b = budgets.get(str(record.get("BudgetName")))
            kind = str(record.get("ActionType"))
            if b is None or kind in NOT_COUNTED_ACTIONS:
                continue
            if b.unhealthy is not None:
                # Even a counted type would not count on this budget.
                unhealthy = unhealthy or b.unhealthy
                continue
            if kind not in COUNTED_ACTIONS:
                unknown = unknown or (kind if ENUM_VALUE.fullmatch(kind) else "UNKNOWN")
                continue
            if not b.partial:
                return Actions(b, unhealthy, unknown)
            if narrower(b, best):
                best = b
        token = got.get("NextToken")
        if not token:
            return Actions(best, unhealthy, unknown)
        kwargs["NextToken"] = token
    if best is not None:
        return Actions(best, unhealthy, unknown)
    raise PagesUnfinishedError


def _has_subscriber(client: Any, account_id: str, name: str, n: dict[str, Any]) -> bool:
    # The alert is named by its type, operator, threshold and threshold type (API reference,
    # Notification); the rest of the returned object is state. A subscriber is an address or
    # a topic: whether the address is verified or the topic subscription confirmed is not in
    # the API (Subscriber).
    keys = ("NotificationType", "ComparisonOperator", "Threshold")
    alert: dict[str, Any] = {k: n[k] for k in keys if k in n}
    if "ThresholdType" in n:
        alert["ThresholdType"] = n["ThresholdType"]
    try:
        got = client.describe_subscribers_for_notification(
            AccountId=account_id, BudgetName=name, Notification=alert, MaxResults=1
        )
    except ClientError as exc:
        if _not_found(exc):
            return False
        raise
    return bool(got.get("Subscribers"))


def _alert_kind(client: Any, account_id: str, name: str) -> str | None:
    """The best rising alert with a subscriber on the budget: its NotificationType when it is
    an actual alert (the first one ends the read), else FORECASTED when only forecast alerts
    have one, else None."""
    found: str | None = None
    try:
        pages = client.get_paginator("describe_notifications_for_budget").paginate(
            AccountId=account_id, BudgetName=name, PaginationConfig={"PageSize": NOTIFICATIONS_PAGE}
        )
        for page in pages:
            for n in page.get("Notifications") or []:
                if n.get("ComparisonOperator") in RISING and _has_subscriber(
                    client, account_id, name, n
                ):
                    kind = str(n.get("NotificationType"))
                    if kind != FORECASTED:
                        return kind
                    found = kind
    except ClientError as exc:
        if _not_found(exc):
            return None
        raise
    return found


Place = Literal["standalone", "member", "management"]


def _organization(orgs: Any, account_id: str) -> Place:
    """Where the account sits. DescribeOrganization works from any account in an
    organization; outside one it fails with AWSOrganizationsNotInUseException."""
    try:
        got = orgs.describe_organization()
    except ClientError as exc:
        if error_code(exc) == NOT_IN_ORG:
            return "standalone"
        raise
    management = (got.get("Organization") or {}).get("MasterAccountId")
    return "management" if management == account_id else "member"


def _other_accounts(orgs: Any) -> bool:
    """Whether the organization has an account besides this (management) account. ListAccounts
    lists every account, the management account included."""
    kwargs: dict[str, Any] = {"MaxResults": ACCOUNTS_PAGE}
    seen = 0
    for _ in range(ACCOUNT_PAGES):
        got = orgs.list_accounts(**kwargs)
        seen += len(got.get("Accounts") or [])
        if seen > 1:
            return True
        token = got.get("NextToken")
        if not token:
            return False
        kwargs["NextToken"] = token
    raise PagesUnfinishedError


def check(session: Any, account_id: str, *, read_actions: bool) -> Result:
    """Run the check with an assumed billing-role session (``AssumedSession``-like)."""
    client = session.client("budgets", connectors_aws.STACK_REGION)
    try:
        watched = _watched_budgets(client, account_id)
    except READ_ERRORS as exc:
        failed = classify(exc)
        return Result("couldnt_check", failed.reason, error_code=failed.code)

    acts: Actions | None = None
    actions_failure = Failure("template_too_old", "")
    if read_actions:
        try:
            acts = _actions(client, account_id, {b.name: b for b in watched})
        except READ_ERRORS as exc:
            actions_failure = classify(exc)
    unknown = None if acts is None else acts.unknown
    # An action of an unknown type might be one that counts: with none that counts, whether
    # there is one is not known (nit 3).
    has_action = None if acts is None or (acts.best is None and unknown) else acts.best is not None
    unhealthy = None if acts is None else acts.unhealthy

    # The best alert read so far, ranked actual over forecast, then whole account over partial,
    # then fewer kinds left out (``narrower``; on a tie the first listed stays): an actual alert
    # on a whole-account budget ends the search; anything less is kept while the remaining
    # budgets are read. An alert on an unhealthy budget is not counted.
    best: tuple[tuple[bool, bool, int], Budget, str] | None = None
    failure: Failure | None = None
    for b in watched[:MAX_BUDGETS_INSPECTED]:
        try:
            kind = _alert_kind(client, account_id, b.name)
        except READ_ERRORS as exc:
            failure = classify(exc)
            break
        if kind is None:
            continue
        if b.unhealthy is not None:
            unhealthy = unhealthy or b.unhealthy
            continue
        rank = (kind != FORECASTED, not b.partial, -len(b.partial))
        if best is None or rank > best[0]:
            best = (rank, b, kind)
        if rank[:2] == (True, True):
            break
    alerting: bool | None
    if best is not None:
        alerting = True
    elif failure is not None or len(watched) > MAX_BUDGETS_INSPECTED:
        alerting = None  # not every budget was read
    else:
        alerting = False

    def result(
        status: Status, reason: Reason, code: str | None = None, caveats: tuple[Caveat, ...] = ()
    ) -> Result:
        return Result(status, reason, len(watched), alerting, has_action, code or None, caveats)

    # The notes come from the budget the answer rests on. When the reads stopped early (a
    # failure, more than 100 budgets, unfinished action pages) they stay (fail-closed). An
    # actual alert on a whole-account budget comes first; then an action on a whole-account
    # budget, which beats a partial or forecast alert and has no note (final review, nit 4).
    action_on = None if acts is None else acts.best
    if best is not None and best[0][:2] == (True, True):
        return result("ok", "alert")
    if action_on is not None and not action_on.partial:
        return result("ok", "action")
    if best is not None:
        _, on, kind = best
        notes: tuple[Caveat, ...] = on.partial
        if kind == FORECASTED:
            notes += ("forecast_alert",)
        return result("ok", "alert", caveats=notes)
    if action_on is not None:
        return result("ok", "action", caveats=action_on.partial)
    if failure is not None:
        return result("couldnt_check", failure.reason, failure.code)
    if alerting is None:
        return result("couldnt_check", "too_many_budgets")
    if unhealthy is not None:
        # Every alert or action found is on a budget AWS is not updating.
        return result("couldnt_check", "budget_unhealthy", unhealthy)
    if unknown is not None:
        # A budget action of a kind this code does not know: it may or may not guard spending.
        return result("couldnt_check", "action_type_unknown", unknown)
    # Every cost and usage budget was read and none has a rising alert with a subscriber.
    # Budget actions belong to cost or usage budgets (AWS Budgets user guide,
    # budgets-action-configure), so with no budget there is no action either.
    actions_unread = bool(watched) and has_action is None
    found: MissingReason = "no_alert" if watched else "no_budget"

    # Before saying "missing", or that budget actions went unread: a member account cannot see
    # the budgets its management account set on it (AWS Budgets user guide,
    # budgets-managing-costs). The Organizations read is on every billing role (review N2).
    orgs = session.client("organizations", connectors_aws.STACK_REGION)
    try:
        place = _organization(orgs, account_id)
    except READ_ERRORS as exc:
        if actions_unread:
            # Two facts unread: the actions reason comes with the update that fixes it.
            return result("couldnt_check", actions_failure.reason, actions_failure.code)
        # The budgets were read; whether this account is an organization member was not.
        return result("couldnt_check", "org_unreadable", classify(exc).code)
    if place == "member":
        return result("couldnt_check", "budgets_elsewhere")
    if actions_unread:
        return result("couldnt_check", actions_failure.reason, actions_failure.code)
    if place == "standalone":
        return result("missing", found)
    try:
        members = _other_accounts(orgs)
    except READ_ERRORS:
        # This account's own reads are complete; whether it has members is not known, so the
        # note that their own budgets are not visible from here is kept.
        members = True
    return result("missing", found, caveats=("org_members",) if members else ())
