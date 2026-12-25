"""Processing the webhook inbox (ADR-032 section 5).

The webhook route stores a verified event (``billing_event``: the provider's event id or the
body's hash, the type and the object to read) and answers 200 at once; this job does the rest:

1. claim the event (still pending), counting the attempt, in a short transaction;
2. read the objects it names from the provider's API, with no database connection held;
3. apply the reading in one transaction (``service.apply_reading``) and close the event.

Jobs for one provider run one at a time (``run_lock``). A failure that is worth retrying (the
provider unreachable, or an object whose workspace is not known yet because an earlier event
has not been processed) leaves the event pending; the sweep queues it again, up to
``MAX_ATTEMPTS``. Everything else closes it (``done``, ``ignored`` or ``failed``).
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta

import procrastinate
from sqlalchemy import text

from cloudoptics.billing import service
from cloudoptics.billing.providers import registry
from cloudoptics.billing.providers.base import ProviderError, RefusedReadingError, WebhookEvent
from cloudoptics.platform.db import get_sessionmaker
from cloudoptics.platform.jobs import defer_once
from cloudoptics.platform.settings import get_settings

log = logging.getLogger(__name__)

blueprint = procrastinate.Blueprint()

PROCESS_TASK = "billing:billing.process_event"
MAX_ATTEMPTS = 8
#: How long the inbox keeps a closed event (Stripe retries for up to three days, Paystack for
#: 72 hours: a redelivery inside this window is still recognised as a duplicate).
KEEP_CLOSED = timedelta(days=30)
RETRY_AFTER = timedelta(minutes=2)

CLAIM = text(
    "UPDATE billing_event SET attempts = attempts + 1 WHERE provider = :p AND dedup_key = :k "
    "AND status = 'pending' AND attempts < :max "
    "RETURNING event_type, object_ref, attempts"
)
CLOSE = text(
    "UPDATE billing_event SET status = :status, outcome = :outcome, processed_at = now() "
    "WHERE provider = :p AND dedup_key = :k"
)
LEAVE_PENDING = text(
    "UPDATE billing_event SET outcome = :outcome WHERE provider = :p AND dedup_key = :k"
)
DUE = text(
    "SELECT provider, dedup_key FROM billing_event WHERE status = 'pending' "
    "AND attempts < :max AND received_at < :before ORDER BY received_at LIMIT 200"
)
GIVE_UP = text(
    "UPDATE billing_event SET status = 'failed', processed_at = now() "
    "WHERE status = 'pending' AND attempts >= :max"
)
FORGET = text("DELETE FROM billing_event WHERE status <> 'pending' AND processed_at < :before")

#: Outcomes after which the event is done; anything else not listed is "ignored".
DONE = frozenset(
    {
        "applied",
        "unchanged",
        "settled",
        "invoice",
        "checkout_paid",
        "checkout_expired",
        "checkout_failed",
        "scheduled",
    }
)
#: Outcomes worth another attempt later (an earlier event may make the workspace known).
LATER = frozenset({"unknown"})


async def defer_event(app: procrastinate.App, provider: str, dedup_key: str) -> None:
    await defer_once(
        app,
        PROCESS_TASK,
        f"billing:{provider}:{dedup_key}",
        f"billing:{provider}",
        provider=provider,
        dedup_key=dedup_key,
    )


@blueprint.task(name="billing.process_event", queue="billing")
async def process_event(provider: str, dedup_key: str) -> str:
    """Process one inbox event; returns its outcome."""
    keys = {"p": provider, "k": dedup_key}
    async with get_sessionmaker()() as session, session.begin():
        claimed = (await session.execute(CLAIM, {**keys, "max": MAX_ATTEMPTS})).one_or_none()
    if claimed is None:
        return "not_pending"
    plugin = registry.get(provider)
    event = WebhookEvent(plugin.name, dedup_key, claimed.event_type, claimed.object_ref)
    try:
        reading = await plugin.webhooks.read(event)
    except RefusedReadingError as exc:
        log.warning("billing: %s %s refused: %s", provider, claimed.event_type, exc)
        await _close(provider, dedup_key, "failed", "refused")
        return "refused"
    except ProviderError as exc:
        log.warning("billing: %s %s not read: %s", provider, claimed.event_type, exc)
        if exc.retry and claimed.attempts < MAX_ATTEMPTS:
            await _leave(provider, dedup_key, "provider_error")
            return "retry"
        await _close(provider, dedup_key, "failed", "provider_error")
        return "failed"
    if reading.checkout is None and reading.subscription is None and reading.invoice is None:
        await _close(provider, dedup_key, "ignored", "not_billing")
        return "not_billing"
    async with get_sessionmaker()() as session, session.begin():
        applied = await service.apply_reading(session, plugin.name, reading)
    outcome = applied.outcome
    if outcome in LATER and claimed.attempts < MAX_ATTEMPTS:
        await _leave(provider, dedup_key, outcome)
        return "retry"
    await _close(provider, dedup_key, "done" if outcome in DONE else "ignored", outcome)
    return outcome


async def _close(provider: str, dedup_key: str, status: str, outcome: str) -> None:
    async with get_sessionmaker()() as session, session.begin():
        await session.execute(
            CLOSE, {"p": provider, "k": dedup_key, "status": status, "outcome": outcome[:64]}
        )


async def _leave(provider: str, dedup_key: str, outcome: str) -> None:
    async with get_sessionmaker()() as session, session.begin():
        await session.execute(LEAVE_PENDING, {"p": provider, "k": dedup_key, "outcome": outcome})


async def sweep_once(now: datetime) -> int:
    """Queue pending events again (in order received), close those out of attempts, and
    forget closed ones after ``KEEP_CLOSED``; returns how many were queued."""
    async with get_sessionmaker()() as session, session.begin():
        await session.execute(GIVE_UP, {"max": MAX_ATTEMPTS})
        await session.execute(FORGET, {"before": now - KEEP_CLOSED})
        due = (await session.execute(DUE, {"max": MAX_ATTEMPTS, "before": now - RETRY_AFTER})).all()
    if get_settings().jobs_mode == "inline":
        for provider, dedup_key in due:
            await process_event(provider, dedup_key)
        return len(due)
    from cloudoptics.platform.jobs import get_job_app

    app = get_job_app()
    for provider, dedup_key in due:
        await defer_event(app, provider, dedup_key)
    return len(due)


@blueprint.periodic(cron="*/5 * * * *")
@blueprint.task(name="billing.sweep", queue="billing", queueing_lock="billing.sweep")
async def sweep(timestamp: int) -> int:
    if not get_settings().billing_enabled:
        return 0
    return await sweep_once(datetime.now(UTC))
