"""The rate book (PRD v2 CUR AC6, AC7): every day's rate for one currency and basis, loaded at once,
with the same rules as ``fx.service.quote`` (FR-FX-02, FR-FX-04), and the money rules built on it.

``fx_rate`` is global and shared by the test session, so each test uses its own currency or
dates (see test_fx.py).
"""

from __future__ import annotations

import random
import uuid
from datetime import date, timedelta
from decimal import Decimal

import pytest

from cloudoptics.fx import book, service
from cloudoptics.platform.db import get_sessionmaker

INSERT = (
    "INSERT INTO fx_rate (id, currency, rate_date, basis, rate, source, source_note, entered_by, "
    "created_at) VALUES (gen_random_uuid(), %s, %s, %s, %s, %s, 'test', "
    "CASE WHEN %s = 'manual' THEN %s::uuid END, now() + make_interval(secs => %s))"
)
STAFF = (
    "INSERT INTO app_user (id, email, auth_subject) VALUES (gen_random_uuid(), %s, %s) RETURNING id"
)
D = Decimal
Row = tuple[str, date, str, str, str]


def add_rates(owner_sql, rows: list[Row]) -> None:  # type: ignore[no-untyped-def]
    """(currency, day, basis, rate, source) rows, inserted in order (later rows are newer)."""
    tag = uuid.uuid4().hex[:8]
    staff = owner_sql(STAFF, f"rates-{tag}@example.com", f"rates-{tag}")[0][0]
    for n, (c, d, b, r, s) in enumerate(rows):
        owner_sql(INSERT, c, d, b, D(r), s, s, staff, n)


def test_cur_ac7_round_money_once_half_even() -> None:
    assert book.money(D("2.675")) == D("2.68")
    assert book.money(D("2.665")) == D("2.66")  # half to even, as Decimal's default context
    assert book.money(D("-0.005")) == D("-0.00")


@pytest.mark.parametrize("seed", [1, 2, 3])
async def test_cur_ac7_book_matches_quote_day_by_day(app, owner_sql, seed: int) -> None:  # type: ignore[no-untyped-def]
    """Random manual (official and market) and feed rates: the book gives exactly what
    ``fx.quote`` gives for every day, basis and currency (one never had a manual rate)."""
    rng = random.Random(seed)  # noqa: S311 - generates test cases, not secrets
    start = date(2019, 1, 1) + timedelta(days=200 * seed)
    manual = f"Q{chr(64 + seed)}M"  # a currency with manual rates (and feed rates)
    feed_only = f"Q{chr(64 + seed)}F"  # a currency that only ever had feed rates
    rows: list[tuple[str, date, str, str, str]] = []
    for i in range(60):
        day = start + timedelta(days=i)
        if rng.random() < 0.35:
            rows.append((manual, day, "official", f"{1500 + rng.randint(0, 99)}.25", "manual"))
        if rng.random() < 0.2:
            rows.append((manual, day, "market", f"{1600 + rng.randint(0, 99)}.5", "manual"))
        if rng.random() < 0.5:
            rows.append((manual, day, "market", f"{1550 + rng.randint(0, 99)}", "feed"))
        if rng.random() < 0.4:
            rows.append((feed_only, day, "market", f"{12 + rng.randint(0, 9)}.125", "feed"))
    # Two entries for one day: the newer wins.
    rows.append((manual, start + timedelta(days=3), "official", "1499.5", "manual"))
    rows.append((manual, start + timedelta(days=3), "official", "1498.75", "manual"))
    add_rates(owner_sql, rows)
    first, last = start - timedelta(days=3), start + timedelta(days=66)
    async with get_sessionmaker()() as session, session.begin():
        for currency in (manual, feed_only):
            for basis in ("official", "market"):
                rates = await book.load(session, currency, basis, first, last)
                day = first
                while day <= last:
                    expected = await service.quote(session, currency, day, basis)  # type: ignore[arg-type]
                    got = rates.on(day)
                    if expected is None:
                        assert got is None, (currency, basis, day)
                    else:
                        assert got is not None, (currency, basis, day)
                        assert (got.rate, got.rate_date, got.basis, got.source, got.estimated) == (
                            D(str(expected.rate)),
                            expected.rate_date,
                            expected.basis,
                            expected.source,
                            expected.estimated,
                        ), (currency, basis, day)
                    day += timedelta(days=1)


async def test_cur_ac7_usd_is_one_and_outside_the_book_is_unknown(app) -> None:  # type: ignore[no-untyped-def]
    async with get_sessionmaker()() as session, session.begin():
        usd = await book.load(session, "USD", "official", date(2026, 1, 1), date(2026, 1, 31))
        q = usd.on(date(2026, 1, 15))
        assert q is not None and (q.rate, q.estimated) == (D(1), False)
        assert usd.convert(D("12.345"), date(2026, 1, 15)) == D("12.345")
        ngn = await book.load(session, "QZZ", "official", date(2026, 1, 1), date(2026, 1, 31))
        # Fail closed: a day the book did not load has no rate, never 1 or 0.
        assert ngn.on(date(2026, 2, 1)) is None
        assert ngn.convert(D(10), date(2026, 1, 10)) is None


async def test_cur_ac7_convert_days_each_day_at_its_rate(app, owner_sql) -> None:  # type: ignore[no-untyped-def]
    c = "QCD"
    d1, d2, d3 = date(2025, 3, 1), date(2025, 3, 2), date(2025, 3, 3)
    add_rates(
        owner_sql,
        [(c, d1, "official", "1000", "manual"), (c, d2, "official", "1100", "manual")],
    )
    async with get_sessionmaker()() as session, session.begin():
        rates = await book.load(session, c, "official", d1, d3)
        got = rates.convert_days({d1: D("10"), d2: D("20")})
        assert got is not None
        assert got.local == D("32000")  # 10 x 1000 + 20 x 1100
        assert got.rate == D("1066.666667")  # 32000 / 30, six places
        assert got.estimated is False
        # d3 carries d2's rate forward, flagged estimated.
        carried = rates.convert_days({d3: D("1")})
        assert carried is not None and carried.estimated is True and carried.local == D("1100")
        # Nothing spent: nothing to convert and no average rate to state.
        assert rates.convert_days({d1: D("0.001")}) is None
        # A day with spend and no rate makes the whole period unavailable (fail closed) ...
        assert rates.convert_days({d1: D(10), date(2025, 2, 27): D(5)}) is None
        # ... while a day with nothing spent and no rate does not.
        assert rates.convert_days({d1: D(10), date(2025, 2, 27): D("0.004")}) is not None


async def test_cur_ac7_month_rate_weighted_by_spend(app, owner_sql) -> None:  # type: ignore[no-untyped-def]
    c = "QMR"
    may = date(2025, 5, 1)
    add_rates(
        owner_sql,
        [(c, may + timedelta(days=i), "official", str(1000 + 10 * i), "manual") for i in range(31)],
    )
    async with get_sessionmaker()() as session, session.begin():
        rates = await book.load(session, c, "official", may, date(2025, 5, 31))
        # Spend on the 1st (rate 1000) and the 3rd (rate 1020) only, 1 : 3.
        weighted = rates.month_rate(may, {may: D(1), may + timedelta(days=2): D(3)})
        assert weighted.rate == D("1015")  # (1 x 1000 + 3 x 1020) / 4
        assert weighted.weighted is True
        assert (weighted.first, weighted.last) == (may, date(2025, 5, 31))
        # No spend: the plain mean of the month's daily rates (1000 ... 1300).
        plain = rates.month_rate(may, {})
        assert plain.rate == D("1150") and plain.weighted is False
        # Negative days (refunds) do not weigh; a negative total cannot flip the rate.
        assert rates.month_rate(may, {may: D(2), may + timedelta(days=1): D(-5)}).rate == D(1000)
        # A day with spend and no rate: the month has no rate.
        june = await book.load(session, c, "official", date(2025, 6, 1), date(2025, 6, 30))
        assert june.month_rate(date(2025, 6, 1), {date(2025, 6, 20): D(5)}).rate is None
