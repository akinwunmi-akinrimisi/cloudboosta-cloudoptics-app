"""Monthly executive report (PRD US-7.1, FR-FX-05, docs/09 §2.4 ``report.monthly``).

On the 3rd working day of each month from 06:00 in the workspace's time zone, the report
for the month before is made and stored (``monthly_report``), then emailed as HTML to
the members who have not turned it off and to the extra addresses an admin set. It holds:
total spend in USD and, for each currency a person can read (``views``: NGN, GBP, PRD v2
CUR AC4/AC5), each day converted at that day's rate with the month's resulting rate stated,
the change against the month before split into usage and exchange-rate effects, monthly
savings at the rate of the day the report was made (AC7), the five services that changed
most, credits applied, budget status, savings found and marked done, the five best open
recommendations, the month's anomalies and a data-accuracy note (how far the bills go, and
the latest check against Cost Explorer).

The stored figures do not change afterwards; an admin can make it again and send it now.
The Reports page shows it with a print layout, so the browser saves it as PDF.
"""

from __future__ import annotations

import asyncio
import calendar
import html
import json
import logging
import uuid
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from typing import Any, Literal

from pydantic import Field
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from cloudoptics.anomalies import service as anomalies
from cloudoptics.budgets import service as budgets
from cloudoptics.credits import service as credits
from cloudoptics.fx import book
from cloudoptics.fx import shown as fx_shown
from cloudoptics.fx import view as fx_view
from cloudoptics.fx.shown import ShownMoney
from cloudoptics.ingestion import queries as costs
from cloudoptics.notifications import once, preferences
from cloudoptics.notifications.email import Email, Outcome, attempt
from cloudoptics.platform.api import ApiModel
from cloudoptics.platform.db import get_sessionmaker, scope
from cloudoptics.platform.ids import uuid7
from cloudoptics.platform.settings import get_settings
from cloudoptics.providers import naming
from cloudoptics.recommendations import queries as recommendations
from cloudoptics.reporting.digest import BUDGET_STATUS, zone
from cloudoptics.trends import changes as what_changed

log = logging.getLogger(__name__)

SEND_HOUR = 6
WORKING_DAY = 3
TOP = 5


def month_start(day: date) -> date:
    return day.replace(day=1)


def previous_month(day: date) -> date:
    return month_start(month_start(day) - timedelta(days=1))


def month_end(month: date) -> date:
    return month.replace(day=calendar.monthrange(month.year, month.month)[1])


def working_day(month: date, n: int = WORKING_DAY) -> date:
    """The ``n``th Monday-to-Friday day of the month (public holidays are not counted)."""
    day, seen = month, 0
    while True:
        if day.weekday() < 5:
            seen += 1
            if seen == n:
                return day
        day += timedelta(days=1)


def due(now: datetime, tz_name: str) -> date | None:
    """The month whose report is due now (its first day): on the 3rd working day of the
    next month from 06:00 in the workspace's time zone (failed sends retry that day);
    ``None`` at any other time."""
    local = now.astimezone(zone(tz_name))
    if local.date() != working_day(month_start(local.date())) or local.hour < SEND_HOUR:
        return None
    return previous_month(local.date())


class Spend(ApiModel):
    """The month in USD and in the currency the bills are paid in. The paid-in amounts are
    decimal strings rounded once, half to even, to that currency's ISO 4217 minor unit; the
    rates six places (review round 2, item 11; older stored reports hold numbers, read the
    same)."""

    usd: float
    local: Decimal | None
    rate: Decimal | None = Field(description="Month average, local per USD")
    previous_usd: float
    previous_local: Decimal | None
    previous_rate: Decimal | None
    change_usd: float
    change_percent: float | None
    #: Local change split into usage and exchange-rate effects (FR-FX-05).
    usage_effect: Decimal | None
    fx_effect: Decimal | None
    credits_usd: float = Field(description="Credits applied this month (zero or negative)")


class Driver(ApiModel):
    service_code: str = ""
    service_name: str
    usd: float
    previous_usd: float
    change_usd: float


class BudgetRow(ApiModel):
    name: str
    currency: str
    amount: float
    status: str
    actual: float | None
    actual_percent: float | None


class Savings(ApiModel):
    open_count: int
    open_usd_month: float
    new_count: int
    done_count: int
    done_usd_month: float
    # Confirmed in AWS this month, and the realised (or estimated) monthly saving.
    verified_count: int = 0
    realised_usd_month: float = 0.0


class TopRecommendation(ApiModel):
    title: str
    savings_usd_month: float
    risk_level: str
    effort: str


class AnomalySummary(ApiModel):
    count: int
    impact_usd: float


class Accuracy(ApiModel):
    data_through: date
    reconciliation: Literal["ok", "mismatch", "failed"] | None
    difference_percent: float | None
    checked_at: datetime | None
    note: str


class DriverView(ApiModel):
    """One driver in one currency: each day at its own rate, rounded once (CUR AC7, B2)."""

    usd: ShownMoney
    previous: ShownMoney
    change: ShownMoney


class CurrencyView(ApiModel):
    """The report's amounts in one currency a person can read (PRD v2 CUR AC4, AC5, AC7),
    worked out once, when the report is made, so the page, its PDF and the email read the
    same (review B1): a period's amounts with every day at its own rate, added and rounded
    once; monthly figures (savings, credits) at the rate of the day it was made. Without a
    rate an amount stays in USD and says so (``noRate``), never 0 (fail closed). ``rate`` and
    ``previousRate`` are the months' averages, for words only."""

    currency: str
    basis: str
    estimated: bool
    total: ShownMoney
    previous_total: ShownMoney
    change: ShownMoney
    usage_effect: str | None
    fx_effect: str | None
    rate: str | None = Field(description="The month's average, local per USD (words only)")
    previous_rate: str | None
    latest_rate: str | None
    latest_date: date | None
    credits_applied: ShownMoney
    anomalies_impact: ShownMoney
    open_savings: ShownMoney
    done_savings: ShownMoney
    realised_savings: ShownMoney
    #: In the order of the report's ``drivers`` and ``topRecommendations``.
    drivers: list[DriverView]
    top_savings: list[ShownMoney]
    what_changed: str | None = None
    credits: str | None = None


class MonthlyReport(ApiModel):
    month: str  # YYYY-MM
    workspace: str
    #: The currency the workspace's bills are paid in (``spend.local``; CUR AC9).
    currency: str
    generated_at: datetime
    spend: Spend
    drivers: list[Driver]
    #: The biggest change by service and region, against the same days of the month before.
    what_changed: str | None = None
    budgets: list[BudgetRow]
    savings: Savings
    top_recommendations: list[TopRecommendation]
    anomalies: AnomalySummary
    #: The credits runway at the end of the month, when there are credits.
    credits: str | None = None
    accuracy: Accuracy
    #: The workspace's providers when the report was made; reports stored before this
    #: field were all AWS.
    providers: list[str] = Field(default_factory=lambda: ["aws"])
    #: The amounts in USD, NGN and GBP, as text; reports stored before currency choice have
    #: none, and show their USD figures with a note.
    views: dict[str, CurrencyView] = Field(default_factory=dict)


def _round(value: float | None) -> float | None:
    return None if value is None else round(value, 2)


async def build(session: AsyncSession, tenant_id: uuid.UUID, month: date) -> MonthlyReport | None:
    """The report for ``month`` (its first day) from the data now; ``None`` without bills
    for it. Inside a tenant-scoped transaction."""
    end = month_end(month)
    span = await costs.data_range(session, end)
    if span is None or span[1] < month:
        return None
    tenant = (
        await session.execute(
            text("SELECT name, paid_in_currency FROM tenant WHERE id = :t"), {"t": tenant_id}
        )
    ).one()
    currency = tenant.paid_in_currency.strip()
    prev = previous_month(month)
    this, last = (
        await costs.period_totals(session, month, end),
        await costs.period_totals(session, prev, month_end(prev)),
    )
    change = this.total - last.total
    services = {s.service_code: s for s in await costs.service_totals(session, month, end)}
    before = {s.service_code: s for s in await costs.service_totals(session, prev, month_end(prev))}
    drivers = [
        Driver(
            service_code=code,
            service_name=(services.get(code) or before[code]).service_name,
            usd=round(services[code].amount if code in services else 0.0, 2),
            previous_usd=round(before[code].amount if code in before else 0.0, 2),
            change_usd=round(
                (services[code].amount if code in services else 0.0)
                - (before[code].amount if code in before else 0.0),
                2,
            ),
        )
        for code in set(services) | set(before)
    ]
    drivers = sorted(
        (d for d in drivers if abs(d.change_usd) >= 0.01), key=lambda d: -abs(d.change_usd)
    )
    start = datetime.combine(month, time(), UTC)
    recs = await recommendations.period(
        session, start, datetime.combine(end + timedelta(days=1), time(), UTC), limit=TOP
    )
    found = await anomalies.period(session, month, end)
    check = await costs.month_reconciliation(session, month)
    through = min(span[1], end)
    clouds = await naming.workspace_providers(session)
    notes = [
        f"From {naming.bills_source(clouds)}, amortised, after credits, up to {through:%d %b %Y}."
    ]
    if through < end:
        notes.append(
            "The last days of the month may still change as "
            f"{naming.clouds(clouds, 'each provider')} finalises the bill."
        )
    if check is not None and check.status == "mismatch":
        notes.append(
            f"The bills differ from {naming.provider_total(clouds)} by "
            f"{check.difference_pct or 0:.1f}% for this "
            "month; Cloudoptics will report again once they agree."
        )
    elif check is not None and check.status == "ok":
        notes.append(f"The bills agree with {naming.provider_total(clouds)} (within 1%).")
    changed = await what_changed.what_changed(session, end)
    runway = await credits.runway(session, end)
    today = datetime.now(UTC).date()
    parts = Parts(
        this=this,
        last=last,
        services=await costs.service_days(session, month, end),
        services_before=await costs.service_days(session, prev, month_end(prev)),
        drivers=drivers[:TOP],
        anomaly_days=found.impact_days,
        recs=recs,
        changed=changed,
        runway=runway,
    )
    views: dict[str, CurrencyView] = {
        ccy: await _currency_view(session, tenant_id, ccy, (prev, end), parts, today)
        for ccy in fx_view.VIEW_CURRENCIES
    }
    paid = await _paid_in(session, tenant_id, currency, this, last, (prev, end), views)
    return MonthlyReport(
        month=f"{month:%Y-%m}",
        workspace=tenant.name,
        currency=currency,
        generated_at=datetime.now(UTC),
        providers=clouds,
        spend=Spend(
            usd=this.total,
            local=paid.local,
            rate=paid.rate,
            previous_usd=last.total,
            previous_local=paid.previous_local,
            previous_rate=paid.previous_rate,
            change_usd=round(change, 2),
            change_percent=round(100 * change / last.total, 1)
            if abs(last.total) >= 0.005
            else None,
            usage_effect=paid.usage_effect,
            fx_effect=paid.fx_effect,
            credits_usd=this.credits,
        ),
        drivers=drivers[:TOP],
        what_changed=what_changed.headline(changed, lambda usd: _money(usd, None, "USD")),
        budgets=[
            BudgetRow(
                name=b.name,
                currency=b.currency,
                amount=b.amount,
                status=b.evaluation.status,
                actual=b.evaluation.in_budget_currency(b.evaluation.actual_usd),
                actual_percent=b.evaluation.actual_percent,
            )
            for b in await budgets.active_budgets(session, end)
        ],
        savings=Savings(
            open_count=recs.open_count,
            open_usd_month=recs.open_savings_usd_month,
            new_count=recs.new_count,
            done_count=recs.done_count,
            done_usd_month=recs.done_savings_usd_month,
            verified_count=recs.verified_count,
            realised_usd_month=recs.realised_usd_month,
        ),
        top_recommendations=[
            TopRecommendation(
                title=t.title,
                savings_usd_month=t.savings_usd_month,
                risk_level=t.risk_level,
                effort=t.effort,
            )
            for t in recs.top
        ],
        anomalies=AnomalySummary(count=found.count, impact_usd=found.impact_usd),
        credits=credits.describe(runway, lambda usd: _money(usd, None, "USD")),
        accuracy=Accuracy(
            data_through=through,
            reconciliation=check.status if check else None,
            difference_percent=_round(check.difference_pct) if check else None,
            checked_at=check.checked_at if check else None,
            note=" ".join(notes),
        ),
        views=views,
    )


@dataclass(frozen=True)
class Parts:
    """What a currency view is worked out from."""

    this: costs.PeriodTotals
    last: costs.PeriodTotals
    services: dict[str, costs.ByDay]
    services_before: dict[str, costs.ByDay]
    drivers: list[Driver]
    anomaly_days: dict[date, Decimal]
    recs: Any
    changed: what_changed.WhatChanged | None
    runway: Any


@dataclass(frozen=True)
class PaidIn:
    """Both months in the currency the bills are paid in, unrounded Decimals or None."""

    local: Decimal | None
    rate: Decimal | None
    previous_local: Decimal | None
    previous_rate: Decimal | None
    usage_effect: Decimal | None
    fx_effect: Decimal | None


def _amount(m: ShownMoney, currency: str) -> Decimal | None:
    return Decimal(m.amount) if m.currency == currency and not m.no_rate else None


def _number(value: str | None) -> Decimal | None:
    return None if value is None else Decimal(value)


async def _paid_in(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    currency: str,
    this: costs.PeriodTotals,
    last: costs.PeriodTotals,
    span: tuple[date, date],
    views: dict[str, CurrencyView],
) -> PaidIn:
    """Both months in the currency the bills are paid in (FXT AC5, AC7; review N2). NGN and GBP
    take the report's own view of that currency, Decimal amounts each day at its own rate and
    rounded once, at the rate paid once an admin has entered one (a month without one at the
    market rate, estimated), so the headline and the view say the same. Another currency is
    worked out the same way at the rate paid, else at the workspace's basis."""
    view = views.get(currency)
    if view is not None:
        return PaidIn(
            _amount(view.total, currency),
            _number(view.rate),
            _amount(view.previous_total, currency),
            _number(view.previous_rate),
            _number(view.usage_effect),
            _number(view.fx_effect),
        )
    basis = await fx_view.default_basis(session, tenant_id, currency)
    rates = await book.load(session, currency, basis, span[0], span[1], span[1], tenant_id)
    now, before = rates.convert_days(this.days), rates.convert_days(last.days)
    split = book.split(before, now) if now and before and before.usd else None

    def money(value: Decimal) -> Decimal:
        """Rounded once, half to even, to the paid-in currency's minor unit (review round 2,
        item 11: UGX has none, KWD three)."""
        return fx_shown.round_money(value, currency)

    return PaidIn(
        None if now is None else money(now.local),
        None if now is None else book.rate_text(now.rate),
        None if before is None else money(before.local),
        None if before is None else book.rate_text(before.rate),
        None if split is None else money(split.usage_effect),
        None if split is None else money(split.fx_effect),
    )


async def _currency_view(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    currency: fx_view.ViewCurrency,
    span: tuple[date, date],
    p: Parts,
    today: date,
) -> CurrencyView:
    words = await fx_view.wording(session, tenant_id, currency, span[0], span[1], today)
    sh = words.shower
    rates = words.rates
    current = rates.convert_days(p.this.days) if sh.converted else None
    previous = rates.convert_days(p.last.days) if sh.converted else None
    split = book.split(previous, current) if current and previous and previous.usd else None
    latest = rates.latest if sh.converted else None
    total = sh.days(p.this.days)
    r = p.recs

    def text(value: Decimal | None) -> str | None:
        return (
            None if value is None else fx_shown.decimal_text(fx_shown.round_money(value, currency))
        )

    def rate(value: Decimal | None) -> str | None:
        return None if value is None else fx_shown.decimal_text(book.rate_text(value))

    def driver(d: Driver) -> DriverView:
        now, before = p.services.get(d.service_code, {}), p.services_before.get(d.service_code, {})
        return DriverView(
            usd=ShownMoney.of(sh.days(now)),
            previous=ShownMoney.of(sh.days(before)),
            change=ShownMoney.of(sh.days(now, before)),
        )

    return CurrencyView(
        currency=currency,
        basis=rates.basis,
        estimated=total.estimated,
        total=ShownMoney.of(total),
        previous_total=ShownMoney.of(sh.days(p.last.days)),
        change=ShownMoney.of(sh.days(p.this.days, p.last.days)),
        usage_effect=None if split is None else text(split.usage_effect),
        fx_effect=None if split is None else text(split.fx_effect),
        rate=None if current is None else rate(current.rate),
        previous_rate=None if previous is None else rate(previous.rate),
        latest_rate=None if latest is None else rate(latest.rate),
        latest_date=None if latest is None else latest.rate_date,
        credits_applied=ShownMoney.of(sh.days(p.this.credit_days)),
        anomalies_impact=ShownMoney.of(sh.days(p.anomaly_days)),
        open_savings=ShownMoney.of(sh.latest(r.open_savings_usd_month)),
        done_savings=ShownMoney.of(sh.latest(r.done_savings_usd_month)),
        realised_savings=ShownMoney.of(sh.latest(r.realised_usd_month or 0)),
        drivers=[driver(d) for d in p.drivers],
        top_savings=[ShownMoney.of(sh.latest(t.savings_usd_month)) for t in r.top],
        what_changed=what_changed.headline(
            p.changed,
            lambda usd: fx_shown.usd(usd).words(),
            lambda c: sh.days(c.days, c.previous_days).words(signed=False),
        ),
        credits=credits.describe(p.runway, lambda usd: sh.latest(usd).words()),
    )


async def store(
    session: AsyncSession, tenant_id: uuid.UUID, report: MonthlyReport, by: uuid.UUID | None
) -> None:
    await session.execute(
        text(
            "INSERT INTO monthly_report (tenant_id, month, content, generated_at, generated_by) "
            "VALUES (:t, :month, CAST(:content AS jsonb), :at, :by) "
            "ON CONFLICT (tenant_id, month) DO UPDATE SET content = EXCLUDED.content, "
            "generated_at = EXCLUDED.generated_at, generated_by = EXCLUDED.generated_by"
        ),
        {
            "t": tenant_id,
            "month": date.fromisoformat(f"{report.month}-01"),
            "content": json.dumps(report.model_dump(mode="json", by_alias=True)),
            "at": report.generated_at,
            "by": by,
        },
    )


async def stored(session: AsyncSession, month: date) -> MonthlyReport | None:
    content = (
        await session.execute(
            text("SELECT content FROM monthly_report WHERE month = :m"), {"m": month}
        )
    ).scalar_one_or_none()
    return None if content is None else MonthlyReport.model_validate(content)


def _money(usd: float | Decimal, local: float | None, currency: str) -> str:
    out = fx_shown.usd(usd).words()
    if local is not None and currency != "USD":
        out += f" ({currency} {local:,.0f})"
    return out


class _Reader:
    """The report's amounts for one reader's currency (CUR AC5): its view's text, the same
    the page and its PDF show (review B1). A report stored before currency choice has no
    views: its USD figures, with a note for a reader of another currency."""

    def __init__(self, r: MonthlyReport, currency: str) -> None:
        self.currency = currency
        self.view = r.views.get(currency)
        self.missing = currency != "USD" and self.view is None

    def say(self, shown: ShownMoney | None, usd: float) -> str:
        return fx_shown.usd(usd).words() if shown is None else shown.words(self.currency)

    def signed(self, shown: ShownMoney | None, usd: float) -> str:
        value = fx_shown.usd(usd) if shown is None else shown.shown(self.currency)
        return f"{'-' if value.amount < 0 else '+'}{value.words(signed=False)}"

    def note(self) -> str | None:
        v = self.view
        if self.missing:
            return f"This report was made before {self.currency} could be chosen: amounts in USD."
        if v is None or v.currency == "USD":
            return None
        if v.total.no_rate:
            return f"No {v.currency} rate for every day of the month: those amounts are in USD."
        estimated = " (some days estimated)" if v.estimated else ""
        # Rates to their 6 places, as the web shows them (review round 3).
        figure = fx_shown.rate_figure
        average = f"; month average {v.currency} {figure(v.rate)} per USD" if v.rate else ""
        latest = (
            f"; monthly savings at {v.currency} {figure(v.latest_rate)} per USD "
            f"({v.latest_date:%d %b %Y})"
            if v.latest_rate is not None and v.latest_date is not None
            else ""
        )
        basis = fx_view.basis_words(v.basis).removeprefix("the ")
        return f"Converted at each day's {basis}{estimated}{average}{latest}."

    def footer(self) -> str:
        """S3: the currency, basis and rate date of the amounts."""
        v = self.view
        if v is None or v.currency == "USD":
            return fx_view.USD_FOOTER
        as_of = v.latest_date or v.total.rate_date
        when = "" if as_of is None else f", rates as of {as_of.day} {as_of:%b %Y}"
        basis = fx_view.basis_words(v.basis)
        return f"Amounts in {v.currency} at {basis}{when}. ≈ marks an estimated rate."


def render(r: MonthlyReport, app_url: str, currency: str = "USD") -> tuple[str, str, str]:
    """Subject, text and HTML of the email, in ``currency`` (the reader's own, CUR AC5)."""
    month = date.fromisoformat(f"{r.month}-01")
    label = f"{month:%B %Y}"
    s = r.spend
    m = _Reader(r, currency)
    v = m.view
    total = m.say(v.total if v else None, s.usd)
    trend = (
        ""
        if s.change_percent is None
        else f" ({what_changed.percent_change(s.change_percent, s.change_usd != 0)} "
        "on the month before)"
    )
    subject = f"{r.workspace}: {naming.clouds(r.providers)} spend for {label} was {total}{trend}"
    link = f"{app_url.rstrip('/')}/reports?month={r.month}"
    sections: list[tuple[str, list[str]]] = []
    before = m.say(v.previous_total if v else None, s.previous_usd)
    lines = [f"Total: {total}; the month before {before}."]
    if v is not None and v.usage_effect is not None and v.fx_effect is not None:
        lines.append(
            f"Change in {v.currency}: {Decimal(v.usage_effect):+,.2f} from usage, "
            f"{Decimal(v.fx_effect):+,.2f} from the exchange rate."
        )
    if s.credits_usd:
        applied = (
            fx_shown.usd(-s.credits_usd).words()
            if v is None
            else v.credits_applied.shown(currency).words(signed=False)
        )
        lines.append(f"{naming.credits_title(r.providers)} applied: {applied}.")
    sections.append(("Spend", lines))
    changed = v.what_changed if v is not None else r.what_changed
    if r.drivers:
        sections.append(
            (
                "What changed most",
                ([changed] if changed else [])
                + [
                    f"{d.service_name}: {m.signed(dv.change if dv else None, d.change_usd)} "
                    f"({m.say(dv.usd if dv else None, d.usd)} this month)"
                    for d, dv in _with_views(r.drivers, v.drivers if v else None)
                ],
            )
        )
    if r.budgets:
        sections.append(
            (
                "Budgets",
                [
                    f"{b.name} ({b.currency} {b.amount:,.0f}): "
                    f"{BUDGET_STATUS.get(b.status, b.status)}"
                    + ("" if b.actual_percent is None else f", {b.actual_percent:.0f}% spent")
                    for b in r.budgets
                ],
            )
        )
    sv = r.savings
    lines = [
        f"{sv.open_count} open recommendations worth "
        f"{m.say(v.open_savings if v else None, sv.open_usd_month)} a month"
        + (f" ({sv.new_count} found this month)." if sv.new_count else "."),
        f"Marked done this month: {sv.done_count}, saving "
        f"{m.say(v.done_savings if v else None, sv.done_usd_month)} a month.",
        *(
            [
                f"Verified in {naming.where(r.providers)} this month: {sv.verified_count}, "
                f"saving {m.say(v.realised_savings if v else None, sv.realised_usd_month)} "
                "a month."
            ]
            if sv.verified_count
            else []
        ),
        *[
            f"{t.title}: {m.say(tv, t.savings_usd_month)} a month, {t.risk_level} risk, effort "
            f"{t.effort}"
            for t, tv in _with_views(r.top_recommendations, v.top_savings if v else None)
        ],
    ]
    sections.append(("Savings", lines))
    if r.anomalies.count:
        days = "day" if r.anomalies.count == 1 else "days"
        sections.append(
            (
                "Anomalies",
                [
                    f"{r.anomalies.count} unusual {days}, "
                    f"{m.say(v.anomalies_impact if v else None, r.anomalies.impact_usd)} "
                    "above normal."
                ],
            )
        )
    runway = v.credits if v is not None else r.credits
    if runway:
        sections.append((naming.credits_title(r.providers), [runway]))
    about = [r.accuracy.note] + ([n] if (n := m.note()) else [])
    sections.append(("About these figures", [" ".join(about), m.footer()]))
    body_text = "\n".join(
        [f"{r.workspace}: {label}", ""]
        + [line for title, items in sections for line in (title, *[f"- {i}" for i in items], "")]
        + [f"See the full report (print or save as PDF): {link}"]
    )
    body_html = (
        f'<h2 style="color:#0B1F4B">{html.escape(r.workspace)}: {html.escape(label)}</h2>'
        + "".join(
            f"<h3>{html.escape(title)}</h3><ul>"
            + "".join(f"<li>{html.escape(i)}</li>" for i in items)
            + "</ul>"
            for title, items in sections
        )
        + f'<p><a href="{html.escape(link)}">See the full report</a> (print or save as PDF).</p>'
        + "<p><small>Turn monthly reports off under Settings, Email notifications.</small></p>"
    )
    return subject, body_text, body_html


def _with_views[T, V](items: list[T], views: list[V] | None) -> list[tuple[T, V | None]]:
    """Each item with its view (None for a report stored without views)."""
    if views is None or len(views) != len(items):
        return [(i, None) for i in items]
    return list(zip(items, views, strict=True))


async def extra_emails(session: AsyncSession) -> list[str]:
    emails = (await session.execute(text("SELECT emails FROM report_setting"))).scalar_one_or_none()
    return sorted({e.lower() for e in emails or []})


async def recipient_currencies(session: AsyncSession, tenant_id: uuid.UUID) -> dict[str, str]:
    """Each recipient's address and own currency (CUR AC5); extra addresses read USD."""
    people = await preferences.recipients(
        session, tenant_id, "monthly_report", ("admin", "member", "viewer")
    )
    groups = preferences.by_currency(people, await extra_emails(session))
    return {e: ccy for ccy, emails in groups.items() for e in emails}


async def recipients(session: AsyncSession, tenant_id: uuid.UUID) -> list[str]:
    return sorted(await recipient_currencies(session, tenant_id))


KIND = "monthly_report"


def dedupe_key(month: str, email: str) -> str:
    return f"report:{month}:{email}"


#: The report's emails go out this many at once, each within ``SEND_TIMEOUT_S``. Postmark's
#: Email API documents no rate or concurrency limit (read 25 Dec 2026), so this only keeps a
#: workspace with many recipients from opening that many connections at the same moment.
SEND_PARALLEL = 25


async def outgoing(
    session: AsyncSession, tenant_id: uuid.UUID, report: MonthlyReport, *, again: bool = False
) -> list[Email]:
    """The report's emails, one per recipient who has not had it (everyone with ``again``),
    each in the recipient's own currency. Made inside the transaction, sent after it."""
    currency_of = await recipient_currencies(session, tenant_id)
    to = sorted(currency_of)
    if not again:
        done = {
            r.dedupe_key
            for r in await session.execute(
                text(
                    "SELECT dedupe_key FROM notification WHERE dedupe_key LIKE :prefix "
                    "AND status <> 'failed'"
                ),
                {"prefix": f"report:{report.month}:%"},
            )
        }
        to = [e for e in to if dedupe_key(report.month, e) not in done]
    emails = []
    for address in to:
        subject, body_text, body_html = render(report, get_settings().app_url, currency_of[address])
        emails.append(Email([address], subject, body_text, body_html, tag="monthly-report"))
    return emails


# An admin's "send again": each email's line is claimed ``sending`` before Postmark is called
# (ADR-038 section 8), whether it was sent, failed or skipped before. A line already
# ``sending`` is not taken: the job (or another resend) is sending it now, or an earlier send
# had no clear answer, so the reader may have it. Literal; values bound.
CLAIM_AGAIN = text(
    "INSERT INTO notification (id, tenant_id, kind, dedupe_key, recipients, subject, status) "
    "VALUES (:id, :t, 'monthly_report', :k, :to, :subject, 'sending') "
    "ON CONFLICT (tenant_id, dedupe_key) DO UPDATE SET recipients = EXCLUDED.recipients, "
    "subject = EXCLUDED.subject, status = 'sending', error = NULL, created_at = now() "
    "WHERE notification.status <> 'sending' "
    "RETURNING id"
)


async def claim_again(
    session: AsyncSession, tenant_id: uuid.UUID, month: str, emails: list[Email]
) -> tuple[list[Email], list[uuid.UUID]]:
    """An admin's resend (``POST /reports/{month}/send``): each email's line claimed
    ``sending`` in the request's transaction, which commits before Postmark is called. A
    request that stops after Postmark took an email leaves its line ``sending``, so the job
    never sends it again. A line that is ``sending`` already is held back (``CLAIM_AGAIN``):
    its email is not sent, and the line is left to whoever claimed it. The emails to send and
    their lines' ids, in order, for ``attempt_all`` and ``record``."""
    claimed: list[Email] = []
    ids: list[uuid.UUID] = []
    for email in emails:
        params = {
            "id": uuid7(),
            "t": tenant_id,
            "k": dedupe_key(month, email.to[0]),
            "to": email.to,
            "subject": email.subject,
        }
        line = (await session.execute(CLAIM_AGAIN, params)).scalar_one_or_none()
        if line is not None:
            claimed.append(email)
            ids.append(line)
    return claimed, ids


async def attempt_all(
    emails: list[Email], tenant_id: uuid.UUID
) -> list[tuple[Outcome, str | None]]:
    """Send the report's emails with no connection or lock held (ADR-029 §8), up to
    ``SEND_PARALLEL`` at once, each within ``SEND_TIMEOUT_S``: so for up to that many
    recipients the whole send takes one email's time. Each email's outcome and error, in
    order; never raises (``attempt``: an answer that never came is ``unknown``, not
    ``failed``)."""
    gate = asyncio.Semaphore(SEND_PARALLEL)

    async def one(email: Email) -> tuple[Outcome, str | None]:
        async with gate:
            return await attempt(email, what="monthly report", ref=f"for tenant {tenant_id}")

    return list(await asyncio.gather(*(one(e) for e in emails)))


async def record(
    session: AsyncSession, ids: list[uuid.UUID], results: list[tuple[Outcome, str | None]]
) -> int:
    """Each claimed line's outcome (``once.record``: an unknown one stays ``sending``, so the
    job's next run does not send it again). Returns emails sent."""
    for line, (outcome, error) in zip(ids, results, strict=True):
        note = once.NOTE_AFTER.get(outcome)
        await once.record(session, [line], outcome, f"{note}: {error}" if note else error)
    return sum(outcome == "sent" for outcome, _ in results)


async def send_due(tenant_id: uuid.UUID, now: datetime) -> int:
    """Make and email last month's report when it is due (the job). Returns emails sent.

    The report is made, stored and its emails prepared in one transaction, which commits:
    that releases the report row its upsert locked and gives the connection back. The emails
    then go out with nothing held, each at most once (``send_each``, ADR-038 §8): its line is
    claimed in a short transaction before Postmark is called and its outcome written in
    another. A certain failure is tried again by the job's next run that day, as before (the
    email log's ``failed`` lines are not "done"); an unknown outcome is not."""
    maker = get_sessionmaker()
    async with maker() as session, session.begin():
        await scope(session, tenant_id=tenant_id)
        tz_name = (
            await session.execute(
                text("SELECT time_zone FROM tenant WHERE id = :t"), {"t": tenant_id}
            )
        ).scalar_one()
        month = due(now, tz_name)
        if month is None:
            return 0
        report = await stored(session, month)
        if report is None:
            report = await build(session, tenant_id, month)
            if report is None:
                return 0
            await store(session, tenant_id, report, None)
        emails = await outgoing(session, tenant_id, report)
    if not emails:
        return 0
    return await send_each(tenant_id, report.month, emails)


async def send_each(tenant_id: uuid.UUID, month: str, emails: list[Email]) -> int:
    """The job's sends: each email claimed, sent and recorded (``once.send``), up to
    ``SEND_PARALLEL`` at once, with no connection held while they go. One email's error is
    logged (its type and the workspace) and the others go on. Returns emails sent."""
    gate = asyncio.Semaphore(SEND_PARALLEL)

    async def one(email: Email) -> bool:
        async with gate:
            try:
                result = await once.send(
                    tenant_id,
                    [once.Line(KIND, dedupe_key(month, email.to[0]))],
                    [email],
                    what="monthly report",
                    ref=f"for tenant {tenant_id}",
                )
            except Exception as exc:  # one email's error never stops the others'
                log.warning(
                    "monthly report for tenant %s: one email could not be claimed or recorded "
                    "(%s); the next run tries it again unless its line is already 'sending'",
                    tenant_id,
                    type(exc).__name__,
                )
                return False
            return result is not None and result.outcome == "sent"

    return sum(await asyncio.gather(*(one(e) for e in emails)))
