"""Credits alerts at 90, 30 and 7 days before the run-out date, to workspace admins (PRD v2 CRD
AC5; ADR-030 §6). An optional email (PRD v1 FR-NOT-02, 03, 06): kind ``credits_alert``, on by
default, read through the notification preferences like the others, and each one says how to
turn it off.

State: ``credit_alert`` (migration 0083), one row per threshold per episode. ``decide`` is the
rule; ``evaluate`` applies it in one transaction, and the rows it marks ``due`` are the outbox:
``deliver`` claims them in a second transaction (``sending``), emails each admin with no
transaction open, records each email in ``notification`` (``credits:<row id>:<email>``, so an
admin already sent to is never sent to again), then marks the row ``sent``, or ``failed`` with
the next try (1, 2, 4 ... hours, at most a day; ``gave_up`` after ``MAX_ATTEMPTS``). A row left
``sending`` by a worker that died is claimed again after ``CLAIM_TIMEOUT``: only the one email in
flight at that moment can go twice (Postmark takes no idempotency key), never a whole alert.

The rules (``decide``):

- A crossing is an armed threshold whose days left are at or under it. One email per crossing,
  for the tightest threshold crossed; looser ones crossed with it are ``covered``. A looser email
  not out yet when a tighter one crosses is ``skipped`` (stale).
- A workspace that had a balance before this shipped starts ``unseen`` (seeded by 0083): at its
  first look, thresholds already passed are ``baseline``, never emailed. A workspace with no rows
  got its first balance after, so its first look counts.
- A fired threshold re-arms (a new episode) once the run-out moves back out past one and a half
  times it (over 135, 45 or 10 days), and has stayed there for 24 hours (``HOLD``; the row's
  ``far_since``), so a balance typed wrong and put right within the day changes nothing. A
  run-out that is "not at this rate" is as far as it gets. While a threshold is on hold, an
  email of it not out yet waits (it is neither sent nor dropped). The 24 hours run without a
  gap: a look with no countdown (below) starts every hold's day again, and an email on hold
  keeps waiting through it.
- Only a runway that can be read is evaluated: ``ok``, ``ending_soon`` or ``used_up`` (0 days).
  No balance, a balance out of date, or credits without an expiry date that do not end within
  90 days (``expiry_unknown``) change nothing; an email still owed then, and not on hold, is
  dropped (``skipped``, "no countdown") rather than sent with a countdown that no longer
  stands. Credits without an
  expiry date may end sooner than their date says, so they never re-arm a threshold.
"""

from __future__ import annotations

import html
import logging
import uuid
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Literal

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from cloudoptics.credits import cliff as cliffs
from cloudoptics.credits import runout, service
from cloudoptics.fx import shown as fx_shown
from cloudoptics.fx import view as fx_view
from cloudoptics.notifications import preferences
from cloudoptics.notifications.email import Email, EmailError, get_mailer
from cloudoptics.platform.db import get_sessionmaker, scope
from cloudoptics.platform.ids import uuid7
from cloudoptics.platform.settings import get_settings
from cloudoptics.providers import naming

log = logging.getLogger(__name__)

THRESHOLDS = (90, 30, 7)
UNSEEN, ARMED = "unseen", "armed"
PENDING = frozenset({"due", "failed"})
MAX_ATTEMPTS = 8
CLAIM_TIMEOUT = timedelta(minutes=30)
#: The runway statuses with a countdown to alert on (``used_up`` counts as 0 days).
READABLE = frozenset({"ok", "ending_soon", "used_up"})
KIND: preferences.Kind = "credits_alert"
ROLES = ("admin",)
#: An optional email (FR-NOT-03): admins can turn it off. If it is ruled critical (sent like the
#: connection alerts, whatever the preferences), set this to False.
OPTIONAL = True
TAG = "credits-alert"
#: How long a far run-out date must hold before a fired threshold re-arms.
HOLD = timedelta(hours=24)
Action = Literal["baseline", "arm", "send", "cover", "hold"]


def rearms(threshold: int, days: int | None) -> bool:
    """A fired threshold re-arms once the run-out is over 1.5 times it away (or never)."""
    return days is None or days * 2 > threshold * 3


@dataclass(frozen=True)
class Decision:
    actions: Mapping[int, Action] = field(default_factory=dict)
    #: Thresholds whose latest row is an email not out yet that no longer applies.
    stale: frozenset[int] = frozenset()

    @property
    def send(self) -> int | None:
        return next((t for t, a in self.actions.items() if a == "send"), None)


def decide(
    latest: Mapping[int, str], days: int | None, held: Collection[int] = THRESHOLDS
) -> Decision:
    """What to do for each threshold, given the status of its latest row (none: no row), the
    days left (None: not at this rate) and the thresholds whose far date has held for a day
    (``held``; a far one not held yet is ``hold``)."""
    actions: dict[int, Action] = {}
    stale: set[int] = set()
    crossed: list[int] = []
    for t in THRESHOLDS:
        status = latest.get(t)
        reached = days is not None and days <= t
        if status == UNSEEN:
            actions[t] = "baseline" if reached else "arm"
        elif status in (None, ARMED):
            if reached:
                crossed.append(t)
            elif status is None:
                actions[t] = "arm"
        elif rearms(t, days):
            if t not in held:
                actions[t] = "hold"
                continue
            actions[t] = "arm"
            if status in PENDING:
                stale.add(t)
    if crossed:
        send = min(crossed)
        for t in crossed:
            actions[t] = "send" if t == send else "cover"
        stale |= {t for t, s in latest.items() if s in PENDING and t > send}
    return Decision(dict(sorted(actions.items(), reverse=True)), frozenset(stale))


# --- The state in the database -------------------------------------------------------------

LATEST = text(
    "SELECT DISTINCT ON (threshold) id, threshold, episode, status, far_since FROM credit_alert "
    "ORDER BY threshold, episode DESC"
)
FAR = text("UPDATE credit_alert SET far_since = :since, updated_at = now() WHERE id = :id")
#: No countdown to judge: a far date has not held without a gap, so every hold starts again.
#: An email still owed keeps waiting (its day restarts at this look); a fired one's hold ends.
END_HOLDS = text(
    "UPDATE credit_alert SET far_since = CASE WHEN status IN ('due', 'failed') THEN :now "
    "ELSE NULL END, updated_at = now() WHERE tenant_id = :t AND far_since IS NOT NULL"
)
INSERT = text(
    "INSERT INTO credit_alert (id, tenant_id, threshold, episode, status, days_left, run_out_on, "
    "crossed_on) VALUES (:id, :t, :threshold, :episode, :status, :days, :run_out, :crossed)"
)
CROSS = text(
    "UPDATE credit_alert SET status = :status, days_left = :days, run_out_on = :run_out, "
    "crossed_on = :crossed, updated_at = now() WHERE id = :id"
)
SET_STATUS = text(
    "UPDATE credit_alert SET status = :status, error = :error, updated_at = now() WHERE id = :id"
)
STATUS_OF = {"baseline": "baseline", "send": "due", "cover": "covered"}


@dataclass(frozen=True)
class Row:
    id: uuid.UUID
    threshold: int
    episode: int
    status: str
    #: When the run-out date was first seen far enough to re-arm this threshold (``HOLD``).
    far_since: datetime | None = None


async def evaluate(
    session: AsyncSession, tenant_id: uuid.UUID, r: service.Runway, now: datetime
) -> Decision | None:
    """Apply ``decide`` to the runway. Inside a tenant-scoped transaction."""
    if r.status not in READABLE:
        await session.execute(END_HOLDS, {"t": tenant_id, "now": now})
        return None
    today = now.date()
    days = 0 if r.status == "used_up" else r.days_left
    rows = {
        row.threshold: Row(row.id, row.threshold, row.episode, row.status, row.far_since)
        for row in await session.execute(LATEST)
    }
    # Credits without an expiry date may end sooner: their date never holds far enough.
    held = frozenset(
        t
        for t, row in rows.items()
        if row.far_since is not None and now - row.far_since >= HOLD and not r.expiry_unknown
    )
    d = decide({t: row.status for t, row in rows.items()}, days, held)
    for t, latest_row in rows.items():
        holding = d.actions.get(t) == "hold" and not r.expiry_unknown
        if holding and latest_row.far_since is None:
            await session.execute(FAR, {"id": latest_row.id, "since": now})
        elif not holding and latest_row.far_since is not None:
            await session.execute(FAR, {"id": latest_row.id, "since": None})
    for t in d.stale:
        await session.execute(SET_STATUS, {"id": rows[t].id, "status": "skipped", "error": "stale"})
    crossing = {"days": days, "run_out": r.depletion_date, "crossed": today}
    for t, action in d.actions.items():
        row = rows.get(t)
        if action == "hold":
            continue
        if action == "arm":
            if row is not None and row.status == UNSEEN:
                await session.execute(SET_STATUS, {"id": row.id, "status": ARMED, "error": None})
            else:
                await session.execute(
                    INSERT,
                    {
                        "id": uuid7(),
                        "t": tenant_id,
                        "threshold": t,
                        "episode": row.episode + 1 if row else 1,
                        "status": ARMED,
                        "days": None,
                        "run_out": None,
                        "crossed": None,
                    },
                )
        elif row is not None:  # unseen (baseline) or armed (a crossing)
            await session.execute(CROSS, {"id": row.id, "status": STATUS_OF[action], **crossing})
        else:  # the first look of a workspace with no rows
            await session.execute(
                INSERT,
                {
                    "id": uuid7(),
                    "t": tenant_id,
                    "threshold": t,
                    "episode": 1,
                    "status": STATUS_OF[action],
                    **crossing,
                },
            )
    return d


# --- The outbox ------------------------------------------------------------------------------

# A row on hold (``far_since``) waits: its countdown may be a typo about to be put right.
CLAIM = text(
    "UPDATE credit_alert SET status = 'sending', attempts = attempts + 1, claimed_at = :now, "
    "updated_at = now() WHERE (status IN ('due', 'failed') AND far_since IS NULL "
    "AND coalesce(next_try_at, '-infinity') <= :now) "
    "OR (status = 'sending' AND claimed_at < :stale) "
    "RETURNING id, threshold, attempts"
)
SENT_KEYS = text(
    "SELECT dedupe_key FROM notification WHERE dedupe_key = ANY(:keys) AND status = 'sent'"
)
RECORD = text(
    "INSERT INTO notification (id, tenant_id, kind, dedupe_key, recipients, subject, status, "
    "error) VALUES (:id, :t, 'credits_alert', :k, :to, :subject, :status, :error) "
    "ON CONFLICT (tenant_id, dedupe_key) DO UPDATE SET subject = EXCLUDED.subject, "
    "status = EXCLUDED.status, error = EXCLUDED.error, created_at = now()"
)
FINISH = text(
    "UPDATE credit_alert SET status = :status, next_try_at = :next, sent_at = :sent_at, "
    "error = :error, updated_at = now() WHERE id = :id AND status = 'sending'"
)
WORKSPACE = text("SELECT name FROM tenant WHERE id = :t")


def dedupe_key(alert_id: uuid.UUID, email: str) -> str:
    return f"credits:{alert_id}:{email.lower()}"


def backoff(attempts: int) -> timedelta:
    """1, 2, 4 ... hours after the try, at most a day."""
    return timedelta(hours=min(2 ** max(attempts - 1, 0), 24))


@dataclass(frozen=True)
class Message:
    subject: str
    text: str
    html: str


def email(
    c: cliffs.Cliff,
    workspace: str,
    providers: tuple[str, ...],
    app_url: str,
    words: fx_view.Wording | None,
) -> Message:
    """The alert in one reader's currency: future amounts at today's rate (CUR AC5, AC7)."""
    r = c.runway

    def latest(usd: Decimal | float) -> str:
        return words.latest(usd) if words else fx_shown.usd(usd).words()

    title = naming.credits_title(providers)
    end = "expire" if r.expires_first else "run out"
    days = r.days_left or 0
    # The exact amounts, as the app converts them: each rounds once (CUR AC7, review 4).
    if r.status == "used_up":
        subject = f"Your {title} have run out"
        lead = f"Your {title} ran out around {r.depletion_date:%d %b %Y}."
    elif days == 0:
        subject = f"Your {title} {end} about now"
        lead = f"At the rate they are used, your {title} {end} about now."
    else:
        subject = f"Your {title} {end} in about {days} days"
        left = r.remaining_exact if r.remaining_exact is not None else Decimal(0)
        lead = (
            f"At the rate they were used over the last {r.burn_days} days of bills "
            f"({latest(r.burn_exact)} a day), your {title} ({latest(left)} left) {end} around "
            f"{r.depletion_date:%d %b %Y}, in about {days} days."
        )
    lines = [lead]
    if r.expiry_unknown:
        lines.append(
            "A credit was entered without its expiry date, so they may run out sooner. Enter "
            "the balance again with each credit's expiry date."
        )
    if r.expiring_unused > runout.NOTHING:
        lines.append(
            f"At this rate {latest(r.expiring_unused)} of them expires unused: AWS does not "
            "refund expired credits."
        )
    if c.bill is not None and c.month is not None:
        amount, low, high = c.bill.exact_amounts()
        lines.append(
            f"The first full month without credits, {c.month:%B %Y}, is likely to cost about "
            f"{latest(amount)} (between {latest(low)} and {latest(high)})."
        )
    summary = cliffs.cut_summary(c, latest)
    cuts = (
        [] if summary is None else [f"{cliffs.CUT_TITLE}: {summary}", *cliffs.cut_items(c, latest)]
    )
    link = f"{app_url.rstrip('/')}/costs"
    settings_link = f"{app_url.rstrip('/')}/settings"
    why = (
        f"You get this email as an admin of {workspace} on Cloudoptics. We send it 90, 30 and "
        "7 days before your credits run out."
    )
    # As the weekly digest: the way to turn it off (FR-NOT-03).
    off = " Turn it off under Settings, Email notifications" if OPTIONAL else ""
    basis = fx_view.footer(words)
    body_text = "\n".join(
        [
            f"{workspace}:",
            "",
            *lines,
            *(["", *cuts] if cuts else []),
            "",
            f"See the countdown: {link}",
            "",
            f"{basis} {why}{off}: {settings_link}" if off else f"{basis} {why}",
        ]
    )
    items = "".join(f"<li>{html.escape(line)}</li>" for line in cuts[1:])
    body_html = (
        f"<p><strong>{html.escape(workspace)}</strong>:</p>"
        + "".join(f"<p>{html.escape(line)}</p>" for line in lines)
        + (f"<p>{html.escape(cuts[0])}</p><ul>{items}</ul>" if cuts else "")
        + f'<p><a href="{html.escape(link)}">See the countdown</a>.</p>'
        + (
            f"<p><small>{html.escape(basis)} {html.escape(why)}{html.escape(off)}: "
            f'<a href="{html.escape(settings_link)}">notification settings</a>.</small></p>'
            if off
            else f"<p><small>{html.escape(basis)} {html.escape(why)}</small></p>"
        )
    )
    return Message(subject, body_text, body_html)


@dataclass
class Delivery:
    """What one run sent: emails sent and failed, and the alert rows finished as each status."""

    sent: int = 0
    failed: int = 0
    finished: dict[str, int] = field(default_factory=dict)


async def deliver(tenant_id: uuid.UUID, now: datetime) -> Delivery:
    """Send the due alerts (the outbox), no transaction open while emailing."""
    result = Delivery()
    today = now.date()
    maker = get_sessionmaker()
    async with maker() as session, session.begin():
        await scope(session, tenant_id=tenant_id)
        claimed = (await session.execute(CLAIM, {"now": now, "stale": now - CLAIM_TIMEOUT})).all()
        if not claimed:
            return result
        # The admins who get it (their choice, else the workspace default, else on).
        admins = (
            await preferences.recipients(session, tenant_id, KIND, ROLES)
            if OPTIONAL
            else await preferences.recipients(session, tenant_id, None, ROLES)
        )
        keys = [dedupe_key(a.id, p.email) for a in claimed for p in admins]
        done = {k for (k,) in await session.execute(SENT_KEYS, {"keys": keys})}
        workspace = (await session.execute(WORKSPACE, {"t": tenant_id})).scalar_one()
        providers = tuple(await naming.workspace_providers(session))
        c = await cliffs.cliff(session, today)
        # A balance entered since that the bills have overtaken: no countdown to send.
        counting = c.runway.status in READABLE
        messages: dict[str, Message] = {}
        for currency in sorted({p.currency.strip() for p in admins} if counting else ()):
            words = await fx_view.wording(
                session,
                tenant_id,
                fx_view.as_view_currency(currency),
                today,
                today,
                today,
            )
            view = None if currency == "USD" else words
            messages[currency] = email(c, workspace, providers, get_settings().app_url, view)
    outcome: dict[uuid.UUID, bool] = {}
    for alert in claimed:
        ok = True
        for person in admins if counting else ():
            key = dedupe_key(alert.id, person.email)
            if key in done:
                continue
            m = messages[person.currency.strip()]
            status, error = "sent", None
            try:
                await get_mailer().send(
                    Email([person.email.lower()], m.subject, m.text, m.html, TAG)
                )
                result.sent += 1
            except EmailError as exc:
                status, error, ok = "failed", str(exc)[:500], False
                result.failed += 1
                # The type only: Postmark's message can hold an address (as email.send_now).
                log.warning("credits alert for %s not sent: %s", tenant_id, type(exc).__name__)
            async with maker() as session, session.begin():
                await scope(session, tenant_id=tenant_id)
                await session.execute(
                    RECORD,
                    {
                        "id": uuid7(),
                        "t": tenant_id,
                        "k": key,
                        "to": [person.email.lower()],
                        "subject": m.subject,
                        "status": status,
                        "error": error,
                    },
                )
        outcome[alert.id] = ok
    async with maker() as session, session.begin():
        await scope(session, tenant_id=tenant_id)
        for alert in claimed:
            if not counting:
                status, nxt, sent_at, error = "skipped", None, None, "no countdown"
            elif not admins:
                status, nxt, sent_at, error = "skipped", None, None, "no recipient"
            elif outcome[alert.id]:
                status, nxt, sent_at, error = "sent", None, now, None
            elif alert.attempts >= MAX_ATTEMPTS:
                status, nxt, sent_at, error = "gave_up", None, None, "email failed"
            else:
                status, nxt, sent_at = "failed", now + backoff(alert.attempts), None
                error = "email failed"
            result.finished[status] = result.finished.get(status, 0) + 1
            await session.execute(
                FINISH,
                {"id": alert.id, "status": status, "next": nxt, "sent_at": sent_at, "error": error},
            )
    return result


async def run(tenant_id: uuid.UUID, now: datetime) -> Delivery:
    """One workspace: look at the runway (and commit what crossed), then send what is due."""
    async with get_sessionmaker()() as session, session.begin():
        await scope(session, tenant_id=tenant_id)
        r = await service.runway(session, now.date())
        await evaluate(session, tenant_id, r, now)
    return await deliver(tenant_id, now)
