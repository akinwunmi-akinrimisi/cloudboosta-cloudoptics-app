"""Emails and alerts in each recipient's own currency (PRD v2 CUR AC5), past costs at the rate
of their day and monthly figures at today's (AC7), budgets in their own currency with the
reader's beside them (AC8). A missing rate says so next to the USD figure (fail closed)."""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

from httpx import AsyncClient
from test_anomalies import cost
from test_budgets import workspace
from test_digest import member
from test_digest import run as send_digest
from test_invites import Outbox, outbox  # noqa: F401 (fixture)

from cloudoptics.anomalies import service as anomalies
from cloudoptics.budgets import service as budgets
from cloudoptics.commitments.service import expiry_email
from cloudoptics.fx import book
from cloudoptics.fx.view import Wording, say
from cloudoptics.platform.db import get_sessionmaker, scope
from cloudoptics.recommendations.notify import assignment_email

DAY = date(2025, 2, 10)  # no other test has NGN or GBP rates in February 2025


def rates(owner_sql, staff: str, rows: list[tuple[str, date, float]]) -> None:
    for currency, day, rate in rows:
        owner_sql(
            "INSERT INTO fx_rate (id, currency, rate_date, basis, rate, source, entered_by) "
            "VALUES (gen_random_uuid(), %s, %s, 'official', %s, 'manual', %s)",
            currency,
            day,
            rate,
            staff,
        )


#: Review S3: every email that shows money states its basis and the rate date.
GBP_FOOTER = (
    "Amounts in GBP at the official rate, rates as of 10 Feb 2025. ≈ marks an estimated rate."
)


def gbp(rate: str | None, day: date = DAY, *, estimated: bool = False) -> Wording:
    quote = (
        None
        if rate is None
        else book.ViewQuote("GBP", Decimal(rate), day, "official", "manual", estimated)
    )
    return Wording("GBP", book.RateBook("GBP", "official", day, day, {day: quote}, day))


def test_cur_ac5_say_fails_closed() -> None:
    assert say(10, "USD", None) == "USD 10.00"
    assert say(10, "GBP", Decimal("0.8")) == "GBP 8.00"
    assert say(10, "NGN", None) == "USD 10.00 (no NGN rate)"  # never NGN 0, never USD as NGN
    assert say(Decimal("0.125"), "GBP", Decimal(1)) == "GBP 0.12"  # half-even, rounded once
    # Review S3: an estimated rate is marked where the amount is.
    assert say(10, "GBP", Decimal("0.8"), estimated=True) == "≈GBP 8.00"
    assert say(10, "USD", Decimal(1), estimated=True) == "USD 10.00"  # USD is never estimated


async def test_cur_ac5_ac7_anomaly_alert_in_each_recipients_currency(
    client: AsyncClient,
    login,
    owner_sql,
    outbox: Outbox,  # noqa: F811
) -> None:
    tenant, admin, connection = await workspace(client, login, owner_sql)
    tid = tenant["id"]
    me = (await client.get("/v1/me", headers=admin)).json()
    reader, reader_headers = await member(client, login, owner_sql, tenant, "member")
    assert (
        await client.patch("/v1/me", json={"currency": "GBP"}, headers=reader_headers)
    ).is_success
    rates(owner_sql, me["id"], [("GBP", DAY - timedelta(days=1), 0.5), ("GBP", DAY, 0.8)])
    cost(owner_sql, tenant, connection, DAY, 100)
    for day, impact in ((DAY - timedelta(days=1), 40), (DAY, 80)):
        owner_sql(
            "INSERT INTO anomaly (id, tenant_id, usage_date, provider_account_id, service_code, "
            "service_name, actual_usd, expected_usd, mad_usd, impact_usd, engine_version) "
            "VALUES (gen_random_uuid(), %s, %s, '111122223333', 'AmazonEC2', 'Amazon EC2', "
            "%s, 10, 0, %s, 'test')",
            tid,
            day,
            impact + 10,
            impact,
        )
    async with get_sessionmaker()() as session, session.begin():
        await scope(session, tenant_id=uuid.UUID(tid))
        settings = await anomalies.load_settings(session)
        assert await anomalies.alert(session, uuid.UUID(tid), settings) == 2
    usd = next(m for m in outbox.sent if me["email"].lower() in m.to)
    theirs = next(m for m in outbox.sent if reader in m.to)
    assert usd.to == [me["email"].lower()] and theirs.to == [reader]
    assert "2 anomalies, USD 120.00 above normal" in usd.subject
    # Each anomaly at its own day's rate: 40 x 0.5 + 80 x 0.8 = 84.
    assert "2 anomalies, GBP 84.00 above normal" in theirs.subject
    assert "GBP 64.00 above" in theirs.text and "GBP 20.00 above" in theirs.text
    assert "USD" not in theirs.text
    # Review S3: the basis and rate date in words, in the text and the HTML.
    assert GBP_FOOTER in theirs.text and GBP_FOOTER in theirs.html
    assert "Amounts in USD, as billed." in usd.text and "Amounts in USD, as billed." in usd.html


async def test_cur_ac5_ac8_budget_alert_in_each_recipients_currency(
    client: AsyncClient,
    login,
    owner_sql,
    outbox: Outbox,  # noqa: F811
) -> None:
    tenant, admin, connection = await workspace(client, login, owner_sql)
    tid = tenant["id"]
    me = (await client.get("/v1/me", headers=admin)).json()
    reader, reader_headers = await member(client, login, owner_sql, tenant, "member")
    assert (
        await client.patch("/v1/me", json={"currency": "GBP"}, headers=reader_headers)
    ).is_success
    rates(owner_sql, me["id"], [("NGN", DAY, 1600), ("GBP", DAY, 0.8)])
    for d in range(1, 11):
        cost(owner_sql, tenant, connection, DAY.replace(day=d), 40)  # USD 400 so far
    reader_id = owner_sql("SELECT id FROM app_user WHERE email = %s", reader)[0][0]
    owner_sql(
        "INSERT INTO budget (id, tenant_id, name, scope, amount, currency, thresholds, "
        "recipients) VALUES (gen_random_uuid(), %s, 'Lagos', '{\"type\": \"tenant\"}', "
        '1000000, \'NGN\', \'[{"kind": "actual", "percent": 50}]\', %s)',
        tid,
        '{"users": ["' + me["id"] + '", "' + str(reader_id) + '"], '
        '"emails": ["finance@example.com"]}',
    )
    async with get_sessionmaker()() as session, session.begin():
        await scope(session, tenant_id=uuid.UUID(tid))
        assert await budgets.alert_budgets(session, uuid.UUID(tid), DAY) == 2
    usd = next(m for m in outbox.sent if "finance@example.com" in m.to)
    theirs = next(m for m in outbox.sent if reader in m.to)
    assert sorted(usd.to) == sorted([me["email"].lower(), "finance@example.com"])
    assert theirs.to == [reader]
    # The budget stays in NGN (AC8); NGN 1,000,000 is USD 625, GBP 500 at today's rate.
    assert usd.subject == theirs.subject == "Budget Lagos: 50% of NGN 1,000,000.00 spent"
    assert "NGN 1,000,000.00, about USD 625.00 at today's rate" in usd.text
    assert "Spent so far: NGN 640,000.00 (USD 400.00)" in usd.text
    assert "NGN 1,000,000.00, about GBP 500.00 at today's rate" in theirs.text
    assert "Spent so far: NGN 640,000.00 (about GBP 320.00 at today's rate)" in theirs.text
    # Review S3: the reader's currency, basis and rate date.
    assert GBP_FOOTER in theirs.text and GBP_FOOTER in theirs.html
    assert "Amounts in USD, as billed." in usd.text
    recorded = owner_sql("SELECT recipients FROM notification WHERE tenant_id = %s", tid)
    assert sorted(recorded[0][0]) == sorted([me["email"].lower(), "finance@example.com", reader])


def test_cur_ac5_ac7_commitment_and_assignment_emails_at_todays_rate() -> None:
    now = datetime(2025, 2, 10, tzinfo=UTC)
    held = SimpleNamespace(
        kind="savings_plan",
        description="Compute Savings Plan",
        account_id="111122223333",
        hourly_commitment_usd=0.125,
        ends_at=now + timedelta(days=20),
        days_left=20,
    )
    _, text_, html_ = expiry_email([(held, 30)], "https://app.example", gbp("0.8"))  # type: ignore[list-item]
    assert "GBP 0.10 an hour (USD 0.125)" in text_
    assert GBP_FOOTER in text_ and GBP_FOOTER in html_  # review S3
    _, text_, _ = expiry_email([(held, 30)], "https://app.example", gbp("0.8", estimated=True))  # type: ignore[list-item]
    assert "≈GBP 0.10 an hour (USD 0.125)" in text_
    _, text_, _ = expiry_email([(held, 30)], "https://app.example", gbp(None))  # type: ignore[list-item]
    assert "USD 0.12 (no GBP rate) an hour" in text_
    _, text_, _ = expiry_email([(held, 30)], "https://app.example")  # type: ignore[list-item]
    assert "USD 0.125 an hour" in text_ and "Amounts in USD, as billed." in text_

    rec = SimpleNamespace(id=uuid.uuid4(), title="Delete volume", savings_usd_month=40)
    _, text_, html_ = assignment_email("Ada", [rec], "https://app.example", gbp("0.8"))
    assert "(GBP 32.00 a month)" in text_ and "GBP 32.00 a month" in html_
    assert GBP_FOOTER in text_ and GBP_FOOTER in html_  # review S3
    _, text_, _ = assignment_email("Ada", [rec], "https://app.example", gbp("0.8", estimated=True))
    assert "(≈GBP 32.00 a month)" in text_
    _, text_, _ = assignment_email("Ada", [rec], "https://app.example", gbp(None))
    assert "(USD 40.00 (no GBP rate) a month)" in text_
    _, text_, _ = assignment_email("Ada", [rec], "https://app.example")
    assert "(USD 40.00 a month)" in text_


async def test_cur_ac5_ac7_digest_month_line_takes_last_months_rates(
    client: AsyncClient,
    login,
    owner_sql,
    outbox: Outbox,  # noqa: F811
) -> None:
    """Review round 2, item 1: "This month so far" sets this month against the same days of
    last month, so the readers' rates start on the first of last month. Before, they started
    on the first of this month and the line fell back to USD with "(no GBP rate)"."""
    tenant, admin, connection = await workspace(client, login, owner_sql)
    tid = tenant["id"]
    owner_sql("UPDATE tenant SET time_zone = 'Africa/Lagos' WHERE id = %s", tid)
    me = (await client.get("/v1/me", headers=admin)).json()
    naira, naira_headers = await member(client, login, owner_sql, tenant, "member")
    pounds, pounds_headers = await member(client, login, owner_sql, tenant, "viewer")
    for headers, currency in ((naira_headers, "NGN"), (pounds_headers, "GBP")):
        r = await client.patch("/v1/me", json={"currency": currency}, headers=headers)
        assert r.is_success
    june, july = date(2025, 6, 1), date(2025, 7, 1)
    for i in range(27):  # USD 10 a day in June, 20 a day in July, the 1st to the 27th
        cost(owner_sql, tenant, connection, june + timedelta(days=i), 10)
        cost(owner_sql, tenant, connection, july + timedelta(days=i), 20)
    rates(
        owner_sql,
        me["id"],
        [("NGN", june + timedelta(days=i), 1500) for i in range(30)]
        + [("GBP", june + timedelta(days=i), 0.8) for i in range(30)]
        + [("NGN", july + timedelta(days=i), 1600) for i in range(28)]
        + [("GBP", july + timedelta(days=i), 0.75) for i in range(28)],
    )
    # The week of 21 Jul 2025, sent at 07:30 in Lagos on the Monday after.
    assert await send_digest(tid, datetime(2025, 7, 28, 6, 30, tzinfo=UTC)) == 3
    text_of = {m.to[0]: m.text for m in outbox.sent}
    # July 1-27: 540 x 1600 = 864,000; June 1-27: 270 x 1500 = 405,000. Each day at its own.
    line = "This month so far: Amazon EC2 in eu-west-2 rose {} (+100%)"
    assert line.format("NGN 459,000.00") in text_of[naira]
    # 540 x 0.75 = 405.00 against 270 x 0.8 = 216.00.
    assert line.format("GBP 189.00") in text_of[pounds]
    assert line.format("USD 270.00") in text_of[me["email"].lower()]
    assert all("rate)" not in t for t in text_of.values())  # never "(no GBP rate)"
    # The preview starts its rates on the same day.
    preview = f"/v1/tenants/{tid}/digest/preview"
    r = await client.get(preview, params={"week": "2025-07-21"}, headers=pounds_headers)
    assert line.format("GBP 189.00") in r.json()["text"]
