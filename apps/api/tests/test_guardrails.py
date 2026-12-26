"""PRD v2 GRD (stage 3b, AWS only; ADR-026): the guardrail check stored per connection, its
jobs, its route and the optional 2.4.0 access update. The collector's own paths are in
test_guardrails_aws.py; here its stubbed answers go through the service and the database."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime
from typing import Any

import pytest
from fake_aws import client_error
from httpx import AsyncClient
from test_access_connect import account, callback_body, link_params, new_link
from test_connections import workspace as connections_workspace
from test_digest import member
from test_guardrails_aws import (
    StubSession,
    budget,
    fails,
    given_actions,
    given_budgets,
    given_notifications,
    given_subscribers,
    in_org,
    no_org,
    notification,
    org_accounts,
    unknown_action,
)
from test_ingestion import connected

from cloudoptics import providers
from cloudoptics.connectors import aws as connectors_aws
from cloudoptics.platform.settings import get_settings


class StubFactory:
    """Stands in for ``connectors.aws.SessionFactory``."""

    def __init__(self, session: StubSession) -> None:
        self.session = session
        self.error: Exception | None = None
        self.calls: list[tuple[str, str, str]] = []

    def assume(self, role_arn: str, external_id: str, name: str) -> StubSession:
        self.calls.append((role_arn, external_id, name))
        if self.error is not None:
            raise self.error
        return self.session


@pytest.fixture(autouse=True)
def _guardrail_check_on(monkeypatch: pytest.MonkeyPatch) -> None:
    # Off by default until the owner publishes template 2.4.0 (ADR-026); these tests turn it
    # on, and test_grd_ac6_off_by_default_hides_the_route_the_poll_and_the_connect_job off.
    monkeypatch.setattr(get_settings(), "guardrail_check", True)


@pytest.fixture
def budgets() -> Iterator[StubFactory]:
    from cloudoptics.connectors import service

    s = StubSession()
    s.activate()
    factory = StubFactory(s)
    service.set_session_factory(factory)
    yield factory
    service.set_session_factory(None)
    s.deactivate()


async def aws_connection(client: AsyncClient, login, owner_sql, **stack: str | None):  # type: ignore[no-untyped-def]
    """A healthy AWS connection; ``stack`` sets ``stack_name`` and ``stack_version``."""
    tenant, connection, headers = await connected(client, login, owner_sql)
    acct = str(
        owner_sql("SELECT provider_account_id FROM cloud_connection WHERE id = %s", connection)[0][
            0
        ]
    )
    if stack:
        owner_sql(
            "UPDATE cloud_connection SET stack_name = %s, stack_version = %s WHERE id = %s",
            stack.get("name"),
            stack.get("version"),
            connection,
        )
    return tenant, connection, headers, acct


def alerting(s: StubSession, acct: str, *, actions: bool = True) -> None:
    given_budgets(s, [budget("monthly")], account=acct)
    if actions:
        given_actions(s, 0, account=acct)
    n = notification()
    given_notifications(s, "monthly", [n], account=acct)
    given_subscribers(s, "monthly", n, account=acct)


def no_alert(s: StubSession, acct: str, *, actions: bool = True) -> None:
    given_budgets(s, [budget("monthly")], account=acct)
    if actions:
        given_actions(s, 0, account=acct)
    given_notifications(s, "monthly", [], account=acct)


def no_budget(s: StubSession, acct: str) -> None:
    """No budget, from an account outside any organization: "missing"."""
    given_budgets(s, [], account=acct)
    no_org(s)


async def run(tenant: str, connection: str) -> str:
    import uuid

    from cloudoptics.guardrails import service

    return await service.check(uuid.UUID(tenant), uuid.UUID(connection))


async def listed(client: AsyncClient, tenant: str, headers: dict[str, str]) -> dict[str, Any]:
    r = await client.get(f"/v1/tenants/{tenant}/guardrails", headers=headers)
    assert r.status_code == 200, r.text
    return r.json()  # type: ignore[no-any-return]


def stored(owner_sql, connection: str) -> list[tuple[Any, ...]]:  # type: ignore[no-untyped-def]
    return owner_sql(  # type: ignore[no-any-return]
        "SELECT status, reason, budget_count, alerting, has_action, verdict, verdict_at, "
        "status_since, checked_at FROM guardrail_check WHERE connection_id = %s",
        connection,
    )


# GRD AC1: checked with the billing role, stored, listed ------------------------------------


async def test_grd_ac1_a_healthy_connection_is_checked_with_the_billing_role(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, budgets: StubFactory
) -> None:
    tenant, connection, headers, acct = await aws_connection(client, login, owner_sql)
    alerting(budgets.session, acct, actions=False)  # the older billing role: no action read
    assert await run(tenant, connection) == "ok"
    budgets.session.assert_done()
    [(role_arn, external_id, name)] = budgets.calls
    conn = owner_sql("SELECT role_arn FROM cloud_connection WHERE id = %s", connection)[0][0]
    assert role_arn == conn and external_id and name.endswith("-guardrails")
    body = await listed(client, tenant, headers)
    assert body["enabled"] is True
    [check] = body["checks"]
    assert check["connectionId"] == connection and check["provider"] == "aws"
    assert check["accountId"] == acct
    assert (check["status"], check["reason"], check["budgetCount"], check["alerting"]) == (
        "ok",
        "alert",
        1,
        True,
    )
    assert check["hasAction"] is None and check["lastVerdict"] == "ok"
    assert check["caveats"] == [] and check["checkedAt"] and check["statusSince"]
    assert check["updateAvailable"] is False  # 2.4.0 not published (owner action)


async def test_grd_ac1_a_2_4_0_stack_reads_budget_actions(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, budgets: StubFactory
) -> None:
    tenant, connection, headers, acct = await aws_connection(
        client, login, owner_sql, name="cloudoptics-access", version="2.4.0"
    )
    given_budgets(budgets.session, [budget("monthly")], account=acct)
    given_actions(budgets.session, 1, account=acct)
    given_notifications(budgets.session, "monthly", [], account=acct)
    assert await run(tenant, connection) == "ok"
    [check] = (await listed(client, tenant, headers))["checks"]
    assert (check["reason"], check["hasAction"]) == ("action", True)
    [row] = stored(owner_sql, connection)
    assert row[:5] == ("ok", "action", 1, False, True)
    version = owner_sql(
        "SELECT template_version FROM guardrail_check WHERE connection_id = %s", connection
    )
    assert version == [("2.4.0",)]


async def test_grd_ac3_missing_comes_first(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, budgets: StubFactory
) -> None:
    tenant, first, headers, acct = await aws_connection(client, login, owner_sql)
    more = []
    for _ in range(2):
        other = account()
        r = await client.post(
            f"/v1/tenants/{tenant}/connections", json={"awsAccountId": other}, headers=headers
        )
        more.append((r.json()["connection"]["id"], other))
    (second, other), (third, _) = more
    # The third is working but not checked yet.
    for working in (second, third):
        owner_sql("UPDATE cloud_connection SET status = 'healthy' WHERE id = %s", working)
    alerting(budgets.session, acct, actions=False)
    no_budget(budgets.session, other)
    assert await run(tenant, first) == "ok"
    assert await run(tenant, second) == "missing"
    checks = (await listed(client, tenant, headers))["checks"]
    assert [(c["connectionId"], c["status"], c["reason"]) for c in checks] == [
        (second, "missing", "no_budget"),
        (third, "couldnt_check", "not_checked_yet"),
        (first, "ok", "alert"),
    ]


async def test_grd_ac6_a_connection_not_yet_checked_is_couldnt_check(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql
) -> None:
    # A blank list must never look like "all covered": an AWS connection with no check yet
    # is listed as couldn't check.
    tenant, connection, headers, acct = await aws_connection(client, login, owner_sql)
    r = await client.post(
        f"/v1/tenants/{tenant}/connections", json={"awsAccountId": account()}, headers=headers
    )
    other = r.json()["connection"]["id"]  # not AWS: GRD for other clouds is Phase 7
    owner_sql("UPDATE cloud_connection SET provider = 'gcp' WHERE id = %s", other)
    [check] = (await listed(client, tenant, headers))["checks"]
    assert (check["connectionId"], check["accountId"]) == (connection, acct)
    assert (check["status"], check["reason"]) == ("couldnt_check", "not_checked_yet")
    assert (check["checkedAt"], check["statusSince"], check["lastVerdict"]) == (None, None, None)
    assert (check["budgetCount"], check["alerting"], check["hasAction"]) == (None, None, None)
    assert check["caveats"] == []


@pytest.mark.parametrize(
    ("status", "shown"),
    [
        ("pending", False),
        ("validating", False),
        ("healthy", True),
        ("degraded", True),
        ("failed", True),
    ],
)
async def test_grd_ac6_only_connections_the_check_runs_for_are_listed(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, status: str, shown: bool
) -> None:
    # check() skips pending and validating connections, so listing one would say "not checked
    # yet" for ever when it is abandoned. A failed one is checked (as not connected).
    tenant, connection, headers, _ = await aws_connection(client, login, owner_sql)
    owner_sql("UPDATE cloud_connection SET status = %s WHERE id = %s", status, connection)
    checks = (await listed(client, tenant, headers))["checks"]
    assert [(c["connectionId"], c["reason"]) for c in checks] == (
        [(connection, "not_checked_yet")] if shown else []
    )


@pytest.mark.parametrize(("hours", "status"), [(47, "missing"), (49, "couldnt_check")])
async def test_grd_ac6_a_check_older_than_two_days_is_stale(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, budgets: StubFactory, hours: int, status: str
) -> None:
    # The poll runs daily: an answer over 48 hours old is not shown as current.
    tenant, connection, headers, acct = await aws_connection(client, login, owner_sql)
    given_budgets(budgets.session, [], account=acct)
    in_org(budgets.session, acct)  # the management account, with a member
    org_accounts(budgets.session, [acct, "222233334444"])
    assert await run(tenant, connection) == "missing"
    owner_sql(
        "UPDATE guardrail_check SET checked_at = now() - make_interval(hours => %s) "
        "WHERE connection_id = %s",
        hours,
        connection,
    )
    [(checked_at,)] = owner_sql(
        "SELECT checked_at FROM guardrail_check WHERE connection_id = %s", connection
    )
    [check] = (await listed(client, tenant, headers))["checks"]
    assert check["status"] == status and check["lastVerdict"] == "missing"
    assert datetime.fromisoformat(check["checkedAt"].replace("Z", "+00:00")) == checked_at
    if status == "couldnt_check":
        assert (check["reason"], check["caveats"], check["statusSince"]) == ("stale", [], None)
    else:
        assert (check["reason"], check["caveats"]) == ("no_budget", ["org_members"])
        assert check["statusSince"]


async def test_grd_ac3_viewers_read_it_and_disconnected_connections_drop_out(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, budgets: StubFactory
) -> None:
    tenant, connection, _, acct = await aws_connection(client, login, owner_sql)
    no_budget(budgets.session, acct)
    assert await run(tenant, connection) == "missing"
    _, viewer = await member(client, login, owner_sql, {"id": tenant}, "viewer")
    assert len((await listed(client, tenant, viewer))["checks"]) == 1
    owner_sql("UPDATE cloud_connection SET status = 'disconnected' WHERE id = %s", connection)
    assert (await listed(client, tenant, viewer))["checks"] == []


# GRD AC5: the warning clears when a guardrail appears --------------------------------------


async def test_grd_ac5_missing_then_ok_clears_the_warning(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, budgets: StubFactory
) -> None:
    tenant, connection, headers, acct = await aws_connection(client, login, owner_sql)
    no_budget(budgets.session, acct)
    assert await run(tenant, connection) == "missing"
    [before] = stored(owner_sql, connection)
    alerting(budgets.session, acct, actions=False)
    assert await run(tenant, connection) == "ok"
    [after] = stored(owner_sql, connection)
    assert after[:6] == ("ok", "alert", 1, True, None, "ok")
    assert after[6] > before[6]  # verdict_at moved on
    assert after[7] > before[7]  # status changed, so status_since moved on
    [check] = (await listed(client, tenant, headers))["checks"]
    assert check["status"] == "ok" and check["lastVerdict"] == "ok"


async def test_grd_ac5_the_same_status_keeps_its_since(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, budgets: StubFactory
) -> None:
    tenant, connection, _, acct = await aws_connection(client, login, owner_sql)
    no_budget(budgets.session, acct)
    no_budget(budgets.session, acct)
    await run(tenant, connection)
    [first] = stored(owner_sql, connection)
    await run(tenant, connection)
    [second] = stored(owner_sql, connection)
    assert second[7] == first[7] and second[8] > first[8]


# GRD AC6: couldn't check, with the last answer kept -----------------------------------------


async def test_grd_ac6_a_failure_keeps_the_last_answer(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, budgets: StubFactory
) -> None:
    tenant, connection, headers, acct = await aws_connection(client, login, owner_sql)
    no_budget(budgets.session, acct)
    assert await run(tenant, connection) == "missing"
    [before] = stored(owner_sql, connection)
    budgets.session.stub.add_client_error(
        "describe_budgets", service_error_code="AccessDeniedException"
    )
    assert await run(tenant, connection) == "couldnt_check"
    [after] = stored(owner_sql, connection)
    assert after[:5] == ("couldnt_check", "access_denied", None, None, None)
    assert (after[5], after[6]) == ("missing", before[6])  # durable: not destroyed
    [check] = (await listed(client, tenant, headers))["checks"]
    assert (check["status"], check["reason"], check["lastVerdict"]) == (
        "couldnt_check",
        "access_denied",
        "missing",
    )


async def test_grd_ac6_the_role_not_assumed_is_couldnt_check(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, budgets: StubFactory
) -> None:
    tenant, connection, _, _ = await aws_connection(client, login, owner_sql)
    budgets.error = client_error("AccessDenied", "AssumeRole")
    assert await run(tenant, connection) == "couldnt_check"
    assert stored(owner_sql, connection)[0][:2] == ("couldnt_check", "access_denied")
    budgets.error = RuntimeError("anything else")
    assert await run(tenant, connection) == "couldnt_check"
    [row] = stored(owner_sql, connection)
    assert row[:2] == ("couldnt_check", "error") and row[5] is None  # never answered


async def test_3a_3_our_refused_renewal_is_couldnt_check_not_access_denied(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, budgets: StubFactory
) -> None:
    """The broker's renewal refused (``BrokerRenewalError`` keeps AWS's AccessDenied) is about
    our own credentials: "couldn't check" for an error, never ``access_denied``, which tells
    the customer that AWS refused their role and to check the connection (ADR-029 §8)."""
    tenant, connection, headers, _ = await aws_connection(client, login, owner_sql)
    denied = client_error("AccessDenied", "AssumeRole")
    budgets.error = connectors_aws.BrokerRenewalError(denied.response, "AssumeRole")
    assert await run(tenant, connection) == "couldnt_check"
    assert stored(owner_sql, connection)[0][:2] == ("couldnt_check", "error")
    [check] = (await listed(client, tenant, headers))["checks"]
    assert (check["status"], check["reason"]) == ("couldnt_check", "error")


async def test_grd_ac6_an_unreadable_external_id_is_couldnt_check(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, budgets: StubFactory, monkeypatch
) -> None:
    # The decrypt runs inside the fail-closed path: a failure there stores "couldn't check"
    # instead of failing the job and leaving the last answer looking current.
    from cloudoptics.guardrails import service

    class Broken:
        def decrypt(self, *_: Any) -> str:
            raise ValueError("bad key")

    tenant, connection, headers, _ = await aws_connection(client, login, owner_sql)
    monkeypatch.setattr(service, "get_encryptor", lambda: Broken())
    assert await run(tenant, connection) == "couldnt_check"
    assert stored(owner_sql, connection)[0][:2] == ("couldnt_check", "error")
    assert budgets.calls == []
    [check] = (await listed(client, tenant, headers))["checks"]
    assert (check["status"], check["reason"]) == ("couldnt_check", "error")


async def test_grd_ac6_a_member_account_is_stored_as_budgets_elsewhere(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, budgets: StubFactory
) -> None:
    tenant, connection, headers, acct = await aws_connection(client, login, owner_sql)
    given_budgets(budgets.session, [], account=acct)
    in_org(budgets.session)  # managed by another account
    assert await run(tenant, connection) == "couldnt_check"
    [row] = stored(owner_sql, connection)
    assert row[:6] == ("couldnt_check", "budgets_elsewhere", 0, False, None, None)
    [check] = (await listed(client, tenant, headers))["checks"]
    assert (check["status"], check["reason"], check["lastVerdict"]) == (
        "couldnt_check",
        "budgets_elsewhere",
        None,
    )


async def test_grd_ac6_an_unreadable_organization_is_stored_as_org_unreadable(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, budgets: StubFactory
) -> None:
    tenant, connection, headers, acct = await aws_connection(client, login, owner_sql)
    given_budgets(budgets.session, [], account=acct)
    fails(budgets.session, "describe_organization", "AccessDeniedException")
    assert await run(tenant, connection) == "couldnt_check"
    [row] = stored(owner_sql, connection)
    assert row[:6] == ("couldnt_check", "org_unreadable", 0, False, None, None)
    [check] = (await listed(client, tenant, headers))["checks"]
    assert (check["status"], check["reason"]) == ("couldnt_check", "org_unreadable")


async def test_grd_ac1_caveats_are_stored_and_replaced(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, budgets: StubFactory
) -> None:
    tenant, connection, headers, acct = await aws_connection(client, login, owner_sql)
    narrowed = {
        "FilterExpression": {"Tags": {"Key": "team", "Values": ["data"]}},
        "Metrics": ["PublicOnDemandCost"],
        "SpendAttributions": ["IAM_PRINCIPAL"],
        "BillingViewArn": f"arn:aws:billing::{acct}:billingview/custom-46f47cb2",
    }
    given_budgets(budgets.session, [budget("tagged", **narrowed)], account=acct)
    n = notification("GREATER_THAN", "FORECASTED")
    given_notifications(budgets.session, "tagged", [n], account=acct)
    given_subscribers(budgets.session, "tagged", n, account=acct)
    assert await run(tenant, connection) == "ok"
    [check] = (await listed(client, tenant, headers))["checks"]
    assert check["caveats"] == [
        "partial_filter",
        "partial_ai",
        "partial_people",
        "partial_view",
        "forecast_alert",
    ]
    budgets.session.stub.add_client_error("describe_budgets", service_error_code="Throttling")
    assert await run(tenant, connection) == "couldnt_check"
    [check] = (await listed(client, tenant, headers))["checks"]
    assert (check["reason"], check["caveats"]) == ("throttled", [])


async def test_grd_ac6_an_unhealthy_budget_is_stored_without_its_reason(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, budgets: StubFactory, caplog
) -> None:
    # Second review, BLOCKER 1: only the reason "budget_unhealthy" is stored; AWS's own reason
    # goes to the log with the connection id, never the budget's name.
    tenant, connection, headers, acct = await aws_connection(
        client, login, owner_sql, name="cloudoptics-access", version="2.4.0"
    )
    health = {"HealthStatus": {"Status": "UNHEALTHY", "StatusReason": "FILTER_INVALID"}}
    given_budgets(budgets.session, [budget("payroll-sick", **health)], account=acct)
    given_actions(budgets.session, 0, account=acct)
    n = notification()
    given_notifications(budgets.session, "payroll-sick", [n], account=acct)
    given_subscribers(budgets.session, "payroll-sick", n, account=acct)
    with caplog.at_level("INFO", logger="cloudoptics.guardrails.service"):
        assert await run(tenant, connection) == "couldnt_check"
    [row] = stored(owner_sql, connection)
    assert row[:5] == ("couldnt_check", "budget_unhealthy", 1, False, False)
    [check] = (await listed(client, tenant, headers))["checks"]
    assert (check["status"], check["reason"], check["caveats"]) == (
        "couldnt_check",
        "budget_unhealthy",
        [],
    )
    logged = " ".join(r.getMessage() for r in caplog.records)
    assert "budget_unhealthy, FILTER_INVALID" in logged and "payroll-sick" not in logged
    dumped = owner_sql("SELECT row_to_json(g)::text FROM guardrail_check g")[0][0]
    assert "FILTER_INVALID" not in dumped and "payroll-sick" not in dumped


async def test_grd_ac6_a_budget_list_not_found_is_stored_with_its_own_reason(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, budgets: StubFactory
) -> None:
    tenant, connection, headers, _ = await aws_connection(client, login, owner_sql)
    fails(budgets.session, "describe_budgets", "NotFoundException")
    assert await run(tenant, connection) == "couldnt_check"
    [check] = (await listed(client, tenant, headers))["checks"]
    assert (check["status"], check["reason"]) == ("couldnt_check", "budget_list_not_found")


async def test_grd_ac6_an_unknown_action_type_is_stored_with_its_own_reason(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, budgets: StubFactory, caplog
) -> None:
    # Final review, nit 3: an action type this code does not know is neither counted nor "no
    # budget action": has_action stays NULL, and the type goes to the log only.
    tenant, connection, headers, acct = await aws_connection(
        client, login, owner_sql, name="cloudoptics-access", version="2.4.0"
    )
    given_budgets(budgets.session, [budget("payroll")], account=acct)
    given_actions(budgets.session, unknown_action("payroll"), account=acct)
    given_notifications(budgets.session, "payroll", [], account=acct)
    with caplog.at_level("INFO", logger="cloudoptics.guardrails.service"):
        assert await run(tenant, connection) == "couldnt_check"
    [row] = stored(owner_sql, connection)
    assert row[:5] == ("couldnt_check", "action_type_unknown", 1, False, None)
    [check] = (await listed(client, tenant, headers))["checks"]
    assert (check["status"], check["reason"], check["hasAction"], check["caveats"]) == (
        "couldnt_check",
        "action_type_unknown",
        None,
        [],
    )
    logged = " ".join(r.getMessage() for r in caplog.records)
    assert "action_type_unknown, SOME_FUTURE_TYPE" in logged and "payroll" not in logged
    dumped = owner_sql("SELECT row_to_json(g)::text FROM guardrail_check g")[0][0]
    assert "SOME_FUTURE_TYPE" not in dumped and "payroll" not in dumped


async def test_grd_ac1_an_unknown_metric_is_stored_as_partial(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, budgets: StubFactory
) -> None:
    tenant, connection, headers, acct = await aws_connection(client, login, owner_sql)
    given_budgets(budgets.session, [budget("future", Metrics=["SomeFutureAiMetric"])], account=acct)
    n = notification()
    given_notifications(budgets.session, "future", [n], account=acct)
    given_subscribers(budgets.session, "future", n, account=acct)
    assert await run(tenant, connection) == "ok"
    [check] = (await listed(client, tenant, headers))["checks"]
    assert (check["reason"], check["caveats"]) == ("alert", ["partial_metric"])


def test_grd_ac6_the_route_names_every_caveat_the_collector_makes() -> None:
    import typing

    from cloudoptics.guardrails import aws, routes

    field = routes.GuardrailCheckOut.model_fields["caveats"].annotation
    assert set(typing.get_args(typing.get_args(field)[0])) == set(aws.CAVEATS)


async def test_grd_ac3_the_tenant_says_whether_the_check_is_on(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch
) -> None:
    # Review N-d: the Overview reads the switch with the workspace, so with the check on a
    # first load of the check that fails shows the error line, and with it off nothing is asked.
    from test_identity import create_tenant

    tenant, _, headers, _ = await aws_connection(client, login, owner_sql)

    async def seen() -> list[bool]:
        got = await client.get(f"/v1/tenants/{tenant}", headers=headers)
        patched = await client.patch(f"/v1/tenants/{tenant}", json={}, headers=headers)
        assert got.status_code == patched.status_code == 200
        return [got.json()["guardrailCheck"], patched.json()["guardrailCheck"]]

    assert await seen() == [True, True]  # the autouse fixture turns the check on
    assert (await create_tenant(client, headers, name="Second"))["guardrailCheck"] is True
    monkeypatch.setattr(get_settings(), "guardrail_check", False)
    assert await seen() == [False, False]
    assert (await create_tenant(client, headers, name="Third"))["guardrailCheck"] is False


async def test_grd_ac6_a_failed_connection_is_couldnt_check_without_calls(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, budgets: StubFactory
) -> None:
    tenant, connection, _, _ = await aws_connection(client, login, owner_sql)
    owner_sql("UPDATE cloud_connection SET status = 'failed' WHERE id = %s", connection)
    assert await run(tenant, connection) == "couldnt_check"
    assert stored(owner_sql, connection)[0][:2] == ("couldnt_check", "not_connected")
    assert budgets.calls == []
    owner_sql("UPDATE cloud_connection SET status = 'pending' WHERE id = %s", connection)
    owner_sql("DELETE FROM guardrail_check WHERE connection_id = %s", connection)
    assert await run(tenant, connection) == "skipped"
    assert stored(owner_sql, connection) == [] and budgets.calls == []
    import uuid

    assert await run(tenant, str(uuid.uuid4())) == "skipped"  # deleted since it was queued


async def test_grd_ac6_an_old_template_offers_the_update_once_published(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, budgets: StubFactory, monkeypatch
) -> None:
    tenant, connection, headers, acct = await aws_connection(
        client, login, owner_sql, name="cloudoptics-access", version="2.3.0"
    )
    no_alert(budgets.session, acct, actions=False)  # 2.3.0: the action read is not made
    assert await run(tenant, connection) == "couldnt_check"
    budgets.session.stub.assert_no_pending_responses()
    [check] = (await listed(client, tenant, headers))["checks"]
    assert (check["reason"], check["budgetCount"], check["alerting"]) == (
        "template_too_old",
        1,
        False,
    )
    assert check["updateAvailable"] is False  # 2.4.0 not yet published
    monkeypatch.setattr(get_settings(), "access_template_published", "2.4.0")
    [check] = (await listed(client, tenant, headers))["checks"]
    assert check["updateAvailable"] is True
    owner_sql("UPDATE cloud_connection SET stack_version = '2.4.0' WHERE id = %s", connection)
    [check] = (await listed(client, tenant, headers))["checks"]
    assert check["updateAvailable"] is False


@pytest.mark.parametrize(
    ("name", "version"),
    [
        ("cloudoptics-billing-access", None),  # the older billing-role.yaml: a required move
        ("cloudoptics-access", "2.0.0"),  # below 2.1.0: a required update
        ("cloudoptics-access", "2.2.0"),  # optional, and it also brings the map role's reads
        ("cloudoptics-access", "2.3.0"),  # optional, and it only adds the action read
        ("cloudoptics-access", "2.4.0"),  # nothing to offer
    ],
)
async def test_grd_ac6_the_update_link_matches_what_settings_offers(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, name: str, version: str | None
) -> None:
    # Second review, SHOULD-FIX 2: the Overview links to Settings whenever Settings offers an
    # update that would let the check read budget actions, and says no more than that.
    monkeypatch.setattr(get_settings(), "access_template_published", "2.4.0")
    tenant, connection, headers, _ = await aws_connection(
        client, login, owner_sql, name=name, version=version
    )
    [check] = (await listed(client, tenant, headers))["checks"]
    got = await client.get(f"/v1/tenants/{tenant}/connections/{connection}/setup", headers=headers)
    assert got.status_code == 200, got.text
    assert check["updateAvailable"] is got.json()["updateAvailable"] is (version != "2.4.0")


async def test_grd_ac6_the_setting_off_checks_and_shows_nothing(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, budgets: StubFactory, monkeypatch
) -> None:
    tenant, connection, headers, acct = await aws_connection(client, login, owner_sql)
    no_budget(budgets.session, acct)
    assert await run(tenant, connection) == "missing"
    monkeypatch.setattr(get_settings(), "guardrail_check", False)
    assert await run(tenant, connection) == "off"
    assert budgets.calls and len(budgets.calls) == 1
    assert await listed(client, tenant, headers) == {"enabled": False, "checks": []}


async def test_grd_ac6_off_by_default_hides_the_route_the_poll_and_the_connect_job(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, fake_aws, monkeypatch
) -> None:
    # Off until the owner publishes template 2.4.0 and turns it on (ADR-026, owner step).
    from fake_aws import healthy_clients

    import cloudoptics.platform.jobs as platform_jobs
    from cloudoptics.connectors import jobs as connector_jobs
    from cloudoptics.guardrails import jobs
    from cloudoptics.ingestion import jobs as ingestion_jobs
    from cloudoptics.platform.settings import Settings

    assert Settings.model_fields["guardrail_check"].default is False
    monkeypatch.setattr(get_settings(), "guardrail_check", False)
    tenant, headers = await connections_workspace(client, login)
    acct = account()
    fake_aws.clients = healthy_clients(acct)
    r = await client.post(
        f"/v1/tenants/{tenant}/connections", json={"awsAccountId": acct}, headers=headers
    )
    connection = r.json()["connection"]["id"]
    queued: list[str] = []

    async def record(app, tenant_id, connection_id):  # type: ignore[no-untyped-def]
        queued.append(connection_id)

    async def ignore(*_: Any, **__: Any) -> None:
        return None

    monkeypatch.setattr(jobs, "defer_check", record)
    monkeypatch.setattr(ingestion_jobs, "defer_snapshot", ignore)
    monkeypatch.setattr(ingestion_jobs, "defer_ingest", ignore)
    monkeypatch.setattr(connector_jobs, "defer_discovery", ignore)
    monkeypatch.setattr(platform_jobs, "get_job_app", lambda: None)
    assert await connector_jobs.validate_connection(tenant, connection) == "healthy"
    assert await jobs.poll(0) == 0
    assert queued == []  # neither on connect nor daily
    assert await run(tenant, connection) == "off"  # before any read
    assert stored(owner_sql, connection) == []
    assert await listed(client, tenant, headers) == {"enabled": False, "checks": []}


async def test_grd_ac6_the_table_refuses_a_missing_without_a_complete_read(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql
) -> None:
    import psycopg

    tenant, connection, _, _ = await aws_connection(client, login, owner_sql)
    insert = (
        "INSERT INTO guardrail_check (tenant_id, connection_id, status, reason, verdict, "
        "verdict_at) VALUES (%s, %s, %s, %s, %s, %s)"
    )
    bad = [
        ("missing", "access_denied", "missing", "now"),  # a failure reason is never missing
        ("ok", "no_alert", "ok", "now"),
        ("couldnt_check", "alert", None, None),
        ("missing", "no_budget", "ok", "now"),  # a complete read sets the verdict to itself
        ("couldnt_check", "error", "missing", None),  # verdict and its time go together
    ]
    for status, reason, verdict, at in bad:
        row = insert.replace("%s, %s)", "%s, now())" if at else "%s, NULL)")
        with pytest.raises(psycopg.errors.CheckViolation):
            owner_sql(row, tenant, connection, status, reason, verdict)
    good = insert.replace("%s, %s)", "%s, now())")
    owner_sql(good, tenant, connection, "couldnt_check", "throttled", "missing")
    caveat = "UPDATE guardrail_check SET reason = %s, caveats = %s WHERE connection_id = %s"
    with pytest.raises(psycopg.errors.CheckViolation):
        owner_sql(caveat, "error", ["org_members", "anything"], connection)
    with pytest.raises(psycopg.errors.CheckViolation):
        owner_sql(caveat, "error", ["filtered_budgets"], connection)  # replaced by partial_*
    owner_sql(caveat, "budgets_elsewhere", ["org_members"], connection)
    owner_sql(caveat, "org_unreadable", [], connection)
    from cloudoptics.guardrails import aws

    # Every reason and note the collector makes is allowed.
    owner_sql(caveat, "error", list(aws.CAVEATS), connection)
    for reason in aws.COULDNT_CHECK_REASONS:
        owner_sql(caveat, reason, [], connection)
    forced = owner_sql("SELECT relforcerowsecurity FROM pg_class WHERE relname = 'guardrail_check'")
    assert forced == [(True,)]


# Jobs: on connect and daily -----------------------------------------------------------------


async def test_grd_ac1_the_daily_poll_queues_working_and_failed_aws_connections(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch
) -> None:
    import cloudoptics.platform.jobs as platform_jobs
    from cloudoptics.guardrails import jobs

    tenant, healthy, headers, _ = await aws_connection(client, login, owner_sql)
    ids = {}
    for status in ("failed", "pending", "disconnected"):
        r = await client.post(
            f"/v1/tenants/{tenant}/connections", json={"awsAccountId": account()}, headers=headers
        )
        ids[status] = r.json()["connection"]["id"]
        owner_sql("UPDATE cloud_connection SET status = %s WHERE id = %s", status, ids[status])
    queued: list[str] = []

    async def fake_defer(app, tenant_id, connection_id):  # type: ignore[no-untyped-def]
        queued.append(connection_id)

    monkeypatch.setattr(jobs, "defer_check", fake_defer)
    monkeypatch.setattr(platform_jobs, "get_job_app", lambda: None)
    count = await jobs.poll(0)
    assert healthy in queued and ids["failed"] in queued
    assert ids["pending"] not in queued and ids["disconnected"] not in queued
    assert count == len(queued)
    monkeypatch.setattr(get_settings(), "guardrail_check", False)
    queued.clear()
    assert await jobs.poll(0) == 0 and queued == []


async def test_grd_ac1_the_check_job_runs_for_aws_only(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, budgets: StubFactory
) -> None:
    from cloudoptics.guardrails import jobs

    tenant, connection, _, acct = await aws_connection(client, login, owner_sql)
    no_budget(budgets.session, acct)
    assert await jobs.check(tenant_id=tenant, connection_id=connection) == "missing"
    assert providers.get("aws").guardrails is not None
    for name in ("gcp", "azure", "digitalocean"):  # Phase 7
        assert providers.get(name).guardrails is None, name


async def test_grd_ac1_connecting_queues_the_check(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, fake_aws, monkeypatch
) -> None:
    from fake_aws import healthy_clients

    import cloudoptics.platform.jobs as platform_jobs
    from cloudoptics.connectors import jobs as connector_jobs
    from cloudoptics.guardrails import jobs
    from cloudoptics.ingestion import jobs as ingestion_jobs

    tenant, headers = await connections_workspace(client, login)
    acct = account()  # its own account: a verified account cannot be connected elsewhere
    fake_aws.clients = healthy_clients(acct)
    r = await client.post(
        f"/v1/tenants/{tenant}/connections", json={"awsAccountId": acct}, headers=headers
    )
    connection = r.json()["connection"]["id"]
    queued: list[str] = []

    async def record(app, tenant_id, connection_id):  # type: ignore[no-untyped-def]
        queued.append(connection_id)

    async def ignore(*_: Any, **__: Any) -> None:
        return None

    monkeypatch.setattr(jobs, "defer_check", record)
    monkeypatch.setattr(ingestion_jobs, "defer_snapshot", ignore)
    monkeypatch.setattr(ingestion_jobs, "defer_ingest", ignore)
    monkeypatch.setattr(connector_jobs, "defer_discovery", ignore)
    monkeypatch.setattr(platform_jobs, "get_job_app", lambda: None)
    assert await connector_jobs.validate_connection(tenant, connection) == "healthy"
    assert queued == [connection]
    monkeypatch.setattr(get_settings(), "guardrail_check", False)
    queued.clear()
    assert await connector_jobs.validate_connection(tenant, connection) == "healthy"
    assert queued == []


# The optional 2.4.0 access update (Settings > Connections) ----------------------------------


async def test_grd_ac6_the_2_4_0_update_is_offered_once_published(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, quick_create, fake_aws, owner_sql, monkeypatch
) -> None:
    from fake_aws import healthy_clients

    acct = account()
    tenant, headers = await connections_workspace(client, login)
    params = link_params((await new_link(client, tenant, headers))["quickCreateUrl"])
    fake_aws.clients = healthy_clients(acct)
    r = await client.post("/v1/cfn/callback", json=callback_body(params, acct))
    connection_id = r.json()["connectionId"]
    settings = get_settings()
    stack = "UPDATE cloud_connection SET stack_version = %s, map_access = %s WHERE id = %s"

    async def setup(version: str, map_access: str = "off") -> dict[str, Any]:
        owner_sql(stack, version, map_access, connection_id)
        got = await client.get(
            f"/v1/tenants/{tenant}/connections/{connection_id}/setup", headers=headers
        )
        assert got.status_code == 200, got.text
        return got.json()  # type: ignore[no-any-return]

    monkeypatch.setattr(settings, "access_template_published", "2.3.0")
    body = await setup("2.3.0")  # 2.4.0 not published: nothing to offer
    assert (body["latestStackVersion"], body["updateAvailable"]) == ("2.3.0", False)

    monkeypatch.setattr(settings, "access_template_published", "2.4.0")  # owner published
    body = await setup("2.3.0")
    assert body["latestStackVersion"] == "2.4.0"
    assert (body["updateAvailable"], body["updateOptional"]) == (True, True)
    assert body["updateNote"] == connectors_aws.GUARDRAIL_UPDATE_NOTE
    assert "optional" in body["updateNote"] and "billing role" in body["updateNote"]
    # A 2.3.0 stack already has the map role's scaling reads: not said again.
    body = await setup("2.3.0", "on")
    assert body["updateNote"] == connectors_aws.GUARDRAIL_UPDATE_NOTE
    body = await setup("2.2.0", "on")  # the update also brings the scaling reads
    assert "application map role" in body["updateNote"] and "billing role" in body["updateNote"]
    assert body["updateNote"].startswith("This update is optional.")
    body = await setup("2.4.0")
    assert (body["updateAvailable"], body["updateNote"]) == (False, None)

    monkeypatch.setattr(settings, "guardrail_check", False)  # nothing to offer it for
    body = await setup("2.3.0")
    assert (body["updateAvailable"], body["updateOptional"]) == (False, False)


def test_grd_ac6_update_notes_name_what_each_update_changes() -> None:
    note = connectors_aws.update_note
    assert note(split=True, scaling=False, guardrail=False) == connectors_aws.OPTIONAL_UPDATE_NOTE
    assert note(split=False, scaling=True, guardrail=False) == connectors_aws.SCALING_UPDATE_NOTE
    assert (
        note(split=True, scaling=True, guardrail=False)
        == connectors_aws.SPLIT_AND_SCALING_UPDATE_NOTE
    )
    assert note(split=False, scaling=False, guardrail=True) == connectors_aws.GUARDRAIL_UPDATE_NOTE
    both = note(split=True, scaling=False, guardrail=True)
    assert "split cost data" in both and "budget actions" in both
    assert "map role" not in both and "billing role" in both
    every = note(split=True, scaling=True, guardrail=True)
    assert "split cost data" in every and "scale" in every and "budget actions" in every
    assert "application map role" in every and "billing role" in every
