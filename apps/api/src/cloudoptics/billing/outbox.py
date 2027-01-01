"""The outbox of provider calls made after a commit (ADR-032 section 5; PR #228 review round 1).

A provider call that follows a change here, or a message to staff, is written as a
``billing_task`` row in the same transaction as the change, and made after the commit with no
database connection held: by the request or job that wrote it (``kick``), else by the sweep. So
a rolled-back change calls nothing, and a call that fails is not lost.

- ``end_subscription``: stop a subscription charging again (a duplicate, a payment of the
  wrong amount, a deleted workspace's): Stripe ``DELETE /v1/subscriptions/{id}``, Paystack
  Disable Subscription.
- ``expire_checkout``: expire a lapsed Stripe Checkout Session, so it can no longer be paid.
- ``change_plan``: make a Paystack plan change (disable, then create from the next payment
  date; reused or undone on a retry, ``providers.paystack``).
- ``alert``: tell staff (``platform_admin_emails``) something needs a person: references and a
  reason only, never personal data, an amount or a provider's message (ASVS 5.0 16.2.5).
  Sent at most once as far as Postmark's answer tells (``email.attempt``, ADR-038 §8): only a
  certain refusal is tried again; an unclear answer or an inactive address closes the call. A
  runner that stops after Postmark took it, before the call is closed, sends it again once
  the lease ends (left as it is: staff alerts, ADR-038 §8).

A call worth retrying stays pending and is tried again after ``RETRY_AFTER``; the claim takes a
lease (``not_before``), and each attempt must finish within ``BUDGET``, a minute less than the
lease, so two runners never make the same call at once (an attempt out of time is a failed
attempt, PR #228 review round 2, R1). A call that cannot be
made is closed as failed and staff are told. One pending row per call (a partial UNIQUE index),
so the same end or alert is never queued twice. With billing off nothing runs: the rows wait.
"""

from __future__ import annotations

import asyncio
import html
import logging
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from cloudoptics.billing.providers import registry
from cloudoptics.billing.providers.base import ProviderError
from cloudoptics.notifications.email import Email, attempt
from cloudoptics.platform.db import get_sessionmaker
from cloudoptics.platform.settings import get_settings

log = logging.getLogger(__name__)

Kind = Literal["end_subscription", "expire_checkout", "change_plan", "alert"]

MAX_ATTEMPTS = 8
#: How long a claimed call is someone's before another runner may take it again.
LEASE = timedelta(minutes=5)
#: How long one attempt may take: under the lease, so it is over before anyone else may claim
#: the call (a Paystack change makes up to about eleven calls of up to 30 s each).
BUDGET = LEASE - timedelta(minutes=1)
RETRY_AFTER = timedelta(minutes=2)
KEEP_CLOSED = timedelta(days=90)
#: Where a session keeps the tasks it queued, for ``take`` after its commit.
QUEUED = "billing_tasks"

#: What each alert says, in plain words: the subject, and what staff should do.
ALERTS: dict[str, tuple[str, str]] = {
    "deleted_workspace": (
        "a payment for a deleted workspace",
        "The subscription has been stopped. Refund the payment in the provider's dashboard.",
    ),
    "second_subscription": (
        "a second subscription was ended",
        "The workspace already had a plan. Refund the second payment in the provider's dashboard.",
    ),
    "amount_mismatch": (
        "a payment of the wrong amount was refused",
        "Nothing was bought and the subscription has been stopped. Check the price in the "
        "provider's dashboard against the catalogue, and refund the payment.",
    ),
    "price_mismatch": (
        "a subscription at another price was refused",
        "Nothing was bought and the subscription has been stopped. Check the price in the "
        "provider's dashboard against the catalogue, and refund the payment.",
    ),
    "change_not_undone": (
        "a plan change could not be undone",
        "The old subscription was disabled and could not be enabled again: the plan will end "
        "at the period end. Enable it in the Paystack dashboard, or ask the customer to keep "
        "the plan in Settings, Plan and billing.",
    ),
    "change_unknown": (
        "a plan change's outcome is not known",
        "Paystack did not say whether the change made a new subscription, or made one late "
        "beside an old plan that will end. Look up the customer's subscriptions in the Paystack "
        "dashboard and check both, the old plan's and the new plan's, before changing either: "
        "keep exactly one of this workspace's that will charge. Never end a subscription "
        "another workspace holds or a payment may still bind (runbook RB-26).",
    ),
    "event_failed": (
        "an event could not be applied",
        "The event was retried and never applied (its workspace was never found, the "
        "subscription a payment creates never came, or the provider did not answer). Look it "
        "up in the provider's dashboard.",
    ),
    "event_refused": (
        "an event was refused",
        "The object it names is not one we can act on (live mode, or a price or amount that "
        "is not the catalogue's). Look it up in the provider's dashboard.",
    ),
    "task_failed": (
        "a payment provider call failed",
        "A call to the provider was retried and did not succeed. Make it in the provider's "
        "dashboard.",
    ),
}

ENQUEUE = text(
    "INSERT INTO billing_task (id, kind, provider, ref, checkout_id, reason, not_before) "
    "VALUES (:id, :kind, :provider, :ref, :checkout, :reason, :at) "
    "ON CONFLICT (kind, provider, ref, reason) WHERE status = 'pending' DO NOTHING RETURNING id"
)
CLAIM = text(
    "UPDATE billing_task SET attempts = attempts + 1, not_before = :lease "
    "WHERE id = :id AND status = 'pending' AND not_before <= :now AND attempts < :max "
    "RETURNING kind, provider, ref, checkout_id, reason, attempts, created_at"
)
CLOSE = text(
    "UPDATE billing_task SET status = :status, outcome = :outcome, processed_at = now() "
    "WHERE id = :id"
)
LATER = text("UPDATE billing_task SET outcome = :outcome, not_before = :at WHERE id = :id")
DUE = text(
    "SELECT id FROM billing_task WHERE status = 'pending' AND not_before <= :now "
    "AND attempts < :max ORDER BY created_at LIMIT 200"
)
#: A call whose last attempt never finished (the runner stopped): closed, staff told.
GIVE_UP = text(
    "UPDATE billing_task SET status = 'failed', outcome = 'gave_up', processed_at = now() "
    "WHERE status = 'pending' AND attempts >= :max AND not_before <= :now "
    "RETURNING id, kind, provider, ref, checkout_id"
)
FORGET = text("DELETE FROM billing_task WHERE status <> 'pending' AND processed_at < :before")


class RetryLaterError(Exception):
    """The call is worth trying again later (the task stays pending)."""


#: A staff alert's outcome, closed: sent, or not tried again (``_send_alert``).
ALERT_OUTCOME = {"sent": "sent", "unknown": "outcome_unknown", "inactive": "inactive_recipient"}


async def enqueue(
    session: AsyncSession,
    kind: Kind,
    provider: str,
    ref: str,
    reason: str,
    *,
    checkout_id: uuid.UUID | None = None,
) -> uuid.UUID | None:
    """Queue a call in the session's transaction; ``None`` if the same one is already pending.
    The caller runs what it queued after its commit (``take`` then ``kick``)."""
    found = (
        await session.execute(
            ENQUEUE,
            {
                "id": uuid.uuid4(),
                "kind": kind,
                "provider": provider,
                "ref": ref[:255],
                "checkout": checkout_id,
                "reason": reason,
                "at": datetime.now(UTC),
            },
        )
    ).scalar()
    if found is None:
        return None
    session.info.setdefault(QUEUED, []).append(found)
    return uuid.UUID(str(found))


async def alert(
    session: AsyncSession,
    reason: str,
    provider: str,
    ref: str,
    *,
    checkout_id: uuid.UUID | None = None,
) -> None:
    """Tell staff, after the commit: ``reason`` is a key of ``ALERTS``."""
    assert reason in ALERTS, reason
    log.warning("billing alert %s: %s %s", reason, provider, ref)
    await enqueue(session, "alert", provider, ref, reason, checkout_id=checkout_id)


def take(session: AsyncSession) -> list[uuid.UUID]:
    """The tasks this session queued (to run once it has committed)."""
    return [uuid.UUID(str(t)) for t in session.info.pop(QUEUED, [])]


async def kick(task_ids: list[uuid.UUID]) -> None:
    """Run (inline) or queue (worker) tasks just committed. With billing off nothing runs: the
    rows wait for the sweep once billing is on."""
    settings = get_settings()
    if not task_ids or not settings.billing_enabled:
        return
    if settings.jobs_mode == "inline":
        for task_id in task_ids:
            await run_task(task_id, datetime.now(UTC))
        return
    from cloudoptics.billing.jobs import defer_task
    from cloudoptics.platform.jobs import get_job_app

    app = get_job_app()
    for task_id in task_ids:
        try:
            await defer_task(app, task_id)
        except Exception as exc:  # the row is stored: the sweep runs it
            log.warning("billing task %s not queued (%s)", task_id, type(exc).__name__)


async def run_task(task_id: uuid.UUID, now: datetime) -> str:
    """Make one queued call; returns its outcome."""
    async with get_sessionmaker()() as session, session.begin():
        row = (
            await session.execute(
                CLAIM, {"id": task_id, "now": now, "lease": now + LEASE, "max": MAX_ATTEMPTS}
            )
        ).one_or_none()
    if row is None:
        return "not_pending"
    final = row.attempts >= MAX_ATTEMPTS
    try:
        async with asyncio.timeout(BUDGET.total_seconds()):
            status, outcome = await _perform(row, final)
    except TimeoutError:
        # Out of time: what the attempt made is reused by the next one (a Paystack change finds
        # the subscription it created), and the lease is not yet over.
        log.warning("billing task %s %s ran out of time", task_id, row.kind)
        if not final:
            await _later(task_id, "timeout", now + RETRY_AFTER)
            return "retry"
        await _close(task_id, "failed", "timeout")
        await _failed(row.kind, row.provider, row.ref, row.checkout_id)
        return "failed"
    except RetryLaterError:
        await _later(task_id, "retry", now + RETRY_AFTER)
        return "retry"
    except ProviderError as exc:
        if exc.retry and not final:
            await _later(task_id, "provider_error", now + RETRY_AFTER)
            return "retry"
        log.warning("billing task %s %s failed: %s", task_id, row.kind, type(exc).__name__)
        await _close(task_id, "failed", "provider_error")
        await _failed(row.kind, row.provider, row.ref, row.checkout_id)
        return "failed"
    await _close(task_id, status, outcome)
    return outcome


async def _perform(row: Any, final: bool) -> tuple[str, str]:
    if row.kind == "alert":
        return "done", await _send_alert(row.reason, row.provider, row.ref, row.checkout_id)
    provider = registry.get(row.provider)
    if row.kind == "end_subscription":
        return "done", await provider.subscriptions.end(row.ref)
    if row.kind == "expire_checkout":
        # The attempt's number gives each try its own key at Stripe (STRIPE-EXPIRE-5XX).
        return "done", await provider.checkout.expire(row.ref, attempt=row.attempts)
    if row.kind == "change_plan":
        from cloudoptics.billing import changes

        return await changes.run(row, final)
    return "failed", "unknown_kind"


async def _send_alert(reason: str, provider: str, ref: str, checkout_id: uuid.UUID | None) -> str:
    settings = get_settings()
    to = sorted(settings.platform_admins)
    if not to:
        log.warning("billing alert %s: no staff address to email", reason)
        return "no_staff_address"
    what, action = ALERTS.get(reason, ALERTS["task_failed"])
    lines = [f"What happened: {what}.", f"Provider: {provider}", f"Reference: {ref}"]
    if checkout_id is not None:
        lines.append(f"Checkout: {checkout_id}")
    lines.append(f"What to do: {action}")
    email = Email(
        to=to,
        subject=f"Cloudoptics billing: {what}",
        text="\n".join(lines),
        html="".join(f"<p>{html.escape(line)}</p>" for line in lines),
        tag="billing_alert",
    )
    # At most once (ADR-038 §8): only a certain refusal is tried again. An unknown outcome
    # (Postmark may have taken it) and an inactive address close the call. The log line has
    # the failure's type and Postmark's ErrorCode only.
    outcome, _ = await attempt(email, what="billing alert", ref=reason)
    if outcome == "failed":
        raise RetryLaterError
    return ALERT_OUTCOME[outcome]


async def _failed(kind: str, provider: str, ref: str, checkout_id: uuid.UUID | None) -> None:
    """A call that could not be made: staff are told (an alert that fails is only logged)."""
    if kind == "alert":
        return
    reason, about = "task_failed", f"{kind}:{ref}"
    if kind == "change_plan" and checkout_id is not None:
        from cloudoptics.billing import changes

        try:
            outcome = await changes.abandon(checkout_id, provider, ref)
        except Exception as exc:  # not closed: staff are told below
            log.warning("billing: a change was not abandoned (%s)", type(exc).__name__)
            # Never "make it in the dashboard": a change made by hand beside one Paystack may
            # have made charges twice. Staff check both subscriptions (review round 4, nit).
            reason, about = "change_unknown", ref
        else:
            # Closed as its last attempt would have been: staff were told what to do, if
            # anything. A change is never made by hand: that could charge twice (round 3, F1).
            log.warning("billing: change task closed on %s (%s)", ref, outcome)
            return
    async with get_sessionmaker()() as session, session.begin():
        await alert(session, reason, provider, about, checkout_id=checkout_id)
        queued = take(session)
    await kick(queued)


async def _close(task_id: uuid.UUID, status: str, outcome: str) -> None:
    async with get_sessionmaker()() as session, session.begin():
        await session.execute(CLOSE, {"id": task_id, "status": status, "outcome": outcome[:64]})


async def _later(task_id: uuid.UUID, outcome: str, at: datetime) -> None:
    async with get_sessionmaker()() as session, session.begin():
        await session.execute(LATER, {"id": task_id, "outcome": outcome, "at": at})


async def sweep(now: datetime) -> int:
    """Close calls out of attempts (staff told), forget old closed ones, and run or queue the
    pending ones that are due; returns how many were due."""
    async with get_sessionmaker()() as session, session.begin():
        gone = (await session.execute(GIVE_UP, {"max": MAX_ATTEMPTS, "now": now})).all()
        await session.execute(FORGET, {"before": now - KEEP_CLOSED})
        due = [r.id for r in await session.execute(DUE, {"now": now, "max": MAX_ATTEMPTS})]
    for row in gone:
        await _failed(row.kind, row.provider, row.ref, row.checkout_id)
    if get_settings().jobs_mode == "inline":
        for task_id in due:
            await run_task(task_id, now)
        return len(due)
    await kick(due)
    return len(due)
