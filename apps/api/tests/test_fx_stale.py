"""Stale manual exchange rates (ADR-010, PRD FR-FX-06 "days since update", FR-FX-07 "alert the
rate owner if a currency's rate is more than 3 working days old").

``fx_rate`` is global; conftest removes the rows each test adds, so a test sees its own rates only.
Dates: Fri 1 Jan 2027, Mon 4 Jan, Fri 8 Jan, Mon 11 Jan (pilot week 1).
"""

from __future__ import annotations

import json
import logging
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import yaml
from httpx import AsyncClient
from test_costmap_group_routes import WEB_FIXTURES
from test_cur_rates import add_rates

from cloudoptics.fx import stale
from cloudoptics.notifications.email import Email, EmailError, set_mailer
from cloudoptics.platform.settings import Settings, get_settings

REPO = Path(__file__).resolve().parents[3]
SPECS = [REPO / "infra" / "digitalocean" / n for n in ("app.yaml", "app.production.yaml")]
STAFF = "rate-desk@cloudoptics.example"
OWNER = "rate-owner@cloudoptics.example"
#: Mon 11 Jan 2027, 08:15 in Lagos (07:15 UTC): the job's scheduled time.
MON = datetime(2027, 1, 11, 7, 15, tzinfo=UTC)
FRI, MON4, THU7 = date(2027, 1, 8), date(2027, 1, 4), date(2027, 1, 7)


class Outbox:
    def __init__(self, *, fail: bool = False) -> None:
        self.sent: list[Email] = []
        self.fail = fail

    async def send(self, email: Email) -> None:
        if self.fail:  # Postmark's words can name the address
            raise EmailError(f"postmark_422: {email.to[0]} is inactive")
        self.sent.append(email)


@pytest.fixture
def outbox() -> Iterator[Outbox]:
    box = Outbox()
    set_mailer(box)
    yield box
    set_mailer(None)


@pytest.fixture
def alerts_on(app, monkeypatch: pytest.MonkeyPatch) -> Settings:  # type: ignore[no-untyped-def]
    settings = get_settings()
    monkeypatch.setattr(settings, "fx_stale_alerts", True)
    monkeypatch.setattr(settings, "fx_rate_owner_emails", "")
    monkeypatch.setattr(
        settings, "platform_admin_emails", f"{STAFF}, Other.Staff@cloudoptics.example"
    )
    return settings


def alert_rows(owner_sql) -> list[tuple[Any, ...]]:  # type: ignore[no-untyped-def]
    return owner_sql(  # type: ignore[no-any-return]
        "SELECT tenant_id, actor_type, target_type, target_id, after FROM audit_log "
        "WHERE action = 'fx_rate.stale_alert' ORDER BY id"
    )


def manual(owner_sql, *rows: tuple[str, date], basis: str = "official") -> None:  # type: ignore[no-untyped-def]
    add_rates(owner_sql, [(c, d, basis, "100", "manual") for c, d in rows])


# --- working-day age --------------------------------------------------------------------------


def test_fx_stale_a_friday_rate_is_one_working_day_old_on_monday_two_on_tuesday() -> None:
    assert stale.working_days_since(FRI, FRI) == 0
    assert stale.working_days_since(FRI, date(2027, 1, 9)) == 0  # Saturday
    assert stale.working_days_since(FRI, date(2027, 1, 10)) == 0  # Sunday
    assert stale.working_days_since(FRI, date(2027, 1, 11)) == 1  # Monday
    assert stale.working_days_since(FRI, date(2027, 1, 12)) == 2  # Tuesday
    assert stale.working_days_since(FRI, date(2027, 1, 14)) == 4  # Thursday: stale
    assert stale.is_stale(stale.working_days_since(FRI, date(2027, 1, 14)))


def test_fx_stale_weekend_effective_dates_count_from_monday() -> None:
    sat, sun = date(2027, 1, 9), date(2027, 1, 10)
    for weekend in (sat, sun):
        assert stale.working_days_since(weekend, date(2027, 1, 11)) == 1  # Monday
        assert stale.working_days_since(weekend, date(2027, 1, 13)) == 3  # Wednesday: fresh
        assert stale.working_days_since(weekend, date(2027, 1, 14)) == 4  # Thursday: stale
    assert stale.working_days_since(sat, sun) == 0


def test_fx_stale_a_rate_effective_today_or_later_is_fresh() -> None:
    assert stale.working_days_since(date(2027, 1, 12), date(2027, 1, 11)) == 0
    assert stale.working_days_since(date(2027, 3, 1), date(2027, 1, 11)) == 0
    assert stale.working_days_since(date(2027, 1, 11), date(2027, 1, 11)) == 0
    assert not stale.is_stale(0)


def test_fx_stale_exactly_three_working_days_is_fresh_four_is_stale() -> None:
    assert stale.STALE_AFTER == 3
    assert stale.working_days_since(MON4, THU7) == 3
    assert not stale.is_stale(3)
    assert stale.working_days_since(MON4, FRI) == 4
    assert stale.is_stale(4)
    assert stale.working_days_since(MON4, date(2027, 1, 18)) == 10  # two weeks on


def test_fx_stale_age_matches_counting_day_by_day() -> None:
    """Every start in a fortnight (each weekday twice) and every span up to 60 days."""

    def counted(start: date, today: date) -> int:
        days = (today - start).days
        return sum((start + timedelta(days=n)).weekday() < 5 for n in range(1, days + 1))

    for s in range(14):
        start = date(2026, 12, 28) + timedelta(days=s)
        for span in range(-3, 61):
            today = start + timedelta(days=span)
            assert stale.working_days_since(start, today) == counted(start, today), (start, today)
    # A rate a year old.
    assert stale.working_days_since(date(2026, 1, 1), date(2027, 1, 1)) == 261


def test_fx_stale_lagos_midnight_is_the_day_boundary() -> None:
    """Lagos is UTC+1 all year: 23:30 UTC on Thursday is already Friday there."""
    thu_2230 = datetime(2027, 1, 7, 22, 30, tzinfo=UTC)  # 23:30 Thursday in Lagos
    thu_2330 = datetime(2027, 1, 7, 23, 30, tzinfo=UTC)  # 00:30 Friday in Lagos
    fri_0030 = datetime(2027, 1, 8, 0, 30, tzinfo=UTC)  # 01:30 Friday in Lagos
    assert stale.lagos_today(thu_2230) == THU7
    assert stale.lagos_today(thu_2330) == FRI
    assert stale.lagos_today(fri_0030) == FRI
    # A Monday rate: fresh until Lagos midnight on Thursday, stale from then on.
    assert stale.working_days_since(MON4, stale.lagos_today(thu_2230)) == 3
    assert stale.working_days_since(MON4, stale.lagos_today(thu_2330)) == 4


# --- the alert job --------------------------------------------------------------------------


async def test_fx_stale_off_sends_and_writes_nothing(app, owner_sql, outbox: Outbox) -> None:  # type: ignore[no-untyped-def]
    assert Settings.model_fields["fx_stale_alerts"].default is False
    assert get_settings().fx_stale_alerts is False
    manual(owner_sql, ("XSA", date(2026, 12, 1)))
    before = alert_rows(owner_sql)
    assert (await stale.run(MON)).status == "off"
    assert outbox.sent == []
    assert alert_rows(owner_sql) == before


def test_fx_stale_no_deployment_switches_it_on() -> None:
    """Off everywhere until the owner decides: neither App Platform spec sets the switch."""
    for spec in SPECS:
        found = spec.read_text(encoding="utf-8")
        assert "CLOUDOPTICS_ENVIRONMENT" in found
        assert "CLOUDOPTICS_FX_STALE_ALERTS" not in found, spec.name
        assert yaml.safe_load(found)


async def test_fx_stale_on_with_none_stale_sends_nothing(  # type: ignore[no-untyped-def]
    owner_sql, outbox: Outbox, alerts_on: Settings
) -> None:
    # Fresh: 3 working days old (Wed 6 Jan to Mon 11 Jan), even with a stale rate before it.
    manual(owner_sql, ("XSB", date(2026, 12, 1)), ("XSB", date(2027, 1, 6)))
    # A feed rate is not the owner's update, and never counts.
    add_rates(owner_sql, [("XSF", date(2026, 12, 1), "market", "100", "feed")])
    # A market rate set today keeps the currency fresh, whatever its official rate.
    manual(owner_sql, ("XSM", date(2026, 12, 1)))
    manual(owner_sql, ("XSM", date(2027, 1, 11)), basis="market")
    before = alert_rows(owner_sql)
    done = await stale.run(MON)
    assert (done.status, done.stale) == ("fresh", ())
    assert outbox.sent == []
    assert alert_rows(owner_sql) == before


async def test_fx_stale_two_stale_currencies_one_email_then_one_audit_row(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, outbox: Outbox, alerts_on: Settings
) -> None:
    # A workspace exists: none of its data may reach the email.
    r = await client.post(
        "/v1/tenants", json={"name": "Quietly Secret Ltd", "countryCode": "NG"},
        headers=await login(),
    )  # fmt: skip
    assert r.status_code == 201, r.text
    manual(owner_sql, ("XSD", MON4), ("XSE", date(2026, 12, 30)), ("XSG", date(2027, 1, 6)))
    before = alert_rows(owner_sql)
    done = await stale.run(MON)
    assert done.status == "sent"
    assert [(s.currency, s.working_days) for s in done.stale] == [("XSD", 5), ("XSE", 8)]
    [email] = outbox.sent
    assert email.to == sorted(["other.staff@cloudoptics.example", STAFF])
    assert email.subject == "Exchange rates more than 3 working days old"
    assert email.tag == "fx-stale-rates"
    assert email.text == (
        "These exchange rates are more than 3 working days old (Monday to Friday, Lagos time). "
        "Set a new rate for each on the staff Exchange rates page.\n"
        "\n"
        "XSD: last rate effective Mon 04 Jan 2027, 5 working days old\n"
        "XSE: last rate effective Wed 30 Dec 2026, 8 working days old\n"
        "\n"
        "http://localhost:5173/staff/rates"
    )
    assert "<li>XSD: last rate effective Mon 04 Jan 2027, 5 working days old</li>" in email.html
    for body in (email.text, email.html):
        assert "Quietly Secret" not in body and "XSG" not in body
        assert r.json()["id"] not in body
    [row] = alert_rows(owner_sql)[len(before) :]
    tenant_id, actor, target_type, target_id, after = row
    assert (tenant_id, actor, target_type, target_id) == (None, "system", "fx_rate", "2027-01-11")
    assert after == {
        "currencies": [
            {"currency": "XSD", "rate_date": "2027-01-04", "working_days": 5},
            {"currency": "XSE", "rate_date": "2026-12-30", "working_days": 8},
        ],
        "recipients": 2,
    }
    assert STAFF not in json.dumps(after)


async def test_fx_stale_rate_owners_first_else_every_staff_address(  # type: ignore[no-untyped-def]
    owner_sql, outbox: Outbox, alerts_on: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    manual(owner_sql, ("XSH", date(2026, 12, 1)))
    assert alerts_on.fx_rate_owners == {STAFF, "other.staff@cloudoptics.example"}
    monkeypatch.setattr(alerts_on, "fx_rate_owner_emails", f" {OWNER.upper()} , ")
    assert alerts_on.fx_rate_owners == {OWNER}
    assert (await stale.run(MON)).status == "sent"
    assert [m.to for m in outbox.sent] == [[OWNER]]
    monkeypatch.setattr(alerts_on, "fx_rate_owner_emails", "")
    assert (await stale.run(MON)).status == "sent"
    assert outbox.sent[1].to == sorted(["other.staff@cloudoptics.example", STAFF])


async def test_fx_stale_no_address_at_all_sends_and_writes_nothing(  # type: ignore[no-untyped-def]
    owner_sql,
    outbox: Outbox,
    alerts_on: Settings,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    manual(owner_sql, ("XSI", date(2026, 12, 1)))
    monkeypatch.setattr(alerts_on, "platform_admin_emails", " , ")
    before = alert_rows(owner_sql)
    with caplog.at_level(logging.WARNING, logger="cloudoptics.fx.stale"):
        assert (await stale.run(MON)).status == "no_recipient"
    assert outbox.sent == []
    assert alert_rows(owner_sql) == before
    assert "no rate owner or staff address" in caplog.text


async def test_fx_stale_a_failed_send_writes_no_audit_row_and_names_no_address(  # type: ignore[no-untyped-def]
    owner_sql, alerts_on: Settings, caplog: pytest.LogCaptureFixture
) -> None:
    """The job fails (and is tried again), with no audit row: the row says an alert was sent."""
    manual(owner_sql, ("XSJ", date(2026, 12, 1)))
    before = alert_rows(owner_sql)
    set_mailer(Outbox(fail=True))
    try:
        with caplog.at_level(logging.INFO), pytest.raises(stale.StaleAlertNotSentError) as err:
            await stale.run(MON)
    finally:
        set_mailer(None)
    assert alert_rows(owner_sql) == before
    assert "@" not in str(err.value) and "@" not in caplog.text
    assert "fx stale-rate email 2027-01-11 not sent: EmailError" in caplog.text


async def test_fx_stale_no_alert_on_a_lagos_weekend(  # type: ignore[no-untyped-def]
    owner_sql, outbox: Outbox, alerts_on: Settings
) -> None:
    manual(owner_sql, ("XSK", date(2026, 12, 1)))
    # 23:30 UTC on Friday is Saturday in Lagos; 23:30 UTC on Sunday is Monday there.
    assert (await stale.run(datetime(2027, 1, 8, 23, 30, tzinfo=UTC))).status == "weekend"
    assert (await stale.run(datetime(2027, 1, 10, 12, tzinfo=UTC))).status == "weekend"
    assert outbox.sent == []
    assert (await stale.run(datetime(2027, 1, 10, 23, 30, tzinfo=UTC))).status == "sent"


def test_fx_stale_job_is_registered_once_per_working_day_at_0815_lagos(app) -> None:  # type: ignore[no-untyped-def]
    from cloudoptics.platform import jobs

    job_app = jobs.get_job_app()
    # The worker serves the queue (test_worker_jobs checks every task's queue against its list).
    [task] = [t for n, t in job_app.tasks.items() if n.endswith("fx:fx.stale_alert")]
    assert (task.queue, task.queueing_lock) == ("notifications", "fx.stale_alert")
    assert task.retry_strategy is not None
    assert task.retry_strategy.max_attempts == 2
    assert task.retry_strategy.wait == 600
    assert task.retry_strategy.retry_exceptions == {stale.StaleAlertNotSentError}
    [periodic] = [
        p for p in job_app.periodic_registry.periodic_tasks.values() if p.task.name == task.name
    ]
    assert periodic.cron == "15 8 * * 1-5"
    assert str(periodic.tzinfo) == "Africa/Lagos"
    # From Friday 08:00 Lagos: Friday 07:15 UTC, then Monday 07:15 UTC (never the weekend).
    fri = datetime(2027, 1, 8, 7, 0, tzinfo=UTC).timestamp()
    first = periodic.croniter.get_next(ret_type=float, start_time=fri)
    second = periodic.croniter.get_next(ret_type=float, start_time=first)
    assert datetime.fromtimestamp(first, UTC) == datetime(2027, 1, 8, 7, 15, tzinfo=UTC)
    assert datetime.fromtimestamp(second, UTC) == datetime(2027, 1, 11, 7, 15, tzinfo=UTC)
    assert jobs.task_timeout("fx:fx.stale_alert") == 2 * 60


async def test_fx_stale_each_scheduled_time_is_deferred_once(app, owner_sql) -> None:  # type: ignore[no-untyped-def]
    """Procrastinate's own de-duplication: two workers deferring the same 08:15 make one job (a
    unique row per task, periodic id and time); the next working day makes another."""
    from procrastinate.periodic import PeriodicDeferrer

    from cloudoptics.platform import jobs

    job_app = jobs.get_job_app()
    [periodic] = [
        p
        for p in job_app.periodic_registry.periodic_tasks.values()
        if p.task.name.endswith("fx:fx.stale_alert")
    ]
    name = periodic.task.name
    mon = int(MON.timestamp())
    tue = mon + 24 * 3600
    count = "SELECT count(*) FROM procrastinate_jobs WHERE task_name = %s"
    try:
        async with job_app.open_async():
            for _ in range(2):  # two workers
                await PeriodicDeferrer(job_app.periodic_registry).defer_jobs([(periodic, mon)])
                # Each run ends before the next looks: the queueing lock is not what stops it.
                owner_sql(
                    "UPDATE procrastinate_jobs SET status = 'succeeded' WHERE task_name = %s", name
                )
            assert owner_sql(count, name) == [(1,)]
            await PeriodicDeferrer(job_app.periodic_registry).defer_jobs([(periodic, tue)])
            assert owner_sql(count, name) == [(2,)]
    finally:
        owner_sql("DELETE FROM procrastinate_periodic_defers WHERE task_name = %s", name)
        owner_sql("DELETE FROM procrastinate_jobs WHERE task_name = %s", name)


# --- the staff rates API ------------------------------------------------------------------------


@pytest.fixture
def staff_list(app, monkeypatch: pytest.MonkeyPatch) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.setattr(get_settings(), "platform_admin_emails", STAFF)


async def test_fx_stale_staff_rates_show_working_days_and_the_stale_flag(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, staff_list
) -> None:
    manual(owner_sql, ("XSL", MON4), ("XSN", date(2026, 12, 30)), ("XSO", date(2027, 1, 6)))
    add_rates(owner_sql, [("XSL", MON4, "official", "1530.25", "manual")])  # same day, newer
    add_rates(owner_sql, [("XSP", MON4, "market", "100", "feed")])  # feed only: not listed
    manual(owner_sql, ("XSQ", date(2027, 1, 12)), basis="market")  # effective tomorrow
    staff = await login(STAFF, mfa=True)
    r = await client.get("/v1/admin/fx/rates", params={"today": "2027-01-11"}, headers=staff)
    assert r.status_code == 200, r.text
    body = r.json()
    assert (body["today"], body["staleAfter"]) == ("2027-01-11", 3)
    rows = {c["currency"]: c for c in body["currencies"]}
    assert "XSP" not in rows
    assert rows["XSL"] == {
        "currency": "XSL",
        "rate": "1530.250000",
        "rateDate": "2027-01-04",
        "basis": "official",
        "workingDaysSinceUpdate": 5,
        "stale": True,
    }
    assert (rows["XSN"]["workingDaysSinceUpdate"], rows["XSN"]["stale"]) == (8, True)
    assert (rows["XSO"]["workingDaysSinceUpdate"], rows["XSO"]["stale"]) == (3, False)
    assert (rows["XSQ"]["workingDaysSinceUpdate"], rows["XSQ"]["stale"]) == (0, False)
    assert rows["XSQ"]["basis"] == "market"
    mine = [c for c in body["currencies"] if c["currency"] in rows]
    assert [c["currency"] for c in mine] == sorted(rows)
    # Without ``today``, the ages count to today in Lagos.
    r = await client.get("/v1/admin/fx/rates", headers=staff)
    assert r.json()["today"] == stale.lagos_today(datetime.now(UTC)).isoformat()
    # The capture the web's staff page and its demo are checked against (rates.test.ts).
    capture = {**body, "currencies": [rows[c] for c in ("XSL", "XSN", "XSO", "XSQ")]}
    WEB_FIXTURES.mkdir(parents=True, exist_ok=True)
    (WEB_FIXTURES / "fx.staffrates.json").write_text(
        json.dumps(capture, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )


async def test_fx_stale_staff_rates_are_for_staff_with_mfa_only(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, staff_list
) -> None:
    r = await client.get("/v1/admin/fx/rates", headers=await login(mfa=True))
    assert r.status_code == 403
    r = await client.get("/v1/admin/fx/rates", headers=await login(STAFF))
    assert (r.status_code, r.json()["code"]) == (401, "mfa_required")
    r = await client.get("/v1/admin/fx/rates", headers=await login(STAFF, mfa=True))
    assert r.status_code == 200
