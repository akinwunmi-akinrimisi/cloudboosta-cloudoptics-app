"""PRD v2 CRD: the sharper credits countdown through the API (ADR-030).

AC1 the runway, extended; AC2 AWS credits from the bills; AC3 days left, the run-out date and
the first full month's bill without credits, in the reader's currency; AC4 the "cut before the
cliff" list (``/costs/credits/cliff``, and the weekly digest until REV). AC5 (the alerts) is
``test_crd_alerts``; the run-out maths alone is ``test_crd_runout``.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, date, datetime, timedelta
from typing import Any

from httpx import AsyncClient
from test_anomalies import cost
from test_budgets import workspace
from test_costmap_group_routes import WEB_FIXTURES, stable
from test_digest import member, recommendation

from cloudoptics.ingestion import focus
from cloudoptics.platform.db import get_sessionmaker, scope
from cloudoptics.reporting import digest

AUG2, SEP1, SEP25, SEP30 = date(2026, 8, 2), date(2026, 9, 1), date(2026, 9, 25), date(2026, 9, 30)
ON_SEP30 = "?today=2026-09-30"
#: A balance entered before the expiry date was required (v1): one total, no expiry, no parts.
LEGACY_BALANCE = (
    "INSERT INTO credit_balance (id, tenant_id, amount_usd, as_of) "
    "VALUES (gen_random_uuid(), %s, %s, %s)"
)


def bills(owner_sql, tenant: dict[str, Any], connection: str, last: date = SEP30) -> None:  # type: ignore[no-untyped-def]
    """USD 20 a day of EC2 from 2 Aug; credits 5 a day in August, 15 a day in September."""
    day = AUG2
    while day <= last:
        cost(owner_sql, tenant, connection, day, 20)
        cost(owner_sql, tenant, connection, day, -(15 if day >= SEP1 else 5), category="Credit")
        day += timedelta(days=1)


def gbp(owner_sql, staff: str) -> None:  # type: ignore[no-untyped-def]
    """GBP at 0.5 a dollar until 24 Sep, 0.8 from 25 Sep (each day: rates carry five days)."""
    owner_sql(
        "INSERT INTO fx_rate (id, currency, rate_date, basis, rate, source, entered_by) "
        "SELECT gen_random_uuid(), 'GBP', d, 'official', "
        "CASE WHEN d >= %s THEN 0.8 ELSE 0.5 END, 'manual', %s "
        "FROM generate_series(%s::date, %s::date, interval '1 day') AS d",
        SEP25,
        staff,
        date(2026, 7, 25),
        SEP30,
    )


def other_cloud(owner_sql, tenant: dict[str, Any], connection: str, day: date, usd: float,
                category: str) -> None:  # type: ignore[no-untyped-def]  # fmt: skip
    """A Google Cloud line on the same bills (Phase 7 counts its credits, not CRD)."""
    owner_sql(
        "INSERT INTO cost_daily (tenant_id, connection_id, provider, usage_date, billing_period, "
        "provider_account_id, service_code, service_name, service_category, region_id, "
        "usage_type, charge_category, billed_cost_usd, effective_cost_usd, net_cost_usd, "
        "data_version) VALUES (%s, %s, 'gcp', %s, %s, 'acme-prod', 'compute', "
        "'Compute Engine', 'Compute', 'europe-west2', 'N2 core', %s, %s, %s, %s, 'v1')",
        tenant["id"],
        connection,
        day,
        day.replace(day=1),
        category,
        usd,
        usd,
        usd,
    )


def capture(name: str, value: Any, ids: dict[str, str]) -> None:
    """A response the web's contract test parses (apps/web/src/api/creditsCaptures.test.ts)."""
    WEB_FIXTURES.mkdir(parents=True, exist_ok=True)
    path = WEB_FIXTURES / name
    path.write_text(
        json.dumps(stable(value, ids), indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )


def amount(shown: dict[str, Any] | None) -> tuple[str, str] | None:
    return None if shown is None else (shown["amount"], shown["currency"])


async def test_crd_ac2_ac3_several_credits_in_the_readers_currency(
    client: AsyncClient, login, owner_sql
) -> None:
    tenant, admin, connection = await workspace(client, login, owner_sql)
    tid = tenant["id"]
    url = f"/v1/tenants/{tid}/costs/credits"
    bills(owner_sql, tenant, connection)
    me = (await client.get("/v1/me", headers=admin)).json()
    _, reader = await member(client, login, owner_sql, tenant, "viewer")
    assert (await client.patch("/v1/me", json={"currency": "GBP"}, headers=reader)).is_success
    gbp(owner_sql, me["id"])

    # Two credits from the AWS Billing console's Credits page, as of 20 Sep.
    body = {
        "asOf": "2026-09-20",
        "credits": [
            {"amountUsd": 600, "expiresOn": "2027-06-30"},
            {"amountUsd": 1000, "expiresOn": "2026-10-15"},
        ],
    }
    c = (await client.put(f"{url}/balance", json=body, headers=admin)).json()
    # The 150 applied since 20 Sep came off the October credit (soonest expiry first): 850 of
    # it and 600 left. October's 31 days at 15 use 465 of the 850 (it covers its whole expiry
    # month); 385 expires unused. The 600 then lasts 40 days from 31 Oct: 10 Dec.
    assert (c["remainingUsd"], c["usedSinceBalanceUsd"]) == (1450, 150)
    assert (c["depletionDate"], c["expiresFirst"], c["expiringUnusedUsd"]) == (
        "2026-12-10",
        False,
        385,
    )
    assert c["balance"]["credits"] == [
        {"amountUsd": 1000, "expiresOn": "2026-10-15"},
        {"amountUsd": 600, "expiresOn": "2027-06-30"},
    ]
    # The previous release reads the total and the earliest expiry (0083 expand).
    assert (c["balance"]["amountUsd"], c["balance"]["expiresOn"]) == (1600, "2026-10-15")
    assert amount(c["remainingShown"]) == ("1450.00", "USD")  # the admin reads USD
    assert c["expiryUnknown"] is False  # every credit has its date

    r = (await client.get(f"{url}{ON_SEP30}", headers=reader)).json()
    assert (r["status"], r["daysLeft"]) == ("ending_soon", 71)
    # CUR AC7: what was applied converts day by day (24 days at 0.5, 6 at 0.8); what is left,
    # the burn and what expires unused look ahead, at today's rate (0.8).
    assert amount(r["appliedMonthShown"]) == ("252.00", "GBP")
    assert amount(r["usedSinceBalanceShown"]) == ("102.00", "GBP")
    assert amount(r["remainingShown"]) == ("1160.00", "GBP")
    assert amount(r["burnShown"]) == ("12.00", "GBP")
    assert amount(r["expiringUnusedShown"]) == ("308.00", "GBP")
    assert r["remainingUsd"] == 1450  # the USD figures stay beside them

    # AC4: six open recommendations, one dismissed (not open) and one with nothing to save.
    now = datetime(2026, 9, 20, tzinfo=UTC)
    for title, saving in (("Ten", 10), ("Fifty", 50), ("Thirty", 30), ("Seventy", 70),
                          ("Twenty", 20), ("Forty", 40), ("Zero", 0)):  # fmt: skip
        recommendation(owner_sql, tenant, f"Delete volume {title}", saving, now)
    recommendation(owner_sql, tenant, "Delete volume Dismissed", 1000, now, "dismissed")
    cliff = (await client.get(f"{url}/cliff{ON_SEP30}", headers=reader)).json()
    # January 2027 is the first month with no credits at all: 31 days at the 20 a day spent
    # before credits (a flat line), four months ahead so 20% either side.
    assert (cliff["month"], cliff["method"], cliff["billUsd"]) == ("2027-01-01", "trend", 620)
    assert amount(cliff["billShown"]) == ("496.00", "GBP")
    assert amount(cliff["billLowShown"]) == ("396.80", "GBP")
    assert amount(cliff["billHighShown"]) == ("595.20", "GBP")
    assert [x["title"] for x in cliff["cuts"]] == [
        f"Delete volume {t}" for t in ("Seventy", "Fifty", "Forty", "Thirty", "Twenty")
    ]
    assert [amount(x["savingShown"]) for x in cliff["cuts"]][:2] == [
        ("56.00", "GBP"),
        ("40.00", "GBP"),
    ]
    assert cliff["cuts"][0]["savingUsdMonth"] == 70 and cliff["cuts"][0]["riskLevel"] == "low"
    # 210 a month of cuts: the first full month comes down from 620 to 410.
    assert amount(cliff["cutsTotalShown"]) == ("168.00", "GBP")
    assert amount(cliff["billAfterCutsShown"]) == ("328.00", "GBP")
    assert (cliff["status"], cliff["daysLeft"], cliff["depletionDate"]) == (
        "ending_soon",
        71,
        "2026-12-10",
    )
    ids: dict[str, str] = {}
    capture("credits.json", r, ids)
    capture("credits.cliff.json", cliff, ids)

    # Further out than 90 days: no list yet, the bill still forecast.
    body = {"amountUsd": 5000, "asOf": "2026-09-20", "expiresOn": "2027-12-31"}
    assert (await client.put(f"{url}/balance", json=body, headers=admin)).is_success
    far = (await client.get(f"{url}/cliff{ON_SEP30}", headers=admin)).json()
    # 4,850 left: 323 days from 30 Sep, 19 Aug 2027; September 2027 is 30 days at 20.
    assert (far["status"], far["daysLeft"], far["cuts"], far["cutsTotalShown"]) == (
        "ok",
        323,
        None,
        None,
    )
    assert (far["month"], far["billUsd"], far["billAfterCutsShown"]) == ("2027-09-01", 600, None)
    capture("credits.cliff.far.json", far, ids)


async def test_crd_ac3_the_balance_takes_one_total_or_each_credit(
    client: AsyncClient, login, owner_sql
) -> None:
    tenant, admin, _ = await workspace(client, login, owner_sql)
    balance = f"/v1/tenants/{tenant['id']}/costs/credits/balance"
    one = {"amountUsd": 10, "expiresOn": "2027-01-01"}
    big = {"amountUsd": 6e8, "expiresOn": "2027-01-01"}
    for bad in (
        # Review 2: every AWS credit has an expiry date, so it is required.
        {"amountUsd": 10, "asOf": "2026-09-20"},
        {"credits": [{"amountUsd": 5}]},
        {"credits": [one, {"amountUsd": 5, "expiresOn": None}]},
        {"asOf": "2026-09-20"},  # neither
        {"amountUsd": 10, "credits": [one]},  # both
        {"credits": [one], "expiresOn": "2027-01-01"},  # each credit has its own
        {"credits": []},
        {"credits": [one] * 21},
        {"credits": [{"amountUsd": -1}]},
        {"asOf": "2026-09-20", "credits": [one, {"amountUsd": 5, "expiresOn": "2026-09-01"}]},
        {"credits": [big, big]},  # over a billion in all
    ):
        r = await client.put(balance, json=bad, headers=admin)
        assert r.status_code == 422, bad
    assert owner_sql("SELECT count(*) FROM credit_balance WHERE tenant_id = %s", tenant["id"]) == [
        (0,)
    ]
    # Twenty credits: the cents kept (half to even), the total stored beside them.
    twenty = [{"amountUsd": 1.005, "expiresOn": "2027-02-28"}]
    twenty += [{"amountUsd": 2, "expiresOn": "2027-01-31"}] * 19
    body = {"asOf": "2026-09-20", "credits": twenty}
    c = (await client.put(balance, json=body, headers=admin)).json()
    assert c["balance"]["amountUsd"] == 39.0 and len(c["balance"]["credits"]) == 20
    assert c["balance"]["credits"][-1] == {"amountUsd": 1.0, "expiresOn": "2027-02-28"}
    assert owner_sql(
        "SELECT after ->> 'credits' FROM audit_log WHERE tenant_id = %s "
        "AND action = 'credits.balance_set'",
        tenant["id"],
    ) == [("20",)]
    # Review 1: AWS's "Amount remaining" is as of the end of the last billing cycle, so a
    # balance given no date is dated the last day of last month, never today.
    today = datetime.now(UTC).date()
    undated = {"amountUsd": 10, "expiresOn": "2099-12-31"}
    c = (await client.put(balance, json=undated, headers=admin)).json()
    assert c["balance"]["asOf"] == (today.replace(day=1) - timedelta(days=1)).isoformat()


async def test_crd_ac3_used_up_zero_burn_and_an_outdated_balance(
    client: AsyncClient, login, owner_sql
) -> None:
    tenant, admin, connection = await workspace(client, login, owner_sql)
    url = f"/v1/tenants/{tenant['id']}/costs/credits"
    bills(owner_sql, tenant, connection)
    put = f"{url}/balance"

    def entered(usd: float) -> dict[str, Any]:
        return {"amountUsd": usd, "asOf": "2026-09-20", "expiresOn": "2027-06-30"}

    # Exactly the 150 applied since: used up on 30 Sep, the last day the bills show.
    c = (await client.put(put, json=entered(150), headers=admin)).json()
    assert (c["status"], c["remainingUsd"], c["daysLeft"], c["depletionDate"]) == (
        "used_up",
        0,
        0,
        "2026-09-30",
    )
    cliff = (await client.get(f"{url}/cliff{ON_SEP30}", headers=admin)).json()
    # The cliff has passed: October is the first full month; no list (Recommendations has it).
    assert (cliff["month"], cliff["billUsd"], cliff["cuts"]) == ("2026-10-01", 620, None)
    # USD 1 over: within the allowance (USD 1, or 1% when more), so a rounding difference.
    c = (await client.put(put, json=entered(149), headers=admin)).json()
    assert c["status"] == "used_up"
    # 30 over: credits arrived since the balance was read. Enter it again.
    c = (await client.put(put, json=entered(120), headers=admin)).json()
    assert (c["status"], c["depletionDate"], c["daysLeft"]) == ("balance_outdated", None, None)
    cliff = (await client.get(f"{url}/cliff{ON_SEP30}", headers=admin)).json()
    assert (cliff["month"], cliff["billShown"], cliff["cuts"]) == (None, None, None)

    # Zero burn: no credits applied in the 30 days to 30 Oct. They last until they expire, at
    # the end of the expiry month, all of them unused.
    day = SEP30 + timedelta(days=1)
    while day <= date(2026, 10, 30):
        cost(owner_sql, tenant, connection, day, 20)
        day += timedelta(days=1)
    body = {"amountUsd": 500, "asOf": "2026-10-30", "expiresOn": "2027-03-15"}
    c = (await client.put(put, json=body, headers=admin)).json()
    assert (c["burnUsdDay"], c["remainingUsd"], c["depletionDate"]) == (0, 500, "2027-03-31")
    assert (c["expiresFirst"], c["expiringUnusedUsd"]) == (True, 500)
    on = await client.get(f"{url}?today=2026-10-31", headers=admin)
    assert (on.json()["status"], on.json()["daysLeft"]) == ("ok", 151)


async def test_crd_ac3_a_balance_without_an_expiry_is_never_read_as_safe(
    client: AsyncClient, login, owner_sql
) -> None:
    """Review 2: every AWS credit has an expiry date, and the API now requires it. A balance
    entered before without one may end sooner than the burn says: it is never ``ok`` and never
    "not at this rate". ``expiryUnknown``, the date the latest it could be, and no cliff."""
    tenant, admin, connection = await workspace(client, login, owner_sql)
    url = f"/v1/tenants/{tenant['id']}/costs/credits"
    bills(owner_sql, tenant, connection)
    owner_sql(LEGACY_BALANCE, tenant["id"], 5000, "2026-09-20")
    c = (await client.get(f"{url}{ON_SEP30}", headers=admin)).json()
    # 4,850 left at 15 a day: 19 Aug 2027 at the latest.
    assert (c["status"], c["expiryUnknown"], c["depletionDate"], c["daysLeft"]) == (
        "expiry_unknown",
        True,
        "2027-08-19",
        323,
    )
    cliff = (await client.get(f"{url}/cliff{ON_SEP30}", headers=admin)).json()
    assert (cliff["status"], cliff["expiryUnknown"], cliff["month"], cliff["cuts"]) == (
        "expiry_unknown",
        True,
        None,
        None,
    )
    # Within 90 days even at the latest: the warning stands (the date may be earlier still).
    owner_sql(LEGACY_BALANCE, tenant["id"], 1000, "2026-09-20")
    c = (await client.get(f"{url}{ON_SEP30}", headers=admin)).json()
    assert (c["status"], c["expiryUnknown"], c["daysLeft"]) == ("ending_soon", True, 56)
    # No credits applied for 30 days: no date at all, and still not "ok".
    day = SEP30 + timedelta(days=1)
    while day <= date(2026, 10, 30):
        cost(owner_sql, tenant, connection, day, 20)
        day += timedelta(days=1)
    owner_sql(LEGACY_BALANCE, tenant["id"], 500, "2026-10-30")
    c = (await client.get(f"{url}?today=2026-10-31", headers=admin)).json()
    assert (c["status"], c["expiryUnknown"], c["depletionDate"], c["daysLeft"]) == (
        "expiry_unknown",
        True,
        None,
        None,
    )


async def test_crd_ac4_overlapping_recommendations_count_once(
    client: AsyncClient, login, owner_sql
) -> None:
    """Review 6: two recommendations for one saving (grouped under one, ``primary_of``) are one
    cut: in the list, in its total and in the bill after the cuts."""
    tenant, admin, connection = await workspace(client, login, owner_sql)
    url = f"/v1/tenants/{tenant['id']}/costs/credits"
    bills(owner_sql, tenant, connection)
    body = {"amountUsd": 1500, "asOf": "2026-09-20", "expiresOn": "2027-06-30"}
    assert (await client.put(f"{url}/balance", json=body, headers=admin)).is_success
    now = datetime(2026, 9, 20, tzinfo=UTC)
    primary = recommendation(owner_sql, tenant, "Delete volume Seventy", 70, now)
    grouped = recommendation(owner_sql, tenant, "Snapshot volume Seventy", 60, now)
    owner_sql("UPDATE recommendation SET primary_of = %s WHERE id = %s", primary, grouped)
    recommendation(owner_sql, tenant, "Delete volume Thirty", 30, now)
    cliff = (await client.get(f"{url}/cliff{ON_SEP30}", headers=admin)).json()
    # 1,350 left at 15 a day runs out on 29 Dec: January 2027 (31 days at 20) is the first full
    # month; the two cuts save 100 a month, not 160.
    assert (cliff["status"], cliff["month"], cliff["billUsd"]) == ("ending_soon", "2027-01-01", 620)
    assert [x["title"] for x in cliff["cuts"]] == ["Delete volume Seventy", "Delete volume Thirty"]
    assert amount(cliff["cutsTotalShown"]) == ("100.00", "USD")
    assert amount(cliff["billAfterCutsShown"]) == ("520.00", "USD")


async def test_crd_ac2_only_aws_credits_count_down(client: AsyncClient, login, owner_sql) -> None:
    """Review 8: credits on another cloud's lines (Phase 7, 7a-4) neither burn the AWS balance
    nor come back in the bill without AWS credits: they stay applied when AWS's run out."""
    tenant, admin, connection = await workspace(client, login, owner_sql)
    url = f"/v1/tenants/{tenant['id']}/costs/credits"
    bills(owner_sql, tenant, connection)
    day = AUG2
    while day <= SEP30:
        other_cloud(owner_sql, tenant, connection, day, 100, "Usage")
        other_cloud(owner_sql, tenant, connection, day, -100, "Credit")
        day += timedelta(days=1)
    body = {"amountUsd": 1500, "asOf": "2026-09-20", "expiresOn": "2027-06-30"}
    assert (await client.put(f"{url}/balance", json=body, headers=admin)).is_success
    c = (await client.get(f"{url}{ON_SEP30}", headers=admin)).json()
    assert (c["burnUsdDay"], c["appliedMonthUsd"], c["daysLeft"]) == (15, 450, 90)
    assert c["daily"][-1] == {"date": "2026-09-30", "amount": 15}
    # The whole bill once AWS's credits are gone: 20 of EC2 a day; Google's 100 stays paid by
    # its own credits.
    assert c["spendBeforeCreditsUsdMonth"] == 600
    cliff = (await client.get(f"{url}/cliff{ON_SEP30}", headers=admin)).json()
    assert (cliff["month"], cliff["billUsd"]) == ("2027-01-01", 620)


async def test_crd_ac2_refunds_arrive_as_credits_and_count_as_used() -> None:
    """CUR 2.0's ``Refund`` line items reach ``cost_daily`` as the charge category ``Credit``
    (``focus``), with nothing to tell them apart there: the burn counts them, so the run-out
    errs early, never late (ADR-030 §2)."""
    assert focus.CHARGE_CATEGORY["Refund"] == "Credit"
    assert focus.CHARGE_CATEGORY["Credit"] == "Credit"


async def test_crd_ac4_the_digest_carries_the_cut_list_until_rev(
    client: AsyncClient, login, owner_sql
) -> None:
    tenant, admin, connection = await workspace(client, login, owner_sql)
    tid = tenant["id"]
    bills(owner_sql, tenant, connection)
    body = {"amountUsd": 1000, "asOf": "2026-09-20", "expiresOn": "2027-06-30"}
    put = await client.put(f"/v1/tenants/{tid}/costs/credits/balance", json=body, headers=admin)
    assert put.is_success
    now = datetime(2026, 9, 20, tzinfo=UTC)
    recommendation(owner_sql, tenant, "Delete volume build-cache", 40, now)
    recommendation(owner_sql, tenant, "Delete volume old-logs", 25.5, now)

    async with get_sessionmaker()() as session, session.begin():
        await scope(session, tenant_id=uuid.UUID(tid))
        built = await digest.build(session, uuid.UUID(tid), date(2026, 9, 21))
    assert built is not None and built.cliff is not None
    _, text_, html_ = digest.render(built, "https://app.example")
    # 27 Sep: 895 left at 14 a day, 63 days: run out on 29 Nov; December is the first full month.
    assert "they run out around 29 Nov 2026 (about 63 days)" in text_
    assert (
        "The first full month without credits, December 2026, is likely to cost about USD 620.00."
    ) in text_
    assert (
        "The 2 biggest savings we found, about USD 65.50 a month. Done before the credits run "
        "out, the first full month comes down to about USD 554.50."
    ) in text_
    assert "Delete volume build-cache: USD 40.00 a month, low risk, effort S" in text_
    assert text_.index("Delete volume build-cache") < text_.index("Delete volume old-logs: ")
    assert "Cut before the cliff" in html_
    # One figure for the bill without credits (review 7): the forecast month's, not also 30 days
    # of the spend before credits.
    assert "the bill is then about" not in text_

    # Further out than 90 days: no list.
    body = {"amountUsd": 5000, "asOf": "2026-09-20", "expiresOn": "2027-12-31"}
    put = await client.put(f"/v1/tenants/{tid}/costs/credits/balance", json=body, headers=admin)
    assert put.is_success
    async with get_sessionmaker()() as session, session.begin():
        await scope(session, tenant_id=uuid.UUID(tid))
        built = await digest.build(session, uuid.UUID(tid), date(2026, 9, 21))
    assert built is not None
    _, text_, _ = digest.render(built, "https://app.example")
    assert "Cut before the cliff" not in text_ and "first full month without credits" in text_
