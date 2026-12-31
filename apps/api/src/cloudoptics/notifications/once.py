"""Emails sent at most once (ADR-038 §1 and §8).

Postmark takes no idempotency key ("At this time, Postmark does not currently support an
idempotency key feature": "What is an idempotency key?", updated 2 Dec 2026), and its Email API
documents no de-duplication (read 31 Dec 2026). A send again after an answer that may have come
after Postmark accepted the email (a read timeout, a lost connection, a 5xx, our own time limit)
could deliver a second copy. So every email that a later run, a job's retry or a stalled job's
second run may try again goes through ``send``, one email at a time:

1. ``claim``: a short transaction of its own claims the email's line(s) in the email log
   (``notification``, status ``sending``) and commits before Postmark is called. A line already
   sent, being sent (its outcome unknown) or skipped is never claimed again; a failed one is,
   unless ``again`` is False (the emails whose failures were never tried again).
2. ``email.attempt`` sends it with no database connection held (ADR-029 §8).
3. ``record``: a second short transaction writes the outcome (``STATUS_AFTER``): ``sent``;
   ``failed`` when Postmark certainly did not take it (the next run tries it again, as before);
   ``skipped`` with ``inactive recipient: ...`` for 422 ``ErrorCode`` 406 (not tried again);
   ``sending`` with ``outcome unknown: ...`` when nobody knows (never sent again).

A worker that stops between 1 and 3 leaves the line ``sending``: that email may be lost, never
sent twice.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import timedelta

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from cloudoptics.notifications.email import Email, Outcome, attempt
from cloudoptics.platform.db import get_sessionmaker, scope
from cloudoptics.platform.ids import uuid7

log = logging.getLogger(__name__)

#: The line's status after each outcome: an unknown one stays ``sending`` (never sent again); an
#: inactive address is ``skipped`` (not tried again).
STATUS_AFTER: dict[Outcome, str] = {
    "sent": "sent",
    "failed": "failed",
    "inactive": "skipped",
    "unknown": "sending",
}
#: The start of a line's error when Postmark refused the address itself (422, ``ErrorCode``
#: 406): such lines are ``skipped``.
INACTIVE_NOTE = "inactive recipient"
UNKNOWN_NOTE = "outcome unknown"
NOTE_AFTER: dict[Outcome, str] = {"unknown": UNKNOWN_NOTE, "inactive": INACTIVE_NOTE}
#: A line claimed ``skipped`` because Postmark refused its one address before (``INACTIVE``).
RESTED = f"{INACTIVE_NOTE}: Postmark refused this address before"
#: The weekly email's kinds: the digest and the review share one line per person and week, so
#: an address Postmark refused for either rests for both.
WEEKLY = ("weekly_review", "weekly_digest")
#: A line still ``sending`` this long after its claim has an unknown outcome: one send takes at
#: most ``SEND_TIMEOUT_S`` (8 s), so the run that claimed it stopped, or Postmark's answer was
#: unclear.
STUCK_AFTER = timedelta(minutes=15)

# Literal statements only; values are always bound parameters.
# Claimed when new, or after a failed send.
CLAIM = text(
    "INSERT INTO notification "
    "(id, tenant_id, kind, dedupe_key, recipients, subject, status, error) "
    "VALUES (:id, :t, :kind, :k, :to, :subject, :status, :error) "
    "ON CONFLICT (tenant_id, dedupe_key) DO UPDATE SET kind = EXCLUDED.kind, "
    "recipients = EXCLUDED.recipients, subject = EXCLUDED.subject, status = EXCLUDED.status, "
    "error = EXCLUDED.error, created_at = now() WHERE notification.status = 'failed' RETURNING id"
)
# Claimed only when new: a failed send of these emails was never tried again.
CLAIM_NEW = text(
    "INSERT INTO notification "
    "(id, tenant_id, kind, dedupe_key, recipients, subject, status, error) "
    "VALUES (:id, :t, :kind, :k, :to, :subject, :status, :error) "
    "ON CONFLICT (tenant_id, dedupe_key) DO NOTHING RETURNING id"
)
RECORD = text(
    "UPDATE notification SET status = :status, error = :error "
    "WHERE id = ANY(CAST(:ids AS uuid[])) AND status = 'sending'"
)
# An earlier email of these kinds to this same one address was refused as inactive: Postmark
# keeps an address suppressed until someone reactivates it there (docs/11g RB-12 step 6 lifts
# this by changing the note).
INACTIVE = text(
    "SELECT 1 FROM notification WHERE kind = ANY(:kinds) AND status = 'skipped' "
    "AND recipients = CAST(:to AS text[]) AND error LIKE :note LIMIT 1"
)
# Lines under a key prefix still being sent long after their claim: their outcome is unknown.
STUCK = text(
    "SELECT count(*) FROM notification WHERE dedupe_key LIKE :prefix AND status = 'sending' "
    "AND created_at < now() - make_interval(mins => :minutes)"
)


@dataclass(frozen=True)
class Line:
    """One line of the email log: its kind and its key (unique per workspace)."""

    kind: str
    key: str


@dataclass(frozen=True)
class Outgoing:
    """One send, made inside a transaction and sent after it commits (``send``): the lines it
    claims, the subject they record (else the first email's), and its emails (one per reader's
    currency, sharing the lines)."""

    lines: list[Line]
    emails: list[Email]
    subject: str | None = None


@dataclass(frozen=True)
class Claimed:
    ids: list[uuid.UUID]
    #: Postmark refused this one address before (``INACTIVE``): the lines are claimed
    #: ``skipped`` with ``RESTED``, and no email goes.
    rested: bool = False


@dataclass(frozen=True)
class Sent:
    """What became of a claimed email (or emails): one outcome for its lines, and how many
    of the emails Postmark accepted."""

    outcome: Outcome
    count: int


async def claim(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    lines: Sequence[Line],
    to: Sequence[str],
    subject: str,
    *,
    again: bool = True,
    rest_kinds: Sequence[str] = (),
) -> Claimed | None:
    """Claim every line for one send, in the caller's transaction, or none of them (a
    savepoint): None when any is sent, being sent, skipped, claimed by another run since the
    caller read the log, or (``again`` False) failed before. With ``rest_kinds``, an email to
    one address that Postmark refused as inactive for any of those kinds is claimed
    ``skipped`` instead, and not sent."""
    rested = (
        bool(rest_kinds)
        and len(to) == 1
        and (
            await session.execute(
                INACTIVE,
                {"kinds": list(rest_kinds), "to": list(to), "note": f"{INACTIVE_NOTE}:%"},
            )
        ).first()
        is not None
    )
    statement = CLAIM if again else CLAIM_NEW
    savepoint = await session.begin_nested()
    ids: list[uuid.UUID] = []
    for line in lines:
        got = (
            await session.execute(
                statement,
                {
                    "id": uuid7(),
                    "t": tenant_id,
                    "kind": line.kind,
                    "k": line.key,
                    "to": list(to),
                    "subject": subject,
                    "status": "skipped" if rested else "sending",
                    "error": RESTED if rested else None,
                },
            )
        ).scalar_one_or_none()
        if got is None:
            await savepoint.rollback()
            return None
        ids.append(got)
    await savepoint.commit()
    return Claimed(ids, rested)


def combine(results: Sequence[tuple[Outcome, str | None]]) -> tuple[Outcome, str | None]:
    """One outcome, and the error for the email log, for the lines that several emails share
    (one per reader's currency). Any email that may have gone, or went, means the lines are
    never claimed again, so nobody gets one twice: an unknown one keeps them ``sending``
    (counted as unknown, docs/11g RB-12 step 6), its error saying how many certainly went
    (``outcome unknown (1 of 2 sent): ...``); some sent and the others refused is ``sent`` with
    a note (those others are not tried again). Only when every email was certainly not
    accepted is it ``failed`` (all tried again: an inactive address among them is refused
    again, nothing more), and ``inactive`` when every one was refused for its addresses."""
    outcomes = [o for o, _ in results]
    errors = {o: e for o, e in reversed(results) if o != "sent"}
    sent = outcomes.count("sent")
    if sent == len(outcomes):
        return "sent", None
    if "unknown" in outcomes:
        went = f" ({sent} of {len(outcomes)} sent)" if sent else ""
        return "unknown", f"{UNKNOWN_NOTE}{went}: {errors['unknown']}"
    if sent:
        refused = errors.get("failed") or errors.get("inactive")
        return "sent", f"partly sent ({sent} of {len(outcomes)}): {refused}"
    if "failed" in outcomes:
        return "failed", errors["failed"]
    return "inactive", f"{INACTIVE_NOTE}: {errors['inactive']}"


async def record(
    session: AsyncSession, ids: Sequence[uuid.UUID], outcome: Outcome, error: str | None
) -> None:
    """Write the outcome of a claimed send on its lines (still ``sending``)."""
    await session.execute(
        RECORD, {"ids": [str(i) for i in ids], "status": STATUS_AFTER[outcome], "error": error}
    )


async def send(
    tenant_id: uuid.UUID,
    lines: Sequence[Line],
    emails: Sequence[Email],
    *,
    what: str,
    ref: object,
    again: bool = True,
    rest_kinds: Sequence[str] = (),
    subject: str | None = None,
) -> Sent | None:
    """Claim the lines (a transaction of their own), send each email with no connection held,
    then record one outcome on the lines (another transaction). None when nothing was claimed:
    sent, being sent, or claimed by another run. ``emails`` share the lines (one email per
    reader's currency); the lines record every address and ``subject`` (else the first
    email's). Raises only what the claim or the record transaction raises (a line already
    claimed then stays ``sending``: never sent twice) and a cancellation."""
    to = sorted({address for email in emails for address in email.to})
    maker = get_sessionmaker()
    async with maker() as session, session.begin():
        await scope(session, tenant_id=tenant_id)
        claimed = await claim(
            session,
            tenant_id,
            lines,
            to,
            subject or emails[0].subject,
            again=again,
            rest_kinds=rest_kinds,
        )
    if claimed is None:
        return None
    if claimed.rested:
        return Sent("inactive", 0)
    results = [await attempt(email, what=what, ref=ref) for email in emails]
    outcome, error = combine(results)
    if len(results) == 1:
        note = NOTE_AFTER.get(outcome)
        error = f"{note}: {results[0][1]}" if note else results[0][1]
    count = sum(o == "sent" for o, _ in results)
    if 0 < count < len(results):  # partly sent, or some sent and the others unknown
        log.warning(
            "%s email %s: %d of %d sent; the others are not tried again, so nobody gets it twice",
            what,
            ref,
            count,
            len(results),
        )
    async with maker() as session, session.begin():
        await scope(session, tenant_id=tenant_id)
        await record(session, claimed.ids, outcome, error)
    return Sent(outcome, count)


async def send_outgoing(
    tenant_id: uuid.UUID, out: Outgoing | None, *, what: str, ref: object, again: bool = True
) -> Sent | None:
    """``send`` for an ``Outgoing`` (None: nothing to send)."""
    if out is None:
        return None
    return await send(
        tenant_id, out.lines, out.emails, what=what, ref=ref, again=again, subject=out.subject
    )


async def stuck(
    session: AsyncSession, tenant_id: uuid.UUID, prefix: str, what: str, of: str
) -> int:
    """Count the lines under ``prefix`` still ``sending`` after ``STUCK_AFTER``: their outcome
    is unknown, so they are not sent again. A warning with the count and the workspace only (no
    address), for the worker log (docs/11g RB-12): ``<what> for tenant <id>: N email(s) of
    <of> still 'sending' after 15 minutes ...``."""
    minutes = int(STUCK_AFTER.total_seconds() // 60)
    count = int((await session.execute(STUCK, {"prefix": prefix, "minutes": minutes})).scalar_one())
    if count:
        log.warning(
            "%s for tenant %s: %d email%s of %s still 'sending' after %d minutes: the outcome "
            "is unknown, so not sent again (docs/11g RB-12)",
            what,
            tenant_id,
            count,
            "" if count == 1 else "s",
            of,
            minutes,
        )
    return count
