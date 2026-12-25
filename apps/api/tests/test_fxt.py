"""PRD v2 FXT (exchange-rate truth): the currency the bills are paid in (AC1), the rate paid each
month, entered by admins with who and when and kept in the audit log (AC2), the three bases of
the paid-in currency (AC3), the gap against the official rate (AC4), the usage-and-rate split at
the rate paid (AC5), and the market rate, marked estimated, for months without one (AC7).

``fx_rate`` is global and shared by the test session, so each test uses its own months of 2023.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import psycopg
from alembic import command
from alembic.config import Config
from conftest import ADMIN_URL, _with_db
from httpx import AsyncClient
from test_budgets import run, spend, workspace
from test_costmap_group_routes import WEB_FIXTURES
from test_cur_api import set_currency
from test_cur_migration import _hand_to_owner, plain_owner  # noqa: F401 (fixture)
from test_cur_rates import add_rates
from test_exports import as_dicts, download, export, rows_of
from test_identity import create_tenant
from test_invites import Outbox, outbox  # noqa: F401 (fixture)
from test_mfa_policy import add_member

from cloudoptics.budgets import service as budgets
from cloudoptics.costmap import cost_routes
from cloudoptics.costmap import local as costmap_local
from cloudoptics.exports import service as exports
from cloudoptics.fx import book
from cloudoptics.fx import shown as fx_shown
from cloudoptics.fx import view as fx_view
from cloudoptics.platform.db import get_sessionmaker, scope
from cloudoptics.reporting import monthly
from cloudoptics.trends import forecast

ACCOUNT = "111122223333"


async def put_paid(
    client: AsyncClient,
    tenant: dict[str, Any],
    headers: dict[str, str],
    month: str,
    rate: Any,
    *,
    confirm: bool = False,
) -> Any:
    """``confirm``: for a month the test gives no official rate (review round 3: such a rate
    waits for confirming), where that check is not what the test is about."""
    body = {"rate": rate, "confirm": True} if confirm else {"rate": rate}
    return await client.put(
        f"/v1/tenants/{tenant['id']}/fx/paid/{month}", json=body, headers=headers
    )


async def set_basis(client: AsyncClient, headers: dict[str, str], basis: str | None) -> Any:
    r = await client.patch("/v1/me", json={"fxBasis": basis}, headers=headers)
    assert r.status_code == 200, r.text
    return r.json()


async def rate_view(
    client: AsyncClient, tenant: dict[str, Any], headers: dict[str, str], first: str, last: str
) -> Any:
    r = await client.get(
        f"/v1/tenants/{tenant['id']}/fx/view",
        params={"from": first, "to": last, "today": last},
        headers=headers,
    )
    assert r.status_code == 200, r.text
    return r.json()


def _days(view: dict[str, Any]) -> dict[str, Any]:
    return {d["date"]: d["quote"] for d in view["days"]}


async def test_fxt_ac1_bills_paid_in_ngn_for_nigeria_else_usd(
    client: AsyncClient, login, owner_sql
) -> None:
    headers = await login()
    assert (await create_tenant(client, headers, countryCode="NG"))["paidInCurrency"] == "NGN"
    assert (await create_tenant(client, headers, countryCode="KE"))["paidInCurrency"] == "USD"
    assert (await create_tenant(client, headers, countryCode="GB"))["paidInCurrency"] == "USD"
    named = await create_tenant(client, headers, countryCode="KE", paidInCurrency="KES")
    assert named["paidInCurrency"] == "KES"
    # The admin sets it; a member cannot.
    r = await client.patch(
        f"/v1/tenants/{named['id']}", json={"paidInCurrency": "NGN"}, headers=headers
    )
    assert r.status_code == 200 and r.json()["paidInCurrency"] == "NGN"
    email = await add_member(client, login, owner_sql, named["id"], "member")
    r = await client.patch(
        f"/v1/tenants/{named['id']}", json={"paidInCurrency": "USD"}, headers=await login(email)
    )
    assert r.status_code == 403


async def test_fxt_ac2_admin_enters_the_rate_paid_with_who_and_when(
    client: AsyncClient, login, owner_sql
) -> None:
    admin = await login()
    me = (await client.get("/v1/me", headers=admin)).json()
    tenant = await create_tenant(client, admin, countryCode="NG")
    # Official rates near the rates paid, so none waits for confirming (review round 3).
    add_rates(
        owner_sql,
        [
            ("NGN", date(2023, 1, 1), "official", "1600", "manual"),
            ("NGN", date(2023, 2, 1), "official", "1600", "manual"),
        ],
    )
    member = await login(await add_member(client, login, owner_sql, tenant["id"], "member"))
    viewer = await login(await add_member(client, login, owner_sql, tenant["id"], "viewer"))

    r = await put_paid(client, tenant, admin, "2023-01", "1610.5")
    assert r.status_code == 200, r.text
    body = r.json()
    assert (body["currency"], body["canEdit"]) == ("NGN", True)
    (entry,) = body["months"]
    assert (entry["month"], entry["currency"], entry["rate"]) == ("2023-01", "NGN", "1610.500000")
    assert entry["enteredBy"] == me["email"] and entry["enteredAt"]
    # A second entry for the month replaces the first; the audit log keeps both.
    assert (await put_paid(client, tenant, admin, "2023-01", 1620)).status_code == 200
    assert (await put_paid(client, tenant, admin, "2023-02", 1650)).status_code == 200
    listing = (await client.get(f"/v1/tenants/{tenant['id']}/fx/paid", headers=viewer)).json()
    assert listing["canEdit"] is False
    assert [(m["month"], m["rate"]) for m in listing["months"]] == [
        ("2023-02", "1650.000000"),
        ("2023-01", "1620.000000"),
    ]
    audit = owner_sql(
        "SELECT action, target_id, before, after, actor_id FROM audit_log "
        "WHERE tenant_id = %s AND action LIKE 'fx.rate_paid.%%' ORDER BY id",
        tenant["id"],
    )
    assert [(a, t) for a, t, *_ in audit] == [
        ("fx.rate_paid.set", "NGN:2023-01"),
        ("fx.rate_paid.set", "NGN:2023-01"),
        ("fx.rate_paid.set", "NGN:2023-02"),
    ]
    assert audit[0][2] is None
    assert audit[1][2] == {"month": "2023-01", "currency": "NGN", "rate": "1610.500000"}
    assert audit[1][3] == {"month": "2023-01", "currency": "NGN", "rate": "1620.000000"}
    assert str(audit[1][4]) == me["id"]

    # Admins only; whole months that have started; a positive rate.
    assert (await put_paid(client, tenant, member, "2023-03", 1600)).status_code == 403
    assert (await put_paid(client, tenant, viewer, "2023-03", 1600)).status_code == 403
    for month, rate in (("2023-13", 1600), ("2023-3", 1600), ("2999-01", 1600)):
        assert (await put_paid(client, tenant, admin, month, rate)).status_code == 422
    for rate in (0, -1, "abc", 1_000_000_000):
        assert (await put_paid(client, tenant, admin, "2023-03", rate)).status_code == 422

    # Removing a month is audited too; there is nothing to remove the second time.
    url = f"/v1/tenants/{tenant['id']}/fx/paid/2023-02"
    assert (await client.delete(url, headers=member)).status_code == 403
    assert (await client.delete(url, headers=admin)).status_code == 204
    assert (await client.delete(url, headers=admin)).status_code == 404
    (removed,) = owner_sql(
        "SELECT before, after FROM audit_log WHERE tenant_id = %s "
        "AND action = 'fx.rate_paid.deleted'",
        tenant["id"],
    )
    assert removed == ({"month": "2023-02", "currency": "NGN", "rate": "1650.000000"}, None)

    # A workspace whose bills are paid in USD has no rate to enter.
    usd = await create_tenant(client, admin, countryCode="KE")
    r = await put_paid(client, usd, admin, "2023-01", 1600)
    assert r.status_code == 409
    assert (await client.get(f"/v1/tenants/{usd['id']}/fx/paid", headers=admin)).json()[
        "canEdit"
    ] is False


def _conflict(
    currency: str, month: str, rate: str, average: str | None, problem: dict[str, Any]
) -> dict[str, Any]:
    """One 409 as the web's demo must answer it: what was sent and the problem's status, code
    and title (the web shows the title)."""
    return {
        "currency": currency,
        "month": month,
        "rate": rate,
        "average": average,
        "problem": {k: problem[k] for k in ("status", "code", "title")},
    }


async def test_fxt_ac2_r2_a_rate_far_from_the_official_average_needs_confirming(
    client: AsyncClient, login, owner_sql
) -> None:
    """Review round 2, item 6: a rate paid more than 50% away from the month's official average
    (a slipped digit, or the rate entered the wrong way round) is held back with 409 until the
    admin confirms it; Settings reads that average next to the input. Review round 3: a month
    without an official rate has nothing to check against, so its rate waits for confirming
    too, and the audit entry says what each confirmed rate was checked against."""
    admin = await login()
    tenant = await create_tenant(client, admin, countryCode="NG")
    viewer = await login(await add_member(client, login, owner_sql, tenant["id"], "viewer"))
    # 1 to 6 Aug 2023 at 1,500 (a rate carries forward five days); nothing after.
    add_rates(owner_sql, [("NGN", date(2023, 8, 1), "official", "1500", "manual")])
    base = f"/v1/tenants/{tenant['id']}/fx/official"
    r = await client.get(f"{base}/2023-08", headers=viewer)
    assert r.status_code == 200, r.text
    assert r.json() == {"month": "2023-08", "currency": "NGN", "rate": "1500.000000"}
    assert (await client.get(f"{base}/2023-09", headers=viewer)).json()["rate"] is None
    assert (await client.get(f"{base}/2023-13", headers=viewer)).status_code == 422

    def stored() -> list[Any]:
        return owner_sql(
            "SELECT month, rate FROM fx_rate_paid WHERE tenant_id = %s ORDER BY month",
            tenant["id"],
        )

    # Rates in the title as every other sentence writes them, 2 to 6 places (review round 3).
    typed = {
        "2250.000001": "2,250.000001",
        "749.999999": "749.999999",
        "0.000667": "0.000667",
        "15000": "15,000.00",
    }
    capture: dict[str, Any] = {}
    for rate, words in typed.items():
        r = await put_paid(client, tenant, admin, "2023-08", rate)
        assert r.status_code == 409, (rate, r.text)
        problem = r.json()
        assert problem["code"] == "rate_far_from_official"
        assert problem["title"] == (
            f"1 USD = NGN {words} is more than 50% away from August 2023's official average of "
            "NGN 1,500.00. Check the statement; if the rate is right, confirm it."
        )
        capture["far"] = _conflict("NGN", "2023-08", rate, "1500.000000", problem)
    assert stored() == []
    assert not owner_sql(
        "SELECT 1 FROM audit_log WHERE tenant_id = %s AND action LIKE 'fx.rate_paid.%%'",
        tenant["id"],
    )
    # 50% either way is still taken; the admin's confirmation takes a far rate.
    for rate in ("2250", "750"):
        assert (await put_paid(client, tenant, admin, "2023-08", rate)).status_code == 200
    r = await client.put(
        f"/v1/tenants/{tenant['id']}/fx/paid/2023-08",
        json={"rate": "15000", "confirm": True},
        headers=admin,
    )
    assert r.status_code == 200, r.text
    assert r.json()["months"][0]["rate"] == "15000.000000"
    # No official rate for September: nothing to check against, so it waits for confirming.
    r = await put_paid(client, tenant, admin, "2023-09", "15000")
    assert r.status_code == 409, r.text
    assert r.json()["code"] == "rate_far_from_official"
    assert r.json()["title"] == (
        "There is no official rate for September 2023 to check 1 USD = NGN 15,000.00 "
        "against. Check the statement; if the rate is right, confirm it."
    )
    capture["unchecked"] = _conflict("NGN", "2023-09", "15000", None, r.json())
    # The web's demo answers the same (apps/web/src/api/demoRatePaid.test.ts reads this).
    path = WEB_FIXTURES / "fx.ratepaid.conflict.json"
    path.write_text(json.dumps(capture, indent=2, sort_keys=True) + "\n", "utf-8")
    assert len(stored()) == 1
    r = await client.put(
        f"/v1/tenants/{tenant['id']}/fx/paid/2023-09",
        json={"rate": "15000", "confirm": True},
        headers=admin,
    )
    assert r.status_code == 200, r.text
    assert [(m.isoformat(), str(v)) for m, v in stored()] == [
        ("2023-08-01", "15000.000000"),
        ("2023-09-01", "15000.000000"),
    ]
    # The audit entry says what a confirmed rate was checked against; a near rate, nothing.
    audit = owner_sql(
        "SELECT target_id, after FROM audit_log WHERE tenant_id = %s "
        "AND action = 'fx.rate_paid.set' ORDER BY id",
        tenant["id"],
    )
    assert [(t, a["rate"], a.get("confirmed_against")) for t, a in audit] == [
        ("NGN:2023-08", "2250.000000", None),
        ("NGN:2023-08", "750.000000", None),
        ("NGN:2023-08", "15000.000000", "1500.000000"),
        ("NGN:2023-09", "15000.000000", "no official rate"),
    ]


async def test_fxt_ac3_three_bases_once_a_rate_paid_exists(
    client: AsyncClient, login, owner_sql
) -> None:
    tenant, headers, _ = await workspace(client, login, owner_sql)  # Nigerian: paid in NGN
    add_rates(
        owner_sql,
        [
            ("NGN", date(2023, 3, 1), "official", "1500", "manual"),
            ("NGN", date(2023, 3, 1), "market", "1550", "manual"),
            ("GBP", date(2023, 3, 1), "official", "0.8", "manual"),
        ],
    )
    await set_currency(client, headers, "NGN")
    before = await rate_view(client, tenant, headers, "2023-03-01", "2023-03-02")
    assert (before["basis"], before["bases"], before["gaps"]) == ("official", ["official"], [])

    assert (await put_paid(client, tenant, headers, "2023-03", 1600)).status_code == 200
    view = await rate_view(client, tenant, headers, "2023-03-01", "2023-03-02")
    # The rate paid is the default once entered.
    assert (view["basis"], view["bases"]) == ("paid", ["paid", "official", "market"])
    paid = {
        "rate": "1600.000000",
        "rateDate": "2023-03-01",
        "basis": "paid",
        "source": "paid",
        "estimated": False,
    }
    assert _days(view) == {"2023-03-01": paid, "2023-03-02": paid}
    assert view["latest"] == paid
    me = (await client.get("/v1/me", headers=headers)).json()
    assert (me["currency"], me["fxBasis"]) == ("NGN", None)

    # Each person may pick another basis; their currency stays.
    me = await set_basis(client, headers, "official")
    assert (me["currency"], me["fxBasis"]) == ("NGN", "official")
    view = await rate_view(client, tenant, headers, "2023-03-01", "2023-03-02")
    assert view["basis"] == "official" and _days(view)["2023-03-01"]["rate"] == "1500.000000"
    await set_basis(client, headers, "market")
    view = await rate_view(client, tenant, headers, "2023-03-01", "2023-03-02")
    assert view["basis"] == "market" and _days(view)["2023-03-01"]["rate"] == "1550.000000"
    assert (await set_currency(client, headers, "NGN"))["fxBasis"] == "market"
    # Null goes back to the default.
    await set_basis(client, headers, None)
    view = await rate_view(client, tenant, headers, "2023-03-01", "2023-03-02")
    assert view["basis"] == "paid"

    # Another currency offers the workspace's basis only, whatever the person picked.
    await set_basis(client, headers, "market")
    await set_currency(client, headers, "GBP")
    gbp = await rate_view(client, tenant, headers, "2023-03-01", "2023-03-02")
    assert (gbp["basis"], gbp["bases"], gbp["gaps"]) == ("official", ["official"], [])
    assert _days(gbp)["2023-03-01"]["rate"] == "0.800000"

    for bad in ({}, {"currency": None}, {"fxBasis": "cheapest"}, {"currency": "EUR"}):
        assert (await client.patch("/v1/me", json=bad, headers=headers)).status_code == 422

    # Rates paid count only in the currency the bills are paid in now: after a change to GBP,
    # the naira view is back to the workspace's basis.
    r = await client.patch(
        f"/v1/tenants/{tenant['id']}", json={"paidInCurrency": "GBP"}, headers=headers
    )
    assert r.status_code == 200, r.text
    await set_currency(client, headers, "NGN")
    moved = await rate_view(client, tenant, headers, "2023-03-01", "2023-03-02")
    assert (moved["basis"], moved["bases"], moved["gaps"]) == ("official", ["official"], [])


async def test_fxt_ac3_r2_budgets_and_their_alerts_read_the_rate_paid(
    client: AsyncClient,
    login,
    owner_sql,
    outbox: Outbox,  # noqa: F811
) -> None:
    """Review round 2, item 5 (the reviewer's probe): a NGN 1,000,000 budget with USD 640 spent
    read 96% at the official rate while every screen said NGN 1,024,000 at the rate paid. A
    budget, its thresholds and its alerts read the workspace's default basis for the budget's
    currency, and the card (API), the email and the CSV name it."""
    tenant, admin, connection = await workspace(client, login, owner_sql)  # paid in NGN
    tid = tenant["id"]
    today = datetime.now(UTC).date()
    month = today.replace(day=1)
    add_rates(
        owner_sql,
        [
            ("NGN", month, "official", "1500", "manual"),
            ("NGN", today, "official", "1500", "manual"),
        ],
    )
    spend(owner_sql, tenant, connection, month, ACCOUNT, 640)
    r = await client.post(
        f"/v1/tenants/{tid}/budgets",
        json={
            "name": "Lagos",
            "amount": 1000000,
            "currency": "NGN",
            "thresholds": [{"kind": "actual", "percent": 100}],
            "recipients": {"emails": ["finance@example.com"]},
        },
        headers=admin,
    )
    assert r.status_code == 201, r.text

    async def card() -> dict[str, Any]:
        r = await client.get(f"/v1/tenants/{tid}/budgets", headers=admin)
        assert r.status_code == 200, r.text
        (one,) = r.json()
        return dict(one)

    before = await card()
    assert (before["actualPercent"], before["rate"], before["rateBasis"]) == (
        96.0,
        1500,
        "official",
    )
    assert await run(tid, today) == 0

    assert (await put_paid(client, tenant, admin, f"{month:%Y-%m}", "1600")).status_code == 200
    after = await card()
    assert (after["status"], after["actualPercent"], after["actual"]) == ("over", 102.4, 1024000)
    assert (after["rate"], after["rateBasis"], after["rateEstimated"]) == (1600, "paid", False)
    assert await run(tid, today) == 1
    [mail] = outbox.sent
    assert "100% of NGN 1,000,000.00 spent" in mail.subject
    assert "Budget checked at the rate you paid: 1 USD = NGN 1,600.00." in mail.text

    await set_currency(client, admin, "NGN")
    done = await export(client, tid, admin, kind="budgets")
    (row,) = as_dicts(await download(client, done["downloadUrl"], admin))
    assert (row["rate_per_usd"], row["rate_per_usd_basis"], row["rate_per_usd_estimated"]) == (
        "1600.000000",
        "paid",
        "false",
    )
    assert (row["actual"], row["actual_percent"], row["amount_in_ngn"]) == (
        "1024000.00",
        "102.4",
        "1000000.00",
    )


async def _budget_card(client: AsyncClient, tid: str, headers: dict[str, str]) -> dict[str, Any]:
    r = await client.get(f"/v1/tenants/{tid}/budgets", headers=headers)
    assert r.status_code == 200, r.text
    (one,) = r.json()
    return dict(one)


async def _ngn_budget(client: AsyncClient, tid: str, headers: dict[str, str]) -> None:
    r = await client.post(
        f"/v1/tenants/{tid}/budgets",
        json={
            "name": "Lagos",
            "amount": 1000000,
            "currency": "NGN",
            "thresholds": [{"kind": "actual", "percent": 100}],
            "recipients": {"emails": ["finance@example.com"]},
        },
        headers=headers,
    )
    assert r.status_code == 201, r.text


def _rate_of(card: dict[str, Any]) -> tuple[Any, ...]:
    return (card["rate"], card["rateBasis"], card["rateEstimated"], card["rateWords"])


async def test_fxt_r3_probe_a_rate_paid_for_last_month_keeps_the_budget_alerting(
    client: AsyncClient,
    login,
    owner_sql,
    outbox: Outbox,  # noqa: F811
) -> None:
    """Review round 3, blocker 1 (the verifier's probe): a Nigerian workspace with official
    rates only, USD 1,100 spent against a NGN 1,000,000 budget, is over at 165%. A rate paid
    for last month only made the rate paid the default, this month had neither a rate paid nor
    a market rate, and the budget went to "no rate" and stopped alerting. It now falls back to
    the official rate, marked estimated, and says so on the card, in the email and the CSV."""
    tenant, admin, connection = await workspace(client, login, owner_sql)  # paid in NGN
    tid = tenant["id"]
    today = datetime.now(UTC).date()
    month = today.replace(day=1)
    last = (month - timedelta(days=1)).replace(day=1)
    add_rates(
        owner_sql,
        [
            ("NGN", last, "official", "1500", "manual"),
            ("NGN", month, "official", "1500", "manual"),
            ("NGN", today, "official", "1500", "manual"),
        ],
    )
    spend(owner_sql, tenant, connection, month, ACCOUNT, 1100)
    await _ngn_budget(client, tid, admin)
    before = await _budget_card(client, tid, admin)
    assert (before["status"], before["actualPercent"]) == ("over", 165.0)
    assert _rate_of(before) == (1500, "official", False, "the official rate")
    assert before["thresholds"][0]["crossed"] is True

    assert (await put_paid(client, tenant, admin, f"{last:%Y-%m}", "1600")).status_code == 200
    after = await _budget_card(client, tid, admin)
    assert (after["status"], after["actualPercent"], after["actual"]) == ("over", 165.0, 1650000)
    no_paid = f"no rate paid for {month:%B %Y}"
    words = f"the official rate (estimated: {no_paid} and no recent market rate)"
    assert _rate_of(after) == (1500, "official", True, words)
    assert after["thresholds"][0]["crossed"] is True
    assert await run(tid, today) == 1
    [mail] = outbox.sent
    assert "100% of NGN 1,000,000.00 spent" in mail.subject
    assert f"Budget checked at {words}: 1 USD = NGN 1,500.00." in mail.text

    done = await export(client, tid, admin, kind="budgets")
    (row,) = as_dicts(await download(client, done["downloadUrl"], admin))
    assert (row["status"], row["rate_per_usd_basis"], row["rate_per_usd_estimated"]) == (
        "over",
        "official",
        "true",
    )
    assert row["rate_per_usd_words"] == words


async def test_fxt_r3_budget_rate_falls_back_paid_then_market_then_official(
    client: AsyncClient, login, owner_sql
) -> None:
    """Review round 3, blocker 1: at the rate paid a budget reads this month's rate paid; without
    one the market rate, estimated; without that the official rate, estimated. A workspace on the
    market rate falls back to the official rate the same way."""
    tenant, admin, connection = await workspace(client, login, owner_sql)  # paid in NGN
    tid = tenant["id"]
    today = datetime.now(UTC).date()
    month = today.replace(day=1)
    last = (month - timedelta(days=1)).replace(day=1)
    add_rates(
        owner_sql,
        [
            ("NGN", last, "official", "1500", "manual"),
            ("NGN", month, "official", "1500", "manual"),
            ("NGN", today, "official", "1500", "manual"),
            ("NGN", today, "market", "1550", "manual"),
        ],
    )
    spend(owner_sql, tenant, connection, month, ACCOUNT, 100)
    await _ngn_budget(client, tid, admin)
    for when, rate in ((last, "1580"), (month, "1600")):
        assert (await put_paid(client, tenant, admin, f"{when:%Y-%m}", rate)).status_code == 200
    card = await _budget_card(client, tid, admin)
    assert _rate_of(card) == (1600, "paid", False, "the rate you paid")
    assert (card["actual"], card["actualPercent"]) == (160000, 16.0)

    no_paid = f"no rate paid for {month:%B %Y}"
    r = await client.delete(f"/v1/tenants/{tid}/fx/paid/{month:%Y-%m}", headers=admin)
    assert r.status_code == 204, r.text
    card = await _budget_card(client, tid, admin)
    assert _rate_of(card) == (1550, "market", True, f"the market rate (estimated: {no_paid})")
    assert card["actual"] == 155000

    owner_sql("DELETE FROM fx_rate WHERE currency = 'NGN' AND basis = 'market'")
    card = await _budget_card(client, tid, admin)
    words = f"the official rate (estimated: {no_paid} and no recent market rate)"
    assert _rate_of(card) == (1500, "official", True, words)
    assert card["actual"] == 150000

    # A workspace on the market rate, with no rate paid: the official rate, estimated.
    owner_sql("DELETE FROM fx_rate_paid WHERE tenant_id = %s", tid)
    owner_sql("UPDATE tenant SET fx_rate_basis = 'market' WHERE id = %s", tid)
    card = await _budget_card(client, tid, admin)
    words = "the official rate (estimated: no recent market rate)"
    assert _rate_of(card) == (1500, "official", True, words)


async def test_fxt_r3_no_rate_at_all_stays_no_rate_and_sends_nothing(
    client: AsyncClient,
    login,
    owner_sql,
    outbox: Outbox,  # noqa: F811
) -> None:
    """Review round 3, blocker 1: with no rate paid, no market rate and no official rate, the
    budget is not checked (never at a made-up rate): "no rate", no percent, no threshold
    crossed, no alert, and no words naming a rate. The card says why (Budgets.test.tsx)."""
    tenant, admin, connection = await workspace(client, login, owner_sql)  # paid in NGN
    tid = tenant["id"]
    today = datetime.now(UTC).date()
    month = today.replace(day=1)
    spend(owner_sql, tenant, connection, month, ACCOUNT, 1100)
    await _ngn_budget(client, tid, admin)
    card = await _budget_card(client, tid, admin)
    assert (card["status"], card["actualPercent"], card["actual"]) == ("no_rate", None, None)
    assert _rate_of(card) == (None, None, False, None)
    assert card["actualUsd"] == 1100
    assert card["thresholds"][0]["crossed"] is False
    assert await run(tid, today) == 0
    assert outbox.sent == []
    done = await export(client, tid, admin, kind="budgets")
    (row,) = as_dicts(await download(client, done["downloadUrl"], admin))
    assert (row["status"], row["rate_per_usd"], row["rate_per_usd_words"]) == ("no_rate", "", "")


def test_fxt_r3_rates_in_words_keep_six_places() -> None:
    """Review round 3: a GBP rate of 0.791234 read "0.79" in a budget email and the monthly
    report. Rates in words read as the web's ``formatRate``: grouped, 2 to 6 places."""
    assert fx_shown.rate_figure(Decimal("0.791234")) == "0.791234"
    assert fx_shown.rate_figure(Decimal("1600")) == "1,600.00"
    assert fx_shown.rate_figure(Decimal("1500.5")) == "1,500.50"
    assert fx_shown.rate_figure(Decimal("1234.5678905")) == "1,234.56789"  # half to even
    assert fx_shown.rate_figure(Decimal("0.7912345")) == "0.791234"
    assert fx_shown.rate_figure(Decimal("0.7912355")) == "0.791236"
    ev = budgets.Evaluation(
        period=date(2023, 10, 1),
        status="on_track",
        data_through=None,
        rate=0.791234,
        amount_usd=None,
        actual_usd=0,
        forecast_usd=None,
        thresholds=[],
        currency="GBP",
        rate_exact=Decimal("0.791234"),
        rate_basis="official",
        rate_words="the official rate",
    )
    assert budgets.rate_words(ev) == "Budget checked at the official rate: 1 USD = GBP 0.791234."
    view = SimpleNamespace(
        currency="GBP",
        total=SimpleNamespace(no_rate=False),
        estimated=False,
        rate="0.791234",
        latest_rate="0.812345",
        latest_date=date(2023, 10, 31),
        basis="official",
    )
    note = monthly._Reader(SimpleNamespace(views={"GBP": view}), "GBP").note()  # type: ignore[arg-type]
    assert note == (
        "Converted at each day's official rate; month average GBP 0.791234 per USD; "
        "monthly savings at GBP 0.812345 per USD (31 Oct 2023)."
    )


async def test_fxt_r3_budget_csv_rate_keeps_six_places(
    client: AsyncClient, login, owner_sql
) -> None:
    """Review round 3 (verify nit): the budgets CSV's ``rate_per_usd`` had 4 places, so GBP
    0.791234 read 0.7912 there and in full on the card and in the email. It is the exact rate,
    6 places, as every other rate column (``rate_<ccy>_per_usd``)."""
    tenant, admin, connection = await workspace(client, login, owner_sql, country="GB")
    tid = tenant["id"]
    today = datetime.now(UTC).date()
    add_rates(owner_sql, [("GBP", today, "official", "0.791234", "manual")])
    spend(owner_sql, tenant, connection, today.replace(day=1), ACCOUNT, 100)
    r = await client.post(
        f"/v1/tenants/{tid}/budgets",
        json={
            "name": "London",
            "amount": 1000,
            "currency": "GBP",
            "thresholds": [{"kind": "actual", "percent": 100}],
        },
        headers=admin,
    )
    assert r.status_code == 201, r.text
    card = await _budget_card(client, tid, admin)
    assert (card["rate"], card["rateWords"]) == (0.791234, "the official rate")
    done = await export(client, tid, admin, kind="budgets")
    (row,) = as_dicts(await download(client, done["downloadUrl"], admin))
    assert (row["currency"], row["rate_per_usd"]) == ("GBP", "0.791234")


def test_fxt_r3_export_header_names_the_rate_paid_with_the_market_rate_standing_in() -> None:
    """Review round 3: a period mixing months with and without a rate paid had no basis, and
    the export header said only "that day's rate". The API says "paid" with the market rate
    standing in; the web lays it out (exportSvg.test.ts)."""
    mixed = costmap_local.Local("NGN", estimated=True, average=Decimal("1590"))
    mixed.basis, mixed.stand_in = None, True
    fx = cost_routes._fx(mixed)
    assert fx is not None and (fx.basis, fx.stand_in, fx.estimated) == ("paid", True, True)
    for basis in ("paid", "market", "official"):
        one = costmap_local.Local("NGN", average=Decimal("1500"), basis=basis)
        fx = cost_routes._fx(one)
        assert fx is not None and (fx.basis, fx.stand_in) == (basis, False)

    def quote(basis: book.ViewBasis) -> book.ViewQuote:
        source: book.ViewSource = "paid" if basis == "paid" else "manual"
        return book.ViewQuote("NGN", Decimal(1500), date(2023, 9, 1), basis, source, False)

    assert costmap_local.period_basis([quote("paid"), quote("market")]) == (None, True)
    assert costmap_local.period_basis([quote("paid"), quote("paid")]) == ("paid", False)
    assert costmap_local.period_basis([quote("market")]) == ("market", False)
    assert costmap_local.period_basis([quote("official")]) == ("official", False)


def test_fxt_ac3_an_export_keeps_the_rate_paid_of_its_workspace() -> None:
    """A large export, written later by the worker, reads the rates paid of the workspace it
    belongs to (the requester's basis is kept with it)."""
    tid = uuid.uuid4()
    paid = fx_view.View("NGN", "paid", ("paid", "official", "market"), tid)
    view, day = exports.view_from(exports.view_params(paid, date(2023, 3, 2)), tid)
    assert (view.currency, view.basis, view.tenant_id, day) == (
        "NGN",
        "paid",
        tid,
        date(2023, 3, 2),
    )
    official = fx_view.View("NGN", "official", ("official",))
    view, _ = exports.view_from(exports.view_params(official, date(2023, 3, 2)), tid)
    assert (view.basis, view.tenant_id) == ("official", None)


async def test_fxt_ac4_gap_against_the_official_rate(client: AsyncClient, login, owner_sql) -> None:
    tenant, headers, connection = await workspace(client, login, owner_sql)
    add_rates(
        owner_sql,
        [
            ("NGN", date(2023, 4, 1), "official", "1500", "manual"),
            ("NGN", date(2023, 4, 2), "official", "1520", "manual"),
        ],
    )
    spend(owner_sql, tenant, connection, date(2023, 4, 1), ACCOUNT, 10.0)
    spend(owner_sql, tenant, connection, date(2023, 4, 2), ACCOUNT, 30.0)
    # The bill is after credits: what the bank or card paid for.
    spend(owner_sql, tenant, connection, date(2023, 4, 2), ACCOUNT, -4.0, "Credit")
    assert (await put_paid(client, tenant, headers, "2023-04", 1600)).status_code == 200
    await set_currency(client, headers, "NGN")
    view = await rate_view(client, tenant, headers, "2023-04-01", "2023-04-02")
    # 36 USD at 1,600 = 57,600 against 10 x 1,500 + 26 x 1,520 = 54,520 at each day's
    # official rate: 3,080 more.
    assert view["gaps"] == [
        {
            "month": "2023-04",
            "paidRate": "1600.000000",
            "officialRate": "1514.444444",
            "usd": "36.00",
            "gap": "3080.00",
            "estimated": False,
        }
    ]
    # The gap stays on whichever basis the person reads at.
    await set_basis(client, headers, "official")
    assert (await rate_view(client, tenant, headers, "2023-04-01", "2023-04-02"))["gaps"] == view[
        "gaps"
    ]


async def test_fxt_ac5_split_at_the_rate_paid(client: AsyncClient, login, owner_sql) -> None:
    tenant, headers, connection = await workspace(client, login, owner_sql)
    tid = uuid.UUID(tenant["id"])
    user = uuid.UUID((await client.get("/v1/me", headers=headers)).json()["id"])
    add_rates(
        owner_sql,
        [
            ("NGN", date(2023, 5, 8), "official", "1400", "manual"),
            ("NGN", date(2023, 6, 8), "official", "1450", "manual"),
        ],
    )
    spend(owner_sql, tenant, connection, date(2023, 5, 10), ACCOUNT, 100.0)
    spend(owner_sql, tenant, connection, date(2023, 6, 10), ACCOUNT, 120.0)
    for month, rate in (("2023-05", 1500), ("2023-06", 1600)):
        assert (await put_paid(client, tenant, headers, month, rate)).status_code == 200
    await set_currency(client, headers, "NGN")
    async with get_sessionmaker()() as session, session.begin():
        await scope(session, tenant_id=tid, user_id=user)
        view = await fx_view.view_for(session, tid, user)
        split = await forecast.decomposition(
            session, view, date(2023, 7, 1), date(2023, 5, 1), date(2023, 7, 5)
        )
        report = await monthly.build(session, tid, date(2023, 6, 1))
    assert view.basis == "paid"
    # 100 USD at 1,500 = 150,000 in May; 120 at 1,600 = 192,000 in June. Usage: +20 USD at
    # May's 1,500 = +30,000; the rate: 192,000 - 150,000 - 30,000 = +12,000.
    assert split is not None
    assert (split.local, split.previous_local, split.rate, split.previous_rate) == (
        "192000.00", "150000.00", "1600.000000", "1500.000000",
    )  # fmt: skip
    assert (split.usage_effect, split.fx_effect) == ("30000.00", "12000.00")
    # The monthly report, in the currency the bills are paid in, splits the same way.
    assert report is not None and report.currency == "NGN"
    assert (report.spend.local, report.spend.previous_local) == (192000, 150000)
    assert (report.spend.usage_effect, report.spend.fx_effect) == (30000, 12000)
    ngn = report.views["NGN"]
    assert (ngn.basis, ngn.usage_effect, ngn.fx_effect) == ("paid", "30000.00", "12000.00")


async def test_fxt_ac5_n2_report_headline_is_its_own_view(
    client: AsyncClient, login, owner_sql
) -> None:
    """Review N2: the report's spend in the currency the bills are paid in is the report's
    own view of that currency (Decimal, each day at its own rate, rounded once), never a month
    rate times the month's USD: two days at two rates and a credit tell the two apart."""
    tenant, headers, connection = await workspace(client, login, owner_sql)
    tid = uuid.UUID(tenant["id"])
    user = uuid.UUID((await client.get("/v1/me", headers=headers)).json()["id"])
    add_rates(
        owner_sql,
        [
            ("NGN", date(2022, 1, 3), "official", "1500", "manual"),
            ("NGN", date(2022, 2, 1), "official", "1500.5", "manual"),
            ("NGN", date(2022, 2, 2), "official", "1530.5", "manual"),
        ],
    )
    spend(owner_sql, tenant, connection, date(2022, 1, 3), ACCOUNT, 10.0)
    spend(owner_sql, tenant, connection, date(2022, 2, 1), ACCOUNT, 10.25)
    spend(owner_sql, tenant, connection, date(2022, 2, 2), ACCOUNT, 10.01)
    spend(owner_sql, tenant, connection, date(2022, 2, 2), ACCOUNT, -2.0, "Credit")
    async with get_sessionmaker()() as session, session.begin():
        await scope(session, tenant_id=tid, user_id=user)
        report = await monthly.build(session, tid, date(2022, 2, 1))
    assert report is not None and report.currency == "NGN"
    ngn = report.views["NGN"]
    # 10.25 x 1,500.5 + 8.01 x 1,530.5 = 15,380.125 + 12,259.305 = 27,639.43, rounded once.
    assert (ngn.basis, ngn.total.amount, ngn.previous_total.amount) == (
        "official", "27639.43", "15000.00"
    )  # fmt: skip
    spent = report.spend
    assert spent.local is not None and spent.previous_local is not None
    assert (Decimal(str(spent.local)), Decimal(str(spent.previous_local))) == (
        Decimal(ngn.total.amount), Decimal(ngn.previous_total.amount)
    )  # fmt: skip
    assert ngn.usage_effect is not None and ngn.fx_effect is not None
    assert (Decimal(str(spent.usage_effect)), Decimal(str(spent.fx_effect))) == (
        Decimal(ngn.usage_effect), Decimal(ngn.fx_effect)
    )  # fmt: skip
    assert ngn.rate is not None and spent.rate == Decimal(ngn.rate)


def test_fxt_ac7_s3_footer_says_the_rate_paid() -> None:
    """Review S3: an email read at the rate paid says so, and that a month without one is at
    the market rate (marked estimated)."""
    day = date(2023, 7, 1)
    quote = book.ViewQuote("NGN", Decimal(1600), day, "paid", "paid", False)
    words = fx_view.Wording("NGN", book.RateBook("NGN", "paid", day, day, {day: quote}, day))
    assert words.on(Decimal(10), day) == "NGN 16,000.00"
    assert words.footer() == (
        "Amounts in NGN at the rate you paid (the market rate for a month without one), "
        "rates as of 1 Jul 2023. ≈ marks an estimated rate."
    )


async def test_fxt_ac7_r2_report_footer_names_the_stand_in_for_a_month_without_a_rate_paid(
    client: AsyncClient, login, owner_sql
) -> None:
    """Review round 2, item 7: the monthly report for a month without a rate paid, read at the
    rate paid, said "at the rate you paid" though the market rate stood in. Its footer and its
    note now say what the emails say (``fx.view.STAND_IN``)."""
    tenant, headers, connection = await workspace(client, login, owner_sql)  # paid in NGN
    tid = uuid.UUID(tenant["id"])
    add_rates(
        owner_sql,
        [
            ("NGN", date(2023, 11, 1), "official", "1500", "manual"),
            ("NGN", date(2023, 11, 1), "market", "1580", "manual"),
        ],
    )
    spend(owner_sql, tenant, connection, date(2023, 11, 1), ACCOUNT, 10.0)
    r = await put_paid(client, tenant, headers, "2023-10", 1600, confirm=True)
    assert r.status_code == 200
    async with get_sessionmaker()() as session, session.begin():
        await scope(session, tenant_id=tid)
        report = await monthly.build(session, tid, date(2023, 11, 1))
    assert report is not None and report.views["NGN"].basis == "paid"
    _, body, _ = monthly.render(report, "https://app.example.com", "NGN")
    assert (
        "Amounts in NGN at the rate you paid (the market rate for a month without one), "
        "rates as of 1 Nov 2023." in body
    )
    assert "Converted at each day's rate you paid (the market rate for a month without one)" in body
    assert "at the rate you paid," not in body and "rate you paid (some" not in body


async def test_fxt_r2_report_paid_in_amounts_round_to_the_currencys_minor_unit(
    client: AsyncClient, login, owner_sql
) -> None:
    """Review round 2, item 11: the report's figures in the currency the bills are paid in
    rounded to two places whatever the currency. They round once, half to even, to its ISO
    4217 minor unit (UGX has none, KES two) and travel as decimal strings."""
    add_rates(
        owner_sql,
        [
            ("UGX", date(2023, 12, 1), "official", "3700.5", "manual"),
            ("KES", date(2023, 12, 1), "official", "129.37", "manual"),
        ],
    )
    got = {}
    for country, currency in (("UG", "UGX"), ("KE", "KES")):
        tenant, _, connection = await workspace(client, login, owner_sql, country, currency)
        spend(owner_sql, tenant, connection, date(2023, 12, 1), ACCOUNT, 100.3)
        tid = uuid.UUID(tenant["id"])
        async with get_sessionmaker()() as session, session.begin():
            await scope(session, tenant_id=tid)
            report = await monthly.build(session, tid, date(2023, 12, 1))
        assert report is not None and report.currency == currency
        got[currency] = report.model_dump(mode="json", by_alias=True)["spend"]
    # 100.3 x 3,700.5 = 371,160.15; 100.3 x 129.37 = 12,975.811.
    assert (got["UGX"]["local"], got["UGX"]["rate"]) == ("371160", "3700.500000")
    assert (got["KES"]["local"], got["KES"]["rate"]) == ("12975.81", "129.370000")


async def test_fxt_ac7_months_without_a_rate_paid_use_the_market_rate_estimated(
    client: AsyncClient, login, owner_sql
) -> None:
    tenant, headers, connection = await workspace(client, login, owner_sql)
    add_rates(
        owner_sql,
        [
            ("NGN", date(2023, 8, 1), "official", "1500", "manual"),
            ("NGN", date(2023, 8, 1), "market", "1580", "manual"),
        ],
    )
    spend(owner_sql, tenant, connection, date(2023, 8, 1), ACCOUNT, 10.0)
    r = await put_paid(client, tenant, headers, "2023-07", 1600, confirm=True)
    assert r.status_code == 200
    await set_currency(client, headers, "NGN")
    view = await rate_view(client, tenant, headers, "2023-07-31", "2023-08-02")
    days = _days(view)
    assert days["2023-07-31"] == {
        "rate": "1600.000000",
        "rateDate": "2023-07-01",
        "basis": "paid",
        "source": "paid",
        "estimated": False,
    }
    market = {
        "rate": "1580.000000",
        "rateDate": "2023-08-01",
        "basis": "market",
        "source": "manual",
        "estimated": True,
    }
    assert days["2023-08-01"] == market and days["2023-08-02"] == market
    assert view["latest"] == market
    august = next(m for m in view["months"] if m["month"] == "2023-08")
    assert (august["rate"], august["estimated"], august["basis"]) == ("1580.000000", True, "market")
    # Fail closed: no market rate within five days is no rate, never the official one.
    later = await rate_view(client, tenant, headers, "2023-08-10", "2023-08-11")
    assert later["latest"] is None
    assert _days(later) == {"2023-08-10": None, "2023-08-11": None}


async def test_fxt_ac7_b3_csv_rows_carry_their_own_rate(
    client: AsyncClient, login, owner_sql
) -> None:
    """Review B3: a month with a rate paid and a month without one, in one export: each row
    has its own rate, basis, rate date and estimated flag (before ``provider``)."""
    tenant, headers, connection = await workspace(client, login, owner_sql)
    add_rates(
        owner_sql,
        [
            ("NGN", date(2023, 10, 2), "official", "1500", "manual"),
            ("NGN", date(2023, 11, 1), "official", "1500", "manual"),
            ("NGN", date(2023, 11, 1), "market", "1580", "manual"),
        ],
    )
    spend(owner_sql, tenant, connection, date(2023, 10, 5), ACCOUNT, 10.0)
    spend(owner_sql, tenant, connection, date(2023, 11, 3), ACCOUNT, 20.0)
    assert (await put_paid(client, tenant, headers, "2023-10", "1600")).status_code == 200
    await set_currency(client, headers, "NGN")
    done = await export(
        client, tenant["id"], headers, kind="costs", start="2023-10-01", end="2023-11-30",
        groupBy=["account"],
    )  # fmt: skip
    text = await download(client, done["downloadUrl"], headers)
    header = rows_of(text)[0]
    assert header[-5:] == [
        "rate_ngn_per_usd", "rate_basis", "rate_date", "rate_estimated", "provider"
    ]  # fmt: skip
    rows = {r["period_start"]: r for r in as_dicts(text)}
    october, november = rows["2023-10-01"], rows["2023-11-01"]
    assert (
        october["amortised_cost_in_ngn"], october["rate_ngn_per_usd"], october["rate_basis"],
        october["rate_date"], october["rate_estimated"],
    ) == ("16000.00", "1600.000000", "paid", "2023-10-01", "false")  # fmt: skip
    assert (
        november["amortised_cost_in_ngn"], november["rate_ngn_per_usd"], november["rate_basis"],
        november["rate_date"], november["rate_estimated"],
    ) == ("31600.00", "1580.000000", "market", "2023-11-01", "true")  # fmt: skip


async def test_fxt_ac3_etag_changes_with_the_basis_and_the_rate_paid(
    client: AsyncClient, login
) -> None:
    """A conditional GET must not answer 304 with another basis's or an older rate's figures."""
    headers = await login()
    tenant = await create_tenant(client, headers)
    url = f"/v1/tenants/{tenant['id']}/costs/forecast"
    etag = (await client.get(url, headers=headers)).headers["etag"]
    assert (await client.get(url, headers={**headers, "If-None-Match": etag})).status_code == 304
    await set_basis(client, headers, "market")
    after_basis = await client.get(url, headers={**headers, "If-None-Match": etag})
    assert after_basis.status_code == 200
    etag = after_basis.headers["etag"]
    r = await put_paid(client, tenant, headers, "2023-09", 1600, confirm=True)
    assert r.status_code == 200
    after_rate = await client.get(url, headers={**headers, "If-None-Match": etag})
    assert after_rate.status_code == 200 and after_rate.headers["etag"] != etag


def test_fxt_0076_round_trip(plain_owner: tuple[Config, str, str]) -> None:  # noqa: F811
    """Up, down and up again as the plain owner of schema public and every object in it
    (review N1): no step may need a superuser, as on the managed cluster."""
    cfg, name, owner_url = plain_owner
    _hand_to_owner(cfg, name, owner_url)
    command.upgrade(cfg, "0076")
    with psycopg.connect(_with_db(ADMIN_URL, name), autocommit=True) as conn:
        forced = conn.execute(
            "SELECT relrowsecurity, relforcerowsecurity FROM pg_class "
            "WHERE relname = 'fx_rate_paid'"
        ).fetchone()
        assert forced == (True, True)
        grants = conn.execute(
            "SELECT privilege_type FROM information_schema.column_privileges "
            "WHERE table_name = 'app_user' AND column_name = 'fx_basis' "
            "AND grantee = 'cloudoptics_app' ORDER BY 1"
        ).fetchall()
        assert grants == [("SELECT",), ("UPDATE",)]
        conn.execute(
            "INSERT INTO tenant (id, name, country_code, display_currency) "
            "VALUES (gen_random_uuid(), 'Old release', 'KE', 'KES')"
        )
        # A workspace the previous release inserts keeps that release's currency.
        assert conn.execute(
            "SELECT paid_in_currency FROM tenant WHERE name = 'Old release'"
        ).fetchone() == ("KES",)
        for bad in (
            "INSERT INTO fx_rate_paid (tenant_id, currency, month, rate) "
            "SELECT id, 'USD', '2023-01-01', 1 FROM tenant LIMIT 1",
            "INSERT INTO fx_rate_paid (tenant_id, currency, month, rate) "
            "SELECT id, 'NGN', '2023-01-15', 1 FROM tenant LIMIT 1",
            "INSERT INTO fx_rate_paid (tenant_id, currency, month, rate) "
            "SELECT id, 'NGN', '2023-01-01', 0 FROM tenant LIMIT 1",
        ):
            try:
                conn.execute(bad)
            except psycopg.errors.CheckViolation:
                continue
            raise AssertionError(bad)
        command.downgrade(cfg, "0082")  # 0076 revises 0082 (#214)
        assert conn.execute("SELECT to_regclass('fx_rate_paid')").fetchone() == (None,)
        assert conn.execute(
            "SELECT count(*) FROM information_schema.columns "
            "WHERE table_name = 'app_user' AND column_name = 'fx_basis'"
        ).fetchone() == (0,)
        command.upgrade(cfg, "0076")
        assert conn.execute("SELECT to_regclass('fx_rate_paid')").fetchone() == ("fx_rate_paid",)
