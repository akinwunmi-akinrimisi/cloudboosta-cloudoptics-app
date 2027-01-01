"""Monthly executive report (PRD US-7.1, FR-FX-05, WBS ADM-9)."""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

from httpx import AsyncClient
from test_anomalies import cost
from test_budgets import workspace
from test_digest import gbp_rates, member, recommendation
from test_invites import Outbox, outbox  # noqa: F401 (fixture)

from cloudoptics.reporting import monthly

AUG, SEP = date(2026, 8, 1), date(2026, 9, 1)
DUE = datetime(2026, 10, 5, 5, 30, tzinfo=UTC)  # 06:30 in Lagos, Monday 5 Oct


def test_the_report_is_due_on_the_third_working_day_from_six_local() -> None:
    assert monthly.working_day(date(2026, 10, 1)) == date(2026, 10, 5)  # Thu, Fri, Mon
    assert monthly.working_day(date(2026, 11, 1)) == date(2026, 11, 4)  # starts on a Sunday
    assert monthly.due(DUE, "Africa/Lagos") == SEP
    assert monthly.due(DUE - timedelta(hours=1), "Africa/Lagos") is None  # 05:30
    assert monthly.due(DUE + timedelta(days=1), "Africa/Lagos") is None
    assert monthly.previous_month(date(2026, 1, 15)) == date(2025, 12, 1)
    assert monthly.month_end(date(2026, 2, 1)) == date(2026, 2, 28)


async def run(tenant_id: str, now: datetime) -> int:
    return await monthly.send_due(uuid.UUID(tenant_id), now)


async def test_cur_ac4_ac5_the_report_is_made_once_emailed_and_kept(
    client: AsyncClient,
    login,
    owner_sql,
    outbox: Outbox,  # noqa: F811
) -> None:
    # Egypt: the exchange rate table is shared by every test, so a currency no other uses
    # on these dates.
    tenant, admin, connection = await workspace(client, login, owner_sql, "EG", "EGP")
    tid = tenant["id"]
    owner_sql("UPDATE tenant SET time_zone = 'Africa/Lagos' WHERE id = %s", tid)
    me = (await client.get("/v1/me", headers=admin)).json()
    # August: USD 10 a day of EC2 at EGP 50. September: 15 a day of EC2 and 2 of S3 at
    # EGP 48, a USD 20 credit and USD 30 of tax.
    for i in range(31):
        day = AUG + timedelta(days=i)
        cost(owner_sql, tenant, connection, day, 10)
        owner_sql(
            "INSERT INTO fx_rate (id, currency, rate_date, basis, rate, source, entered_by) "
            "VALUES (gen_random_uuid(), 'EGP', %s, 'official', %s, 'manual', %s)",
            day,
            50 if day < SEP else 48,
            me["id"],
        )
    for i in range(30):
        day = SEP + timedelta(days=i)
        cost(owner_sql, tenant, connection, day, 15)
        cost(owner_sql, tenant, connection, day, 2, service_code="AmazonS3", usage_type="Storage")
        owner_sql(
            "INSERT INTO fx_rate (id, currency, rate_date, basis, rate, source, entered_by) "
            "VALUES (gen_random_uuid(), 'EGP', %s, 'official', 48, 'manual', %s)",
            day,
            me["id"],
        )
    cost(owner_sql, tenant, connection, date(2026, 9, 10), -20, category="Credit")
    cost(owner_sql, tenant, connection, date(2026, 9, 30), 30, category="Tax")
    await client.post(
        f"/v1/tenants/{tid}/budgets", json={"name": "Company", "amount": 500}, headers=admin
    )
    when = datetime(2026, 9, 15, 10, tzinfo=UTC)
    recommendation(owner_sql, tenant, "Delete volume build-cache", 40, when)
    done = recommendation(owner_sql, tenant, "Old snapshot", 5, when, status="done")
    owner_sql(
        "INSERT INTO recommendation_event (id, tenant_id, recommendation_id, kind, from_status, "
        "to_status, created_at) VALUES (gen_random_uuid(), %s, %s, 'status_changed', 'new', "
        "'done', %s)",
        tid,
        done,
        when,
    )

    viewer_email, viewer = await member(client, login, owner_sql, tenant, "viewer")
    _, quiet = await member(client, login, owner_sql, tenant, "member")
    # The viewer reads GBP (CUR AC5): August at 0.8, September at 0.75, today 0.5.
    assert (await client.patch("/v1/me", json={"currency": "GBP"}, headers=viewer)).is_success
    today = datetime.now(UTC).date()
    days = {AUG + timedelta(days=i): (0.8 if i < 31 else 0.75) for i in range(61)}
    gbp = gbp_rates(owner_sql, me["id"], days | {today: 0.5})
    r = await client.put(
        f"/v1/tenants/{tid}/notification-preferences/me",
        json={"monthlyReport": False},
        headers=quiet,
    )
    assert r.json()["mine"]["monthlyReport"] is False
    settings = f"/v1/tenants/{tid}/reports/settings"
    assert (
        await client.put(settings, json={"emails": ["board@example.com"]}, headers=viewer)
    ).status_code == 403
    r = await client.put(settings, json={"emails": ["Board@Example.com"]}, headers=admin)
    assert r.json() == {"emails": ["board@example.com"]}

    assert await run(tid, DUE - timedelta(hours=1)) == 0  # not yet
    assert await run(tid, DUE) == 3
    assert sorted(m.to[0] for m in outbox.sent) == sorted(
        [me["email"].lower(), viewer_email, "board@example.com"]
    )
    mail = next(m for m in outbox.sent if m.to == [me["email"].lower()])
    # 450 + 60 - 20 + 30 = 520 against 310, in USD (the admin's currency, CUR AC2).
    assert mail.subject == (
        "Acme Pay: AWS spend for September 2026 was USD 520.00 (+68% on the month before)"
    )
    text_ = mail.text
    assert "the month before USD 310.00." in text_
    assert "AWS credits applied: USD 20.00." in text_
    assert "- Amazon EC2: +USD 120.00 (USD 430.00 this month)" in text_
    assert "- Amazon S3: +USD 60.00" in text_
    assert "Company (USD 500): over budget, 104% spent" in text_
    assert "1 open recommendations worth USD 40.00 a month (1 found this month)." in text_
    assert "Marked done this month: 1, saving USD 5.00 a month." in text_
    assert "EGP" not in text_
    assert "/reports?month=2026-09" in text_
    assert "Amounts in USD, as billed." in text_  # review S3
    # The GBP reader: each month at its own rate; savings at today's (CUR AC5, AC7).
    theirs = next(m for m in outbox.sent if m.to == [viewer_email])
    assert theirs.subject == (
        "Acme Pay: AWS spend for September 2026 was GBP 390.00 (+68% on the month before)"
    )
    text_ = theirs.text
    assert "Total: GBP 390.00; the month before GBP 248.00." in text_
    # Usage: 210 x 0.8 = +168; rate: 390 - 248 - 168 = -26 (FR-FX-05).
    assert "Change in GBP: +168.00 from usage, -26.00 from the exchange rate." in text_
    assert "AWS credits applied: GBP 15.00." in text_
    # Each driver day by day (review B2): 430 x 0.75 against 310 x 0.8, not 120 at one rate.
    assert "- Amazon EC2: +GBP 74.50 (GBP 322.50 this month)" in text_
    assert "1 open recommendations worth GBP 20.00 a month" in text_
    assert "Company (USD 500): over budget" in text_  # a budget stays in its own currency
    assert "month average GBP 0.75 per USD" in text_
    assert "monthly savings at GBP 0.50 per USD" in text_
    # Review S3: the basis in the same words as every other email, and the rate date.
    assert "Amounts in GBP at the official rate, rates as of " in text_
    assert "≈ marks an estimated rate." in text_
    # The board's address is not a user: USD.
    board = next(m for m in outbox.sent if m.to == ["board@example.com"])
    assert "USD 520.00" in board.subject
    assert await run(tid, DUE + timedelta(hours=1)) == 0  # once

    base = f"/v1/tenants/{tid}/reports"
    listing = (await client.get(base, headers=viewer)).json()
    assert [(r["month"], r["spendUsd"], r["spendLocal"]) for r in listing["reports"]] == [
        ("2026-09", 520, "24960.00")
    ]
    view = (await client.get(f"{base}/2026-09", headers=viewer)).json()
    assert view["stored"] is True
    report = view["report"]
    # The bills-paid-in currency (EGP) keeps its figures (CUR AC9, FR-FX-05).
    # Usage: 210 x 50 = +10,500; rate: 520 x (48 - 50) = -1,040.
    assert (report["spend"]["usageEffect"], report["spend"]["fxEffect"]) == ("10500.00", "-1040.00")
    gb = report["views"]["GBP"]
    # Every amount as a decimal string, converted and rounded once (review B1).
    assert (gb["total"]["amount"], gb["previousTotal"]["amount"]) == ("390.00", "248.00")
    assert (gb["rate"], gb["latestRate"]) == ("0.750000", "0.500000")
    assert (gb["usageEffect"], gb["fxEffect"], gb["estimated"]) == ("168.00", "-26.00", False)
    assert gb["total"]["currency"] == "GBP" and gb["total"]["kind"] == "days"
    assert report["views"]["NGN"]["currency"] == "NGN"
    assert [d["serviceName"] for d in report["drivers"]] == ["Amazon EC2", "Amazon S3"]
    assert report["accuracy"]["dataThrough"] == "2026-09-30"
    # Stored figures stay as they were when the data changes.
    cost(owner_sql, tenant, connection, date(2026, 9, 20), 1000)
    view = (await client.get(f"{base}/2026-09", headers=viewer)).json()
    assert view["report"]["spend"]["usd"] == 520
    # August has no report yet: worked out now, with no month before it.
    august = (await client.get(f"{base}/2026-08", headers=viewer)).json()
    assert august["stored"] is False and august["report"]["spend"]["changePercent"] is None
    assert (await client.get(f"{base}/2026-07", headers=viewer)).status_code == 404
    assert (await client.get(f"{base}/2026-13", headers=viewer)).status_code == 422
    # The workspace's own month (Africa/Lagos, above): the last hour of a month in UTC is
    # already the next month there, and the report of an ended month is not refused.
    this_month = f"{datetime.now(ZoneInfo('Africa/Lagos')):%Y-%m}"
    assert (await client.get(f"{base}/{this_month}", headers=viewer)).status_code == 422

    # An admin makes it again from today's data and sends it to everyone.
    assert (await client.post(f"{base}/2026-09/send", headers=viewer)).status_code == 403
    r = await client.post(f"{base}/2026-09/send", headers=admin)
    assert r.json()["sentTo"] == 3 and r.json()["report"]["spend"]["usd"] == 1520
    assert r.json()["heldBack"] == 0
    assert len(outbox.sent) == 6
    actions = owner_sql(
        "SELECT action FROM audit_log WHERE tenant_id = %s AND action LIKE 'report%%' ORDER BY id",
        tid,
    )
    assert actions == [("report_settings.updated",), ("report.sent",)]
    owner_sql("DELETE FROM fx_rate WHERE id = ANY(%s::uuid[])", gbp)


def test_cur_ac5_a_report_stored_before_currency_choice_reads_usd() -> None:
    old = {
        "month": "2026-09",
        "workspace": "Acme",
        "currency": "NGN",
        "generatedAt": "2026-10-05T06:00:00Z",
        "spend": {
            "usd": 100, "local": 150000, "rate": 1500, "previousUsd": 90,
            "previousLocal": 135000, "previousRate": 1500, "changeUsd": 10,
            "changePercent": 11.1, "usageEffect": 15000, "fxEffect": 0, "creditsUsd": 0,
        },
        "drivers": [],
        "budgets": [],
        "savings": {
            "openCount": 1, "openUsdMonth": 10, "newCount": 0, "doneCount": 0,
            "doneUsdMonth": 0,
        },
        "topRecommendations": [],
        "anomalies": {"count": 0, "impactUsd": 0},
        "accuracy": {
            "dataThrough": "2026-09-30", "reconciliation": None, "differencePercent": None,
            "checkedAt": None, "note": "From the bills.",
        },
    }  # fmt: skip
    report = monthly.MonthlyReport.model_validate(old)
    assert report.views == {}
    subject, text_, _ = monthly.render(report, "https://app.example", "NGN")
    # Never NGN made up from a rate the report did not keep: USD, and it says so.
    assert "USD 100.00" in subject and "NGN 1" not in text_
    assert "made before NGN could be chosen: amounts in USD" in text_
    assert "worth USD 10.00 a month" in text_


async def test_no_bills_no_report(client: AsyncClient, login, owner_sql) -> None:
    tenant, _, _ = await workspace(client, login, owner_sql)
    owner_sql("UPDATE tenant SET time_zone = 'Africa/Lagos' WHERE id = %s", tenant["id"])
    assert await run(tenant["id"], DUE) == 0
