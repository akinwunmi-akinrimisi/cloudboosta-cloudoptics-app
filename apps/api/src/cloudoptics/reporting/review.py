"""The founder weekly review (PRD v2 REV, ADR-038): one page, every Monday, instead of the
weekly digest.

With ``Settings.weekly_review`` on, the hourly ``digest.weekly`` job sends this instead of the
digest (``reporting.jobs.weekly``), from 07:00 on Monday in the workspace's time zone (AC1,
``digest.due``). Off, nothing here runs and the digest goes out as before.

What it says (AC2), each amount in the reader's own currency and rate basis (CUR AC5, AC7):

- spend last week against the week before, over complete days only. The newest bill day of each
  connection is still filling, so the review counts up to the day before the earliest such
  newest day, and compares the same weekdays of the week before (``completeness``). A
  connection whose newest bill day is more than ``LATE_AFTER`` behind the newest of any, or
  more than ``LATE_AFTER`` and a day behind the workspace's date (its export stopped, say),
  holds nobody back: its spend is left out of both weeks, and one line names it and its newest
  bill day, however long ago that was. A connection with no bill of its own is not judged.
  When every connection is late, each is named and nothing is compared;
- the month-end forecast (``trends.forecast.outlook``) as of that same complete day, from the
  same connections: a late one is left out and named there too, so its missing days are never
  counted as no spend;
- the budget alert check (PRD v2 GRD, ADR-026): "not checked" while it is off or could not
  finish, never "missing" or "fine";
- the credits (CRD AC3) and, from 90 days before they run out, the cut list (CRD AC4,
  ``credits.cliff``);
- at most five actions (``LIMIT``), each with its owner, its monthly saving, its risk and its
  steps (AC3), ranked by ``RANKED`` (ADR-038 §3).

Who gets it: the members who get the weekly digest (the same preference, ``weekly_digest``).
Once a week each: the review takes the digest's line in the email log
(``digest:<week start>:<email>``), so a person gets the digest or the review that week, never
both, and never two of either. One person at a time: their line is claimed (``sending``) in a
short transaction that commits, then Postmark is called with no connection held (ADR-029 §8),
then the outcome is written (``notifications.email.attempt``). A worker that stops mid-run so
loses at most the one email in flight. A definite refusal is ``failed`` and tried again at the
next hourly run that Monday. An address Postmark refuses as inactive (406) is ``skipped``: not
tried again that week, nor in later weeks while the person's address is the same. An unknown
outcome (our time limit, a lost connection after the request was written, a 500) stays
``sending``, as does the line of a worker that stopped: it may have been sent, so it is never
sent again (at most once). One person's error is logged and the run goes on to the next
person. Each run on Monday counts the lines still ``sending`` after ``STUCK_AFTER`` and logs a
warning with the count and the workspace (docs/11g RB-12 says what to do).

The first send of a week stores its five actions (``weekly_review``), so the app's review page
shows the same five, each with what happened to it since. Admins and members get a "Mark as
done" and a "Not relevant" link per open action (``review_links``); viewers, who cannot change
recommendations, get none, and in a workspace that requires multi-factor sign-in the links
open the app instead.
"""

from __future__ import annotations

import html
import logging
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any, Literal

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from cloudoptics.credits import cliff as cliffs
from cloudoptics.credits import service as credits
from cloudoptics.fx import shown as fx_shown
from cloudoptics.fx import view as fx_view
from cloudoptics.guardrails import service as guardrails
from cloudoptics.ingestion.queries import ByDay, data_range
from cloudoptics.notifications import preferences
from cloudoptics.notifications.email import Email, Outcome, attempt
from cloudoptics.platform.db import get_sessionmaker, scope
from cloudoptics.platform.ids import uuid7
from cloudoptics.platform.settings import get_settings
from cloudoptics.providers import naming
from cloudoptics.recommendations.queries import OPEN
from cloudoptics.reporting import digest, review_links
from cloudoptics.reporting import review_words as words
from cloudoptics.trends import forecast as forecasts

log = logging.getLogger(__name__)

#: At most this many actions (AC2).
LIMIT = 5
#: A recommendation of a kind (rule) the workspace has marked not relevant ranks at this share
#: of its priority (ADR-038 §4).
NOT_RELEVANT_WEIGHT = Decimal("0.5")
#: Steps shown per action; the rest are on its page.
STEP_LIMIT = 8
KIND = "weekly_review"
TAG = "weekly-review"
#: A connection whose newest bill day is more than this before the newest of any connection, or
#: more than this and a day before the workspace's date (a day's bill comes a day or two
#: late), is left out of the spend and the forecast and named (two days: one provider's bills
#: can come a day later than another's without that).
LATE_AFTER = timedelta(days=2)
#: A line still ``sending`` this long after its claim has an unknown outcome: one send takes at
#: most ``SEND_TIMEOUT_S`` (8 s), so the run that claimed it stopped, or Postmark's answer was
#: unclear.
STUCK_AFTER = timedelta(minutes=15)

ActionState = Literal["open", "done", "not_relevant", "closed"]

# Literal statements only; values are always bound parameters.
TENANT = text("SELECT name, time_zone, mfa_required FROM tenant WHERE id = :t")
# Each connection's newest bill day, for the connections still connected with bills in the two
# weeks compared (a disconnected one sends no more bills: it holds nothing back).
NEWEST_BY_SOURCE = text(
    "SELECT c.id, c.provider, c.provider_account_id AS account, c.account_type, "
    "max(d.usage_date) AS newest "
    "FROM cost_daily d JOIN cloud_connection c ON c.id = d.connection_id "
    "WHERE d.usage_date BETWEEN :first AND :today AND c.status <> 'disconnected' "
    "GROUP BY c.id, c.provider, c.provider_account_id, c.account_type"
)
# The other connections still connected: each one's newest bill day before the two weeks,
# however old (its bills stopped earlier, so it is late). Read from its newest billing period
# through the (connection_id, billing_period) index, so only that month of its own bills is
# read, not the workspace's history. None for a connection with no bill of its own (a member
# account billed through its management account's export, or one whose first bill has not
# come): it has no days to count as no spend, and it is not judged.
NEWEST_BEFORE = text(
    "SELECT c.id, c.provider, c.provider_account_id AS account, c.account_type, n.newest "
    "FROM cloud_connection c CROSS JOIN LATERAL ("
    "SELECT max(d.usage_date) AS newest FROM cost_daily d "
    "WHERE d.connection_id = c.id AND d.usage_date < :first AND d.billing_period = ("
    "SELECT max(p.billing_period) FROM cost_daily p "
    "WHERE p.connection_id = c.id AND p.usage_date < :first)) n "
    "WHERE c.status <> 'disconnected' AND n.newest IS NOT NULL "
    "AND c.id <> ALL(CAST(:recent AS uuid[]))"
)
# Spend by day without tax, as the digest counts it, leaving out the late connections.
SPEND_DAYS = text(
    "SELECT usage_date, sum(effective_cost_usd) AS amount FROM cost_daily "
    "WHERE usage_date BETWEEN :first AND :last AND charge_category <> 'Tax' "
    "AND connection_id <> ALL(CAST(:late AS uuid[])) GROUP BY usage_date"
)
# The ranking (ADR-038 §3): open recommendations with a saving, alternatives left out (they
# would count one resource twice), by the engine's priority (monthly saving x confidence x
# risk x effort weights, PRD FR-REC-04) at half weight for a kind the workspace marked not
# relevant, then by saving, then by id so equal ones always come in the same order.
RANKED = text(
    "SELECT r.id FROM recommendation r WHERE r.status = ANY(:open) AND r.primary_of IS NULL "
    "AND r.savings_usd_month > 0 ORDER BY r.priority_score * CASE WHEN EXISTS (SELECT 1 FROM "
    "recommendation d WHERE d.rule_id = r.rule_id AND d.status = 'dismissed') THEN :weight "
    "ELSE 1 END DESC, r.savings_usd_month DESC, r.id LIMIT :limit"
)
STORED = text("SELECT recommendation_ids FROM weekly_review WHERE week_start = :w")
STORE = text(
    "INSERT INTO weekly_review (tenant_id, week_start, recommendation_ids) "
    "VALUES (:t, :w, CAST(:ids AS uuid[])) ON CONFLICT (tenant_id, week_start) DO NOTHING"
)
ACTIONS = text(
    "SELECT r.id, r.title, r.rule_id, r.provider, r.savings_usd_month, r.risk_level, "
    "r.reversibility, r.fix, r.status, r.assignee_id, "
    "coalesce(u.display_name, u.email::text) AS owner FROM recommendation r "
    "LEFT JOIN app_user u ON u.id = r.assignee_id WHERE r.id = ANY(CAST(:ids AS uuid[]))"
)
DONE = text(
    "SELECT dedupe_key FROM notification WHERE dedupe_key LIKE :prefix AND status <> 'failed'"
)
# One line per person and week in the email log, shared with the digest (its key): claimed
# here, and claimed again only after a failed send.
CLAIM = text(
    "INSERT INTO notification "
    "(id, tenant_id, kind, dedupe_key, recipients, subject, status, error) "
    "VALUES (:id, :t, 'weekly_review', :k, :to, :subject, :status, :error) "
    "ON CONFLICT (tenant_id, dedupe_key) DO UPDATE SET kind = EXCLUDED.kind, "
    "subject = EXCLUDED.subject, status = EXCLUDED.status, error = EXCLUDED.error, "
    "created_at = now() WHERE notification.status = 'failed' RETURNING id"
)
RECORD = text(
    "UPDATE notification SET status = :status, error = :error WHERE id = :id AND status = 'sending'"
)
# This week's lines still being sent long after their claim: their outcome is unknown.
STUCK = text(
    "SELECT count(*) FROM notification WHERE dedupe_key LIKE :prefix AND status = 'sending' "
    "AND created_at < now() - make_interval(mins => :minutes)"
)
#: The start of a line's error when Postmark refused the address itself (406): such lines are
#: ``skipped``, and the review is not sent to that address again (``INACTIVE``).
INACTIVE_NOTE = "inactive recipient"
# An earlier review to this same address was refused as inactive: Postmark keeps an address
# suppressed until someone reactivates it there (docs/11g RB-12 step 6 lifts this).
INACTIVE = text(
    "SELECT 1 FROM notification WHERE kind = 'weekly_review' AND status = 'skipped' "
    "AND recipients = CAST(:to AS text[]) AND error LIKE :note LIMIT 1"
)


@dataclass(frozen=True)
class Action:
    id: uuid.UUID
    title: str
    rule_id: str
    savings_usd_month: Decimal
    risk_level: str
    reversibility: str
    status: str
    assignee_id: uuid.UUID | None
    owner: str | None
    steps: tuple[str, ...]
    console_url: str | None

    @property
    def state(self) -> ActionState:
        if self.status in OPEN:
            return "open"
        if self.status in ("done", "verified", "not_verified"):
            return "done"
        return "not_relevant" if self.status == "dismissed" else "closed"


@dataclass(frozen=True)
class Late:
    """A connection left out of the week's spend: its newest bill day is too far behind."""

    #: "AWS account 123456789012" (``naming.connection_label``).
    label: str
    newest: date


@dataclass(frozen=True)
class Completeness:
    #: The newest day complete for every connection counted; None: no connection is judged, or
    #: every one is late.
    complete: date | None
    late: tuple[Late, ...] = ()
    late_ids: tuple[uuid.UUID, ...] = ()


@dataclass(frozen=True)
class Review:
    workspace: str
    week_start: date
    week_end: date
    #: The last day of last week whose bills are complete; None: none is yet.
    through: date | None
    #: The newest complete bill day of every connection (None: no bills in the two weeks).
    complete: date | None
    spend_days: ByDay
    #: The same weekdays of the week before.
    previous_days: ByDay
    outlook: forecasts.Outlook | None
    #: None: the guardrail check is off for this deployment.
    guardrails: tuple[guardrails.CheckRow, ...] | None
    runway: credits.Runway
    cliff: cliffs.Cliff
    actions: tuple[Action, ...]
    providers: tuple[str, ...] = ("aws",)
    mfa_required: bool = False
    #: Connections whose bills stopped coming: left out of the spend, and named.
    late: tuple[Late, ...] = ()

    @property
    def first_day(self) -> date:
        """The first day whose rate the review needs (the week before)."""
        return self.week_start - timedelta(days=7)


def steps_of(fix: Mapping[str, Any]) -> tuple[tuple[str, ...], str | None]:
    """The exact steps (AC3): the console clicks, then the checklist (a Savings Plan's figures);
    with neither, the commands. And the console page's link, if the rule gives one."""
    console = fix.get("console")
    console = console if isinstance(console, Mapping) else {}
    lines = [s for s in console.get("steps") or [] if isinstance(s, str) and s.strip()]
    lines += [s for s in fix.get("checklist") or [] if isinstance(s, str) and s.strip()]
    if not lines:
        lines = [
            f"Run this command: {s}"
            for s in fix.get("steps") or []
            if isinstance(s, str) and s.strip()
        ]
    url = console.get("url")
    link = url if isinstance(url, str) and url.startswith("https://") else None
    return tuple(lines), link


async def ranked(session: AsyncSession, limit: int = LIMIT) -> list[uuid.UUID]:
    """The open recommendations the review asks for, best first (ADR-038 §3, §4)."""
    rows = await session.execute(
        RANKED, {"open": list(OPEN), "weight": NOT_RELEVANT_WEIGHT, "limit": limit}
    )
    return list(rows.scalars())


async def selection(
    session: AsyncSession, tenant_id: uuid.UUID, week_start: date, *, store: bool
) -> list[uuid.UUID]:
    """The week's actions: the stored ones once a review of the week went out, else the ranking
    now. ``store``: keep the ranking as the week's (the first send of the week); a review made
    at the same time keeps whichever was stored first."""
    stored = (await session.execute(STORED, {"w": week_start})).scalar_one_or_none()
    if stored is not None:
        return list(stored)
    ids = await ranked(session)
    if not store:
        return ids
    await session.execute(STORE, {"t": tenant_id, "w": week_start, "ids": ids})
    return list((await session.execute(STORED, {"w": week_start})).scalar_one())


async def _actions(session: AsyncSession, ids: Sequence[uuid.UUID]) -> tuple[Action, ...]:
    rows = {r.id: r for r in await session.execute(ACTIONS, {"ids": list(ids)})}
    out = []
    for rid in ids:
        r = rows.get(rid)
        if r is None:  # deleted with its connection's data since
            continue
        steps, link = steps_of(r.fix or {})
        out.append(
            Action(
                id=r.id,
                title=r.title,
                rule_id=r.rule_id,
                savings_usd_month=Decimal(r.savings_usd_month or 0),
                risk_level=r.risk_level,
                reversibility=r.reversibility,
                status=r.status,
                assignee_id=r.assignee_id,
                owner=r.owner,
                steps=steps,
                console_url=link,
            )
        )
    return tuple(out)


async def _spend(
    session: AsyncSession, first: date, last: date, late: Sequence[uuid.UUID]
) -> ByDay:
    rows = await session.execute(SPEND_DAYS, {"first": first, "last": last, "late": list(late)})
    return {r.usage_date: Decimal(r.amount) for r in rows}


async def completeness(session: AsyncSession, first: date, today: date) -> Completeness:
    """Which bill days are complete, connection by connection, for every connection still
    connected that has bills of its own. Each connection's newest day is still filling. A
    connection whose newest day is more than ``LATE_AFTER`` before the newest of any, or more
    than ``LATE_AFTER`` and a day before ``today`` (the bills of the day before come a day or
    two late), is late: it is named and left out, of the spend and of the forecast. So is one
    whose bills stopped before ``first`` (``NEWEST_BEFORE``), however long ago. The others are
    complete up to the day before the earliest of their newest days; when every connection is
    late, no day is."""
    recent = list(await session.execute(NEWEST_BY_SOURCE, {"first": first, "today": today}))
    before = await session.execute(
        NEWEST_BEFORE, {"first": first, "recent": [r.id for r in recent]}
    )
    rows = recent + list(before)
    if not rows:
        return Completeness(None)
    cutoff = max(max(r.newest for r in rows) - LATE_AFTER, today - LATE_AFTER - timedelta(days=1))
    late = sorted((r for r in rows if r.newest < cutoff), key=lambda r: (r.newest, r.id))
    current = [r for r in rows if r.newest >= cutoff]
    return Completeness(
        min(r.newest for r in current) - timedelta(days=1) if current else None,
        tuple(
            Late(naming.connection_label(r.provider, r.account, r.account_type), r.newest)
            for r in late
        ),
        tuple(r.id for r in late),
    )


async def build(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    week_start: date,
    today: date,
    now: datetime,
    action_ids: Sequence[uuid.UUID],
) -> Review | None:
    """The review of the week starting ``week_start`` as of ``today`` (the workspace's date);
    None without bills for that week (as the digest). Inside a tenant-scoped transaction."""
    week_end = week_start + timedelta(days=6)
    span = await data_range(session, today)
    if span is None or span[1] < week_start:
        return None
    tenant = (await session.execute(TENANT, {"t": tenant_id})).one()
    known = await completeness(session, week_start - timedelta(days=7), today)
    complete = known.complete
    through = None if complete is None or complete < week_start else min(complete, week_end)
    spend: ByDay = {}
    previous: ByDay = {}
    if through is not None:
        spend = await _spend(session, week_start, through, known.late_ids)
        week = timedelta(days=7)
        previous = await _spend(session, week_start - week, through - week, known.late_ids)
    outlook = (
        None
        if complete is None
        else await forecasts.outlook(session, tenant_id, complete, leave_out=known.late_ids)
    )
    checks = (
        tuple(await guardrails.checks(session, now)) if get_settings().guardrail_check else None
    )
    runway = await credits.runway(session, today)
    return Review(
        workspace=tenant.name,
        week_start=week_start,
        week_end=week_end,
        through=through,
        complete=complete,
        spend_days=spend,
        previous_days=previous,
        outlook=outlook,
        guardrails=checks,
        runway=runway,
        cliff=await cliffs.cliff(session, today, runway),
        actions=await _actions(session, action_ids),
        providers=tuple(await naming.workspace_providers(session)),
        mfa_required=bool(tenant.mfa_required),
        late=known.late,
    )


# The words ----------------------------------------------------------------------------------


@dataclass(frozen=True)
class Section:
    title: str
    lines: list[str]
    #: The app page that shows more, and the link's words.
    path: str
    link: str


@dataclass(frozen=True)
class ActionText:
    id: uuid.UUID
    title: str
    saving: str
    risk: str
    owner: str
    assignee_id: uuid.UUID | None
    steps: list[str]
    console_url: str | None
    state: ActionState
    #: What happened to it since the review was made; None while it is open.
    done_text: str | None


@dataclass(frozen=True)
class Written:
    """The review in one reader's words and currency: what the email and the app show."""

    heading: str
    intro: str
    sections: list[Section]
    actions_title: str
    actions: list[ActionText]
    terms: list[words.Term]
    #: The currency line every email with money ends with (S3).
    basis: str
    subject: str = ""

    def all_text(self) -> str:
        parts = [self.heading, self.intro, self.actions_title, self.basis]
        for s in self.sections:
            parts += [s.title, *s.lines, s.link]
        for a in self.actions:
            parts += [a.title, a.saving, a.risk, a.owner, *a.steps, a.done_text or ""]
        return "\n".join(parts)


def _day(d: date) -> str:
    return f"{d:%a} {d.day} {d:%b}"


def _span(first: date, last: date) -> str:
    return f"{first.day} {first:%b} to {last.day} {last:%b %Y}"


def _things(n: int) -> str:
    return "nothing to do" if n == 0 else f"{n} thing{'s' if n > 1 else ''} to do"


def late_lines(r: Review, line: str = words.SPEND_LATE) -> list[str]:
    """One line per late connection, with its newest bill day (and the year when it is not the
    week's: a connection's bills can have stopped long before)."""
    return [
        line.format(
            account=x.label,
            day=_day(x.newest)
            if x.newest.year == r.week_end.year
            else f"{_day(x.newest)} {x.newest.year}",
        )
        for x in r.late
    ]


def all_late(r: Review) -> bool:
    """Every connection judged is late: no day is complete."""
    return bool(r.late) and r.complete is None


def spend_lines(r: Review, shower: fx_shown.Shower) -> list[str]:
    if r.through is None:
        first = words.SPEND_ALL_LATE if all_late(r) else words.SPEND_NONE_COMPLETE
        return [first, *late_lines(r)]
    now = shower.days(r.spend_days).words()
    before = shower.days(r.previous_days).words()
    whole = r.through == r.week_end
    when = "last week" if whole else f"from {_day(r.week_start)} to {_day(r.through)}"
    same = "the week before" if whole else "on the same days the week before"
    lines = [f"Spent {now} {when}, against {before} {same}."]
    total = sum(r.spend_days.values(), Decimal(0))
    previous = sum(r.previous_days.values(), Decimal(0))
    if previous < Decimal("0.005"):
        lines.append(words.SPEND_NOTHING_BEFORE)
    else:
        change = shower.days(r.spend_days, r.previous_days)
        percent = round(100 * (total - previous) / previous)
        if change.amount == 0:
            lines.append("That is the same as the week before.")
        else:
            more = "more" if change.amount > 0 else "less"
            lines.append(f"That is {change.words(signed=False)} {more} ({percent:+}%).")
    if not whole:
        lines.append(
            f"Bills from {_day(r.through + timedelta(days=1))} are not complete yet, so they are "
            "not counted."
        )
    lines += late_lines(r)
    lines.append(words.SPEND_NO_TAX)
    return lines


def forecast_lines(r: Review, latest: Callable[[Decimal | float], str]) -> list[str]:
    """The month-end forecast from the connections that are up to date; each late one named."""
    late = late_lines(r, words.FORECAST_LATE)
    o = r.outlook
    if o is None or o.month_end is None or o.month_end_month is None:
        return [words.FORECAST_ALL_LATE if all_late(r) else words.FORECAST_NONE, *late]
    line = f"{o.month_end_month:%B %Y} is likely to end at about {latest(o.month_end.amount)}"
    if o.month_end_range is not None:
        low, high = o.month_end_range
        line += f" (most likely between {latest(low)} and {latest(high)})"
    through = _day(o.data_through or r.week_end)
    return [f"{line}, counting complete days of bills up to {through}.", *late]


#: Why a budget alert check did not finish, in a few words (the Overview says more;
#: apps/web pages/Guardrails.tsx ``couldntCheckText``).
GUARDRAIL_REASONS = {
    "access_denied": "AWS refused to let Cloudoptics read the budgets.",
    "throttled": "AWS asked Cloudoptics to slow down; it checks again tomorrow.",
    "template_too_old": "No budget alert found, and Cloudoptics can't read budget actions yet.",
    "too_many_budgets": "There are more than 100 budgets; Cloudoptics read the first 100.",
    "budgets_elsewhere": "A budget set for it elsewhere in your organisation can't be seen "
    "from here.",
    "org_unreadable": "No budget alert found here, but one set elsewhere in your organisation "
    "can't be ruled out.",
    "budget_unhealthy": "AWS marks the budget with the alert as unhealthy, so it may not send.",
    "budget_list_not_found": "AWS didn't return the list of budgets.",
    "action_type_unknown": "A budget action of a kind Cloudoptics doesn't know was found.",
    "not_connected": "The connection to this account is not working.",
    "not_checked_yet": "Cloudoptics hasn't read this account's budgets yet.",
    "stale": "The last check is more than two days old.",
}


def guardrail_lines(r: Review) -> list[str]:
    if r.guardrails is None:
        return [words.GUARDRAIL_OFF]
    if not r.guardrails:
        return [words.GUARDRAIL_NO_AWS]
    lines = []
    for c in r.guardrails:
        who = f"AWS account {c.account_id}" if c.account_id else "An AWS account"
        if c.status == "ok":
            what = "a budget action" if c.reason == "action" else "a budget alert"
            lines.append(f"{who}: {what} is set up.")
        elif c.status == "missing":
            lines.append(f"{who}: no budget alert found.")
        else:
            why = GUARDRAIL_REASONS.get(c.reason, "The check could not finish.")
            lines.append(f"{who}: not checked. {why}")
    return [*lines, words.GUARDRAIL_MORE]


def credit_lines(r: Review, latest: Callable[[Decimal | float], str]) -> list[str]:
    c = r.cliff
    month_bill = c.bill is not None and c.month is not None
    line = credits.describe(r.runway, latest, with_bill=not month_bill)
    if line is None:
        return [words.CREDITS_NONE]
    lines = [line]
    if c.bill is not None and c.month is not None:
        lines.append(
            f"The first full month without credits, {c.month:%B %Y}, is likely to cost about "
            f"{latest(c.bill.exact_amounts()[0])}."
        )
    return lines


def cut_lines(r: Review, latest: Callable[[Decimal | float], str]) -> list[str] | None:
    """PRD v2 CRD AC4: from 90 days before the credits run out, what to cut first."""
    summary = cliffs.cut_summary(r.cliff, latest)
    if summary is None:
        return None
    items = [f"{s.title}: about {latest(s.savings_usd_month)} a month." for s in r.cliff.cuts or []]
    return [words.CUT_INTRO + summary, *items]


def action_text(a: Action, latest: Callable[[Decimal | float], str]) -> ActionText:
    steps = list(a.steps[:STEP_LIMIT])
    if len(a.steps) > STEP_LIMIT:
        steps.append(words.STEPS_MORE)
    return ActionText(
        id=a.id,
        title=a.title,
        saving=f"Saves about {latest(a.savings_usd_month)} a month.",
        risk=f"Risk: {a.risk_level}. {words.UNDO.get(a.reversibility, '')}".strip(),
        owner=f"Owner: {a.owner}." if a.owner else words.OWNER_NONE,
        assignee_id=a.assignee_id,
        steps=steps or [words.STEPS_NONE],
        console_url=a.console_url,
        state=a.state,
        done_text=None if a.state == "open" else words.STATE[a.state],
    )


def write(r: Review, wording: fx_view.Wording | None) -> Written:
    """The review in ``wording``'s currency (USD without)."""
    shower = fx_shown.USD_SHOWER if wording is None else wording.shower

    def latest(usd: Decimal | float) -> str:
        return shower.latest(usd).words()

    sections = [
        Section(words.SPEND_TITLE, spend_lines(r, shower), "/costs", "Open the Costs page"),
        Section(words.FORECAST_TITLE, forecast_lines(r, latest), "/costs", "Open the Costs page"),
        Section(words.GUARDRAIL_TITLE, guardrail_lines(r), "/overview", "Open the Overview"),
        Section(
            naming.credits_title(r.providers),
            credit_lines(r, latest),
            "/costs",
            "Open the Costs page",
        ),
    ]
    cuts = cut_lines(r, latest)
    if cuts is not None:
        sections.append(Section(cliffs.CUT_TITLE, cuts, "/recommendations", "Open the list"))
    actions = [action_text(a, latest) for a in r.actions]
    things = _things(len(actions))
    written = Written(
        heading=f"Weekly review for {r.workspace}: {_span(r.week_start, r.week_end)}",
        intro=words.INTRO,
        sections=sections,
        actions_title=f"{things[0].upper()}{things[1:]} this week",
        actions=actions,
        terms=[],
        basis=fx_view.footer(wording),
        subject=f"Your weekly review for {r.workspace}: {things}",
    )
    # The buttons and links say "Mark as done" and "Not relevant": always explained.
    every = "\n".join(
        [written.all_text(), words.LINK_DONE, words.LINK_NOT_RELEVANT, words.ACTIONS_NONE]
    )
    return Written(**{**written.__dict__, "terms": words.used(every)})


# The email ----------------------------------------------------------------------------------


@dataclass(frozen=True)
class Links:
    done: str
    not_relevant: str


def render(
    w: Written,
    workspace: str,
    app_url: str,
    *,
    links: Mapping[uuid.UUID, Links] | None,
    can_act: bool,
) -> tuple[str, str, str]:
    """Subject, text and HTML. ``links``: each open action's one-click links (admins and
    members); ``can_act`` without links: they mark it in the app (a workspace that requires
    multi-factor sign-in)."""
    app = app_url.rstrip("/")
    esc = html.escape
    text_lines = [w.heading, w.intro, ""]
    body = f"<h1>{esc(w.heading)}</h1><p>{esc(w.intro)}</p>"
    for s in w.sections:
        text_lines += [s.title, *[f"- {line}" for line in s.lines], f"  {s.link}: {app}{s.path}"]
        text_lines.append("")
        lines = "".join(f"<li>{esc(line)}</li>" for line in s.lines)
        body += (
            f"<h2>{esc(s.title)}</h2><ul>{lines}</ul>"
            f'<p><a href="{esc(app + s.path)}">{esc(s.link)}</a></p>'
        )
    text_lines.append(w.actions_title)
    body += f"<h2>{esc(w.actions_title)}</h2>"
    if not w.actions:
        text_lines.append(f"- {words.ACTIONS_NONE}")
        body += f"<p>{esc(words.ACTIONS_NONE)}</p>"
    elif not can_act:
        text_lines.append(words.VIEWER_NOTE)
        body += f"<p>{esc(words.VIEWER_NOTE)}</p>"
    items = []
    for n, a in enumerate(w.actions, 1):
        page = f"{app}/recommendations/{a.id}"
        anchors: list[tuple[str, str]] = []
        owner = a.owner
        if a.state == "open":
            mine = None if links is None else links.get(a.id)
            if mine is not None:
                anchors += [
                    (words.LINK_DONE, mine.done),
                    (words.LINK_NOT_RELEVANT, mine.not_relevant),
                ]
            elif can_act:
                anchors.append((words.LINK_MARK_IN_APP, f"{app}/review"))
            if a.assignee_id is None and can_act:
                anchors.append((words.LINK_CHOOSE_OWNER, page))
        anchors.append((words.LINK_OPEN, page))
        if a.console_url:
            anchors.append((words.LINK_CONSOLE, a.console_url))
        facts = [a.done_text] if a.done_text else [a.saving, a.risk, owner]
        text_lines += [f"{n}. {a.title}", *[f"   {f}" for f in facts if f]]
        if a.state == "open":
            text_lines += [f"   {words.STEPS_TITLE}"]
            text_lines += [f"     {i}) {step}" for i, step in enumerate(a.steps, 1)]
        text_lines += [f"   {label}: {url}" for label, url in anchors]
        steps = (
            f"<p>{esc(words.STEPS_TITLE)}</p><ol>"
            + "".join(f"<li>{esc(step)}</li>" for step in a.steps)
            + "</ol>"
            if a.state == "open"
            else ""
        )
        links_html = " · ".join(f'<a href="{esc(url)}">{esc(label)}</a>' for label, url in anchors)
        items.append(
            f"<li><h3>{esc(a.title)}</h3>"
            + "".join(f"<p>{esc(f)}</p>" for f in facts if f)
            + steps
            + f"<p>{links_html}</p></li>"
        )
    if items:
        body += f"<ol>{''.join(items)}</ol>"
    text_lines.append("")
    if w.terms:
        text_lines += [words.WORDS_TITLE, *[f"- {words.explain(t)}" for t in w.terms], ""]
        body += f"<h2>{esc(words.WORDS_TITLE)}</h2><ul>" + "".join(
            f"<li><strong>{esc(t.name)}</strong>: {esc(t.meaning)}</li>" for t in w.terms
        ) + "</ul>"  # fmt: skip
    footer = f"{w.basis} {words.FOOTER.format(workspace=workspace)}"
    settings_link = f"{app}/settings"
    text_lines.append(f"{footer}: {settings_link}")
    body += (
        f'<p><small>{esc(footer)}: <a href="{esc(settings_link)}">'
        f"{esc(words.LINK_SETTINGS)}</a>.</small></p>"
    )
    return w.subject, "\n".join(text_lines), body


# Sending ------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Outgoing:
    notification_id: uuid.UUID
    email: Email


@dataclass
class _Readers:
    """One wording per currency for the email's amounts (CUR AC5)."""

    review: Review
    tenant_id: uuid.UUID
    today: date
    written: dict[str, Written] = field(default_factory=dict)

    async def get(self, session: AsyncSession, currency: str) -> Written:
        if currency not in self.written:
            wording = await fx_view.wording(
                session,
                self.tenant_id,
                fx_view.as_view_currency(currency),
                self.review.first_day,
                self.review.week_end,
                self.today,
            )
            self.written[currency] = write(self.review, wording)
        return self.written[currency]


def dedupe_key(week_start: date, email: str) -> str:
    """The digest's key: one weekly email per person, the digest or the review."""
    return digest.dedupe_key(week_start, email)


@dataclass(frozen=True)
class Plan:
    """One run's work: the week's review, and who still waits for it (each with whether they
    may act on it: admins and members)."""

    week_start: date
    review: Review
    waiting: list[tuple[preferences.Recipient, bool]]
    readers: _Readers


async def stuck(session: AsyncSession, tenant_id: uuid.UUID, week_start: date) -> int:
    """Say how many of the week's lines are still ``sending`` after ``STUCK_AFTER``: their
    outcome is unknown, so they are not sent again. A warning with the count and the workspace
    only (no address), for the worker log (docs/11g RB-12)."""
    count = int(
        (
            await session.execute(
                STUCK,
                {
                    "prefix": f"digest:{week_start.isoformat()}:%",
                    "minutes": int(STUCK_AFTER.total_seconds() // 60),
                },
            )
        ).scalar_one()
    )
    if count:
        log.warning(
            "weekly review for tenant %s: %d email%s of the week of %s still 'sending' after %d "
            "minutes: the outcome is unknown, so not sent again (docs/11g RB-12)",
            tenant_id,
            count,
            "" if count == 1 else "s",
            week_start.isoformat(),
            int(STUCK_AFTER.total_seconds() // 60),
        )
    return count


async def plan(session: AsyncSession, tenant_id: uuid.UUID, now: datetime) -> Plan | None:
    """This week's review and who still waits for it (the first transaction of ``send_due``);
    the first run of the week stores its actions. None when not due, or nobody waits, or there
    are no bills for the week."""
    tenant = (await session.execute(TENANT, {"t": tenant_id})).one()
    tz = digest.zone(tenant.time_zone)
    week_start = digest.due(now, tz)
    if week_start is None:
        return None
    await stuck(session, tenant_id, week_start)
    acting = await preferences.recipients(session, tenant_id, "weekly_digest", ("admin", "member"))
    reading = await preferences.recipients(session, tenant_id, "weekly_digest", ("viewer",))
    done = {
        r.dedupe_key
        for r in await session.execute(DONE, {"prefix": f"digest:{week_start.isoformat()}:%"})
    }
    waiting = [(p, True) for p in acting] + [(p, False) for p in reading]
    waiting = [(p, act) for p, act in waiting if dedupe_key(week_start, p.email) not in done]
    if not waiting:
        return None
    today = now.astimezone(tz).date()
    span = await data_range(session, today)
    if span is None or span[1] < week_start:
        return None  # no bills for the week: no review, and no week's actions stored
    ids = await selection(session, tenant_id, week_start, store=True)
    review = await build(session, tenant_id, week_start, today, now, ids)
    if review is None:
        return None
    return Plan(week_start, review, waiting, _Readers(review, tenant_id, now.date()))


async def claim(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    due: Plan,
    person: preferences.Recipient,
    can_act: bool,
) -> Outgoing | None:
    """Claim one person's line for the week and make their email, with their links (a short
    transaction of its own). None when their line is sent, being sent, or claimed by another
    run since ``plan`` read the log."""
    review = due.review
    written = await due.readers.get(session, person.currency)
    inactive = (
        await session.execute(INACTIVE, {"to": [person.email], "note": f"{INACTIVE_NOTE}:%"})
    ).first() is not None
    claimed = (
        await session.execute(
            CLAIM,
            {
                "id": uuid7(),
                "t": tenant_id,
                "k": dedupe_key(due.week_start, person.email),
                "to": [person.email],
                "subject": written.subject,
                # Postmark refused this address before: the week's line says so, and no email.
                "status": "skipped" if inactive else "sending",
                "error": f"{INACTIVE_NOTE}: Postmark refused this address before"
                if inactive
                else None,
            },
        )
    ).scalar_one_or_none()
    if claimed is None or inactive:
        return None
    links: dict[uuid.UUID, Links] | None = None
    if can_act and not review.mfa_required:
        app_url = get_settings().app_url
        links = {}
        for a in review.actions:
            if a.state != "open":
                continue
            done_token = await review_links.new_link(
                session, tenant_id, person.user_id, a.id, "done", due.week_start
            )
            not_token = await review_links.new_link(
                session, tenant_id, person.user_id, a.id, "not_relevant", due.week_start
            )
            links[a.id] = Links(
                review_links.url(app_url, done_token), review_links.url(app_url, not_token)
            )
    subject, body_text, body_html = render(
        written, review.workspace, get_settings().app_url, links=links, can_act=can_act
    )
    return Outgoing(
        claimed,
        Email([person.email], subject, body_text, body_html, tag=TAG, links_untracked=True),
    )


#: The line's status after each outcome: an unknown one stays ``sending`` (never sent again);
#: an inactive address is ``skipped`` (never tried again, ``INACTIVE``).
STATUS_AFTER: dict[Outcome, str] = {
    "sent": "sent",
    "failed": "failed",
    "inactive": "skipped",
    "unknown": "sending",
}
NOTE_AFTER: dict[Outcome, str] = {"unknown": "outcome unknown", "inactive": INACTIVE_NOTE}


async def send_due(tenant_id: uuid.UUID, now: datetime) -> int:
    """Send this week's review to everyone still waiting for it (the job). Returns emails sent.

    One transaction reads who waits and makes the review. Then, one person at a time: a short
    transaction claims their line and makes their email; the email goes out with no connection
    held; a third writes the outcome (ADR-029 §8). A run that stops loses at most the email in
    flight, whose line stays ``sending``. One person's error is logged (its type and the
    workspace) and the run goes on: a claim that failed was rolled back, so the next run tries
    that person again; a line already claimed keeps its status (``sending``: never twice).
    """
    maker = get_sessionmaker()
    async with maker() as session, session.begin():
        await scope(session, tenant_id=tenant_id)
        due = await plan(session, tenant_id, now)
    if due is None:
        return 0
    sent = 0
    for person, can_act in due.waiting:
        try:
            sent += await _send_one(maker, tenant_id, due, person, can_act) == "sent"
        except Exception as exc:  # one person's error never stops the others'
            log.warning(
                "weekly review for tenant %s: one person's email could not be made or "
                "recorded (%s); the others go on, and the next run tries that person again "
                "unless their line is already 'sending'",
                tenant_id,
                type(exc).__name__,
            )
    return sent


async def _send_one(
    maker: Any,
    tenant_id: uuid.UUID,
    due: Plan,
    person: preferences.Recipient,
    can_act: bool,
) -> Outcome | None:
    """One person: claim (a transaction), send (no connection held), record (another)."""
    async with maker() as session, session.begin():
        await scope(session, tenant_id=tenant_id)
        outgoing = await claim(session, tenant_id, due, person, can_act)
    if outgoing is None:
        return None
    outcome, error = await attempt(
        outgoing.email, what="weekly review", ref=f"for tenant {tenant_id}"
    )
    note = NOTE_AFTER.get(outcome)
    async with maker() as session, session.begin():
        await scope(session, tenant_id=tenant_id)
        await session.execute(
            RECORD,
            {
                "id": outgoing.notification_id,
                "status": STATUS_AFTER[outcome],
                "error": f"{note}: {error}" if note else error,
            },
        )
    return outcome


async def latest(
    session: AsyncSession, tenant_id: uuid.UUID, now: datetime, today: date | None = None
) -> Review | None:
    """The review of the last full week for the app (AC2: the same page as the email): the
    stored actions once the week's review went out, else the ranking now (not stored: a page
    view decides nothing). ``today``: the workspace's date (default: now in its time zone).
    None without bills for that week."""
    if today is None:
        tz_name = (await session.execute(TENANT, {"t": tenant_id})).one().time_zone
        today = now.astimezone(digest.zone(tz_name)).date()
    week_start = digest.week_before(today)
    ids = await selection(session, tenant_id, week_start, store=False)
    return await build(session, tenant_id, week_start, today, now, ids)
