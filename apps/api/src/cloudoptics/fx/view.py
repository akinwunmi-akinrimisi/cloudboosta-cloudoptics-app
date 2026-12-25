"""Whose currency, at which basis: the viewer's (PRD v2 CUR AC3) or an email recipient's (AC5).

A person picks USD, NGN or GBP (``app_user.currency``); everyone starts on USD (AC2). The basis
is the workspace's (``tenant.fx_rate_basis``, official unless staff set market), except in the
currency the workspace's bills are paid in once an admin has entered a rate paid (FXT AC3):
that view offers the rate paid, official and market, and the rate paid is the default; each
person may pick another (``app_user.fx_basis``). Emails and reports use the default. Costs are
stored in USD; converted amounts are worked out from the rate book (``fx.book``) for that
currency and basis: past costs at the rate of their day, forecasts, budgets and monthly
savings at today's rate (AC7, FR-FX-03).
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from functools import cached_property
from typing import Literal

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from cloudoptics.fx import book, shown

ViewCurrency = Literal["USD", "NGN", "GBP"]
VIEW_CURRENCIES: tuple[ViewCurrency, ...] = ("USD", "NGN", "GBP")
#: The longest rate window the web asks for at once.
MAX_DAYS = 400

USER_CURRENCY = text("SELECT currency FROM app_user WHERE id = :u")
USER_VIEW = text("SELECT currency, fx_basis FROM app_user WHERE id = :u")
HAS_PAID = text("SELECT EXISTS (SELECT 1 FROM fx_rate_paid WHERE tenant_id = :t AND currency = :c)")
PAID_IN = text("SELECT paid_in_currency FROM tenant WHERE id = :t")
TENANT_BASIS = text("SELECT fx_rate_basis FROM tenant WHERE id = :t")
# Spend before credits per day (credits would pull a month's weighting towards zero).
DAY_WEIGHTS = text(
    "SELECT usage_date, coalesce(sum(effective_cost_usd) "
    "FILTER (WHERE charge_category <> 'Credit'), 0) AS gross FROM cost_daily "
    "WHERE usage_date BETWEEN :first AND :last GROUP BY usage_date"
)
# The bill per day, after credits: what the bank or card paid for (the FXT AC4 gap).
DAY_NET = text(
    "SELECT usage_date, coalesce(sum(effective_cost_usd), 0) AS usd FROM cost_daily "
    "WHERE usage_date BETWEEN :first AND :last GROUP BY usage_date"
)


@dataclass(frozen=True)
class View:
    currency: ViewCurrency
    basis: book.ViewBasis
    #: The bases this view offers: rate paid, official and market once a rate paid exists.
    bases: tuple[book.ViewBasis, ...]
    #: The workspace, for a ``paid`` view (its rates paid are the workspace's own).
    tenant_id: uuid.UUID | None = None

    @property
    def converted(self) -> bool:
        return self.currency != "USD"


USD_VIEW = View("USD", "official", ("official",))


def as_view_currency(value: object) -> ViewCurrency:
    """A stored currency choice; anything else reads as USD (the default, AC2)."""
    code = str(value or "USD").strip()
    return code if code in VIEW_CURRENCIES else "USD"


_currency = as_view_currency


async def view_for(session: AsyncSession, tenant_id: uuid.UUID, user_id: uuid.UUID | None) -> View:
    """The view of ``user_id`` in this workspace (USD for an address that is not a user,
    such as an extra report recipient). Inside a tenant-scoped transaction."""
    currency: ViewCurrency = "USD"
    chosen = None
    if user_id is not None:
        row = (await session.execute(USER_VIEW, {"u": user_id})).one_or_none()
        if row is not None:
            currency, chosen = _currency(row.currency), row.fx_basis
    return await currency_view(session, tenant_id, currency, chosen)


async def currency_view(
    session: AsyncSession, tenant_id: uuid.UUID, currency: ViewCurrency, chosen: object = None
) -> View:
    """The view of ``currency`` in this workspace, at the basis ``chosen`` when the view
    offers it, else the default (FXT AC3). Emails and reports pass no choice."""
    default = await default_basis(session, tenant_id, currency)
    if default != "paid":
        return View(currency, default, (default,))
    bases: tuple[book.ViewBasis, ...] = ("paid", "official", "market")
    basis: book.ViewBasis = chosen if chosen in bases else "paid"
    return View(currency, basis, bases, tenant_id)


async def default_basis(
    session: AsyncSession, tenant_id: uuid.UUID, currency: str
) -> book.ViewBasis:
    """The basis amounts in ``currency`` read at unless a person picks another (FXT AC3): the
    rate paid in the currency the workspace's bills are paid in, once an admin has entered one;
    else the workspace's basis. Budgets, their thresholds and alerts, emails and reports use it
    (review round 2, item 5)."""
    basis_row = (await session.execute(TENANT_BASIS, {"t": tenant_id})).scalar_one_or_none()
    workspace: book.ViewBasis = "market" if basis_row == "market" else "official"
    if currency == "USD":
        return workspace
    paid_in = (await session.execute(PAID_IN, {"t": tenant_id})).scalar_one_or_none()
    if str(paid_in or "").strip() != currency or not await has_rates_paid(
        session, tenant_id, currency
    ):
        return workspace
    return "paid"


async def has_rates_paid(session: AsyncSession, tenant_id: uuid.UUID, currency: str) -> bool:
    """Whether an admin has entered a rate paid in ``currency`` for any month (FXT AC2)."""
    return bool((await session.execute(HAS_PAID, {"t": tenant_id, "c": currency})).scalar_one())


async def money_currencies(session: AsyncSession, tenant_id: uuid.UUID) -> tuple[str, ...]:
    """The currencies a budget or an alert minimum can be set in: the three a person can read
    (USD, NGN, GBP) and the one the workspace's bills are paid in."""
    paid_in = str((await session.execute(PAID_IN, {"t": tenant_id})).scalar_one()).strip()
    return tuple(dict.fromkeys((*VIEW_CURRENCIES, paid_in)))


async def shower_for(
    session: AsyncSession, view: View, first: date, last: date, today: date
) -> shown.Shower:
    """Shows amounts in ``view``'s currency with the rates from ``first`` to ``last`` and
    today's (``fx.shown``)."""
    if not view.converted:
        return shown.USD_SHOWER
    lo, hi = min(first, today), max(last, today)
    return shown.Shower(view.currency, await book_for(session, view, lo, hi, today))


async def reader_shower(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    user_id: uuid.UUID,
    days: Iterable[date],
    today: date,
) -> shown.Shower:
    """Shows amounts in the reader's currency, with the rates of ``days`` and today's."""
    view = await view_for(session, tenant_id, user_id)
    span = [*days, today]
    return await shower_for(session, view, min(span), max(span), today)


async def book_for(
    session: AsyncSession, view: View, first: date, last: date, today: date | None = None
) -> book.RateBook:
    return await book.load(session, view.currency, view.basis, first, last, today, view.tenant_id)


async def day_weights(session: AsyncSession, first: date, last: date) -> dict[date, Decimal]:
    """Each day's spend before credits (tenant-scoped)."""
    rows = await session.execute(DAY_WEIGHTS, {"first": first, "last": last})
    return {r.usage_date: Decimal(r.gross) for r in rows}


def month_starts(first: date, last: date) -> list[date]:
    months = []
    month = first.replace(day=1)
    while month <= last:
        months.append(month)
        month = (month + timedelta(days=32)).replace(day=1)
    return months


@dataclass(frozen=True)
class Gap:
    """What the workspace paid for a month's bill against the official rate (FXT AC4):
    ``gap`` = the bill at the rate paid less the bill at each day's official rate, in the
    paid-in currency, unrounded. None when a day with spend has no official rate."""

    month: date
    paid_rate: Decimal
    official_rate: Decimal | None
    usd: Decimal
    gap: Decimal | None
    estimated: bool


@dataclass(frozen=True)
class RateView:
    view: View
    first: date
    last: date
    latest: book.ViewQuote | None
    days: list[tuple[date, book.ViewQuote | None]]
    months: list[book.MonthRate]
    gaps: list[Gap]


async def rate_view(
    session: AsyncSession, view: View, first: date, last: date, today: date
) -> RateView:
    """Every day's rate from ``first`` to ``last``, each month's spend-weighted rate, and
    today's rate. A USD view has no days or months to convert."""
    if not view.converted:
        latest = book.ViewQuote("USD", Decimal(1), today, view.basis, "manual", estimated=False)
        return RateView(view, first, last, latest, [], [], [])
    end = max(last, today)
    rates = await book_for(session, view, first, end, today)
    weights = await day_weights(session, first, last)
    days = []
    day = first
    while day <= last:
        days.append((day, rates.on(day)))
        day += timedelta(days=1)
    # Months are weighed inside the window only.
    window = book.RateBook(view.currency, view.basis, first, last, dict(days), min(today, last))
    months = [window.month_rate(m, weights) for m in month_starts(first, last)]
    gaps = await paid_gaps(session, view, first, last, today) if "paid" in view.bases else []
    return RateView(view, first, last, rates.latest, days, months, gaps)


async def paid_gaps(
    session: AsyncSession, view: View, first: date, last: date, today: date
) -> list[Gap]:
    """The gap against the official rate for each month from ``first`` to ``last`` that has a
    rate paid (FXT AC4): the month's bill, after credits, from its first to its last day."""
    paid_book = await book.load(session, view.currency, "paid", first, last, today, view.tenant_id)
    months = [
        m
        for m in month_starts(first, last)
        if (q := paid_book.on(max(m, first))) is not None and q.source == "paid"
    ]
    if not months:
        return []
    start, end = months[0], min(_month_end(months[-1]), today)
    official = await book.load(session, view.currency, "official", start, end, today)
    rows = await session.execute(DAY_NET, {"first": start, "last": end})
    net = {r.usage_date: Decimal(r.usd) for r in rows}
    gaps = []
    for m in months:
        q = paid_book.on(max(m, first))
        assert q is not None
        bill = {d: v for d, v in net.items() if d.replace(day=1) == m}
        usd = sum(bill.values(), Decimal(0))
        at_official = official.convert_days(bill)
        gap = None if at_official is None else usd * q.rate - at_official.local
        gaps.append(
            Gap(
                m,
                q.rate,
                None if at_official is None else at_official.rate,
                usd,
                gap,
                at_official is not None and at_official.estimated,
            )
        )
    return gaps


def _month_end(month: date) -> date:
    return (month.replace(day=1) + timedelta(days=32)).replace(day=1) - timedelta(days=1)


def say(
    usd: float | Decimal, currency: str, rate: Decimal | None, *, estimated: bool = False
) -> str:
    """A USD amount in ``currency`` for an email or a CSV note, rounded once (``fx.shown``).
    Without a rate it says so next to the USD figure: never zero, never USD passed off as the
    currency. "≈" marks an estimated rate."""
    shower = shown.Shower(currency, None)
    if currency == "USD":
        return shown.usd(usd).words()
    quote = (
        None
        if rate is None
        else book.ViewQuote(currency, rate, date.min, "official", "manual", estimated)
    )
    return shower.at(usd, quote).words()


#: How an email names the rate basis (S3); the web's ``BASIS_LABEL``.
BASIS_WORDS: dict[str, str] = {
    "official": "the official rate",
    "market": "the market rate",
    "paid": "the rate you paid",
}


#: At the rate paid, a month without one reads the market rate, marked estimated (FXT AC7).
STAND_IN = " (the market rate for a month without one)"


def basis_words(basis: str) -> str:
    """The basis amounts were read at, for an email or a report: "the rate you paid (the market
    rate for a month without one)" says what stood in for a month without a rate paid (FXT AC7;
    review round 2, item 7)."""
    words = BASIS_WORDS.get(basis, basis)
    return words + STAND_IN if basis == "paid" else words


@dataclass(frozen=True)
class Wording:
    """Money in one person's currency for an email (CUR AC5): past costs at their day's rate,
    a period's total day by day (each day at its own rate, rounded once), monthly figures at
    today's rate (AC7). ``footer`` states the currency, basis and rate date (S3)."""

    currency: ViewCurrency
    rates: book.RateBook

    @cached_property
    def shower(self) -> shown.Shower:
        """One shower per email, so the footer knows the newest rate its amounts used."""
        return shown.Shower(self.currency, self.rates)

    def on(self, usd: float | Decimal, day: date) -> str:
        return self.shower.on(usd, day).words()

    def latest(self, usd: float | Decimal) -> str:
        return self.shower.latest(usd).words()

    def days(self, by_day: Mapping[date, Decimal | float]) -> str:
        """A period's total: each day at its own rate, added, rounded once."""
        return self.shower.days(by_day).words()

    def footer(self) -> str:
        """ "Amounts in NGN at the official rate, rates as of 3 Mar 2026. ≈ marks an estimated
        rate." (USD: "Amounts in USD, as billed.")"""
        if self.currency == "USD":
            return USD_FOOTER
        latest = self.rates.latest
        # The newest rate the email's amounts used; else today's, if there is one.
        as_of = self.shower.newest or (latest.rate_date if latest is not None else None)
        basis = basis_words(self.rates.basis)
        when = "" if as_of is None else f", rates as of {as_of.day} {as_of:%b %Y}"
        return f"Amounts in {self.currency} at {basis}{when}. ≈ marks an estimated rate."


ONE = Decimal(1)
USD_FOOTER = "Amounts in USD, as billed."


def footer(words: Wording | None) -> str:
    """The line every email with money ends with: its currency, basis and rate date (S3)."""
    return USD_FOOTER if words is None else words.footer()


async def wording(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    currency: ViewCurrency,
    first: date,
    last: date,
    today: date,
) -> Wording:
    """Rates for an email in ``currency`` covering ``first`` to ``today``, at the
    workspace's default basis for it (the rate paid once entered, FXT AC3)."""
    view = await currency_view(session, tenant_id, currency)
    return Wording(currency, await book_for(session, view, first, max(last, today), today))
