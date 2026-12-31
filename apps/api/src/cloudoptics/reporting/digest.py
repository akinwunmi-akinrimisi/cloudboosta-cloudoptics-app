"""Weekly digest (PRD US-6.4, FR-NOT-02/03/06, docs/09 §2.4 ``digest.weekly``).

Every Monday from 07:00 in the workspace's time zone, each member who has not turned it
off gets one email about the week before (Monday to Sunday, the providers' charge days in UTC):
spend against the week before and the services that changed most, open recommendations
(the best five, and what is new), savings marked done, budgets this month, and the week's
anomalies. Amounts are in each member's own currency (PRD v2 CUR AC5): the week's spend at
the week's spend-weighted rate (each day at its own rate, AC7), the week before at its own,
monthly savings and credits at today's rate. A day with spend but no rate shows USD with
"no <currency> rate" beside it, never zero (fail closed).
With deployment advice on (S5b), an "Applications" section has at most one line per application
whose traffic changed enough during the week that another way of running it now costs less
(the daily drift check, ``costmap.drift_digest``; ADR-024 §7, ADR-014: email only, never an
email per event); its saving is a monthly figure, so it reads at today's rate too.

Each member gets their own email, at most once a week (``notification`` key
``digest:<week start>:<email>``, shared with the weekly review). One person at a time
(``notifications.once``, ADR-038 §8): their line is claimed (``sending``) in a short
transaction that commits, the email goes with no database connection held, and the outcome is
written in another. A definite refusal is ``failed`` and tried again at the next hourly run that
Monday. An address Postmark refuses as inactive (422, ErrorCode 406) is ``skipped``, and rests
in later weeks while the address is the same, as for the review. An unknown outcome (our time
limit, a lost connection after the request was written, a 500) stays ``sending`` and is never
sent again. A workspace without bills for the week gets no digest.
"""

from __future__ import annotations

import html
import logging
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from cloudoptics.anomalies import service as anomalies
from cloudoptics.budgets import service as budgets
from cloudoptics.costmap import drift_digest
from cloudoptics.costmap.report.copy import DRIFT_CHECKING, DRIFT_SAVING, DRIFT_TITLE
from cloudoptics.credits import cliff as cliffs
from cloudoptics.credits import service as credits
from cloudoptics.fx import shown as fx_shown
from cloudoptics.fx import view as fx_view
from cloudoptics.ingestion.queries import ByDay, add_days, data_range, service_days, service_totals
from cloudoptics.notifications import once, preferences
from cloudoptics.notifications.email import Email
from cloudoptics.platform.db import get_sessionmaker, scope
from cloudoptics.platform.settings import get_settings
from cloudoptics.providers import naming
from cloudoptics.recommendations import queries as recommendations
from cloudoptics.trends import changes as what_changed

log = logging.getLogger(__name__)

SEND_HOUR = 7
TOP_CHANGES = 3
BUDGET_STATUS = {
    "on_track": "on track",
    "at_risk": "forecast over budget",
    "over": "over budget",
    "no_data": "no bills yet this month",
    "no_rate": "no exchange rate yet",
}


def zone(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        return ZoneInfo("UTC")


def week_before(local_day: date) -> date:
    """The Monday of the full week before the one ``local_day`` is in."""
    return local_day - timedelta(days=local_day.weekday() + 7)


def due(now: datetime, tz: ZoneInfo) -> date | None:
    """The week to send now (its Monday), or ``None`` outside Monday 07:00-24:00 local."""
    local = now.astimezone(tz)
    if local.weekday() != 0 or local.hour < SEND_HOUR:
        return None
    return week_before(local.date())


@dataclass(frozen=True)
class Change:
    service_name: str
    this_week: float
    last_week: float
    #: The two weeks by day, so the change converts day by day (CUR AC7).
    this_days: ByDay = field(default_factory=dict)
    last_days: ByDay = field(default_factory=dict)

    @property
    def delta(self) -> float:
        return self.this_week - self.last_week


@dataclass(frozen=True)
class Digest:
    workspace: str
    week_start: date
    week_end: date
    data_through: date
    spend: float
    previous: float
    changes: list[Change]
    recommendations: recommendations.RecommendationPeriod
    budgets: list[budgets.BudgetLine]
    anomalies: anomalies.AnomalyPeriod
    credits: credits.Runway
    #: The month so far against the same days last month, as of the week's end.
    month_changes: what_changed.WhatChanged | None = None
    #: The workspace's providers, for the wording ("Your AWS week", "Your cloud week").
    providers: tuple[str, ...] = ("aws",)
    #: The week's drift lines, one per application at most (S5b, plan Task 37).
    drift: tuple[drift_digest.DriftLine, ...] = ()
    #: ``spend`` and ``previous`` by day (CUR AC7: each day converts at its own rate).
    spend_days: ByDay = field(default_factory=dict)
    previous_days: ByDay = field(default_factory=dict)
    #: The first full month without credits and, from 90 days out, what to cut before it
    #: (PRD v2 CRD AC3, AC4; the weekly review, REV, takes this over).
    cliff: cliffs.Cliff | None = None

    @property
    def change_percent(self) -> float | None:
        if self.previous < 0.005:
            return None
        return round(100 * (self.spend - self.previous) / self.previous, 1)

    def money(self, usd: float) -> str:
        return f"USD {usd:,.2f}"

    @property
    def first_day(self) -> date:
        """The first day whose rate the digest needs: the week before, and the first day of
        last month, where the days "This month so far" compares with start
        (``changes.periods``; review round 2, item 1)."""
        last_month = (self.week_end.replace(day=1) - timedelta(days=1)).replace(day=1)
        return min(self.week_start - timedelta(days=7), last_month)


@dataclass(frozen=True)
class Amounts:
    """How one reader sees the digest's amounts (CUR AC5, AC7): a period's total with each day
    at its own rate, rounded once; a change the same way; monthly figures at today's rate."""

    days: Callable[[ByDay], str]
    change: Callable[[ByDay, ByDay], str]
    latest: Callable[[Decimal | float], str]


def amounts(d: Digest, words: fx_view.Wording | None) -> Amounts:
    shower = fx_shown.USD_SHOWER if words is None else words.shower

    def change(now: ByDay, before: ByDay) -> str:
        """Signed: "+NGN 1,500.00" or "-NGN 750.00"."""
        s = shower.days(now, before)
        return f"{'-' if s.amount < 0 else '+'}{s.words(signed=False)}"

    return Amounts(
        days=lambda by_day: shower.days(by_day).words(),
        change=change,
        latest=lambda usd: shower.latest(usd).words(),
    )


async def build(session: AsyncSession, tenant_id: uuid.UUID, week_start: date) -> Digest | None:
    """The digest for the week starting ``week_start``; ``None`` without bills for it.
    Inside a tenant-scoped transaction."""
    week_end = week_start + timedelta(days=6)
    span = await data_range(session, week_end)
    if span is None or span[1] < week_start:
        return None
    tenant = (
        await session.execute(text("SELECT name FROM tenant WHERE id = :t"), {"t": tenant_id})
    ).one()
    this_week = {s.service_code: s for s in await service_totals(session, week_start, week_end)}
    last_week = {
        s.service_code: s
        for s in await service_totals(
            session, week_start - timedelta(days=7), week_start - timedelta(days=1)
        )
    }
    before = week_start - timedelta(days=1)
    this_days = await service_days(session, week_start, week_end)
    last_days = await service_days(session, week_start - timedelta(days=7), before)
    changes = [
        Change(
            (this_week.get(code) or last_week[code]).service_name,
            this_week[code].amount if code in this_week else 0.0,
            last_week[code].amount if code in last_week else 0.0,
            this_days.get(code, {}),
            last_days.get(code, {}),
        )
        for code in set(this_week) | set(last_week)
    ]
    changes = [c for c in changes if abs(c.delta) >= 0.01]
    changes.sort(key=lambda c: -abs(c.delta))
    start = datetime.combine(week_start, time(), UTC)
    settings = get_settings()
    runway = await credits.runway(session, week_end)
    drift = (
        await drift_digest.lines(
            session, week_start, week_end, review_on=settings.costmap_deploy_review
        )
        if settings.deploy_enabled(tenant_id)
        else []
    )
    return Digest(
        workspace=tenant.name,
        week_start=week_start,
        week_end=week_end,
        data_through=min(span[1], week_end),
        spend=round(sum(s.amount for s in this_week.values()), 2),
        previous=round(sum(s.amount for s in last_week.values()), 2),
        changes=changes[:TOP_CHANGES],
        recommendations=await recommendations.period(session, start, start + timedelta(days=7)),
        budgets=await budgets.active_budgets(session, week_end + timedelta(days=1)),
        anomalies=await anomalies.period(session, week_start, week_end),
        credits=runway,
        month_changes=await what_changed.what_changed(session, week_end),
        providers=tuple(await naming.workspace_providers(session)),
        drift=tuple(drift),
        spend_days=add_days(this_days.values()) or {},
        previous_days=add_days(last_days.values()) or {},
        cliff=await cliffs.cliff(session, week_end, runway),
    )


def _days(d: Digest) -> str:
    return f"{d.week_start:%d %b} to {d.week_end:%d %b %Y}"


def render(d: Digest, app_url: str, words: fx_view.Wording | None = None) -> tuple[str, str, str]:
    """Subject, text and HTML, in the currency of ``words`` (USD without)."""
    app = app_url.rstrip("/")
    m = amounts(d, words)
    pct = d.change_percent
    changed = round(d.spend - d.previous, 2) != 0
    trend = (
        "" if pct is None else f" ({what_changed.percent_change(pct, changed)} on the week before)"
    )
    subject = f"Your {naming.clouds(d.providers)} week: {m.days(d.spend_days)} spent{trend}"
    sections: list[tuple[str, list[str], str]] = []

    spend = [f"Spent {m.days(d.spend_days)}, against {m.days(d.previous_days)} the week before."]
    if d.data_through < d.week_end:
        spend.append(f"Bills so far cover up to {d.data_through:%a %d %b}.")
    spend += [
        f"{c.service_name}: {m.change(c.this_days, c.last_days)} (now {m.days(c.this_days)})"
        for c in d.changes
    ]
    month = what_changed.headline(
        d.month_changes, d.money, lambda c: m.change(c.days, c.previous_days)[1:]
    )
    if month:
        spend.append(f"This month so far: {month}")
    sections.append(("Spend", spend, f"{app}/costs"))

    r = d.recommendations
    recs = [
        f"{r.open_count} open, worth {m.latest(r.open_savings_usd_month)} a month"
        + (f"; {r.new_count} new this week." if r.new_count else ".")
    ]
    recs += [
        f"{t.title}: {m.latest(t.savings_usd_month)} a month, {t.risk_level} risk, effort "
        f"{t.effort}{' (new)' if t.new else ''}"
        for t in r.top
    ]
    if r.done_count:
        recs.append(
            f"Marked done this week: {r.done_count}, saving {m.latest(r.done_savings_usd_month)}"
            " a month."
        )
    if r.verified_count:
        recs.append(
            f"Verified in {naming.where(d.providers)} this week: {r.verified_count}, saving "
            f"{m.latest(r.realised_usd_month)} a month."
        )
    sections.append(("Recommendations", recs, f"{app}/recommendations"))

    if d.budgets:
        lines = []
        for b in d.budgets:
            ev = b.evaluation
            line = f"{b.name} ({b.currency} {b.amount:,.0f}): {BUDGET_STATUS[ev.status]}"
            if ev.actual_percent is not None:
                line += f", {ev.actual_percent:.0f}% spent"
            if ev.forecast_percent is not None:
                line += f", forecast {ev.forecast_percent:.0f}%"
            lines.append(line)
        sections.append(("Budgets this month", lines, f"{app}/budgets"))

    a = d.anomalies
    if a.count or a.open_count:
        lines = []
        if a.count:
            days = "day" if a.count == 1 else "days"
            lines.append(f"{a.count} unusual {days}, {m.days(a.impact_days)} above normal.")
        if a.open_count:
            lines.append(f"{a.open_count} still open.")
        sections.append(("Anomalies", lines, f"{app}/anomalies"))

    if d.drift:
        # A monthly saving: the reader's currency at today's rate, from the exact Decimal,
        # rounded once, half to even, to the minor unit (review B1; drift N3).
        lines = [
            DRIFT_CHECKING.format(application=x.application)
            if x.saving_usd is None
            else DRIFT_SAVING.format(application=x.application, amount=m.latest(x.saving_usd))
            for x in d.drift
        ]
        sections.append((DRIFT_TITLE, lines, f"{app}/applications"))

    c = d.cliff
    month_bill = c is not None and c.bill is not None and c.month is not None
    # One figure for the bill without credits (review 7): the first full month's forecast when
    # there is one, not also 30 days of the spend before credits.
    runway = credits.describe(d.credits, m.latest, with_bill=not month_bill)
    if runway:
        lines = [runway]
        if c is not None and c.bill is not None and c.month is not None:
            lines.append(
                f"The first full month without credits, {c.month:%B %Y}, is likely to cost about "
                f"{m.latest(c.bill.exact_amounts()[0])}."
            )
        sections.append((naming.credits_title(d.providers), lines, f"{app}/costs"))
    summary = None if d.cliff is None else cliffs.cut_summary(d.cliff, m.latest)
    if d.cliff is not None and summary is not None:
        # PRD v2 CRD AC4: until the weekly review (REV) is built, the digest carries the list.
        cut_list = cliffs.cut_items(d.cliff, m.latest)
        sections.append((cliffs.CUT_TITLE, [summary, *cut_list], f"{app}/recommendations"))

    settings_link = f"{app}/settings"
    basis = fx_view.footer(words)
    footer = (
        f"{basis} You get this weekly digest as a member of {d.workspace} on Cloudoptics. "
        "Turn it off under Settings, Email notifications"
    )
    text_lines = [f"{d.workspace}: {_days(d)}", ""]
    for title, lines, link in sections:
        text_lines += [title, *[f"- {line}" for line in lines], f"  {link}", ""]
    text_lines += [f"{footer}: {settings_link}"]
    body = f"<p><strong>{html.escape(d.workspace)}</strong>: {html.escape(_days(d))}</p>"
    for title, lines, link in sections:
        items = "".join(f"<li>{html.escape(line)}</li>" for line in lines)
        body += (
            f"<h3>{html.escape(title)}</h3><ul>{items}</ul>"
            f'<p><a href="{html.escape(link)}">Open {html.escape(title.lower())}</a></p>'
        )
    body += (
        f'<p><small>{html.escape(footer)}: <a href="{html.escape(settings_link)}">'
        "notification settings</a>.</small></p>"
    )
    return subject, "\n".join(text_lines), body


def dedupe_key(week_start: date, email: str) -> str:
    return f"digest:{week_start.isoformat()}:{email}"


KIND = "weekly_digest"
TAG = "weekly-digest"
# The week's lines that are sent, being sent or skipped: a ``failed`` one is tried again.
DONE = text(
    "SELECT dedupe_key FROM notification WHERE dedupe_key LIKE :prefix AND status <> 'failed'"
)


@dataclass(frozen=True)
class Planned:
    """One run's work: the week, and each person still waiting with their email's subject,
    text and HTML (in their own currency)."""

    week_start: date
    outgoing: list[tuple[preferences.Recipient, tuple[str, str, str]]]


async def plan(session: AsyncSession, tenant_id: uuid.UUID, now: datetime) -> Planned | None:
    """This week's digest and who still waits for it, inside a tenant-scoped transaction. None
    when it is not due, nobody waits, or there are no bills for the week."""
    tz_name = (
        await session.execute(text("SELECT time_zone FROM tenant WHERE id = :t"), {"t": tenant_id})
    ).scalar_one()
    week_start = due(now, zone(tz_name))
    if week_start is None:
        return None
    week = week_start.isoformat()
    await once.stuck(session, tenant_id, f"digest:{week}:%", "weekly digest", f"the week of {week}")
    people = await preferences.recipients(
        session, tenant_id, "weekly_digest", ("admin", "member", "viewer")
    )
    if not people:
        return None
    done = {r.dedupe_key for r in await session.execute(DONE, {"prefix": f"digest:{week}:%"})}
    waiting = [p for p in people if dedupe_key(week_start, p.email) not in done]
    if not waiting:
        return None
    digest = await build(session, tenant_id, week_start)
    if digest is None:
        return None
    renders: dict[str, tuple[str, str, str]] = {}
    for person in waiting:
        # Each reader's own currency (CUR AC5); one render per currency.
        if person.currency not in renders:
            words = await fx_view.wording(
                session,
                tenant_id,
                fx_view.as_view_currency(person.currency),
                digest.first_day,
                digest.week_end,
                now.date(),
            )
            renders[person.currency] = render(digest, get_settings().app_url, words)
    return Planned(week_start, [(p, renders[p.currency]) for p in waiting])


async def send_due(tenant_id: uuid.UUID, now: datetime) -> int:
    """Send this week's digest to everyone still waiting for it (the job). Returns emails sent.

    One transaction reads who waits and makes the digest. Then, one person at a time
    (``once.send``): a short transaction claims their line, the email goes with no connection
    held, and another writes the outcome. A run that stops loses at most the email in flight,
    whose line stays ``sending``. One person's error is logged (its type and the workspace) and
    the run goes on: a claim that failed was rolled back, so the next run tries that person
    again; a line already claimed keeps its status (``sending``: never twice)."""
    async with get_sessionmaker()() as session, session.begin():
        await scope(session, tenant_id=tenant_id)
        planned = await plan(session, tenant_id, now)
    if planned is None:
        return 0
    sent = 0
    for person, (subject, body_text, body_html) in planned.outgoing:
        try:
            result = await once.send(
                tenant_id,
                [once.Line(KIND, dedupe_key(planned.week_start, person.email))],
                [Email([person.email], subject, body_text, body_html, tag=TAG)],
                what="weekly digest",
                ref=f"for tenant {tenant_id}",
                rest_kinds=once.WEEKLY,
            )
        except Exception as exc:  # one person's error never stops the others'
            log.warning(
                "weekly digest for tenant %s: one person's email could not be claimed or "
                "recorded (%s); the others go on, and the next run tries that person again "
                "unless their line is already 'sending'",
                tenant_id,
                type(exc).__name__,
            )
            continue
        sent += result is not None and result.outcome == "sent"
    return sent
