"""PRD v2 GRD (stage 3b, AWS only; ADR-026): the read-only AWS Budgets guardrail collector and
the 2.4.0 template permission it reads budget actions with.

The fakes are real botocore ``budgets`` and ``organizations`` clients behind
``botocore.stub.Stubber``, which checks every request and every canned response against the
service model botocore ships (the AWS API references' shapes): a response the API cannot return
is refused at setup. No credentials: the clients are unsigned and the Stubber answers before
anything is sent.

``tests/data/budgets-service-reference.json`` and ``organizations-service-reference.json`` are
the AWS Service Authorization Reference for AWS Budgets and for AWS Organizations,
https://servicereference.us-east-1.amazonaws.com/v1/budgets/budgets.json (fetched 24 Dec 2026;
SHA-256 1a55200afada034cd2784660cc717282a7497cb39987c4477f273182db9cf12f; 16,611 bytes; v1.5,
13 actions) and .../v1/organizations/organizations.json (fetched 24 Dec 2026; SHA-256
c47b0027988c034c517c1b2a470f8f7d73cf41506377de80e2ba47de48336daf; 52,302 bytes; v1.5, 64
actions), stored unchanged.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import boto3
import pytest
from botocore import UNSIGNED
from botocore.config import Config
from botocore.exceptions import EndpointConnectionError
from botocore.stub import Stubber
from test_cloudformation import load

from cloudoptics.connectors import aws as connectors_aws
from cloudoptics.guardrails import aws

ACCOUNT = "111122223333"
MANAGEMENT = "999988887777"
DATA = Path(__file__).parent / "data"
SAR = {
    "budgets": (
        DATA / "budgets-service-reference.json",
        "1a55200afada034cd2784660cc717282a7497cb39987c4477f273182db9cf12f",
    ),
    "organizations": (
        DATA / "organizations-service-reference.json",
        "c47b0027988c034c517c1b2a470f8f7d73cf41506377de80e2ba47de48336daf",
    ),
}


class StubSession:
    """Stands in for ``connectors.aws.AssumedSession``: stubbed ``budgets`` and
    ``organizations`` clients."""

    def __init__(self) -> None:
        unsigned = Config(signature_version=UNSIGNED)
        self.budgets = boto3.session.Session().client(
            "budgets", region_name="us-east-1", config=unsigned
        )
        self.organizations = boto3.session.Session().client(
            "organizations", region_name="us-east-1", config=unsigned
        )
        self.stub = Stubber(self.budgets)
        self.org = Stubber(self.organizations)
        self.asked: list[tuple[str, str]] = []
        # Every operation called, stubbed or not, in order: an unstubbed call raises a
        # BotoCoreError, which the collector may catch, so tests that need "never asked" read it.
        self.calls: list[str] = []
        for c in (self.budgets, self.organizations):
            c.meta.events.register("provide-client-params.*.*", self._called)

    def _called(self, model: Any, **_: Any) -> None:
        self.calls.append(model.name)

    def client(self, service: str, region: str = "us-east-1") -> Any:
        self.asked.append((service, region))
        return self.organizations if service == "organizations" else self.budgets

    def activate(self) -> None:
        self.stub.activate()
        self.org.activate()

    def deactivate(self) -> None:
        self.stub.deactivate()
        self.org.deactivate()

    def assert_done(self) -> None:
        self.stub.assert_no_pending_responses()
        self.org.assert_no_pending_responses()


@pytest.fixture
def session() -> Any:
    s = StubSession()
    s.activate()
    yield s
    s.deactivate()


# Documented shapes (AWS Budgets API reference: Budget, Notification, Action; AWS Organizations
# API reference: DescribeOrganization, ListAccounts).


def budget(name: str, kind: str = "COST", **extra: Any) -> dict[str, Any]:
    return {"BudgetName": name, "TimeUnit": "MONTHLY", "BudgetType": kind, **extra}


def notification(op: str = "GREATER_THAN", kind: str = "ACTUAL", **extra: Any) -> dict[str, Any]:
    return {
        "NotificationType": kind,
        "ComparisonOperator": op,
        "Threshold": 80.0,
        "ThresholdType": "PERCENTAGE",
        "NotificationState": "OK",
        **extra,
    }


# Each action type with its definition (API reference, Action and Definition; botocore 1.45.3).
DEFINITIONS: dict[str, dict[str, Any]] = {
    "APPLY_IAM_POLICY": {
        "IamActionDefinition": {
            "PolicyArn": "arn:aws:iam::aws:policy/AWSDenyAll",
            "Roles": ["developers"],
        }
    },
    "APPLY_SCP_POLICY": {
        "ScpActionDefinition": {"PolicyId": "p-examplepolicy", "TargetIds": ["ou-exam-pleid12"]}
    },
    "RUN_SSM_DOCUMENTS": {
        "SsmActionDefinition": {
            "ActionSubType": "STOP_EC2_INSTANCES",
            "Region": "us-east-1",
            "InstanceIds": ["i-0123456789abcdef0"],
        }
    },
    # An AI cost budget's Bedrock block (user guide, budgets-action-block-bedrock).
    "BLOCK_SERVICE": {"BlockServiceActionDefinition": {"Service": "BEDROCK"}},
}


def action(name: str = "monthly", kind: str = "APPLY_IAM_POLICY") -> dict[str, Any]:
    return {
        "ActionId": "11111111-2222-3333-4444-555555555555",
        "BudgetName": name,
        "NotificationType": "ACTUAL",
        "ActionType": kind,
        "ActionThreshold": {"ActionThresholdValue": 100.0, "ActionThresholdType": "PERCENTAGE"},
        "Definition": DEFINITIONS[kind],
        "ExecutionRoleArn": f"arn:aws:iam::{ACCOUNT}:role/budgets-action",
        "ApprovalModel": "AUTOMATIC",
        "Status": "STANDBY",
        "Subscribers": [{"SubscriptionType": "EMAIL", "Address": "finance@example.com"}],
    }


def given_budgets(s: StubSession, *pages: list[dict[str, Any]], account: str = ACCOUNT) -> None:
    for i, page in enumerate(pages):
        params: dict[str, Any] = {
            "AccountId": account,
            "MaxResults": aws.BUDGETS_PAGE,
            "ShowFilterExpression": True,
        }
        if i:
            params["NextToken"] = f"b{i}"
        response: dict[str, Any] = {"Budgets": page}
        if i < len(pages) - 1:
            response["NextToken"] = f"b{i + 1}"
        s.stub.add_response("describe_budgets", response, params)


def given_actions(
    s: StubSession, *pages: int | dict[str, Any], more: bool = False, account: str = ACCOUNT
) -> None:
    """One page per item (MaxResults is 1): 0 is an empty page, 1 an IAM-policy action on the
    budget "monthly", a dict that action record. A NextToken links each page to the next, and
    the last one too when ``more``."""
    for i, page in enumerate(pages):
        params: dict[str, Any] = {"AccountId": account, "MaxResults": aws.ACTIONS_PAGE}
        if i:
            params["NextToken"] = f"a{i}"
        records = [page] if isinstance(page, dict) else [action() for _ in range(page)]
        response: dict[str, Any] = {"Actions": records}
        if more or i < len(pages) - 1:
            response["NextToken"] = f"a{i + 1}"
        s.stub.add_response("describe_budget_actions_for_account", response, params)


def given_notifications(
    s: StubSession, name: str, *pages: list[dict[str, Any]], account: str = ACCOUNT
) -> None:
    for i, page in enumerate(pages):
        params: dict[str, Any] = {
            "AccountId": account,
            "BudgetName": name,
            "MaxResults": aws.NOTIFICATIONS_PAGE,
        }
        if i:
            params["NextToken"] = f"n{i}"
        response: dict[str, Any] = {"Notifications": page}
        if i < len(pages) - 1:
            response["NextToken"] = f"n{i + 1}"
        s.stub.add_response("describe_notifications_for_budget", response, params)


def given_subscribers(
    s: StubSession, name: str, n: dict[str, Any], count: int = 1, account: str = ACCOUNT
) -> None:
    asked = {k: n[k] for k in ("NotificationType", "ComparisonOperator", "Threshold") if k in n}
    if "ThresholdType" in n:
        asked["ThresholdType"] = n["ThresholdType"]
    # Subscribers is optional in the response; when present it has 1 to 11 items.
    topic = {"SubscriptionType": "SNS", "Address": f"arn:aws:sns:us-east-1:{ACCOUNT}:alerts"}
    response: dict[str, Any] = {"Subscribers": [topic] * count} if count else {}
    s.stub.add_response(
        "describe_subscribers_for_notification",
        response,
        {"AccountId": account, "BudgetName": name, "Notification": asked, "MaxResults": 1},
    )


def no_org(s: StubSession) -> None:
    """DescribeOrganization from an account outside any organization (documented error)."""
    s.org.add_client_error(
        "describe_organization",
        service_error_code="AWSOrganizationsNotInUseException",
        service_message="Your account is not a member of an organization.",
        http_status_code=400,
    )


def in_org(s: StubSession, management: str = MANAGEMENT) -> None:
    arn = f"arn:aws:organizations::{management}"
    s.org.add_response(
        "describe_organization",
        {
            "Organization": {
                "Id": "o-exampleorgid",
                "Arn": f"{arn}:organization/o-exampleorgid",
                "FeatureSet": "ALL",
                "MasterAccountArn": f"{arn}:account/o-exampleorgid/{management}",
                "MasterAccountId": management,
            }
        },
        {},
    )


def org_accounts(s: StubSession, *pages: list[str]) -> None:
    for i, ids in enumerate(pages):
        params: dict[str, Any] = {"MaxResults": aws.ACCOUNTS_PAGE}
        if i:
            params["NextToken"] = f"o{i}"
        accounts = [
            {"Id": a, "Arn": f"arn:aws:organizations::{ACCOUNT}:account/o-exampleorgid/{a}"}
            for a in ids
        ]
        response: dict[str, Any] = {"Accounts": accounts}
        if i < len(pages) - 1:
            response["NextToken"] = f"o{i + 1}"
        s.org.add_response("list_accounts", response, params)


def fails(s: StubSession, method: str, code: str) -> None:
    stub = s.org if method in ("describe_organization", "list_accounts") else s.stub
    stub.add_client_error(method, service_error_code=code, service_message=code)


# The calls before any alert is read: the budget list, then the budget actions.
FIRST_CALLS = ("DescribeBudgets", "DescribeBudgetActionsForAccount")
SUBSCRIBERS = "DescribeSubscribersForNotification"


def run(s: StubSession, *, read_actions: bool = True) -> aws.Result:
    got = aws.check(s, ACCOUNT, read_actions=read_actions)
    s.assert_done()
    return got


# GRD AC1: ok and missing, each from a complete read ---------------------------------------


def test_grd_ac1_cost_budget_with_an_alert_that_has_a_subscriber_is_ok(session: Any) -> None:
    given_budgets(session, [budget("monthly")])
    given_actions(session, 0)
    n = notification()
    given_notifications(session, "monthly", [n])
    given_subscribers(session, "monthly", n)
    got = run(session)
    assert (got.status, got.reason, got.caveats) == ("ok", "alert", ())
    assert (got.budget_count, got.alerting, got.has_action) == (1, True, False)
    # Global endpoint, us-east-1 signing; Organizations is asked only before a "missing".
    assert session.asked == [("budgets", "us-east-1")]


def test_grd_ac1_usage_budget_and_forecast_alerts_count_too(session: Any) -> None:
    # A forecast alert counts, with a caveat: AWS needs about 5 weeks of usage data before it
    # can forecast (AWS Budgets best practices).
    given_budgets(session, [budget("hours", "USAGE")])
    given_actions(session, 0)
    n = notification("EQUAL_TO", "FORECASTED")
    given_notifications(session, "hours", [n])
    given_subscribers(session, "hours", n)
    got = run(session)
    assert (got.status, got.caveats) == ("ok", ("forecast_alert",))


def test_grd_ac1_a_budget_action_alone_is_ok(session: Any) -> None:
    given_budgets(session, [budget("monthly")])
    given_actions(session, 1)
    given_notifications(session, "monthly", [])
    got = run(session)
    assert (got.status, got.reason, got.has_action, got.alerting) == ("ok", "action", True, False)


def test_grd_ac1_one_action_record_is_enough(session: Any) -> None:
    # MaxResults 1: only whether an action exists, never the records (they hold people's
    # addresses, IAM names and instance IDs). given_actions asks with MaxResults 1.
    assert aws.ACTIONS_PAGE == 1
    given_budgets(session, [budget("monthly")])
    given_actions(session, 1)
    given_notifications(session, "monthly", [])
    assert run(session).has_action is True


def test_grd_ac1_an_empty_action_page_with_a_token_reads_the_next(session: Any) -> None:
    # An empty page with a NextToken says nothing yet: the next page is read.
    given_budgets(session, [budget("monthly")])
    given_actions(session, 0, 0, 1)
    given_notifications(session, "monthly", [])
    got = run(session)
    assert (got.status, got.reason, got.has_action) == ("ok", "action", True)


def test_grd_ac1_no_budget_at_all_is_missing(session: Any) -> None:
    given_budgets(session, [])
    given_actions(session, 0)
    no_org(session)
    got = run(session)
    assert (got.status, got.reason, got.caveats) == ("missing", "no_budget", ())
    assert (got.budget_count, got.alerting, got.has_action) == (0, False, False)
    assert session.asked == [("budgets", "us-east-1"), ("organizations", "us-east-1")]


def test_grd_ac1_an_empty_budget_list_may_leave_the_key_out(session: Any) -> None:
    session.stub.add_response(
        "describe_budgets",
        {},
        {"AccountId": ACCOUNT, "MaxResults": aws.BUDGETS_PAGE, "ShowFilterExpression": True},
    )
    given_actions(session, 0)
    no_org(session)
    got = run(session)
    assert (got.status, got.reason, got.budget_count) == ("missing", "no_budget", 0)


def test_grd_ac1_a_budget_without_any_alert_is_missing(session: Any) -> None:
    given_budgets(session, [budget("monthly")])
    given_actions(session, 0)
    given_notifications(session, "monthly", [])
    no_org(session)
    got = run(session)
    assert (got.status, got.reason, got.budget_count, got.alerting) == (
        "missing",
        "no_alert",
        1,
        False,
    )


def test_grd_ac1_an_alert_without_a_subscriber_is_not_a_guardrail(session: Any) -> None:
    given_budgets(session, [budget("monthly")])
    given_actions(session, 0)
    n = notification()
    given_notifications(session, "monthly", [n])
    given_subscribers(session, "monthly", n, count=0)
    no_org(session)
    got = run(session)
    assert (got.status, got.reason) == ("missing", "no_alert")


def test_grd_ac1_only_rising_alerts_count(session: Any) -> None:
    # LESS_THAN fires when spend stays below the line: it does not warn of overspend.
    given_budgets(session, [budget("monthly")])
    given_actions(session, 0)
    given_notifications(session, "monthly", [notification("LESS_THAN")])
    no_org(session)
    got = run(session)  # no subscriber call for a falling alert
    assert (got.status, got.reason) == ("missing", "no_alert")


@pytest.mark.parametrize(
    "kind",
    [
        "RI_UTILIZATION",
        "RI_COVERAGE",
        "SAVINGS_PLANS_UTILIZATION",
        "SAVINGS_PLANS_COVERAGE",
    ],
)
def test_grd_ac1_commitment_budgets_do_not_watch_spend(session: Any, kind: str) -> None:
    given_budgets(session, [budget("ri", kind)])
    given_actions(session, 0)
    no_org(session)
    got = run(session)  # never asked for their alerts
    assert (got.status, got.reason, got.budget_count) == ("missing", "no_budget", 0)


def test_grd_ac1_a_budget_or_alert_deleted_mid_check_has_no_alert(session: Any) -> None:
    # NotFoundException for a budget or alert just listed: it is gone, so it guards nothing.
    given_budgets(session, [budget("gone"), budget("alert-gone")])
    given_actions(session, 0)
    fails(session, "describe_notifications_for_budget", "NotFoundException")
    n = notification()
    given_notifications(session, "alert-gone", [n])
    fails(session, "describe_subscribers_for_notification", "NotFoundException")
    no_org(session)
    got = run(session)
    assert (got.status, got.reason, got.budget_count) == ("missing", "no_alert", 2)


def test_grd_ac1_an_alert_deleted_mid_check_does_not_hide_the_next_one(session: Any) -> None:
    given_budgets(session, [budget("monthly")])
    given_actions(session, 0)
    first, second = notification(), notification("GREATER_THAN", "FORECASTED")
    given_notifications(session, "monthly", [first, second])
    fails(session, "describe_subscribers_for_notification", "NotFoundException")
    given_subscribers(session, "monthly", second)
    got = run(session)
    assert (got.status, got.reason) == ("ok", "alert")


def test_grd_ac1_every_page_is_read(session: Any) -> None:
    given_budgets(session, [budget("a", "RI_COVERAGE")], [budget("b")])
    given_actions(session, 0)
    late = notification("GREATER_THAN", "FORECASTED")
    given_notifications(session, "b", [notification("LESS_THAN")], [late])
    given_subscribers(session, "b", late)
    got = run(session)
    assert (got.status, got.budget_count) == ("ok", 1)


def test_grd_ac1_the_first_alerting_budget_ends_the_search(session: Any) -> None:
    given_budgets(session, [budget("a"), budget("b")])
    given_actions(session, 0)
    n = notification()
    given_notifications(session, "a", [n])
    given_subscribers(session, "a", n)
    got = run(session)
    assert (got.status, got.budget_count) == ("ok", 2)
    assert session.calls == [*FIRST_CALLS, "DescribeNotificationsForBudget", SUBSCRIBERS]


# Our own guide sets up an 80% actual alert and a 100% forecast alert. A forecast alert can't
# fire until AWS has about 5 weeks of usage data (budgets-best-practices), so an actual alert is
# preferred, and the forecast caveat stays only when no actual alert with a subscriber was read.


def test_grd_ac1_an_actual_alert_after_a_forecast_one_drops_the_caveat(session: Any) -> None:
    given_budgets(session, [budget("monthly")])
    given_actions(session, 0)
    forecast, actual = notification(kind="FORECASTED"), notification()
    given_notifications(session, "monthly", [forecast, actual])
    given_subscribers(session, "monthly", forecast)
    given_subscribers(session, "monthly", actual)
    got = run(session)
    assert (got.status, got.reason, got.alerting, got.caveats) == ("ok", "alert", True, ())


def test_grd_ac1_an_actual_alert_before_a_forecast_one_ends_the_search(session: Any) -> None:
    given_budgets(session, [budget("monthly"), budget("other")])
    given_actions(session, 0)
    actual, forecast = notification(), notification(kind="FORECASTED")
    given_notifications(session, "monthly", [actual, forecast])
    given_subscribers(session, "monthly", actual)
    got = run(session)
    assert (got.status, got.reason, got.alerting, got.caveats) == ("ok", "alert", True, ())
    # Neither the forecast alert's subscribers nor "other" is asked about.
    assert session.calls == [*FIRST_CALLS, "DescribeNotificationsForBudget", SUBSCRIBERS]


@pytest.mark.parametrize("names", [("forecast", "actual"), ("actual", "forecast")])
def test_grd_ac1_an_actual_alert_on_any_budget_beats_a_forecast_alert(
    session: Any, names: tuple[str, str]
) -> None:
    given_budgets(session, [budget(name) for name in names])
    given_actions(session, 0)
    for name in names:
        n = notification(kind="FORECASTED" if name == "forecast" else "ACTUAL")
        given_notifications(session, name, [n])
        given_subscribers(session, name, n)
        if name == "actual":
            break  # the search ends at the first actual alert
    got = run(session)
    assert (got.status, got.reason, got.alerting, got.caveats) == ("ok", "alert", True, ())
    asked = names.index("actual") + 1
    assert session.calls.count("DescribeNotificationsForBudget") == asked


def test_grd_ac1_a_forecast_alert_alone_keeps_the_caveat_after_every_budget(
    session: Any,
) -> None:
    given_budgets(session, [budget("a"), budget("b"), budget("c")])
    given_actions(session, 0)
    forecast = notification(kind="FORECASTED")
    given_notifications(session, "a", [forecast])
    given_subscribers(session, "a", forecast)
    given_notifications(session, "b", [notification("LESS_THAN")])
    silent = notification()
    given_notifications(session, "c", [silent])
    given_subscribers(session, "c", silent, count=0)
    got = run(session)
    assert (got.status, got.reason, got.alerting, got.caveats) == (
        "ok",
        "alert",
        True,
        ("forecast_alert",),
    )


def test_grd_ac6_a_failure_after_a_forecast_alert_keeps_ok_and_the_caveat(session: Any) -> None:
    # A forecast alert with a subscriber was read, so the answer stays ok; no actual alert was
    # read, so the caveat stays.
    given_budgets(session, [budget("a"), budget("b")])
    given_actions(session, 0)
    forecast = notification(kind="FORECASTED")
    given_notifications(session, "a", [forecast])
    given_subscribers(session, "a", forecast)
    fails(session, "describe_notifications_for_budget", "ThrottlingException")
    got = run(session)
    assert (got.status, got.reason, got.alerting, got.caveats) == (
        "ok",
        "alert",
        True,
        ("forecast_alert",),
    )


def test_grd_ac6_too_many_budgets_after_a_forecast_alert_keeps_ok_and_the_caveat(
    session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(aws, "MAX_BUDGETS_INSPECTED", 1)
    given_budgets(session, [budget("a"), budget("b")])
    given_actions(session, 0)
    forecast = notification(kind="FORECASTED")
    given_notifications(session, "a", [forecast])
    given_subscribers(session, "a", forecast)
    got = run(session)
    assert (got.status, got.reason, got.alerting, got.caveats) == (
        "ok",
        "alert",
        True,
        ("forecast_alert",),
    )
    assert session.calls.count("DescribeNotificationsForBudget") == 1  # "b" is not asked about


def test_grd_ac1_threshold_type_is_optional_in_the_alert(session: Any) -> None:
    given_budgets(session, [budget("monthly")])
    given_actions(session, 0)
    n = notification()
    del n["ThresholdType"]
    given_notifications(session, "monthly", [n])
    given_subscribers(session, "monthly", n)
    assert run(session).status == "ok"


def alert(session: StubSession, name: str, kind: str = "ACTUAL") -> None:
    """The budget ``name`` has one rising alert of ``kind`` with a subscriber."""
    n = notification(kind=kind)
    given_notifications(session, name, [n])
    given_subscribers(session, name, n)


def alert_on(session: StubSession, b: dict[str, Any]) -> aws.Result:
    """One budget, with an actual alert that has a subscriber."""
    given_budgets(session, [b])
    given_actions(session, 0)
    alert(session, b["BudgetName"])
    return run(session)


# What part of the spending a budget watches (SHOULD-FIX 1 of the second review). The note comes
# from the budget the answer rests on, never from the other budgets.
EC2 = {"FilterExpression": {"Dimensions": {"Key": "SERVICE", "Values": ["Amazon EC2"]}}}
# An AI cost budget: a COST budget with the PublicOnDemandCost or EstimatedContractedCost metric
# (user guide, create-ai-cost-budget, "Creating an AI cost budget with the API"); per person
# with SpendAttributions and BudgetLimitDimensions (API reference, Budget).
AI = {"Metrics": ["PublicOnDemandCost"]}
PER_PRINCIPAL = {
    "SpendAttributions": ["IAM_PRINCIPAL"],
    "BudgetLimitDimensions": [{"Key": "IAM_PRINCIPAL", "Type": "DIMENSION"}],
}
CUSTOM_VIEW = {
    "BillingViewArn": f"arn:aws:billing::{ACCOUNT}:billingview/custom-46f47cb2-a11d-43f3-983d"
}


@pytest.mark.parametrize(
    ("shape", "caveats"),
    [
        (EC2, ("partial_filter",)),
        ({"FilterExpression": {"Tags": {"Key": "team", "Values": ["data"]}}}, ("partial_filter",)),
        ({"CostFilters": {"LinkedAccount": [ACCOUNT]}}, ("partial_filter",)),
        (AI, ("partial_ai",)),
        ({"Metrics": ["EstimatedContractedCost"]}, ("partial_ai",)),
        ({"SpendAttributions": ["IDENTITY_CENTER_USER"]}, ("partial_people",)),
        (
            {"BudgetLimitDimensions": [{"Key": "IDENTITY_CENTER_USER", "Type": "DIMENSION"}]},
            ("partial_people",),
        ),
        (CUSTOM_VIEW, ("partial_view",)),
        # Another account's primary view is not this account's spending.
        (
            {"BillingViewArn": f"arn:aws:billing::{MANAGEMENT}:billingview/primary"},
            ("partial_view",),
        ),
        ({**AI, **PER_PRINCIPAL, **EC2}, ("partial_filter", "partial_ai", "partial_people")),
    ],
)
def test_grd_ac1_an_alert_on_a_partial_budget_says_what_it_leaves_out(
    session: Any, shape: dict[str, Any], caveats: tuple[str, ...]
) -> None:
    got = alert_on(session, budget("narrow", **shape))
    assert (got.status, got.reason, got.alerting, got.caveats) == ("ok", "alert", True, caveats)


@pytest.mark.parametrize(
    "shape",
    [
        {},
        {"CostFilters": {}},
        {"Metrics": ["UnblendedCost"]},
        {"Metrics": ["AmortizedCost", "UnblendedCost"]},
        # The account's own primary view: everything the account sees by default (Billing API
        # reference, ListBillingViews: "Every AWS account has a unique PRIMARY billing view").
        {"BillingViewArn": f"arn:aws:billing::{ACCOUNT}:billingview/primary"},
        {"BillingViewArn": f"arn:aws-cn:billing::{ACCOUNT}:billingview/primary"},
    ],
)
def test_grd_ac1_an_alert_on_a_whole_account_budget_has_no_note(
    session: Any, shape: dict[str, Any]
) -> None:
    got = alert_on(session, budget("everything", **shape))
    assert (got.status, got.caveats) == ("ok", ())


def test_grd_ac1_a_filtered_alert_beside_a_silent_whole_budget_still_says_partial(
    session: Any,
) -> None:
    # Reviewer probe P1: the note is about the budget with the alert, not about all budgets.
    given_budgets(session, [budget("ec2-only", **EC2), budget("everything")])
    given_actions(session, 0)
    alert(session, "ec2-only")
    given_notifications(session, "everything", [])
    got = run(session)
    assert (got.status, got.reason, got.caveats) == ("ok", "alert", ("partial_filter",))


def test_grd_ac1_an_ai_cost_budget_per_principal_is_partial(session: Any) -> None:
    # Reviewer probe P2: an AI cost budget counts only Bedrock, Kiro and AWS Quick spend, here
    # per IAM principal, and AWS gives it a 100% alert by default (create-ai-cost-budget).
    got = alert_on(session, budget("bedrock-per-user", **AI, **PER_PRINCIPAL))
    assert (got.status, got.reason, got.caveats) == (
        "ok",
        "alert",
        ("partial_ai", "partial_people"),
    )


@pytest.mark.parametrize("names", [("narrow", "whole"), ("whole", "narrow")])
def test_grd_ac1_an_actual_alert_on_a_whole_account_budget_is_preferred(
    session: Any, names: tuple[str, str]
) -> None:
    shapes = {"narrow": EC2, "whole": {}}
    given_budgets(session, [budget(name, **shapes[name]) for name in names])
    given_actions(session, 0)
    for name in names:
        alert(session, name)
        if name == "whole":
            break  # an actual alert on a whole-account budget ends the search
    got = run(session)
    assert (got.status, got.reason, got.caveats) == ("ok", "alert", ())
    assert session.calls.count("DescribeNotificationsForBudget") == names.index("whole") + 1


@pytest.mark.parametrize("names", [("narrow", "forecast"), ("forecast", "narrow")])
def test_grd_ac1_an_actual_alert_on_a_partial_budget_beats_a_forecast_one(
    session: Any, names: tuple[str, str]
) -> None:
    # Actual before forecast (final review N-a), then whole account before partial: the note
    # is the partial budget's, and no forecast note.
    given_budgets(session, [budget(n, **(EC2 if n == "narrow" else {})) for n in names])
    given_actions(session, 0)
    for name in names:
        alert(session, name, "ACTUAL" if name == "narrow" else "FORECASTED")
    got = run(session)
    assert (got.status, got.reason, got.caveats) == ("ok", "alert", ("partial_filter",))


@pytest.mark.parametrize("names", [("narrow", "whole"), ("whole", "narrow")])
def test_grd_ac1_forecast_alerts_prefer_a_whole_account_budget_too(
    session: Any, names: tuple[str, str]
) -> None:
    shapes = {"narrow": EC2, "whole": {}}
    given_budgets(session, [budget(name, **shapes[name]) for name in names])
    given_actions(session, 0)
    for name in names:
        alert(session, name, "FORECASTED")
    got = run(session)
    assert (got.status, got.reason, got.caveats) == ("ok", "alert", ("forecast_alert",))


# Between two partial budgets (final review, nit 1): the one that leaves out fewer kinds of
# spending, and on a tie the first AWS lists, so the note names what the kept budget leaves out.
AI_PER_USER = {**AI, **PER_PRINCIPAL}
SHAPES: dict[str, dict[str, Any]] = {"ec2": EC2, "ai": AI, "ai-per-user": AI_PER_USER, "all": {}}


@pytest.mark.parametrize("names", [("ec2", "ai-per-user"), ("ai-per-user", "ec2")])
def test_grd_ac1_the_alert_whose_budget_leaves_out_less_is_kept(
    session: Any, names: tuple[str, str]
) -> None:
    given_budgets(session, [budget(n, **SHAPES[n]) for n in names])
    given_actions(session, 0)
    for name in names:
        alert(session, name)
    got = run(session)
    assert (got.status, got.reason, got.caveats) == ("ok", "alert", ("partial_filter",))


@pytest.mark.parametrize(
    ("names", "caveats"),
    [(("ec2", "ai"), ("partial_filter",)), (("ai", "ec2"), ("partial_ai",))],
)
def test_grd_ac1_between_two_equally_partial_alerts_the_first_listed_is_kept(
    session: Any, names: tuple[str, str], caveats: tuple[str, ...]
) -> None:
    given_budgets(session, [budget(n, **SHAPES[n]) for n in names])
    given_actions(session, 0)
    for name in names:
        alert(session, name)
    got = run(session)
    assert (got.status, got.reason, got.caveats) == ("ok", "alert", caveats)


# Budget.Metrics (final review, nit 2) is an allow-list. These are the values the API reference
# documents (Budget, read 24 Dec 2026), the same as botocore's Metric enum.
DOCUMENTED_METRICS = {
    "BlendedCost",
    "UnblendedCost",
    "AmortizedCost",
    "NetUnblendedCost",
    "NetAmortizedCost",
    "UsageQuantity",
    "NormalizedUsageAmount",
    "Hours",
    "PublicOnDemandCost",
    "EstimatedContractedCost",
}


def test_grd_ac1_every_documented_metric_is_whole_account_or_ai() -> None:
    model = StubSession().budgets.meta.service_model
    assert set(model.shape_for("Metric").enum) == DOCUMENTED_METRICS
    assert aws.WHOLE_METRICS | aws.AI_METRICS == DOCUMENTED_METRICS
    assert not aws.WHOLE_METRICS & aws.AI_METRICS
    assert {"PublicOnDemandCost", "EstimatedContractedCost"} == aws.AI_METRICS


@pytest.mark.parametrize("metric", sorted(aws.WHOLE_METRICS))
def test_grd_ac1_a_budget_on_each_whole_account_metric_has_no_note(
    session: Any, metric: str
) -> None:
    got = alert_on(session, budget("everything", Metrics=[metric]))
    assert (got.status, got.reason, got.caveats) == ("ok", "alert", ())


@pytest.mark.parametrize("metric", ["SomeFutureAiMetric", "unblendedcost"])
def test_grd_ac1_a_metric_not_known_to_be_whole_account_is_partial(
    session: Any, metric: str
) -> None:
    # Reviewer probe F3: a metric AWS adds later may count only part of the spending, as the AI
    # cost metrics do, so it is never taken as whole-account.
    got = alert_on(session, budget("future", Metrics=[metric]))
    assert (got.status, got.reason, got.caveats) == ("ok", "alert", ("partial_metric",))


def test_grd_ac1_an_unknown_metric_loses_to_a_whole_account_alert(session: Any) -> None:
    given_budgets(session, [budget("future", Metrics=["SomeFutureAiMetric"]), budget("all")])
    given_actions(session, 0)
    alert(session, "future")
    alert(session, "all")
    got = run(session)
    assert (got.status, got.reason, got.caveats) == ("ok", "alert", ())


# A budget AWS marks UNHEALTHY is not being updated (API reference, HealthStatus): its alerts are
# not counted (BLOCKER 1 of the second review). The reason AWS gives stays in memory, for the log.
HEALTH_REASONS = (
    "BILLING_VIEW_NO_ACCESS",
    "BILLING_VIEW_UNHEALTHY",
    "FILTER_INVALID",
    "MULTI_YEAR_HISTORICAL_DATA_DISABLED",
    "IDENTITY_CENTER_PREFERENCE_CHANGED",
)


def sick(reason: str = "MULTI_YEAR_HISTORICAL_DATA_DISABLED") -> dict[str, Any]:
    return {"HealthStatus": {"Status": "UNHEALTHY", "StatusReason": reason}}


def test_grd_ac6_the_documented_health_reasons_are_known() -> None:
    import botocore.session

    model = botocore.session.get_session().get_service_model("budgets")
    assert model.shape_for("HealthStatusReason").enum == list(HEALTH_REASONS)
    assert model.shape_for("HealthStatusValue").enum == ["HEALTHY", "UNHEALTHY"]
    assert set(aws.HEALTH_REASONS) == set(HEALTH_REASONS)


@pytest.mark.parametrize("reason", HEALTH_REASONS)
def test_grd_ac6_an_alert_only_on_an_unhealthy_budget_is_couldnt_check(
    session: Any, reason: str
) -> None:
    # Reviewer probe P3.
    given_budgets(session, [budget("monthly", **sick(reason))])
    given_actions(session, 0)
    alert(session, "monthly")
    got = run(session)  # Organizations is not asked: this is not a would-be "missing"
    assert (got.status, got.reason, got.error_code) == ("couldnt_check", "budget_unhealthy", reason)
    assert (got.budget_count, got.alerting, got.caveats) == (1, False, ())
    assert "monthly" not in repr(got)


def test_grd_ac6_an_unhealthy_budget_without_a_reason_is_still_unhealthy(session: Any) -> None:
    given_budgets(session, [budget("monthly", HealthStatus={"Status": "UNHEALTHY"})])
    given_actions(session, 0)
    alert(session, "monthly")
    got = run(session)
    assert (got.status, got.reason, got.error_code) == (
        "couldnt_check",
        "budget_unhealthy",
        "UNHEALTHY",
    )


def test_grd_ac6_a_budget_with_only_a_health_reason_is_unhealthy(session: Any) -> None:
    # A reason with no status is not proof of health: fail closed (OWASP ASVS V16.5.3).
    given_budgets(session, [budget("monthly", HealthStatus={"StatusReason": "FILTER_INVALID"})])
    given_actions(session, 0)
    alert(session, "monthly")
    got = run(session)
    assert (got.status, got.reason, got.error_code) == (
        "couldnt_check",
        "budget_unhealthy",
        "FILTER_INVALID",
    )


@pytest.mark.parametrize(
    "health",
    [{}, {"HealthStatus": {"Status": "HEALTHY"}}, {"HealthStatus": {"LastUpdatedTime": 1}}],
)
def test_grd_ac1_a_healthy_budget_or_one_without_a_status_counts(
    session: Any, health: dict[str, Any]
) -> None:
    got = alert_on(session, budget("monthly", **health))
    assert (got.status, got.reason) == ("ok", "alert")


@pytest.mark.parametrize("names", [("sick", "well"), ("well", "sick")])
def test_grd_ac1_a_healthy_alert_beside_an_unhealthy_one_is_ok(
    session: Any, names: tuple[str, str]
) -> None:
    given_budgets(session, [budget(n, **(sick() if n == "sick" else EC2)) for n in names])
    given_actions(session, 0)
    for name in names:
        alert(session, name)
    got = run(session)  # the caveat is the healthy budget's, never the unhealthy one's
    assert (got.status, got.reason, got.alerting, got.caveats) == (
        "ok",
        "alert",
        True,
        ("partial_filter",),
    )


def test_grd_ac6_a_failed_read_after_an_unhealthy_alert_is_that_failure(session: Any) -> None:
    # Not every budget was read, so whether a healthy one has an alert is unknown.
    given_budgets(session, [budget("sick", **sick()), budget("other")])
    given_actions(session, 0)
    alert(session, "sick")
    fails(session, "describe_notifications_for_budget", "ThrottlingException")
    got = run(session)
    assert (got.status, got.reason, got.alerting) == ("couldnt_check", "throttled", None)


def test_grd_ac6_an_unhealthy_alert_on_an_old_template_says_unhealthy(session: Any) -> None:
    # Budget actions are unread, but what is known for sure is that the only alert is on a
    # budget AWS isn't updating: that is what the founder can fix.
    given_budgets(session, [budget("monthly", **sick("FILTER_INVALID"))])
    alert(session, "monthly")
    got = run(session, read_actions=False)
    assert (got.status, got.reason, got.has_action) == ("couldnt_check", "budget_unhealthy", None)


def test_grd_ac6_an_unhealthy_budget_without_an_alert_is_plain_missing(session: Any) -> None:
    given_budgets(session, [budget("monthly", **sick())])
    given_actions(session, 0)
    given_notifications(session, "monthly", [])
    no_org(session)
    got = run(session)
    assert (got.status, got.reason) == ("missing", "no_alert")


# Budget actions: read one record at a time, kept only as yes or no. A Bedrock block alone is not
# an account-wide guardrail: its SCP doesn't apply to the management account, and it stops only
# new Bedrock requests (user guide, budgets-action-block-bedrock).


@pytest.mark.parametrize("kind", ["APPLY_IAM_POLICY", "APPLY_SCP_POLICY", "RUN_SSM_DOCUMENTS"])
def test_grd_ac1_an_action_of_each_kind_counts(session: Any, kind: str) -> None:
    given_budgets(session, [budget("monthly")])
    given_actions(session, action(kind=kind))
    given_notifications(session, "monthly", [])
    got = run(session)
    assert (got.status, got.reason, got.has_action, got.caveats) == ("ok", "action", True, ())


def test_grd_ac1_a_bedrock_block_alone_is_not_a_guardrail(session: Any) -> None:
    given_budgets(session, [budget("bedrock", **AI)])
    given_actions(session, action("bedrock", "BLOCK_SERVICE"))
    given_notifications(session, "bedrock", [])
    no_org(session)
    got = run(session)
    assert (got.status, got.reason, got.has_action) == ("missing", "no_alert", False)


def test_grd_ac1_the_read_goes_on_past_a_bedrock_block(session: Any) -> None:
    given_budgets(session, [budget("bedrock", **AI), budget("monthly")])
    given_actions(session, action("bedrock", "BLOCK_SERVICE"), action("monthly"))
    given_notifications(session, "bedrock", [])
    given_notifications(session, "monthly", [])
    got = run(session)
    assert (got.status, got.reason, got.has_action, got.caveats) == ("ok", "action", True, ())


def test_grd_ac6_endless_bedrock_blocks_are_couldnt_check(session: Any) -> None:
    given_budgets(session, [budget("bedrock", **AI)])
    blocks = [action("bedrock", "BLOCK_SERVICE")] * aws.ACTION_PAGES
    given_actions(session, *blocks, more=True)
    given_notifications(session, "bedrock", [])
    no_org(session)
    got = run(session)
    assert (got.status, got.reason, got.has_action) == ("couldnt_check", "error", None)
    assert got.error_code == "PagesUnfinishedError"


def test_grd_ac1_an_action_on_a_partial_budget_says_so(session: Any) -> None:
    given_budgets(session, [budget("ec2", **EC2)])
    given_actions(session, action("ec2"))
    given_notifications(session, "ec2", [])
    got = run(session)
    assert (got.status, got.reason, got.caveats) == ("ok", "action", ("partial_filter",))


@pytest.mark.parametrize("names", [("ec2", "monthly"), ("monthly", "ec2")])
def test_grd_ac1_an_action_on_a_whole_account_budget_is_preferred(
    session: Any, names: tuple[str, str]
) -> None:
    given_budgets(session, [budget("ec2", **EC2), budget("monthly")])
    given_actions(session, *[action(n) for n in names][: names.index("monthly") + 1], more=True)
    given_notifications(session, "ec2", [])
    given_notifications(session, "monthly", [])
    got = run(session)  # the read stops at the whole-account action, though more pages exist
    assert (got.status, got.reason, got.caveats) == ("ok", "action", ())


def test_grd_ac1_a_partial_action_stays_when_the_pages_run_out(session: Any) -> None:
    # A real action was read; whether a better one exists is unknown, so the note stays.
    given_budgets(session, [budget("ec2", **EC2)])
    given_actions(session, action("ec2"), *([0] * (aws.ACTION_PAGES - 1)), more=True)
    given_notifications(session, "ec2", [])
    got = run(session)
    assert (got.status, got.reason, got.has_action, got.caveats) == (
        "ok",
        "action",
        True,
        ("partial_filter",),
    )


def test_grd_ac6_an_action_only_on_an_unhealthy_budget_is_couldnt_check(session: Any) -> None:
    given_budgets(session, [budget("monthly", **sick("BILLING_VIEW_NO_ACCESS"))])
    given_actions(session, action("monthly"))
    given_notifications(session, "monthly", [])
    got = run(session)
    assert (got.status, got.reason, got.has_action, got.error_code) == (
        "couldnt_check",
        "budget_unhealthy",
        False,
        "BILLING_VIEW_NO_ACCESS",
    )


@pytest.mark.parametrize(
    ("names", "caveats"),
    [(("ec2", "ai"), ("partial_filter",)), (("ai", "ec2"), ("partial_ai",))],
)
def test_grd_ac1_between_two_equally_partial_actions_the_first_listed_is_kept(
    session: Any, names: tuple[str, str], caveats: tuple[str, ...]
) -> None:
    # Reviewer probe E1 (final review, nit 1): keeping the last partial action instead of the
    # first changes the note, so the tie-break is explicit: the first action AWS lists.
    given_budgets(session, [budget("ec2", **EC2), budget("ai", **AI)])
    given_actions(session, *[action(n) for n in names])
    given_notifications(session, "ec2", [])
    given_notifications(session, "ai", [])
    got = run(session)
    assert (got.status, got.reason, got.has_action, got.caveats) == ("ok", "action", True, caveats)


@pytest.mark.parametrize("names", [("ec2", "ai-per-user"), ("ai-per-user", "ec2")])
def test_grd_ac1_the_action_whose_budget_leaves_out_less_is_kept(
    session: Any, names: tuple[str, str]
) -> None:
    given_budgets(session, [budget("ec2", **EC2), budget("ai-per-user", **AI_PER_USER)])
    given_actions(session, *[action(n) for n in names])
    given_notifications(session, "ec2", [])
    given_notifications(session, "ai-per-user", [])
    got = run(session)
    assert (got.status, got.reason, got.caveats) == ("ok", "action", ("partial_filter",))


# A whole-account action beats a partial or forecast alert (final review, nit 4; reviewer probe
# G1): the answer rests on the action, with no note. Without one, the alert's notes stay.
@pytest.mark.parametrize("names", [("ec2", "all"), ("all", "ec2")])
@pytest.mark.parametrize("forecast", [False, True])
def test_grd_ac1_a_whole_account_action_beats_a_partial_or_forecast_alert(
    session: Any, names: tuple[str, str], forecast: bool
) -> None:
    given_budgets(session, [budget(n, **SHAPES[n]) for n in names])
    given_actions(session, action("all"))
    for name in names:
        if name == "ec2":
            alert(session, "ec2", "FORECASTED" if forecast else "ACTUAL")
        else:
            given_notifications(session, "all", [])
    got = run(session)
    assert (got.status, got.reason, got.alerting, got.has_action, got.caveats) == (
        "ok",
        "action",
        True,
        True,
        (),
    )


def test_grd_ac1_a_whole_account_action_beats_a_forecast_whole_account_alert(
    session: Any,
) -> None:
    given_budgets(session, [budget("all")])
    given_actions(session, action("all"))
    alert(session, "all", "FORECASTED")
    got = run(session)
    assert (got.status, got.reason, got.caveats) == ("ok", "action", ())


@pytest.mark.parametrize("forecast", [False, True])
def test_grd_ac1_a_partial_alert_keeps_its_notes_beside_a_partial_action(
    session: Any, forecast: bool
) -> None:
    given_budgets(session, [budget("ec2", **EC2), budget("ai", **AI)])
    given_actions(session, action("ai"))
    alert(session, "ec2", "FORECASTED" if forecast else "ACTUAL")
    given_notifications(session, "ai", [])
    got = run(session)
    notes = ("partial_filter", "forecast_alert") if forecast else ("partial_filter",)
    assert (got.status, got.reason, got.has_action, got.caveats) == ("ok", "alert", True, notes)


def test_grd_ac1_an_actual_whole_account_alert_still_comes_first(session: Any) -> None:
    given_budgets(session, [budget("all")])
    given_actions(session, action("all"))
    alert(session, "all")
    got = run(session)
    assert (got.status, got.reason, got.has_action, got.caveats) == ("ok", "alert", True, ())


# A budget action of a type this code does not know (final review, nit 3; ADR-026 fail closed):
# never counted, never read as "no action". The record keeps a documented Definition so the
# Stubber accepts it; only ActionType is new.
def unknown_action(name: str = "monthly", kind: str = "SOME_FUTURE_TYPE") -> dict[str, Any]:
    record = action(name)
    record["ActionType"] = kind
    return record


def test_grd_ac6_an_unknown_action_type_alone_is_couldnt_check(session: Any) -> None:
    given_budgets(session, [budget("monthly")])
    given_actions(session, unknown_action())
    given_notifications(session, "monthly", [])
    got = run(session)
    assert (got.status, got.reason, got.alerting, got.has_action, got.error_code) == (
        "couldnt_check",
        "action_type_unknown",
        False,
        None,
        "SOME_FUTURE_TYPE",
    )
    assert got.caveats == ()
    assert "DescribeOrganization" not in session.calls


@pytest.mark.parametrize("kind", ["some future type", "block_service", "X" * 65])
def test_grd_ac6_an_action_type_that_is_not_an_enum_value_is_logged_as_unknown(
    session: Any, kind: str
) -> None:
    given_budgets(session, [budget("monthly")])
    given_actions(session, unknown_action(kind=kind))
    given_notifications(session, "monthly", [])
    got = run(session)
    assert (got.reason, got.has_action, got.error_code) == ("action_type_unknown", None, "UNKNOWN")


@pytest.mark.parametrize("first", [True, False])
def test_grd_ac1_an_unknown_action_type_beside_one_that_counts_is_ok(
    session: Any, first: bool
) -> None:
    # The counted action on a whole-account budget ends the read either way.
    given_budgets(session, [budget("monthly")])
    if first:
        given_actions(session, unknown_action(), action())
    else:
        given_actions(session, action(), more=True)
    given_notifications(session, "monthly", [])
    got = run(session)
    assert (got.status, got.reason, got.has_action, got.caveats) == ("ok", "action", True, ())


def test_grd_ac1_an_unknown_action_type_does_not_hide_an_alert(session: Any) -> None:
    given_budgets(session, [budget("monthly")])
    given_actions(session, unknown_action())
    alert(session, "monthly")
    got = run(session)
    assert (got.status, got.reason, got.alerting, got.has_action) == ("ok", "alert", True, None)


def test_grd_ac6_an_unknown_action_type_on_an_unhealthy_budget_is_unhealthy(
    session: Any,
) -> None:
    given_budgets(session, [budget("monthly", **sick("FILTER_INVALID"))])
    given_actions(session, unknown_action())
    given_notifications(session, "monthly", [])
    got = run(session)
    assert (got.status, got.reason, got.has_action, got.error_code) == (
        "couldnt_check",
        "budget_unhealthy",
        False,
        "FILTER_INVALID",
    )


def test_grd_ac6_an_unhealthy_budget_is_named_before_an_unknown_action_type(
    session: Any,
) -> None:
    # Both are "couldn't check" and nothing is counted either way; the unhealthy budget comes
    # first, since fixing it in AWS is a step the user can take.
    given_budgets(session, [budget("sick", **sick("FILTER_INVALID")), budget("monthly")])
    given_actions(session, action("sick"), unknown_action("monthly"))
    given_notifications(session, "sick", [])
    given_notifications(session, "monthly", [])
    got = run(session)
    assert (got.status, got.reason, got.has_action) == ("couldnt_check", "budget_unhealthy", None)


def test_grd_ac1_an_unknown_action_type_on_a_budget_not_listed_does_not_count(
    session: Any,
) -> None:
    given_budgets(session, [budget("ri", "RI_COVERAGE")])
    given_actions(session, unknown_action())
    no_org(session)
    got = run(session)
    assert (got.status, got.reason, got.has_action) == ("missing", "no_budget", False)


def test_grd_ac6_an_unknown_action_type_then_unfinished_pages_is_couldnt_check(
    session: Any,
) -> None:
    given_budgets(session, [budget("monthly")])
    given_actions(session, unknown_action(), *([0] * (aws.ACTION_PAGES - 1)), more=True)
    given_notifications(session, "monthly", [])
    no_org(session)
    got = run(session)
    assert (got.status, got.reason, got.has_action) == ("couldnt_check", "error", None)
    assert got.error_code == "PagesUnfinishedError"


def test_grd_ac1_an_action_on_a_budget_not_listed_does_not_count(session: Any) -> None:
    # Actions belong to cost or usage budgets (budgets-action-configure): one whose budget is not
    # a listed cost or usage budget (deleted in between, or a commitment budget) guards nothing.
    given_budgets(session, [budget("ri", "RI_COVERAGE")])
    given_actions(session, action("monthly"))
    no_org(session)
    got = run(session)
    assert (got.status, got.reason, got.has_action) == ("missing", "no_budget", False)


def test_grd_ac1_a_management_account_with_members_is_missing_with_a_caveat(
    session: Any,
) -> None:
    # Budgets that member accounts set for themselves are not visible from here (AWS Budgets
    # user guide, budgets-managing-costs): the management account's own answer stands.
    given_budgets(session, [])
    given_actions(session, 0)
    in_org(session, ACCOUNT)
    org_accounts(session, [ACCOUNT, "222233334444"])
    got = run(session)
    assert (got.status, got.reason, got.caveats) == ("missing", "no_budget", ("org_members",))


def test_grd_ac1_a_management_account_alone_is_plain_missing(session: Any) -> None:
    given_budgets(session, [budget("monthly")])
    given_actions(session, 0)
    given_notifications(session, "monthly", [])
    in_org(session, ACCOUNT)
    org_accounts(session, [ACCOUNT])
    got = run(session)
    assert (got.status, got.reason, got.caveats) == ("missing", "no_alert", ())


def test_grd_ac1_an_empty_accounts_page_with_a_token_reads_on(session: Any) -> None:
    # Organizations' List calls can return an empty page with a NextToken (ListAccounts note).
    given_budgets(session, [])
    given_actions(session, 0)
    in_org(session, ACCOUNT)
    org_accounts(session, [], [ACCOUNT], ["222233334444"])
    assert run(session).caveats == ("org_members",)


@pytest.mark.parametrize("code", ["AccessDeniedException", "TooManyRequestsException"])
def test_grd_ac1_an_unreadable_member_list_keeps_the_caveat(session: Any, code: str) -> None:
    # The management account's own reads are complete, so it is still missing; whether it has
    # members is unknown, so the Overview says their own budgets are not visible.
    given_budgets(session, [])
    given_actions(session, 0)
    in_org(session, ACCOUNT)
    fails(session, "list_accounts", code)
    got = run(session)
    assert (got.status, got.caveats) == ("missing", ("org_members",))


def test_grd_ac1_the_result_holds_no_budget_names_or_addresses(session: Any) -> None:
    given_budgets(session, [budget("payroll-secret")])
    given_actions(session, action("payroll-secret"))
    given_notifications(session, "payroll-secret", [])
    got = run(session)
    assert "payroll-secret" not in repr(got) and "example.com" not in repr(got)


# GRD AC6: every failed or unread fact is "couldn't check", never "missing" -----------------


@pytest.mark.parametrize(
    ("code", "reason"),
    [
        ("AccessDeniedException", "access_denied"),
        ("AccessDenied", "access_denied"),
        ("ThrottlingException", "throttled"),
        ("TooManyRequestsException", "throttled"),
        ("InternalErrorException", "error"),
        ("InvalidParameterException", "error"),
        # Not documented as "no budgets" (unproven U1, ADR-026): its own reason, never "none".
        ("NotFoundException", "budget_list_not_found"),
    ],
)
def test_grd_ac6_the_budget_list_failing_is_couldnt_check(
    session: Any, code: str, reason: str
) -> None:
    fails(session, "describe_budgets", code)
    got = run(session)  # nothing else is asked
    assert (got.status, got.reason, got.error_code) == ("couldnt_check", reason, code)
    assert (got.budget_count, got.alerting, got.has_action) == (None, None, None)


@pytest.mark.parametrize(
    ("code", "reason"),
    [("ThrottlingException", "throttled"), ("NotFoundException", "error")],
)
def test_grd_ac6_a_failed_second_page_is_couldnt_check(
    session: Any, code: str, reason: str
) -> None:
    # A NotFoundException after a page of budgets says nothing about "no budgets": an error.
    session.stub.add_response(
        "describe_budgets",
        {"Budgets": [budget("a")], "NextToken": "b1"},
        {"AccountId": ACCOUNT, "MaxResults": aws.BUDGETS_PAGE, "ShowFilterExpression": True},
    )
    fails(session, "describe_budgets", code)
    got = run(session)
    assert (got.status, got.reason, got.error_code) == ("couldnt_check", reason, code)


@pytest.mark.parametrize(
    ("code", "reason"),
    [("AccessDeniedException", "access_denied"), ("ThrottlingException", "throttled")],
)
def test_grd_ac6_an_alert_read_failing_is_couldnt_check(
    session: Any, code: str, reason: str
) -> None:
    given_budgets(session, [budget("monthly"), budget("other")])
    given_actions(session, 0)
    fails(session, "describe_notifications_for_budget", code)
    got = run(session)  # stops at the first failure: "other" is not asked about
    assert (got.status, got.reason, got.budget_count, got.alerting) == (
        "couldnt_check",
        reason,
        2,
        None,
    )


def test_grd_ac6_a_subscriber_read_failing_is_couldnt_check(session: Any) -> None:
    given_budgets(session, [budget("monthly")])
    given_actions(session, 0)
    n = notification()
    given_notifications(session, "monthly", [n])
    fails(session, "describe_subscribers_for_notification", "InternalErrorException")
    got = run(session)
    assert (got.status, got.reason, got.error_code) == (
        "couldnt_check",
        "error",
        "InternalErrorException",
    )


def test_grd_ac6_a_network_failure_is_couldnt_check(session: Any) -> None:
    class Down:
        def client(self, service: str, region: str = "us-east-1") -> Any:
            return self

        def get_paginator(self, name: str) -> Any:
            raise EndpointConnectionError(endpoint_url="https://budgets.amazonaws.com")

    got = aws.check(Down(), ACCOUNT, read_actions=True)
    assert (got.status, got.reason, got.error_code) == (
        "couldnt_check",
        "error",
        "EndpointConnectionError",
    )


def test_grd_ac6_an_old_template_leaves_budget_actions_unread(session: Any) -> None:
    # Below 2.4.0 the billing role cannot read budget actions: they are not asked for, and a
    # budget without an alert might still carry one.
    given_budgets(session, [budget("monthly")])
    given_notifications(session, "monthly", [])
    no_org(session)
    got = run(session, read_actions=False)
    assert (got.status, got.reason) == ("couldnt_check", "template_too_old")
    assert (got.budget_count, got.alerting, got.has_action) == (1, False, None)
    assert "DescribeBudgetActionsForAccount" not in session.calls


@pytest.mark.parametrize("found", ["no_budget", "no_alert"])
def test_grd_ac6_a_member_account_on_an_old_template_is_budgets_elsewhere(
    session: Any, found: str
) -> None:
    # Review N2: the Organizations read is granted on every stack, so it runs before "budget
    # actions not checked": a member account gets "couldn't see every budget", not the guide
    # that tells it to create a budget its management account may already have set.
    given_budgets(session, [budget("monthly")] if found == "no_alert" else [])
    if found == "no_alert":
        given_notifications(session, "monthly", [])
    in_org(session, MANAGEMENT)
    got = run(session, read_actions=False)
    assert (got.status, got.reason) == ("couldnt_check", "budgets_elsewhere")
    assert session.calls[-1] == "DescribeOrganization"


def test_grd_ac6_an_old_template_whose_organization_is_unreadable_says_actions_unread(
    session: Any,
) -> None:
    # Two facts unread: the actions reason is kept, since it comes with the update that fixes it.
    given_budgets(session, [budget("monthly")])
    given_notifications(session, "monthly", [])
    fails(session, "describe_organization", "AccessDeniedException")
    got = run(session, read_actions=False)
    assert (got.status, got.reason, got.error_code) == ("couldnt_check", "template_too_old", None)


def test_grd_ac6_an_old_template_on_a_management_account_says_actions_unread(
    session: Any,
) -> None:
    given_budgets(session, [budget("monthly")])
    given_notifications(session, "monthly", [])
    in_org(session, ACCOUNT)
    got = run(session, read_actions=False)  # its member list is not needed for this answer
    assert (got.status, got.reason, got.caveats) == ("couldnt_check", "template_too_old", ())
    assert "ListAccounts" not in session.calls


def test_grd_ac6_an_old_template_still_finds_an_alert(session: Any) -> None:
    given_budgets(session, [budget("monthly")])
    n = notification()
    given_notifications(session, "monthly", [n])
    given_subscribers(session, "monthly", n)
    got = run(session, read_actions=False)
    assert (got.status, got.reason, got.has_action) == ("ok", "alert", None)


def test_grd_ac6_an_old_template_with_no_budget_is_missing(session: Any) -> None:
    # Budget actions belong to cost or usage budgets (AWS Budgets user guide,
    # budgets-action-configure): with none of those there can be no action either.
    given_budgets(session, [budget("ri", "RI_UTILIZATION")])
    no_org(session)
    got = run(session, read_actions=False)
    assert (got.status, got.reason, got.has_action) == ("missing", "no_budget", None)


@pytest.mark.parametrize(
    ("code", "reason"),
    [("AccessDeniedException", "access_denied"), ("ThrottlingException", "throttled")],
)
def test_grd_ac6_a_failed_action_read_is_couldnt_check(
    session: Any, code: str, reason: str
) -> None:
    given_budgets(session, [budget("monthly")])
    fails(session, "describe_budget_actions_for_account", code)
    given_notifications(session, "monthly", [])
    no_org(session)
    got = run(session)
    assert (got.status, got.reason, got.has_action, got.alerting) == (
        "couldnt_check",
        reason,
        None,
        False,
    )


def test_grd_ac6_a_failed_action_read_does_not_hide_an_alert(session: Any) -> None:
    given_budgets(session, [budget("monthly")])
    fails(session, "describe_budget_actions_for_account", "AccessDeniedException")
    n = notification()
    given_notifications(session, "monthly", [n])
    given_subscribers(session, "monthly", n)
    got = run(session)
    assert (got.status, got.reason, got.has_action) == ("ok", "alert", None)


def test_grd_ac6_a_network_failure_reading_actions_is_couldnt_check(
    session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A connection error (after botocore's retries) on the action read is a failed read like an
    # AWS error: the alerts are still read, and with none found the answer is couldn't check.
    def down(**_: Any) -> Any:
        raise EndpointConnectionError(endpoint_url="https://budgets.amazonaws.com")

    monkeypatch.setattr(session.budgets, "describe_budget_actions_for_account", down)
    given_budgets(session, [budget("monthly")])
    given_notifications(session, "monthly", [])
    no_org(session)
    got = run(session)
    assert (got.status, got.reason, got.error_code, got.has_action, got.alerting) == (
        "couldnt_check",
        "error",
        "EndpointConnectionError",
        None,
        False,
    )


def test_grd_ac6_endless_empty_action_pages_are_couldnt_check(session: Any) -> None:
    # Empty pages that keep promising more: after ACTION_PAGES of them the answer is unknown.
    given_budgets(session, [budget("monthly")])
    given_actions(session, *([0] * aws.ACTION_PAGES), more=True)
    given_notifications(session, "monthly", [])
    no_org(session)
    got = run(session)  # no page past ACTION_PAGES is asked for
    assert (got.status, got.reason, got.has_action) == ("couldnt_check", "error", None)
    assert got.error_code == "PagesUnfinishedError"


def test_grd_ac6_an_action_does_not_hide_an_alert_read_failure_from_ok(session: Any) -> None:
    # An action is a guardrail even when a budget's alerts could not be read.
    given_budgets(session, [budget("monthly")])
    given_actions(session, 1)
    fails(session, "describe_notifications_for_budget", "ThrottlingException")
    got = run(session)
    assert (got.status, got.reason, got.alerting) == ("ok", "action", None)


def test_grd_ac6_too_many_budgets_to_inspect_is_couldnt_check(
    session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(aws, "MAX_BUDGETS_INSPECTED", 2)
    given_budgets(session, [budget("a"), budget("b"), budget("c")])
    given_actions(session, 0)
    given_notifications(session, "a", [])
    given_notifications(session, "b", [])
    got = run(session)  # "c" is not asked about
    assert (got.status, got.reason, got.budget_count, got.alerting) == (
        "couldnt_check",
        "too_many_budgets",
        3,
        None,
    )


def test_grd_ac6_exactly_the_limit_is_read_in_full(
    session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(aws, "MAX_BUDGETS_INSPECTED", 2)
    given_budgets(session, [budget("a"), budget("b")])
    given_actions(session, 0)
    given_notifications(session, "a", [])
    given_notifications(session, "b", [])
    no_org(session)
    got = run(session)
    assert (got.status, got.reason, got.alerting) == ("missing", "no_alert", False)


@pytest.mark.parametrize("found", ["no_budget", "no_alert"])
def test_grd_ac6_a_member_account_is_couldnt_check_budgets_elsewhere(
    session: Any, found: str
) -> None:
    # A budget the management account set on this account is not visible from here (AWS
    # Budgets user guide, budgets-managing-costs), so no alert here does not mean none at all.
    given_budgets(session, [budget("monthly")] if found == "no_alert" else [])
    given_actions(session, 0)
    if found == "no_alert":
        given_notifications(session, "monthly", [])
    in_org(session, MANAGEMENT)
    got = run(session)
    assert (got.status, got.reason, got.caveats) == ("couldnt_check", "budgets_elsewhere", ())


@pytest.mark.parametrize(
    "code",
    [
        "AccessDeniedException",
        "TooManyRequestsException",
        "ServiceException",
        "ConcurrentModificationException",
    ],
)
@pytest.mark.parametrize("found", ["no_budget", "no_alert"])
def test_grd_ac6_an_organizations_failure_is_couldnt_check_org_unreadable(
    session: Any, code: str, found: str
) -> None:
    # The budgets were read; whether the account is an organization member was not. Its own
    # reason, so the page never says AWS refused to let Cloudoptics read the budgets.
    given_budgets(session, [budget("monthly")] if found == "no_alert" else [])
    given_actions(session, 0)
    if found == "no_alert":
        given_notifications(session, "monthly", [])
    fails(session, "describe_organization", code)
    got = run(session)
    assert (got.status, got.reason, got.error_code) == ("couldnt_check", "org_unreadable", code)


def test_grd_ac6_an_organizations_network_failure_is_couldnt_check(
    session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    def down(**_: Any) -> Any:
        raise EndpointConnectionError(endpoint_url="https://organizations.us-east-1.amazonaws.com")

    monkeypatch.setattr(session.organizations, "describe_organization", down)
    given_budgets(session, [])
    given_actions(session, 0)
    got = run(session)
    assert (got.status, got.reason, got.error_code) == (
        "couldnt_check",
        "org_unreadable",
        "EndpointConnectionError",
    )


def test_grd_ac6_every_couldnt_check_reason_is_known() -> None:
    assert set(aws.COULDNT_CHECK_REASONS) == {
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
    }
    assert set(aws.REASONS) == set(aws.OK_REASONS) | set(aws.MISSING_REASONS) | set(
        aws.COULDNT_CHECK_REASONS
    )
    assert set(aws.CAVEATS) == {
        "org_members",
        "forecast_alert",
        "partial_filter",
        "partial_ai",
        "partial_metric",
        "partial_people",
        "partial_view",
    }


# GRD AC2: settings-read permissions only, on the billing role, in template 2.4.0 ------------


def sar(service: str = "budgets") -> dict[str, Any]:
    path, digest = SAR[service]
    raw = path.read_bytes()
    assert hashlib.sha256(raw).hexdigest() == digest  # stored unchanged
    return json.loads(raw)  # type: ignore[no-any-return]


def billing_statements(name: str = "cloudoptics-access.yaml") -> list[dict[str, Any]]:
    role = load(name)["Resources"]["BillingRole"]["Properties"]
    return [s for p in role["Policies"] for s in p["PolicyDocument"]["Statement"]]


def actions_of(statements: list[dict[str, Any]]) -> set[str]:
    out: set[str] = set()
    for s in statements:
        body = s["If"][1] if "If" in s else s
        acts = body["Action"]
        out |= {acts} if isinstance(acts, str) else set(acts)
    return out


def test_grd_ac2_every_call_is_a_read_granted_on_the_billing_role() -> None:
    granted = actions_of(billing_statements())
    for op, action_name in aws.OPERATION_ACTION.items():
        service, name = action_name.split(":", 1)
        catalogue = sar(service)
        entry = {a["Name"]: a for a in catalogue["Actions"]}[name]
        assert entry["Annotations"]["Properties"]["IsWrite"] is False, op
        assert entry["Annotations"]["Properties"]["IsPermissionManagement"] is False, op
        assert action_name in granted, op
        ops = {o["Name"]: o for o in catalogue.get("Operations", [])}
        authorized = {f"{a['Service']}:{a['Name']}" for a in ops[op]["AuthorizedActions"]}
        assert action_name in authorized, op


def test_grd_ac2_the_organizations_reads_need_no_new_permission() -> None:
    # DescribeOrganization and ListAccounts are already on every billing role: the published
    # 2.3.0 access stack and the older billing-role.yaml.
    org = {a for a in aws.OPERATION_ACTION.values() if a.startswith("organizations:")}
    assert org == {"organizations:DescribeOrganization", "organizations:ListAccounts"}
    for name in ("published/cloudoptics-access.yaml", "billing-role.yaml"):
        assert org <= actions_of(billing_statements(name)), name


def test_grd_ac2_the_new_permission_is_one_read_with_no_resource_type() -> None:
    [stmt] = [s for s in billing_statements() if s.get("Sid") == "BudgetGuardrails"]
    assert stmt == {
        "Sid": "BudgetGuardrails",
        "Effect": "Allow",
        "Action": ["budgets:DescribeBudgetActionsForAccount"],
        "Resource": "*",
    }
    [entry] = [a for a in sar()["Actions"] if a["Name"] == "DescribeBudgetActionsForAccount"]
    assert entry.get("Resources", []) == []  # SAR: no resource type, so Resource "*"


def test_grd_ac2_no_budgets_write_anywhere_in_the_templates() -> None:
    writes = {
        f"budgets:{a['Name']}"
        for a in sar()["Actions"]
        if a["Annotations"]["Properties"]["IsWrite"]
        or a["Annotations"]["Properties"]["IsPermissionManagement"]
    }
    assert "budgets:CreateBudgetAction" in writes and "budgets:ModifyBudget" in writes
    for name in ("cloudoptics-access.yaml", "billing-role.yaml"):
        granted = actions_of(billing_statements(name))
        assert not {a for a in granted if a.startswith("budgets:")} & writes, name
        assert not [a for a in granted if a.startswith("budgets:") and "*" in a], name


def test_grd_ac2_older_roles_already_read_budgets_and_alerts() -> None:
    # The budget, alert and subscriber reads need budgets:ViewBudget, granted since the first
    # billing role: only the action read is new in 2.4.0.
    assert "budgets:ViewBudget" in actions_of(billing_statements("billing-role.yaml"))
    assert "budgets:DescribeBudgetActionsForAccount" not in actions_of(
        billing_statements("billing-role.yaml")
    )


def test_grd_ac2_template_is_2_4_0_and_the_published_copy_is_not() -> None:
    template = load("cloudoptics-access.yaml")
    assert template["Metadata"]["cloudoptics"]["templateVersion"] == "2.4.0"
    assert template["Resources"]["Setup"]["Properties"]["TemplateVersion"] == "2.4.0"
    assert template["Outputs"]["TemplateVersion"]["Value"] == "2.4.0"
    assert connectors_aws.ACCESS_TEMPLATE_VERSION == "2.4.0"
    assert connectors_aws.GUARDRAIL_TEMPLATE_VERSION == "2.4.0"
    # Publishing is an owner action (Staging setup): the hosted copy stays 2.3.0 until then.
    published = load("published/cloudoptics-access.yaml")
    assert published["Metadata"]["cloudoptics"]["templateVersion"] == "2.3.0"
    assert "budgets:DescribeBudgetActionsForAccount" not in actions_of(
        billing_statements("published/cloudoptics-access.yaml")
    )


@pytest.mark.parametrize(
    ("stack", "version", "reads"),
    [
        ("cloudoptics-access", "2.4.0", True),
        ("cloudoptics-access", "2.10.0", True),
        ("cloudoptics-access", "2.3.0", False),
        ("cloudoptics-access", None, False),
        ("cloudoptics-billing-access", "2.4.0", False),  # the older billing-role.yaml
        (None, None, False),
    ],
)
def test_grd_ac6_only_a_2_4_0_access_stack_reads_actions(
    stack: str | None, version: str | None, reads: bool
) -> None:
    assert aws.reads_actions(stack, version) is reads
