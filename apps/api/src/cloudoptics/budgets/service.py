"""Budget evaluation and alerts (PRD US-6.1/6.2, FR-NOT-04).

A budget is monthly, for the workspace or some of its accounts, in USD or a local currency.
Spend comes from the bills (CUR) in USD; a local-currency budget is converted with the
latest rate (FR-FX-03): the rate paid, else the market rate, else the official rate, the
last two marked estimated (review round 3, blocker 1). Without any rate it is not evaluated
(status ``no_rate``).

Each threshold (a percent of actual or of forecast spend) alerts at most once a month: the
``notification`` row ``budget:<id>:<kind>:<percent>:<YYYY-MM>`` records it. Thresholds
crossed in the same evaluation go out as one email per reader's currency. The evaluation
commits first; then the thresholds' lines are claimed before Postmark is called
(``notifications.once``, ADR-038 §8), so an evaluation, a job's retry or a stalled job's second
run never sends one again. A send that certainly failed for every reader is tried at the next
evaluation; one whose outcome is unknown, or that went to some readers, is not.
"""

from __future__ import annotations

import html
import logging
import uuid
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any, Literal

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from cloudoptics.fx import book
from cloudoptics.fx import shown as fx_shown
from cloudoptics.fx import view as fx_view
from cloudoptics.ingestion.queries import month_spend
from cloudoptics.notifications import once
from cloudoptics.notifications.email import Email
from cloudoptics.platform.db import get_sessionmaker, scope
from cloudoptics.platform.ids import uuid7
from cloudoptics.platform.settings import get_settings

log = logging.getLogger(__name__)

Status = Literal["on_track", "at_risk", "over", "no_data", "no_rate"]
DEFAULT_THRESHOLDS = [
    {"kind": "actual", "percent": 50},
    {"kind": "actual", "percent": 80},
    {"kind": "actual", "percent": 100},
    {"kind": "forecast", "percent": 100},
]


@dataclass(frozen=True)
class Threshold:
    kind: Literal["actual", "forecast"]
    percent: int
    crossed: bool
    alerted: bool  # an alert went out (or was due) for it this month


@dataclass(frozen=True)
class Evaluation:
    period: date
    status: Status
    data_through: date | None
    rate: float | None  # budget currency per USD
    amount_usd: float | None
    actual_usd: float
    forecast_usd: float | None
    thresholds: list[Threshold]
    #: The budget's currency (its minor unit rounds the converted amounts).
    currency: str = "USD"
    #: ``rate`` exactly, as the rate book holds it (review round 2, item 3).
    rate_exact: Decimal | None = None
    #: The basis of ``rate`` and whether it is estimated (review round 2, item 5).
    rate_basis: book.ViewBasis | None = None
    rate_estimated: bool = False
    #: ``rate``'s basis in words, with why it is estimated (review round 3, blocker 1).
    rate_words: str | None = None

    def in_budget_currency(self, usd: float | None) -> float | None:
        """``usd`` at the budget currency's rate, rounded once, half to even, to that
        currency's minor unit (``fx.shown``)."""
        if usd is None or self.rate is None:
            return None
        local = fx_shown.as_decimal(usd) * fx_shown.as_decimal(self.rate)
        return float(fx_shown.round_money(local, self.currency))

    @property
    def actual_percent(self) -> float | None:
        if not self.amount_usd:
            return None
        return round(100 * self.actual_usd / self.amount_usd, 1)

    @property
    def forecast_percent(self) -> float | None:
        if not self.amount_usd or self.forecast_usd is None:
            return None
        return round(100 * self.forecast_usd / self.amount_usd, 1)


def dedupe_key(budget_id: uuid.UUID, kind: str, percent: int, period: date) -> str:
    return f"budget:{budget_id}:{kind}:{percent}:{period:%Y-%m}"


async def _alerted(session: AsyncSession, budget_id: uuid.UUID, period: date) -> set[str]:
    rows = await session.execute(
        text(
            "SELECT dedupe_key FROM notification WHERE dedupe_key LIKE :prefix "
            "AND status <> 'failed'"
        ),
        {"prefix": f"budget:{budget_id}:%:{period:%Y-%m}"},
    )
    return {r.dedupe_key for r in rows}


CURRENT_TENANT = text("SELECT app_current_tenant()")


@dataclass(frozen=True)
class BudgetRate:
    """Today's units of a budget's currency per USD, exact, from the rate book every screen
    reads (review round 2, item 3), at the workspace's default basis for that currency: the
    rate paid once an admin has entered one (FXT AC3; review round 2, item 5). ``rate`` is None
    only without any rate (the budget then says "no rate")."""

    rate: Decimal | None
    #: What the rate is: at the rate paid, a month without one reads the market rate, estimated;
    #: without that (or on the market rate without one) the official rate, estimated.
    basis: book.ViewBasis | None = None
    estimated: bool = False
    #: The basis in words for the card, the email and the CSV, with why it is estimated.
    words: str | None = None


def checked_at(default: book.ViewBasis, quote: book.ViewQuote, month: date) -> str:
    """The rate a budget is checked at, in words (review round 3, blocker 1): "the rate you
    paid"; "the market rate (estimated: no rate paid for December 2026)"; "the official rate
    (estimated: no rate paid for December 2026 and no recent market rate)"."""
    missing = []
    if default == "paid" and quote.basis != "paid":
        missing.append(f"no rate paid for {month:%B %Y}")
    if default != "official" and quote.basis == "official":
        missing.append("no recent market rate")
    words = fx_view.BASIS_WORDS[quote.basis]
    if missing:
        return f"{words} (estimated: {' and '.join(missing)})"
    return f"{words} (estimated)" if quote.estimated else words


async def budget_rate(session: AsyncSession, currency: str, today: date) -> BudgetRate:
    """Inside the workspace's tenant-scoped transaction. The default basis first (the rate
    paid, with the market rate standing in for a month without one); when that gives no rate
    for today, the official rate, estimated, so a budget keeps alerting (review round 3,
    blocker 1). No rate at all stays None: never a made-up rate."""
    tenant_id = (await session.execute(CURRENT_TENANT)).scalar_one()
    default = await fx_view.default_basis(session, tenant_id, currency)
    quote = (await book.load(session, currency, default, today, today, today, tenant_id)).latest
    if quote is None and default != "official":
        official = await book.load(session, currency, "official", today, today, today, tenant_id)
        quote = official.latest
    if quote is None:
        return BudgetRate(None)
    estimated = quote.estimated or quote.basis != default
    words = checked_at(default, quote, today.replace(day=1))
    return BudgetRate(quote.rate, quote.basis, estimated, words)


def in_currency(
    amount: Decimal, currency: str, rate: Decimal | None, wanted: str, wanted_rate: Decimal | None
) -> Decimal | None:
    """A budget's ``amount`` in ``wanted`` (review round 2, item 3): as set when the currencies
    match; else the amount over its own rate times the other's, rounded once, half to even, to
    ``wanted``'s minor unit. Never through a USD figure rounded to cents."""
    if currency == wanted:
        return fx_shown.round_money(amount, wanted)
    if rate is None or wanted_rate is None:
        return None
    return fx_shown.round_money(amount / rate * wanted_rate, wanted)


async def evaluate(session: AsyncSession, budget: Any, today: date) -> Evaluation:
    """Inside a tenant-scoped transaction."""
    period = today.replace(day=1)
    scope = budget.scope or {}
    accounts = scope.get("accounts") if scope.get("type") == "accounts" else None
    spend = await month_spend(session, today, accounts)
    currency = budget.currency.strip()
    at = await budget_rate(session, currency, today)
    exact = at.rate
    rate = float(exact) if exact is not None else None
    amount = fx_shown.as_decimal(budget.amount)
    usd_text = None if exact is None else fx_shown.round_money(amount / exact, "USD")
    amount_usd = None if usd_text is None else float(usd_text)
    alerted = await _alerted(session, budget.id, period)

    def reached(usd: float | None, percent: int = 100) -> bool:
        """Has ``usd`` of spend reached ``percent`` of the budget, in the budget's currency?"""
        if exact is None or usd is None:
            return False
        return fx_shown.as_decimal(usd) * exact * 100 >= amount * percent

    def crossed(kind: str, percent: int) -> bool:
        value = spend.effective if kind == "actual" else spend.forecast
        if spend.data_through is None:
            return False
        return reached(value, percent)

    thresholds = [
        Threshold(
            t["kind"],
            int(t["percent"]),
            crossed(t["kind"], int(t["percent"])),
            dedupe_key(budget.id, t["kind"], int(t["percent"]), period) in alerted,
        )
        for t in budget.thresholds
    ]
    status: Status
    if amount_usd is None:
        status = "no_rate"
    elif spend.data_through is None:
        status = "no_data"
    elif reached(spend.effective):
        status = "over"
    elif reached(spend.forecast):
        status = "at_risk"
    else:
        status = "on_track"
    return Evaluation(
        period=period,
        status=status,
        data_through=spend.data_through,
        rate=rate,
        amount_usd=amount_usd,
        actual_usd=spend.effective,
        forecast_usd=spend.forecast,
        thresholds=thresholds,
        currency=currency,
        rate_exact=exact,
        rate_basis=at.basis,
        rate_estimated=at.estimated,
        rate_words=at.words,
    )


def _money(amount: float | Decimal | None, currency: str) -> str:
    """An amount in the budget's own currency, rounded once, half to even, to its minor unit."""
    if amount is None:
        return "unknown"
    digits = fx_shown.minor_digits(currency)
    return f"{currency} {fx_shown.round_money(fx_shown.as_decimal(amount), currency):,.{digits}f}"


def rate_words(ev: Evaluation) -> str | None:
    """Which rate a budget in another currency than USD is checked at (review round 2, item 5):
    "Budget checked at the rate you paid: 1 USD = NGN 1,600.00." The rate to its 6 places, as
    the card shows it (review round 3). None for a USD budget or without a rate."""
    if ev.currency == "USD" or ev.rate_exact is None or ev.rate_words is None:
        return None
    rate = fx_shown.rate_figure(ev.rate_exact)
    return f"Budget checked at {ev.rate_words}: 1 USD = {ev.currency} {rate}."


def budget_email(
    budget: Any, ev: Evaluation, due: list[Threshold], words: fx_view.Wording | None = None
) -> tuple[str, str, str]:
    """Subject, text and HTML for thresholds just crossed. The budget stays in the currency it
    was set in; a recipient who reads another currency also gets its amounts in theirs, at
    today's rate, with that said (PRD v2 CUR AC5, AC7, AC8)."""
    ccy = budget.currency.strip()
    top = max(due, key=lambda t: (t.kind == "actual", t.percent))
    amount = _money(float(budget.amount), ccy)
    if top.kind == "actual":
        subject = f"Budget {budget.name}: {top.percent}% of {amount} spent"
    else:
        subject = f"Budget {budget.name}: forecast to reach {top.percent}% this month"
    link = f"{get_settings().app_url.rstrip('/')}/budgets"
    theirs = words if words is not None and words.currency != ccy else None

    def shown(usd: float | None, in_budget: float | None) -> str:
        """The budget's own currency first; the reader's next to it, with a note (AC8)."""
        own = _money(in_budget, ccy)
        if usd is None or (ccy == "USD" and theirs is None):
            return own
        if theirs is None or theirs.currency == "USD":
            return f"{own} ({fx_shown.usd(usd).words()})"
        return f"{own} (about {theirs.latest(usd)} at today's rate)"

    total = amount
    if theirs is not None:
        budget_usd = Decimal(str(budget.amount)) / Decimal(str(ev.rate)) if ev.rate else None
        total = (
            f"{amount}; no {ccy} rate to convert it"
            if budget_usd is None
            else f"{amount}, about {theirs.latest(budget_usd)} at today's rate"
        )
    # S3: the email says which currency, basis and rate date its amounts use.
    basis = (
        fx_view.footer(words)
        if words is not None or ccy == "USD"
        else f"Budget amounts in {ccy} at today's rate; spend in USD, as billed."
    )
    checked = rate_words(ev)
    if checked is not None:
        basis = f"{checked} {basis}"
    actual = shown(ev.actual_usd, ev.in_budget_currency(ev.actual_usd))
    forecast = shown(ev.forecast_usd, ev.in_budget_currency(ev.forecast_usd))
    crossed = ", ".join(f"{t.percent}% of {t.kind}" for t in due)
    lines = [
        f"Budget: {budget.name} ({total} for {ev.period:%B %Y})",
        f"Spent so far: {actual}, data to {ev.data_through}",
        f"Forecast for the month: {forecast}",
        f"Crossed: {crossed}",
        "",
        f"See the budget: {link}",
        "",
        basis,
    ]
    body = (
        f"<p>Budget <strong>{html.escape(budget.name)}</strong> "
        f"({html.escape(total)} for {ev.period:%B %Y})</p>"
        f"<ul><li>Spent so far: {html.escape(actual)}, data to "
        f"{ev.data_through}</li><li>Forecast for the month: {html.escape(forecast)}</li>"
        f"<li>Crossed: {html.escape(crossed)}</li></ul>"
        f'<p><a href="{html.escape(link)}">See the budget</a></p>'
        f"<p><small>{html.escape(basis)}</small></p>"
    )
    return subject, "\n".join(lines), body


# Members' own currencies, for the budget's addresses that are members' addresses too.
MEMBER_CURRENCIES = text(
    "SELECT u.id, lower(u.email) AS email, u.currency FROM membership m "
    "JOIN app_user u ON u.id = m.user_id WHERE m.tenant_id = :t"
)


async def recipient_groups(
    session: AsyncSession, tenant_id: uuid.UUID, budget: Any
) -> dict[str, list[str]]:
    """The budget's email addresses plus its users who are still members, grouped by each
    one's currency (CUR AC5): an address that is not a member's gets USD."""
    wanted = budget.recipients or {}
    users = {str(u) for u in wanted.get("users", [])}
    emails = {e.lower() for e in wanted.get("emails", [])}
    members = (await session.execute(MEMBER_CURRENCIES, {"t": tenant_id})).all()
    currency_of = {m.email: m.currency.strip() for m in members}
    emails |= {m.email for m in members if str(m.id) in users}
    groups: dict[str, list[str]] = {}
    for email in sorted(emails):
        groups.setdefault(currency_of.get(email, "USD"), []).append(email)
    return dict(sorted(groups.items()))


async def recipients(session: AsyncSession, tenant_id: uuid.UUID, budget: Any) -> list[str]:
    """The budget's email addresses plus its users who are still members."""
    groups = await recipient_groups(session, tenant_id, budget)
    return sorted(e for emails in groups.values() for e in emails)


KIND = "budget_alert"
# Thresholds crossed with nobody to email: their lines say so, and they are not sent later.
NO_RECIPIENT = text(
    "INSERT INTO notification (id, tenant_id, kind, dedupe_key, recipients, subject, status) "
    "VALUES (:id, :t, 'budget_alert', :k, '{}', :subject, 'skipped') "
    "ON CONFLICT (tenant_id, dedupe_key) DO UPDATE SET recipients = EXCLUDED.recipients, "
    "subject = EXCLUDED.subject, status = EXCLUDED.status, error = NULL, created_at = now() "
    "WHERE notification.status = 'failed'"
)


async def prepare_alerts(
    session: AsyncSession, tenant_id: uuid.UUID, today: date
) -> list[tuple[uuid.UUID, once.Outgoing]]:
    """Evaluate every active budget: for each with thresholds newly crossed, its email, one per
    reader's currency (CUR AC5), inside a tenant-scoped transaction. Sends nothing."""
    out: list[tuple[uuid.UUID, once.Outgoing]] = []
    budgets = await session.execute(
        text(
            "SELECT id, name, scope, amount, currency, thresholds, recipients FROM budget "
            "WHERE is_active ORDER BY created_at"
        )
    )
    for budget in budgets.all():
        ev = await evaluate(session, budget, today)
        due = [t for t in ev.thresholds if t.crossed and not t.alerted]
        if not due:
            continue
        keys = [dedupe_key(budget.id, t.kind, t.percent, ev.period) for t in due]
        groups = await recipient_groups(session, tenant_id, budget)
        subject = budget_email(budget, ev, due)[0]
        if not groups:
            for k in keys:
                await session.execute(
                    NO_RECIPIENT, {"id": uuid7(), "t": tenant_id, "k": k, "subject": subject}
                )
            continue
        emails = []
        for currency, addresses in groups.items():
            words = await fx_view.wording(
                session, tenant_id, fx_view.as_view_currency(currency), today, today, today
            )
            _, body_text, body_html = budget_email(budget, ev, due, words)
            emails.append(Email(addresses, subject, body_text, body_html, tag="budget-alert"))
        out.append((budget.id, once.Outgoing([once.Line(KIND, k) for k in keys], emails)))
    return out


async def alert_budgets(tenant_id: uuid.UUID, today: date) -> int:
    """Evaluate every active budget, commit, then email the thresholds newly crossed, each
    budget's at most once (its own transactions; none held while an email goes). Returns
    emails sent."""
    async with get_sessionmaker()() as session, session.begin():
        await scope(session, tenant_id=tenant_id)
        due = await prepare_alerts(session, tenant_id, today)
    sent = 0
    for budget_id, out in due:
        try:
            result = await once.send_outgoing(
                tenant_id, out, what="budget alert", ref=f"{budget_id} for tenant {tenant_id}"
            )
        except Exception as exc:  # one budget's error never stops the others'
            log.warning(
                "budget alert %s for tenant %s could not be claimed or recorded (%s)",
                budget_id,
                tenant_id,
                type(exc).__name__,
            )
            continue
        sent += 0 if result is None else result.count
    return sent


@dataclass(frozen=True)
class BudgetLine:
    name: str
    currency: str
    amount: float
    evaluation: Evaluation


async def active_budgets(session: AsyncSession, today: date) -> list[BudgetLine]:
    """Every active budget and how its month is going (for the weekly digest)."""
    rows = await session.execute(
        text(
            "SELECT id, name, scope, amount, currency, thresholds, recipients FROM budget "
            "WHERE is_active ORDER BY created_at"
        )
    )
    return [
        BudgetLine(r.name, r.currency.strip(), float(r.amount), await evaluate(session, r, today))
        for r in rows.all()
    ]
