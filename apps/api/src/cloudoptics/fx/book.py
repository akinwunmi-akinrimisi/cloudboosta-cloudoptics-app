"""The rate book: every day's rate for one currency and basis, loaded with two queries (PRD v2
CUR AC6, AC7).

The rules are those of ``fx.service.quote`` (FR-FX-02, FR-FX-04), applied to a whole range:

- USD is always 1.
- A currency that has ever had a manual (staff) rate uses manual rates only: the day's own rate
  of the basis asked for, or the latest one up to five days earlier, flagged estimated. Nothing
  older: the day has no rate.
- A currency that never had a manual rate uses the reference feed the same way, always
  flagged estimated.

Money rules (the shared brief): amounts stay ``Decimal`` and unrounded until shown, then round
once to the currency's minor unit with ``ROUND_HALF_EVEN`` (the default of Python's decimal
context, which the rest of the codebase uses through ``quantize``). NGN, GBP and USD all have
two minor-unit digits in ISO 4217. A day with spend and no rate makes a converted total
unknown (``None``): never zero, never the USD amount in disguise (fail closed).
"""

from __future__ import annotations

import dataclasses
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import ROUND_HALF_EVEN, Decimal
from typing import Any, Literal

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from cloudoptics.fx.service import MAX_CARRY_FORWARD

ViewBasis = Literal["official", "market", "paid"]
ViewSource = Literal["manual", "feed", "paid"]

#: ISO 4217 minor units of the currencies a person can view in (CUR AC1).
MINOR_UNIT = Decimal("0.01")
RATE_PLACES = Decimal("0.000001")
#: Below this a USD amount is nothing (half a cent), as in ``fx.convert_days``.
NOTHING = Decimal("0.005")
ONE = Decimal(1)

EVER_MANUAL = text(
    "SELECT EXISTS (SELECT 1 FROM fx_rate WHERE currency = :c AND source = 'manual')"
)
# Oldest first, and within a day oldest entry first: a later row replaces an earlier one, so
# the newest entry of a day wins as in fx.service._LATEST (rate_date DESC, created_at DESC,
# id DESC).
RATES = text(
    "SELECT rate_date, rate, basis, source FROM fx_rate WHERE currency = :c AND source = :s "
    "AND (CAST(:basis AS text) IS NULL OR basis = :basis) "
    "AND rate_date BETWEEN :first AND :last ORDER BY rate_date, created_at, id"
)
# The workspace's rates paid (FXT AC2), one per month; tenant-scoped by row-level security.
RATES_PAID = text(
    "SELECT month, rate FROM fx_rate_paid WHERE tenant_id = :t AND currency = :c "
    "AND month BETWEEN :first AND :last"
)


def money(amount: Decimal) -> Decimal:
    """Round once, to the minor unit, half to even."""
    return amount.quantize(MINOR_UNIT, rounding=ROUND_HALF_EVEN)


def rate_text(rate: Decimal) -> Decimal:
    return rate.quantize(RATE_PLACES, rounding=ROUND_HALF_EVEN)


@dataclass(frozen=True)
class ViewQuote:
    """Local currency units per 1 USD for one day, and where the number came from."""

    currency: str
    rate: Decimal
    rate_date: date
    basis: ViewBasis
    source: ViewSource
    estimated: bool


@dataclass(frozen=True)
class Converted:
    """A sum of USD amounts, each converted at its own day's rate."""

    usd: Decimal
    local: Decimal  # unrounded: round once where it is shown (``money``)
    rate: Decimal  # the resulting average, local per USD, six places (for showing)
    estimated: bool


@dataclass(frozen=True)
class Split:
    """Month-over-month change in local currency = usage effect + FX effect (FR-FX-05):
    the change in USD at the earlier month's rate, and the rest (the later month's USD at
    the change in rate). Unrounded: the two add up to the change exactly."""

    usage_effect: Decimal
    fx_effect: Decimal


def split(previous: Converted, current: Converted) -> Split:
    usage = (current.usd - previous.usd) * (previous.local / previous.usd)
    return Split(usage, current.local - previous.local - usage)


@dataclass(frozen=True)
class MonthRate:
    """One rate for a month's amounts: the month's daily rates weighted by each day's spend
    (``weighted``), or their plain mean when the month has no spend. ``rate`` is None when a
    day with spend has no rate."""

    month: date
    first: date
    last: date
    rate: Decimal | None
    estimated: bool
    basis: ViewBasis | None
    weighted: bool


class RateBook:
    """Rates for ``currency`` and ``basis`` from ``first`` to ``last`` (inclusive)."""

    def __init__(
        self,
        currency: str,
        basis: ViewBasis,
        first: date,
        last: date,
        days: Mapping[date, ViewQuote | None],
        today: date,
    ) -> None:
        self.currency = currency
        self.basis = basis
        self.first = first
        self.last = last
        self.today = today
        self._days = dict(days)

    def on(self, day: date) -> ViewQuote | None:
        """The rate for a cost on ``day``; None when there is none (or ``day`` was not
        loaded)."""
        if self.currency == "USD" and self.first <= day <= self.last:
            return ViewQuote("USD", ONE, day, self.basis, "manual", estimated=False)
        return self._days.get(day)

    @property
    def latest(self) -> ViewQuote | None:
        """Today's rate, for forecasts, budgets and monthly savings (CUR AC7)."""
        return self.on(self.today)

    def convert(self, usd: Decimal, day: date) -> Decimal | None:
        q = self.on(day)
        return None if q is None else usd * q.rate

    def convert_days(self, by_day: Mapping[date, Decimal | float]) -> Converted | None:
        """Each day's USD at that day's rate. None when a day with spend has no rate, or when
        nothing was spent (there is then no average rate to state)."""
        total = Decimal(0)
        local = Decimal(0)
        estimated = False
        for day, value in by_day.items():
            usd = Decimal(str(value))
            q = self.on(day)
            if q is None:
                if abs(usd) >= NOTHING:
                    return None
                continue
            total += usd
            local += usd * q.rate
            estimated = estimated or q.estimated
        if abs(total) < NOTHING:
            return None
        return Converted(total, local, rate_text(local / total), estimated)

    def month_rate(self, month: date, weights: Mapping[date, Decimal | float]) -> MonthRate:
        """The rate for amounts of ``month`` (its first day): its days inside the book,
        weighted by spend. Negative days (refunds) do not weigh, so the rate always lies
        between the month's lowest and highest daily rate."""
        return self.span_rate(
            month, max(month, self.first), min(_month_end(month), self.last, self.today), weights
        )

    def span_rate(
        self, month: date, first: date, last: date, weights: Mapping[date, Decimal | float]
    ) -> MonthRate:
        """The same for any days from ``first`` to ``last`` (a week in the digest), labelled
        ``month``."""
        weighted_sum = Decimal(0)
        weight_total = Decimal(0)
        rates: list[ViewQuote] = []
        estimated = False
        bases: set[ViewBasis] = set()
        missing = False
        day = first
        while day <= last:
            q = self.on(day)
            w = max(Decimal(str(weights.get(day, 0))), Decimal(0))
            if q is None:
                missing = missing or w >= NOTHING
            else:
                rates.append(q)
                if w > 0:
                    weighted_sum += w * q.rate
                    weight_total += w
                    estimated = estimated or q.estimated
                    bases.add(q.basis)
            day += timedelta(days=1)
        if missing:
            return MonthRate(month, first, last, None, False, None, weight_total >= NOTHING)
        if weight_total >= NOTHING:
            return MonthRate(
                month,
                first,
                last,
                rate_text(weighted_sum / weight_total),
                estimated,
                _one_basis(bases, self.basis),
                True,
            )
        if not rates:
            return MonthRate(month, first, last, None, False, None, False)
        mean = sum((q.rate for q in rates), Decimal(0)) / len(rates)
        return MonthRate(
            month,
            first,
            last,
            rate_text(mean),
            any(q.estimated for q in rates),
            _one_basis({q.basis for q in rates}, self.basis),
            False,
        )


def _one_basis(bases: set[ViewBasis], asked: ViewBasis) -> ViewBasis:
    return next(iter(bases)) if len(bases) == 1 else asked


def _month_end(month: date) -> date:
    return (month.replace(day=1) + timedelta(days=32)).replace(day=1) - timedelta(days=1)


def _quote(currency: str, row: Any, day: date, *, feed: bool) -> ViewQuote:
    return ViewQuote(
        currency=currency,
        rate=Decimal(row.rate),
        rate_date=row.rate_date,
        basis=row.basis,
        source=row.source,
        estimated=feed or row.rate_date != day,
    )


def carry_forward(
    currency: str, rows: list[Any], first: date, last: date, *, feed: bool
) -> dict[date, ViewQuote | None]:
    """Each day's quote from ``rows`` (oldest first): its own rate, or the latest one at most
    five days earlier."""
    by_date: dict[date, Any] = {}
    for row in rows:
        by_date[row.rate_date] = row  # a later entry of the same day replaces an earlier one
    out: dict[date, ViewQuote | None] = {}
    day = first
    while day <= last:
        found = None
        back = day
        while day - back <= MAX_CARRY_FORWARD:
            row = by_date.get(back)
            if row is not None:
                found = _quote(currency, row, day, feed=feed)
                break
            back -= timedelta(days=1)
        out[day] = found
        day += timedelta(days=1)
    return out


async def load(
    session: AsyncSession,
    currency: str,
    basis: ViewBasis,
    first: date,
    last: date,
    today: date | None = None,
    tenant_id: uuid.UUID | None = None,
) -> RateBook:
    """The book for ``currency`` from ``first`` to ``last`` (``today`` defaults to ``last``).
    The ``paid`` basis needs the workspace (``tenant_id``, inside its scope)."""
    today = today or last
    if currency == "USD":
        return RateBook("USD", basis, first, last, {}, today)
    if basis == "paid":
        return await _load_paid(session, currency, first, last, today, tenant_id)
    since = first - MAX_CARRY_FORWARD
    ever_manual = (await session.execute(EVER_MANUAL, {"c": currency})).scalar_one()
    if ever_manual:
        rows = list(
            await session.execute(
                RATES, {"c": currency, "s": "manual", "basis": basis, "first": since, "last": last}
            )
        )
        days = carry_forward(currency, rows, first, last, feed=False)
    else:
        rows = list(
            await session.execute(
                RATES, {"c": currency, "s": "feed", "basis": None, "first": since, "last": last}
            )
        )
        days = carry_forward(currency, rows, first, last, feed=True)
    return RateBook(currency, basis, first, last, days, today)


async def _load_paid(
    session: AsyncSession,
    currency: str,
    first: date,
    last: date,
    today: date,
    tenant_id: uuid.UUID | None,
) -> RateBook:
    """Each day of a month at the rate the workspace paid that month (FXT AC2, AC3); a month
    without one at the staff-set market rate, marked estimated (AC7), or no rate at all."""
    market = await load(session, currency, "market", first, last, today)
    paid: dict[date, Decimal] = {}
    if tenant_id is not None:
        rows = await session.execute(
            RATES_PAID, {"t": tenant_id, "c": currency, "first": first.replace(day=1), "last": last}
        )
        paid = {r.month: Decimal(r.rate) for r in rows}
    days: dict[date, ViewQuote | None] = {}
    day = first
    while day <= last:
        month = day.replace(day=1)
        if month in paid:
            days[day] = ViewQuote(currency, paid[month], month, "paid", "paid", estimated=False)
        else:
            q = market.on(day)
            days[day] = None if q is None else dataclasses.replace(q, estimated=True)
        day += timedelta(days=1)
    return RateBook(currency, "paid", first, last, days, today)
