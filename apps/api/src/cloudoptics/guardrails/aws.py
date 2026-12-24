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
nothing; the same error from the budget list itself is not documented as "no budgets" and stays
a failure.

Only counts and flags leave this module: budget names, alert addresses, action details (which
can hold people's email addresses, IAM user names and instance IDs) and organization account
IDs are never stored or logged.
"""

from __future__ import annotations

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
    "not_connected",
    "error",
]
Reason = Literal[OkReason, MissingReason, CouldntCheckReason]
# Notes that go with an answer:
# - org_members: a management account with members; budgets members set for themselves are
#   not visible from it;
# - filtered_budgets: every cost and usage budget is filtered (service, tag, account ...), so
#   it may watch only part of the account's spending;
# - forecast_alert: the only alert with a subscriber that was read is a forecast alert, which
#   cannot fire until AWS has about 5 weeks of usage data (AWS Budgets user guide,
#   budgets-best-practices). An actual alert on any budget is preferred and drops the note.
Caveat = Literal["org_members", "filtered_budgets", "forecast_alert"]

STATUSES: tuple[Status, ...] = get_args(Status)
OK_REASONS: tuple[OkReason, ...] = get_args(OkReason)
MISSING_REASONS: tuple[MissingReason, ...] = get_args(MissingReason)
COULDNT_CHECK_REASONS: tuple[CouldntCheckReason, ...] = get_args(CouldntCheckReason)
REASONS: tuple[str, ...] = OK_REASONS + MISSING_REASONS + COULDNT_CHECK_REASONS
CAVEATS: tuple[Caveat, ...] = get_args(Caveat)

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
# actions: 1, since only whether one exists matters and the records hold personal data.
BUDGETS_PAGE = 1000
NOTIFICATIONS_PAGE = 100
ACTIONS_PAGE = 1
# Pages read before an answer counts as unknown. List calls can return an empty page with a
# NextToken while more results exist (Organizations API reference, ListAccounts note).
ACTION_PAGES = 5
ACCOUNTS_PAGE = 2
ACCOUNT_PAGES = 5

ACCESS_CODES = frozenset({"AccessDeniedException", "AccessDenied", "UnauthorizedOperation"})
THROTTLE_CODES = frozenset(
    {"ThrottlingException", "Throttling", "TooManyRequestsException", "RequestLimitExceeded"}
)
NOT_FOUND = "NotFoundException"
# DescribeOrganization from an account that is not in an organization (API reference).
NOT_IN_ORG = "AWSOrganizationsNotInUseException"


class PagesUnfinishedError(Exception):
    """Pages kept promising more past the page limit: the answer is unknown."""


@dataclass(frozen=True)
class Result:
    """``budget_count``: cost and usage budgets (None when the list was not read).
    ``alerting``: True when one has a rising alert with a subscriber, False when every one was
    read and none has, None when the search did not finish. ``has_action``: whether a budget
    action exists (None when not read). ``caveats``: notes on the answer (see ``Caveat``).
    ``error_code`` is AWS's error code or the exception's class name, for the log only."""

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


READ_ERRORS = (ClientError, BotoCoreError, PagesUnfinishedError)


def error_code(exc: BaseException) -> str:
    if isinstance(exc, ClientError):
        return str(exc.response.get("Error", {}).get("Code") or "ClientError")
    return type(exc).__name__


def classify(exc: BaseException) -> Failure:
    code = error_code(exc)
    if isinstance(exc, ClientError) and code in ACCESS_CODES:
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


def _watched_budgets(client: Any, account_id: str) -> list[tuple[str, bool]]:
    """Cost and usage budgets: (name, filtered). With ShowFilterExpression the response
    carries each budget's FilterExpression; CostFilters is the deprecated form (API
    reference, DescribeBudgets and Budget)."""
    found: list[tuple[str, bool]] = []
    pages = client.get_paginator("describe_budgets").paginate(
        AccountId=account_id,
        ShowFilterExpression=True,
        PaginationConfig={"PageSize": BUDGETS_PAGE},
    )
    for page in pages:
        for b in page.get("Budgets") or []:
            if b.get("BudgetType") in WATCHED_TYPES:
                filtered = bool(b.get("FilterExpression") or b.get("CostFilters"))
                found.append((str(b["BudgetName"]), filtered))
    return found


def _action_found(client: Any, account_id: str) -> bool:
    """Whether the account has a budget action, one record per page. An empty page with a
    NextToken says nothing yet; past ACTION_PAGES of those the answer is unknown."""
    kwargs: dict[str, Any] = {"AccountId": account_id, "MaxResults": ACTIONS_PAGE}
    for _ in range(ACTION_PAGES):
        got = client.describe_budget_actions_for_account(**kwargs)
        if got.get("Actions"):
            return True
        token = got.get("NextToken")
        if not token:
            return False
        kwargs["NextToken"] = token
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

    has_action: bool | None = None
    actions_failure = Failure("template_too_old", "")
    if read_actions:
        try:
            has_action = _action_found(client, account_id)
        except READ_ERRORS as exc:
            actions_failure = classify(exc)

    # The best alert read so far: the first actual alert ends the search; a forecast alert is
    # kept while the remaining budgets are read for an actual one.
    kind: str | None = None
    failure: Failure | None = None
    for name, _ in watched[:MAX_BUDGETS_INSPECTED]:
        try:
            got = _alert_kind(client, account_id, name)
        except READ_ERRORS as exc:
            failure = classify(exc)
            break
        if got is not None:
            kind = got
            if got != FORECASTED:
                break
    alerting: bool | None
    if kind is not None:
        alerting = True
    elif failure is not None or len(watched) > MAX_BUDGETS_INSPECTED:
        alerting = None  # not every budget was read
    else:
        alerting = False

    def result(
        status: Status, reason: Reason, code: str | None = None, caveats: tuple[Caveat, ...] = ()
    ) -> Result:
        return Result(status, reason, len(watched), alerting, has_action, code or None, caveats)

    if alerting or has_action:
        notes: list[Caveat] = []
        if watched and all(filtered for _, filtered in watched):
            notes.append("filtered_budgets")
        if kind == FORECASTED:
            # No actual alert with a subscriber was read: every budget was read without one,
            # or the reads stopped early (fail-closed: the note stays).
            notes.append("forecast_alert")
        return result("ok", "alert" if alerting else "action", caveats=tuple(notes))
    if failure is not None:
        return result("couldnt_check", failure.reason, failure.code)
    if alerting is None:
        return result("couldnt_check", "too_many_budgets")
    # Every cost and usage budget was read and none has a rising alert with a subscriber.
    # Budget actions belong to cost or usage budgets (AWS Budgets user guide,
    # budgets-action-configure), so with no budget there is no action either.
    if watched and has_action is None:
        return result("couldnt_check", actions_failure.reason, actions_failure.code)
    found: MissingReason = "no_alert" if watched else "no_budget"

    # Before saying "missing": a member account cannot see the budgets its management account
    # set on it (AWS Budgets user guide, budgets-managing-costs).
    orgs = session.client("organizations", connectors_aws.STACK_REGION)
    try:
        place = _organization(orgs, account_id)
    except READ_ERRORS as exc:
        # The budgets were read; whether this account is an organization member was not.
        return result("couldnt_check", "org_unreadable", classify(exc).code)
    if place == "member":
        return result("couldnt_check", "budgets_elsewhere")
    if place == "standalone":
        return result("missing", found)
    try:
        members = _other_accounts(orgs)
    except READ_ERRORS:
        # This account's own reads are complete; whether it has members is not known, so the
        # note that their own budgets are not visible from here is kept.
        members = True
    return result("missing", found, caveats=("org_members",) if members else ())
