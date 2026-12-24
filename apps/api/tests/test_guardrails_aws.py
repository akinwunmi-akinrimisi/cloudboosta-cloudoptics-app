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


def action(name: str = "monthly") -> dict[str, Any]:
    return {
        "ActionId": "11111111-2222-3333-4444-555555555555",
        "BudgetName": name,
        "NotificationType": "ACTUAL",
        "ActionType": "APPLY_IAM_POLICY",
        "ActionThreshold": {"ActionThresholdValue": 100.0, "ActionThresholdType": "PERCENTAGE"},
        "Definition": {
            "IamActionDefinition": {
                "PolicyArn": "arn:aws:iam::aws:policy/AWSDenyAll",
                "Roles": ["developers"],
            }
        },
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


def given_actions(s: StubSession, *pages: int, more: bool = False, account: str = ACCOUNT) -> None:
    """One page per number: how many action records it holds (0 or 1, MaxResults is 1); a
    NextToken links each page to the next, and the last one too when ``more``."""
    for i, count in enumerate(pages):
        params: dict[str, Any] = {"AccountId": account, "MaxResults": aws.ACTIONS_PAGE}
        if i:
            params["NextToken"] = f"a{i}"
        response: dict[str, Any] = {"Actions": [action() for _ in range(count)]}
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


def alert_on(session: StubSession, *budgets: dict[str, Any]) -> aws.Result:
    """Budgets listed; the first one has an actual alert with a subscriber."""
    given_budgets(session, list(budgets))
    given_actions(session, 0)
    n = notification()
    given_notifications(session, budgets[0]["BudgetName"], [n])
    given_subscribers(session, budgets[0]["BudgetName"], n)
    return run(session)


@pytest.mark.parametrize(
    "narrowed",
    [
        {"FilterExpression": {"Dimensions": {"Key": "SERVICE", "Values": ["Amazon EC2"]}}},
        {"FilterExpression": {"Tags": {"Key": "team", "Values": ["data"]}}},
        {"CostFilters": {"LinkedAccount": [ACCOUNT]}},
    ],
)
def test_grd_ac1_every_budget_filtered_adds_the_filter_caveat(
    session: Any, narrowed: dict[str, Any]
) -> None:
    # Budgets come with their filters (ShowFilterExpression, in given_budgets): a filtered
    # budget may watch only part of the account's spending.
    got = alert_on(session, budget("ec2", **narrowed), budget("tagged", **narrowed))
    assert (got.status, got.caveats) == ("ok", ("filtered_budgets",))


def test_grd_ac1_one_unfiltered_budget_means_no_filter_caveat(session: Any) -> None:
    ec2 = {"FilterExpression": {"Dimensions": {"Key": "SERVICE", "Values": ["Amazon EC2"]}}}
    got = alert_on(session, budget("ec2", **ec2), budget("everything", CostFilters={}))
    assert (got.status, got.caveats) == ("ok", ())


def test_grd_ac1_an_action_with_no_cost_budget_listed_has_no_filter_caveat(session: Any) -> None:
    # No cost or usage budget listed (a race, or only commitment budgets): nothing to call filtered.
    given_budgets(session, [budget("ri", "RI_COVERAGE")])
    given_actions(session, 1)
    got = run(session)
    assert (got.status, got.reason, got.caveats) == ("ok", "action", ())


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
    given_actions(session, 1)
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
        # Not documented as "no budgets": a list call failed, so nothing was read.
        ("NotFoundException", "error"),
    ],
)
def test_grd_ac6_the_budget_list_failing_is_couldnt_check(
    session: Any, code: str, reason: str
) -> None:
    fails(session, "describe_budgets", code)
    got = run(session)  # nothing else is asked
    assert (got.status, got.reason, got.error_code) == ("couldnt_check", reason, code)
    assert (got.budget_count, got.alerting, got.has_action) == (None, None, None)


def test_grd_ac6_a_failed_second_page_is_couldnt_check(session: Any) -> None:
    session.stub.add_response(
        "describe_budgets",
        {"Budgets": [budget("a")], "NextToken": "b1"},
        {"AccountId": ACCOUNT, "MaxResults": aws.BUDGETS_PAGE, "ShowFilterExpression": True},
    )
    fails(session, "describe_budgets", "ThrottlingException")
    got = run(session)
    assert (got.status, got.reason) == ("couldnt_check", "throttled")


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
    # budget without an alert might still carry one. Organizations is not asked either.
    given_budgets(session, [budget("monthly")])
    given_notifications(session, "monthly", [])
    got = run(session, read_actions=False)
    assert (got.status, got.reason) == ("couldnt_check", "template_too_old")
    assert (got.budget_count, got.alerting, got.has_action) == (1, False, None)
    assert ("organizations", "us-east-1") not in session.asked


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
        "not_connected",
        "error",
    }
    assert set(aws.REASONS) == set(aws.OK_REASONS) | set(aws.MISSING_REASONS) | set(
        aws.COULDNT_CHECK_REASONS
    )
    assert set(aws.CAVEATS) == {"org_members", "filtered_budgets", "forecast_alert"}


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
