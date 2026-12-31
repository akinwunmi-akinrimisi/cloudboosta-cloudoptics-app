"""Forecasts (PRD FR-ANA-09, US-3.2).

- This month: the Overview's month-end forecast (``ingestion.queries.month_end_forecast``):
  month to date + the last 7 days' average daily spend x the days left + the known
  monthly charges not billed yet.
- The next three months: a straight-line trend fitted to the last 90 days of daily spend
  (least squares; once-a-month charges and tax left out, then added back at last month's
  amounts and the window's tax share). Bounded: no projected day goes below half or above
  one and a half times the last 30 days' average, nor below zero. With under 28 days of
  bills there is no trend, and the run rate carries on flat.
- Range: about 90% of the daily noise around the fit over the days forecast
  (1.645 x residual standard deviation x the square root of the days), widened with each
  month ahead; at least 5% a month ahead and at most 50%.

Amounts are USD and the same for everyone in the workspace (``outlook``, cached). The viewer's
currency is applied per request (``in_view``, PRD v2 CUR AC3, AC7): today's rate (staff-set,
carried forward up to five days and flagged estimated), to which the page applies a scenario,
and last month against the month before split into usage and exchange-rate effects with each
day converted at its own rate (FR-FX-05).
"""

from __future__ import annotations

import calendar
import dataclasses
import math
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from typing import Literal

from sqlalchemy.ext.asyncio import AsyncSession

from cloudoptics.fx import book, shown
from cloudoptics.fx.view import View
from cloudoptics.ingestion import queries

TREND_DAYS = 90
MIN_TREND_DAYS = 28
LEVEL_DAYS = 30
BOUND = 0.5
Z = 1.645
MIN_SPREAD = 0.05
MAX_SPREAD = 0.5
MONTHS_AHEAD = 3

Method = Literal["trend", "run_rate"]


def month_start(day: date) -> date:
    return day.replace(day=1)


def next_month(month: date) -> date:
    return (month + timedelta(days=32)).replace(day=1)


def month_days(month: date) -> int:
    return calendar.monthrange(month.year, month.month)[1]


@dataclass(frozen=True)
class Fit:
    """``daily(t)`` = intercept + slope x t, for day ``t`` counted from the first day of
    the fitted series; ``sigma`` is the residual standard deviation."""

    intercept: float
    slope: float
    sigma: float
    level: float  # the last 30 days' average, which bounds the projection
    method: Method

    def daily(self, t: int) -> float:
        value = self.intercept + self.slope * t
        if self.method == "trend":
            value = min(max(value, self.level * (1 - BOUND)), self.level * (1 + BOUND))
        return max(value, 0.0)


def fit(values: Sequence[float], run_rate: float) -> Fit:
    """A bounded straight line through ``values`` (one per day, oldest first), or the flat
    ``run_rate`` when there are fewer than 28 days."""
    n = len(values)
    level = sum(values[-LEVEL_DAYS:]) / min(n, LEVEL_DAYS) if n else run_rate
    if n < MIN_TREND_DAYS:
        sigma = _sd([v - run_rate for v in values]) if n >= 2 else 0.0
        return Fit(run_rate, 0.0, sigma, level, "run_rate")
    mean_t = (n - 1) / 2
    mean_v = sum(values) / n
    sxx = sum((t - mean_t) ** 2 for t in range(n))
    slope = sum((t - mean_t) * (v - mean_v) for t, v in enumerate(values)) / sxx
    intercept = mean_v - slope * mean_t
    residuals = [v - (intercept + slope * t) for t, v in enumerate(values)]
    return Fit(intercept, slope, _sd(residuals), level, "trend")


def _sd(values: Sequence[float]) -> float:
    if len(values) < 2:
        return 0.0
    mean = sum(values) / len(values)
    return math.sqrt(sum((v - mean) ** 2 for v in values) / (len(values) - 1))


def spread(amount: float, sigma: float, days: int, ahead: int) -> float:
    """Half the range for a month ``ahead`` months out (0 for this month)."""
    noise = Z * sigma * math.sqrt(days) * math.sqrt(max(ahead, 1))
    if ahead == 0:
        return round(noise, 2)
    size = abs(amount)
    return round(min(max(noise, MIN_SPREAD * ahead * size), MAX_SPREAD * size), 2)


@dataclass(frozen=True)
class MonthForecast:
    month: date
    amount: float
    low: float
    high: float
    method: Method
    #: ``amount``, ``low`` and ``high`` before rounding (``project``), so a conversion to
    #: another currency rounds once (CUR AC7; PRD v2 CRD AC3).
    exact: tuple[Decimal, Decimal, Decimal] | None = None

    def exact_amounts(self) -> tuple[Decimal, Decimal, Decimal]:
        if self.exact is not None:
            return self.exact
        return (Decimal(str(self.amount)), Decimal(str(self.low)), Decimal(str(self.high)))


def project(
    line: Fit, window_first: date, month: date, monthly: float, tax_share: float, ahead: int
) -> MonthForecast:
    """One month ahead: the fitted days of ``month``, plus the monthly charges, plus tax at the
    window's share; its range widens with each month ``ahead``."""
    n = month_days(month)
    offset = (month - window_first).days
    usd = (sum(line.daily(offset + i) for i in range(n)) + monthly) * (1 + tax_share)
    width = spread(usd, line.sigma, n, ahead)
    exact, half = Decimal(repr(usd)), Decimal(repr(width))
    return MonthForecast(
        month,
        round(usd, 2),
        round(max(usd - width, 0.0), 2),
        round(usd + width, 2),
        line.method,
        (exact, max(exact - half, Decimal(0)), exact + half),
    )


def months_between(start: date, month: date) -> int:
    return (month.year - start.year) * 12 + month.month - start.month


async def month_without_credits(
    session: AsyncSession, month: date, today: date
) -> MonthForecast | None:
    """The bill for ``month`` with no credits at all (PRD v2 CRD AC3): the months-ahead method
    of ``outlook`` run on the spend before credits. The same last 90 days of bills, with credits
    added back to each day (``TrendDay.credits``); the same bounded straight line (or the last
    7 days' run rate under 28 days of bills); last month's once-a-month charges; and tax at its
    share of the spend before credits (AWS promotional credits never pay tax, AWS Promotional
    Credit Terms §7, so the bills show tax on the whole spend). ``None`` without bills, or for a
    month before the next one."""
    span = await queries.data_range(session, today)
    if span is None:
        return None
    first, last = span
    start = month_start(last)
    ahead = months_between(start, month)
    if ahead < 1:
        return None
    window_first = max(first, last - timedelta(days=TREND_DAYS - 1))
    days = await queries.trend_days(session, window_first, last)
    by_day = {d.usage_date: d for d in days}
    span_days = (last - window_first).days + 1
    series = [
        by_day[d].spend + by_day[d].credits if d in by_day else 0.0
        for d in (window_first + timedelta(days=i) for i in range(span_days))
    ]
    recent = series[-queries.RUN_RATE_DAYS :]
    line = fit(series, sum(recent) / len(recent))
    charges = await queries.monthly_charges(session, start, last, last)
    monthly = sum(c.expected for c in charges)
    if not charges:
        monthly = sum(d.monthly for d in days if d.usage_date >= start)
    before_tax = sum(d.spend + d.credits + d.monthly for d in days)
    tax_share = sum(d.tax for d in days) / before_tax if before_tax > 0.005 else 0.0
    return project(line, window_first, month, monthly, tax_share, ahead)


@dataclass(frozen=True)
class Decomposition:
    """Last month against the month before, in the viewer's currency (FR-FX-05). Local
    amounts and rates are decimal strings, each rounded once (``fx.shown``)."""

    month: date
    previous_month: date
    usd: float
    previous_usd: float
    local: str | None
    previous_local: str | None
    rate: str | None  # month average, local per USD
    previous_rate: str | None
    usage_effect: str | None
    fx_effect: str | None


@dataclass(frozen=True)
class Outlook:
    status: Literal["no_data", "ready"]
    currency: str
    basis: book.ViewBasis
    data_through: date | None
    quote: book.ViewQuote | None
    month_end: queries.Forecast | None
    month_end_month: date | None
    month_end_range: tuple[float, float] | None
    months: list[MonthForecast]
    monthly_charges_usd: float  # once-a-month charges included in each month ahead
    tax_share: float  # tax as a share of the rest, added to each month ahead
    trend_days: int
    decomposition: Decomposition | None
    #: The first day with bills (for the split's months); not shown.
    first_day: date | None = None


async def outlook(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    today: date,
    *,
    leave_out: Sequence[uuid.UUID] = (),
) -> Outlook:
    """The USD forecast, the same for every member (cached by the route). Inside a
    tenant-scoped transaction. ``in_view`` adds the viewer's currency. ``leave_out``: the
    connections whose bills are not counted at all (the weekly review's late ones, ADR-038
    §2), so their missing days are never read as no spend."""
    span = await queries.data_range(session, today, leave_out=leave_out)
    if span is None:
        return Outlook(
            "no_data", "USD", "official", None, None, None, None, None, [], 0.0, 0.0, 0, None
        )
    first, last = span
    start = month_start(last)
    effective = (await queries.period_totals(session, start, last, leave_out=leave_out)).total
    month_end = await queries.month_end_forecast(
        session, start, last, effective, leave_out=leave_out
    )

    days = await queries.trend_days(
        session, max(first, last - timedelta(days=TREND_DAYS - 1)), last, leave_out=leave_out
    )
    by_day = {d.usage_date: d for d in days}
    window_first = max(first, last - timedelta(days=TREND_DAYS - 1))
    span_days = (last - window_first).days + 1
    series = [
        by_day[d].spend if d in by_day else 0.0
        for d in (window_first + timedelta(days=i) for i in range(span_days))
    ]
    line = fit(series, month_end.daily_run_rate)
    charges = await queries.monthly_charges(session, start, last, last, leave_out=leave_out)
    monthly = sum(c.expected for c in charges)
    if not charges:
        # Last month had none; take the ones this month's bills already show.
        monthly = sum(d.monthly for d in days if d.usage_date >= start)
    before_tax = sum(d.spend + d.monthly for d in days)
    tax_share = sum(d.tax for d in days) / before_tax if before_tax > 0.005 else 0.0

    remaining = month_days(start) - month_end.days_covered
    half = spread(month_end.amount, line.sigma, remaining, 0)
    months: list[MonthForecast] = []
    month = start
    for ahead in range(1, MONTHS_AHEAD + 1):
        month = next_month(month)
        months.append(project(line, window_first, month, monthly, tax_share, ahead))
    return Outlook(
        status="ready",
        currency="USD",
        basis="official",
        data_through=last,
        quote=None,
        month_end=month_end,
        month_end_month=start,
        month_end_range=(
            round(max(month_end.amount - half, 0.0), 2),
            round(month_end.amount + half, 2),
        ),
        months=months,
        monthly_charges_usd=round(monthly, 2),
        tax_share=round(tax_share, 4),
        trend_days=len(series),
        decomposition=None,
        first_day=first,
    )


async def in_view(session: AsyncSession, o: Outlook, view: View, today: date) -> Outlook:
    """``o`` in ``view``'s currency: today's rate and the usage-and-rate split. A new
    object: ``o`` may be the cached one."""
    rates = await book.load(session, view.currency, view.basis, today, today, today, view.tenant_id)
    split = None
    if o.status == "ready" and o.month_end_month is not None and o.first_day is not None:
        split = await decomposition(session, view, o.month_end_month, o.first_day, today)
    return dataclasses.replace(
        o,
        currency=view.currency,
        basis=view.basis,
        quote=rates.latest,
        decomposition=split,
    )


def _float(value: Decimal | None, *, rate: bool = False) -> str | None:
    """A local amount (or a rate) as a decimal string, rounded once, half to even."""
    if value is None:
        return None
    return shown.decimal_text(book.rate_text(value) if rate else book.money(value))


async def decomposition(
    session: AsyncSession, view: View, this_month: date, first: date, today: date
) -> Decomposition | None:
    """The month before ``this_month`` against the one before that; ``None`` until the
    bills cover both. Each day converts at its own rate; amounts round once."""
    month = month_start(this_month - timedelta(days=1))
    previous = month_start(month - timedelta(days=1))
    if first > previous:
        return None
    end = this_month - timedelta(days=1)
    cur = await queries.period_totals(session, month, end)
    prev = await queries.period_totals(session, previous, month - timedelta(days=1))
    rates = await book.load(
        session, view.currency, view.basis, previous, end, today, view.tenant_id
    )
    cur_local = rates.convert_days(cur.by_day) if view.converted else None
    prev_local = rates.convert_days(prev.by_day) if view.converted else None
    split = book.split(prev_local, cur_local) if cur_local and prev_local else None
    return Decomposition(
        month=month,
        previous_month=previous,
        usd=cur.total,
        previous_usd=prev.total,
        local=_float(cur_local.local) if cur_local else None,
        previous_local=_float(prev_local.local) if prev_local else None,
        rate=_float(cur_local.rate, rate=True) if cur_local else None,
        previous_rate=_float(prev_local.rate, rate=True) if prev_local else None,
        usage_effect=_float(split.usage_effect) if split else None,
        fx_effect=_float(split.fx_effect) if split else None,
    )
