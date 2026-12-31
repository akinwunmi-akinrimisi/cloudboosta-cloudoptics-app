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
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
import yaml
from httpx import AsyncClient
from pydantic import ValidationError
from test_costmap_group_routes import WEB_FIXTURES
from test_cur_rates import STAFF as NEW_USER
from test_cur_rates import add_rates

from cloudoptics.fx import book, stale
from cloudoptics.notifications.email import Email, EmailError, set_mailer
from cloudoptics.platform.db import get_sessionmaker
from cloudoptics.platform.settings import Settings, get_settings

REPO = Path(__file__).resolve().parents[3]
SPECS = [REPO / "infra" / "digitalocean" / n for n in ("app.yaml", "app.production.yaml")]
STAFF = "rate-desk@cloudoptics.example"
OWNER = "rate-owner@cloudoptics.example"
#: Mon 11 Jan 2027, 08:15 in Lagos (07:15 UTC): the job's scheduled time.
MON = datetime(2027, 1, 11, 7, 15, tzinfo=UTC)
FRI, MON4, THU7 = date(2027, 1, 8), date(2027, 1, 4), date(2027, 1, 7)


class Outbox:
    """Takes every email, or refuses all (``fail``) or those to the addresses in ``down`` as
    Postmark refuses an inactive recipient: HTTP 422, ErrorCode 406, words that name it."""

    def __init__(self, *, fail: bool = False, down: frozenset[str] | set[str] = frozenset()):
        self.sent: list[Email] = []
        self.tried: list[str] = []
        self.fail = fail
        self.down = set(down)

    async def send(self, email: Email) -> None:
        self.tried.extend(email.to)
        # As the real mailer marks them (email.REFUSED_STATUSES): a 422 is a refusal, with
        # Postmark's ErrorCode.
        if self.fail:
            raise EmailError(f"postmark_422: 300: {email.to[0]} is invalid", refused=True, code=300)
        if set(email.to) & self.down:
            raise EmailError(
                f"postmark_422: 406: {email.to[0]} is inactive", refused=True, code=406
            )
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


async def test_fx_stale_a_rate_entered_without_a_date_takes_the_lagos_date(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """At 00:30 on Friday in Lagos it is still Thursday in UTC. A rate entered then with no date
    takes Friday, the day its age counts to (``stale.lagos_today``), so it is 0 working days
    old, not 1 at once. A rate dated Thursday is back-dated on the same Lagos clock, and needs a
    reason."""
    from cloudoptics.fx import routes

    at = datetime(2027, 1, 7, 23, 30, tzinfo=UTC)  # 00:30 Friday in Lagos

    class Frozen(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> datetime:  # type: ignore[override]
            return at.astimezone(tz)

    entered: dict[str, Any] = {}

    async def set_rate(_session: Any, **kw: Any) -> Any:
        entered.update(kw)
        return type("Set", (), {**kw, "source": "manual", "estimated": False})

    monkeypatch.setattr(routes, "datetime", Frozen)
    monkeypatch.setattr(routes.service, "set_rate", set_rate)
    body = routes.RateCreate(currency="XSF", rate=Decimal("1500"))
    quote = await routes.set_rate(body, None, None)  # type: ignore[arg-type]
    assert entered["rate_date"] == quote.rate_date == FRI == stale.lagos_today(at)
    assert stale.working_days_since(quote.rate_date, stale.lagos_today(at)) == 0
    with pytest.raises(ValidationError, match="a back-dated rate needs a reason"):
        routes.RateCreate(currency="XSF", rate=Decimal("1500"), rate_date=THU7)
    late = routes.RateCreate(currency="XSF", rate=Decimal("1500"), rate_date=THU7, reason="late")
    assert late.rate_date == THU7
    assert routes.RateCreate(currency="XSF", rate=Decimal("1500"), rate_date=FRI).reason is None


async def test_fx_stale_a_rate_entered_at_2359_in_lagos_takes_that_day(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One minute before Lagos's midnight (22:59 UTC) it is still Thursday there: a rate entered
    with no date takes Thursday, and a rate dated Thursday is not back-dated."""
    from cloudoptics.fx import routes

    at = datetime(2027, 1, 7, 22, 59, tzinfo=UTC)  # 23:59 Thursday in Lagos

    class Frozen(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> datetime:  # type: ignore[override]
            return at.astimezone(tz)

    entered: dict[str, Any] = {}

    async def set_rate(_session: Any, **kw: Any) -> Any:
        entered.update(kw)
        return type("Set", (), {**kw, "source": "manual", "estimated": False})

    monkeypatch.setattr(routes, "datetime", Frozen)
    monkeypatch.setattr(routes.service, "set_rate", set_rate)
    await routes.set_rate(routes.RateCreate(currency="XSF", rate=Decimal("1500")), None, None)  # type: ignore[arg-type]
    assert entered["rate_date"] == THU7 == stale.lagos_today(at)
    assert routes.RateCreate(currency="XSF", rate=Decimal("1500"), rate_date=THU7).reason is None


@pytest.mark.parametrize(
    "at", [datetime(2027, 1, 7, 23, 30, tzinfo=UTC), datetime(2027, 1, 8, 0, 30, tzinfo=UTC)]
)
async def test_fx_stale_the_hour_lagos_is_a_day_ahead_of_utc(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, staff_list, monkeypatch: pytest.MonkeyPatch, at: datetime
) -> None:
    """From 00:00 in Lagos to 00:00 UTC (23:00 to 24:00 UTC) the desk's day is a day ahead of
    the customers' day, which is the UTC day. A rate entered then with no date takes Lagos's
    date: 0 working days old on the desk, while customers keep the previous rate until 00:00
    UTC. A rate given that hour's UTC date is back-dated, so without a reason it is refused,
    with a detail that says why. At 00:30 UTC both days are Friday."""
    from cloudoptics.fx import routes, service

    class Frozen(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> datetime:  # type: ignore[override]
            return at.astimezone(tz)

    monkeypatch.setattr(routes, "datetime", Frozen)
    assert stale.lagos_today(at) == FRI
    ahead = at.date() < FRI  # 23:30 UTC on Thursday
    ccy = "XSR" if ahead else "XSS"
    staff = await login(STAFF, mfa=True)
    thursday = {"currency": ccy, "rate": "100", "rateDate": "2027-01-07", "reason": "Thursday's"}
    r = await client.post("/v1/admin/fx/rates", json=thursday, headers=staff)
    assert r.status_code == 201, r.text
    r = await client.post(
        "/v1/admin/fx/rates", json={"currency": ccy, "rate": "101"}, headers=staff
    )
    assert (r.status_code, r.json()["rateDate"]) == (201, "2027-01-08"), r.text
    desk = (await client.get("/v1/admin/fx/rates", headers=staff)).json()["rates"]
    mine = [
        (x["rateDate"], x["workingDaysSinceUpdate"], x["stale"])
        for x in desk
        if x["currency"] == ccy
    ]
    assert mine == [("2027-01-08", 0, False)]
    async with get_sessionmaker()() as session, session.begin():
        seen = await service.quote(session, ccy, at.date())  # a customer's "today" (UTC)
    assert seen is not None
    assert (seen.rate, seen.rate_date) == ((100.0, THU7) if ahead else (101.0, FRI))
    utc_day = {"currency": ccy, "rate": "101", "rateDate": at.date().isoformat(), "confirm": True}
    r = await client.post("/v1/admin/fx/rates", json=utc_day, headers=staff)
    if ahead:
        assert r.status_code == 422, r.text
        assert "2027-01-07 is before today's date in Lagos (2027-01-08)" in r.text, r.text
    else:
        assert r.status_code == 201, r.text


# --- the alert job --------------------------------------------------------------------------


async def test_fx_stale_off_sends_and_writes_nothing(  # type: ignore[no-untyped-def]
    app, owner_sql, outbox: Outbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert Settings.model_fields["fx_stale_alerts"].default is False
    assert get_settings().fx_stale_alerts is False
    manual(owner_sql, ("XSA", date(2026, 12, 1)))
    before = alert_rows(owner_sql)

    def no_database() -> None:
        raise AssertionError("the switch is off: the job must not open a session")

    # Off is decided before any read (review R12): a session would fail the test.
    monkeypatch.setattr(stale, "get_sessionmaker", no_database)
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
    # Both bases fresh.
    manual(owner_sql, ("XSM", date(2027, 1, 11)))
    manual(owner_sql, ("XSM", date(2027, 1, 8)), basis="market")
    before = alert_rows(owner_sql)
    done = await stale.run(MON)
    assert (done.status, done.stale) == ("fresh", ())
    assert outbox.sent == []
    assert alert_rows(owner_sql) == before


async def test_fx_stale_a_fresh_official_rate_does_not_hide_a_stale_market_rate(  # type: ignore[no-untyped-def]
    owner_sql, outbox: Outbox, alerts_on: Settings
) -> None:
    """Each basis on its own: market readers lose their rate when the market rate goes stale,
    whatever the official rate (fix round 1, item 2)."""
    manual(owner_sql, ("XSM", date(2027, 1, 11)))  # official, set today
    manual(owner_sql, ("XSM", MON4), basis="market")  # 5 working days old
    done = await stale.run(MON)
    assert done.status == "sent"
    assert [(s.currency, s.basis, s.working_days) for s in done.stale] == [("XSM", "market", 5)]
    assert "XSM market: last rate effective Mon 04 Jan 2027, 5 working days old" in (
        outbox.sent[0].text
    )
    assert "XSM official" not in outbox.sent[0].text


async def test_fx_stale_a_future_dated_rate_does_not_hide_the_rate_in_force(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, outbox: Outbox, alerts_on: Settings
) -> None:
    """Review F1: a rate dated after today is not in force (the lookup's rule), so it neither
    makes the rate in force fresh nor shows as "Up to date"; a basis whose only rate is in the
    future has no rate in force and is not listed yet."""
    staff = await login(STAFF, mfa=True)
    manual(owner_sql, ("XSR", MON4))  # in force on Mon 11 Jan: 5 working days old
    # Entered after it: a planned rate, and a year-ahead typo (the rate desk accepts both).
    for day in ("2027-01-12", "2027-12-01"):
        r = await client.post(
            "/v1/admin/fx/rates",
            json={"currency": "XSR", "rate": "100", "rateDate": day, "confirm": True},
            headers=staff,
        )
        assert r.status_code == 201, r.text
    manual(owner_sql, ("XSW", date(2027, 1, 12)), basis="market")  # only a future rate
    done = await stale.run(MON)
    assert done.status == "sent"
    assert [(s.currency, s.basis, s.rate_date, s.working_days) for s in done.stale] == [
        ("XSR", "official", MON4, 5)
    ]
    assert "XSR official: last rate effective Mon 04 Jan 2027" in outbox.sent[0].text
    r = await client.get("/v1/admin/fx/rates", params={"today": "2027-01-11"}, headers=staff)
    rows = {(c["currency"], c["basis"]): c for c in r.json()["rates"]}
    assert [k for k in rows if k[0] in ("XSR", "XSW")] == [("XSR", "official")]
    assert r.json()["futureOnly"] == 1  # XSW market: the page says none is in force yet
    xsr = rows["XSR", "official"]
    assert (xsr["rateDate"], xsr["workingDaysSinceUpdate"], xsr["stale"]) == ("2027-01-04", 5, True)
    # On its date the planned rate is in force, and fresh.
    r = await client.get("/v1/admin/fx/rates", params={"today": "2027-01-12"}, headers=staff)
    [xsr] = [c for c in r.json()["rates"] if c["currency"] == "XSR"]
    assert (xsr["rateDate"], xsr["workingDaysSinceUpdate"], xsr["stale"]) == (
        "2027-01-12",
        0,
        False,
    )
    assert r.json()["futureOnly"] == 0  # XSW is in force from its date


async def test_fx_stale_age_comes_from_the_effective_date_not_the_entry_time(  # type: ignore[no-untyped-def]
    owner_sql, outbox: Outbox, alerts_on: Settings
) -> None:
    """A back-dated entry made after a newer-dated rate does not replace it (review R3); on the
    same effective date, the newest entry wins (as the lookup)."""
    manual(owner_sql, ("XSS", THU7))  # Thursday: 2 working days old on Monday
    add_rates(owner_sql, [("XSS", THU7, "official", "105", "manual")])  # same day, newer
    add_rates(owner_sql, [("XSS", date(2026, 12, 1), "official", "90", "manual")])  # newest entry
    async with get_sessionmaker()() as session:
        [age] = [a for a in await stale.ages(session, MON.date()) if a.currency == "XSS"]
    assert (age.rate_date, age.working_days, age.stale) == (THU7, 2, False)
    assert age.rate == Decimal("105")
    assert (await stale.run(MON)).status == "fresh"
    assert outbox.sent == []


async def test_fx_stale_two_entries_in_one_moment_the_lookup_takes_what_the_book_takes(  # type: ignore[no-untyped-def]
    app, owner_sql
) -> None:
    """Two rows for one date with the same entry time (one transaction): the highest id wins, in
    the lookup as in the book (review N5), so the page shows the rate customers are shown."""
    user = owner_sql(NEW_USER, "tied-rates@example.com", "tied-rates")[0][0]
    tied = (
        "INSERT INTO fx_rate (id, currency, rate_date, basis, rate, source, source_note, "
        "entered_by, created_at) VALUES (%s, 'XST', %s, 'official', %s, 'manual', 'test', %s, %s)"
    )
    at = datetime(2027, 1, 4, 9, tzinfo=UTC)
    owner_sql(tied, "ffffffff-0000-4000-8000-000000000000", MON4, Decimal("90"), user, at)
    owner_sql(tied, "00000000-0000-4000-8000-000000000000", MON4, Decimal("95"), user, at)
    async with get_sessionmaker()() as session:
        [age] = [a for a in await stale.ages(session, MON.date()) if a.currency == "XST"]
        rates = await book.load(session, "XST", "official", MON4, MON4)
    shown = rates.on(MON4)
    assert shown is not None
    assert age.rate == shown.rate == Decimal("90")


async def test_fx_stale_two_stale_currencies_one_email_each_then_one_audit_row(  # type: ignore[no-untyped-def]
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
    assert (done.status, done.sent) == ("sent", 2)
    assert [(s.currency, s.working_days) for s in done.stale] == [("XSD", 5), ("XSE", 8)]
    # One email per recipient, each with the whole list.
    assert [m.to for m in outbox.sent] == [["other.staff@cloudoptics.example"], [STAFF]]
    for email in outbox.sent:
        assert email.subject == "Exchange rates more than 3 working days old"
        assert email.tag == "fx-stale-rates"
        assert email.text == (
            "These exchange rates are more than 3 working days old (Monday to Friday, Lagos "
            "time). Set a new rate for each on the staff Exchange rates page.\n"
            "\n"
            "XSD official: last rate effective Mon 04 Jan 2027, 5 working days old\n"
            "XSE official: last rate effective Wed 30 Dec 2026, 8 working days old\n"
            "\n"
            "http://localhost:5173/staff/rates"
        )
        line = "<li>XSD official: last rate effective Mon 04 Jan 2027, 5 working days old</li>"
        assert line in email.html
        for body in (email.text, email.html):
            assert "Quietly Secret" not in body and "XSG" not in body
            assert r.json()["id"] not in body
    [row] = alert_rows(owner_sql)[len(before) :]
    tenant_id, actor, target_type, target_id, after = row
    assert (tenant_id, actor, target_type, target_id) == (None, "system", "fx_rate", "2027-01-11")
    assert after == {
        "rates": [
            {"currency": "XSD", "basis": "official", "rate_date": "2027-01-04", "working_days": 5},
            {"currency": "XSE", "basis": "official", "rate_date": "2026-12-30", "working_days": 8},
        ],
        "recipients": 2,
        "sent": 2,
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
    assert [m.to for m in outbox.sent[1:]] == [["other.staff@cloudoptics.example"], [STAFF]]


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
    """Every recipient's send fails: the job fails (and is tried again), with no audit row."""
    manual(owner_sql, ("XSJ", date(2026, 12, 1)))
    before = alert_rows(owner_sql)
    box = Outbox(fail=True)
    set_mailer(box)
    try:
        with caplog.at_level(logging.INFO), pytest.raises(stale.StaleAlertNotSentError) as err:
            await stale.run(MON)
    finally:
        set_mailer(None)
    assert box.tried == ["other.staff@cloudoptics.example", STAFF]  # each one was tried
    assert alert_rows(owner_sql) == before
    assert "@" not in str(err.value) and "@" not in caplog.text
    assert caplog.text.count("fx stale-rate email 2027-01-11 not sent: EmailError") == 2


async def test_fx_stale_one_bad_address_does_not_block_the_others(  # type: ignore[no-untyped-def]
    owner_sql, alerts_on: Settings, caplog: pytest.LogCaptureFixture
) -> None:
    """Postmark refuses an inactive recipient (406): the others still get the alert, the job
    succeeds (nobody gets it twice) and the audit row counts what went."""
    manual(owner_sql, ("XSY", date(2026, 12, 1)))
    before = alert_rows(owner_sql)
    box = Outbox(down={"other.staff@cloudoptics.example"})
    set_mailer(box)
    try:
        with caplog.at_level(logging.INFO):
            done = await stale.run(MON)
    finally:
        set_mailer(None)
    assert (done.status, done.sent) == ("sent", 1)
    assert [m.to for m in box.sent] == [[STAFF]]
    [row] = alert_rows(owner_sql)[len(before) :]
    assert (row[4]["recipients"], row[4]["sent"]) == (2, 1)
    assert "@" not in caplog.text
    assert "fx stale-rate email 2027-01-11 not sent: EmailError" in caplog.text
    assert "fx stale-rate alert for 2027-01-11: 1 of 2 emails sent" in caplog.text


async def test_fx_stale_out_of_time_stops_sending_and_still_writes_the_audit_row(  # type: ignore[no-untyped-def]
    owner_sql,
    outbox: Outbox,
    alerts_on: Settings,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The sends stop themselves before the job's time limit (``SEND_BUDGET_S``), so the audit
    row records what went and nobody is emailed twice; those not tried wait for the next working
    day. Here the budget is spent after the first email."""
    manual(owner_sql, ("XSZ", date(2026, 12, 1)))
    monkeypatch.setattr(stale, "SEND_BUDGET_S", 0)
    before = alert_rows(owner_sql)
    with caplog.at_level(logging.WARNING, logger="cloudoptics.fx.stale"):
        done = await stale.run(MON)
    assert (done.status, done.sent) == ("sent", 1)
    assert [m.to for m in outbox.sent] == [["other.staff@cloudoptics.example"]]
    [row] = alert_rows(owner_sql)[len(before) :]
    assert (row[4]["recipients"], row[4]["sent"]) == (2, 1)
    assert "fx stale-rate alert for 2027-01-11: out of time after 1 of 2 emails" in caplog.text
    assert "@" not in caplog.text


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
    assert jobs.task_timeout("fx:fx.stale_alert") == 5 * 60
    # The sends stop in time for one more send (8 s at most) and the audit row.
    assert jobs.task_timeout("fx:fx.stale_alert") >= stale.SEND_BUDGET_S + 60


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
    manual(owner_sql, ("XSM", date(2027, 1, 11)))  # official fresh, market stale: two rows
    manual(owner_sql, ("XSM", date(2026, 12, 30)), basis="market")
    manual(owner_sql, ("XSQ", date(2027, 1, 12)), basis="market")  # effective tomorrow
    staff = await login(STAFF, mfa=True)
    r = await client.get("/v1/admin/fx/rates", params={"today": "2027-01-11"}, headers=staff)
    assert r.status_code == 200, r.text
    assert r.headers["cache-control"] == "no-store"
    body = r.json()
    assert (body["today"], body["staleAfter"]) == ("2027-01-11", 3)
    rows = {(c["currency"], c["basis"]): c for c in body["rates"]}
    assert ("XSP", "market") not in rows and ("XSQ", "market") not in rows
    assert body["futureOnly"] == 1  # XSQ market: dated tomorrow, none in force yet
    assert rows["XSL", "official"] == {
        "currency": "XSL",
        "rate": "1530.250000",
        "rateDate": "2027-01-04",
        "basis": "official",
        "workingDaysSinceUpdate": 5,
        "stale": True,
    }

    def age(key: tuple[str, str]) -> tuple[int, bool]:
        return rows[key]["workingDaysSinceUpdate"], rows[key]["stale"]

    assert age(("XSN", "official")) == (8, True)
    assert age(("XSO", "official")) == (3, False)
    assert age(("XSM", "official")) == (0, False)
    assert age(("XSM", "market")) == (8, True)
    assert list(rows) == sorted(rows)  # by currency, then basis
    # Without ``today``, the ages count to today in Lagos.
    r = await client.get("/v1/admin/fx/rates", headers=staff)
    assert r.json()["today"] == stale.lagos_today(datetime.now(UTC)).isoformat()
    # The capture the web's staff page and its demo are checked against (rates.test.ts).
    keep = [("XSL", "official"), ("XSM", "market"), ("XSM", "official"), ("XSN", "official")]
    capture = {**body, "rates": [rows[k] for k in [*keep, ("XSO", "official")]]}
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
