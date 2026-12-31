"""Processing the webhook inbox (ADR-032 section 5).

The webhook route stores a verified event (``billing_event``: the provider's event id or the
body's hash, the type and the object to read) and answers 200 at once; this job does the rest:

1. claim the event (still pending), counting the attempt, in a short transaction;
2. read the objects it names from the provider's API, with no database connection held;
3. apply the reading in one transaction (``service.apply_reading``) and close the event.

Jobs for one provider run one at a time (``run_lock``). A failure that is worth retrying (the
provider unreachable, or an object whose workspace is not known yet because an earlier event
has not been processed) leaves the event pending; the sweep queues it again, up to
``MAX_ATTEMPTS``. Everything else closes it (``done``, ``ignored`` or ``failed``); an event
refused, or still not applied after its last attempt, is reported to staff. Provider calls the
apply queued (``outbox``) are made after its commit.

The sweep (every five minutes) also lapses checkouts past their expiry (a Stripe session is
then expired at Stripe), applies Paystack plan changes whose start date has passed (whatever
events did or did not arrive, ``changes.apply_due``), and runs the outbox.
"""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime, timedelta

import procrastinate
from sqlalchemy import text

from cloudoptics.billing import changes, outbox, service
from cloudoptics.billing.providers import registry
from cloudoptics.billing.providers.base import ProviderError, RefusedReadingError, WebhookEvent
from cloudoptics.platform.db import get_sessionmaker, scheduler_scope, scope
from cloudoptics.platform.jobs import defer_once
from cloudoptics.platform.settings import get_settings

log = logging.getLogger(__name__)

blueprint = procrastinate.Blueprint()

PROCESS_TASK = "billing:billing.process_event"
RUN_TASK = "billing:billing.run_task"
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
    "WHERE status = 'pending' AND attempts >= :max RETURNING provider, dedup_key, event_type"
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
        "second_subscription",
        "deleted_workspace",
        "duplicate_ended",
        "duplicate_already_ended",
        "change_unknown",
        "refused:amount_mismatch",
        "refused:price_mismatch",
        "refused:second_subscription",
    }
)
#: Outcomes worth another attempt later: an earlier event may make the workspace known, and a
#: Paystack payment waits for the subscription Paystack creates after it.
LATER = frozenset({"unknown", "awaiting_subscription"})


async def defer_event(app: procrastinate.App, provider: str, dedup_key: str) -> None:
    await defer_once(
        app,
        PROCESS_TASK,
        f"billing:{provider}:{dedup_key}",
        f"billing:{provider}",
        provider=provider,
        dedup_key=dedup_key,
    )


async def defer_task(app: procrastinate.App, task_id: uuid.UUID) -> None:
    await defer_once(
        app, RUN_TASK, f"billing:task:{task_id}", "billing:tasks", task_id=str(task_id)
    )


@blueprint.task(name="billing.run_task", queue="billing")
async def run_task(task_id: str) -> str:
    """Make one outbox call (``outbox.run_task``)."""
    if not get_settings().billing_enabled:
        return "billing_off"
    return await outbox.run_task(uuid.UUID(task_id), datetime.now(UTC))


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
        log.warning("billing: %s %s refused (%s)", provider, claimed.event_type, type(exc).__name__)
        await _close(provider, dedup_key, "failed", "refused", alert="event_refused", event=event)
        return "refused"
    except ProviderError as exc:
        log.warning(
            "billing: %s %s not read (%s)", provider, claimed.event_type, type(exc).__name__
        )
        if exc.retry and claimed.attempts < MAX_ATTEMPTS:
            await _leave(provider, dedup_key, "provider_error")
            return "retry"
        await _close(
            provider, dedup_key, "failed", "provider_error", alert="event_failed", event=event
        )
        return "failed"
    if reading.checkout is None and reading.subscription is None and reading.invoice is None:
        await _close(provider, dedup_key, "ignored", "not_billing")
        return "not_billing"
    # A lapsed checkout's payment that may still bind a Paystack subscription is asked of
    # Verify Transaction first, with no transaction open (review round 7, ADR-032 section 6).
    subs = [reading.subscription] if reading.subscription is not None else []
    cleared = await service.lapsed_unpaid(plugin.name, subs)
    async with get_sessionmaker()() as session, session.begin():
        applied = await service.apply_reading(session, plugin.name, reading, cleared=cleared)
        queued = outbox.take(session)
    await outbox.kick(queued)
    outcome = applied.outcome
    if outcome in LATER:
        if claimed.attempts < MAX_ATTEMPTS:
            await _leave(provider, dedup_key, outcome)
            return "retry"
        await _close(provider, dedup_key, "failed", outcome, alert="event_failed", event=event)
        return outcome
    await _close(provider, dedup_key, "done" if outcome in DONE else "ignored", outcome)
    return outcome


def _named(event_type: str, dedup_key: str) -> str:
    """How staff find an event in the provider's dashboard: its type and id (never its body)."""
    return f"{event_type}:{dedup_key}"


async def _close(
    provider: str,
    dedup_key: str,
    status: str,
    outcome: str,
    *,
    alert: str | None = None,
    event: WebhookEvent | None = None,
) -> None:
    async with get_sessionmaker()() as session, session.begin():
        await session.execute(
            CLOSE, {"p": provider, "k": dedup_key, "status": status, "outcome": outcome[:64]}
        )
        if alert is not None and event is not None:
            await outbox.alert(session, alert, provider, _named(event.event_type, dedup_key))
        queued = outbox.take(session)
    await outbox.kick(queued)


async def _leave(provider: str, dedup_key: str, outcome: str) -> None:
    async with get_sessionmaker()() as session, session.begin():
        await session.execute(LEAVE_PENDING, {"p": provider, "k": dedup_key, "outcome": outcome})


async def sweep_once(now: datetime) -> int:
    """Queue pending events again (in order received), close those out of attempts (staff are
    told), and forget closed ones after ``KEEP_CLOSED``; then lapse checkouts past their
    expiry, apply due plan changes, look for strays of changes before they start (review round
    3, F2(b)) and run the outbox. Returns how many events were queued."""
    async with get_sessionmaker()() as session, session.begin():
        gone = (await session.execute(GIVE_UP, {"max": MAX_ATTEMPTS})).all()
        for row in gone:
            await outbox.alert(
                session, "event_failed", row.provider, _named(row.event_type, row.dedup_key)
            )
        await session.execute(FORGET, {"before": now - KEEP_CLOSED})
        due = (await session.execute(DUE, {"max": MAX_ATTEMPTS, "before": now - RETRY_AFTER})).all()
        queued = outbox.take(session)
    await outbox.kick(queued)
    if get_settings().jobs_mode == "inline":
        for provider, dedup_key in due:
            await process_event(provider, dedup_key)
    else:
        from cloudoptics.platform.jobs import get_job_app

        app = get_job_app()
        for provider, dedup_key in due:
            await defer_event(app, provider, dedup_key)
    await lapse_checkouts(now)
    await changes.apply_due(now)
    await changes.reconcile(now)
    await outbox.sweep(now)
    return len(due)


async def lapse_checkouts(now: datetime) -> int:
    """Expire every workspace's checkouts past their expiry (a read never does), and their
    Stripe sessions at Stripe; returns how many workspaces had one."""
    async with get_sessionmaker()() as session, session.begin():
        await scheduler_scope(session)
        tenants = [
            r.tenant_id for r in await session.execute(service.LAPSED_WORKSPACES, {"now": now})
        ]
    for tenant_id in tenants:
        async with get_sessionmaker()() as session, session.begin():
            await scope(session, tenant_id=tenant_id)
            await service.expire_lapsed(session, now)
            queued = outbox.take(session)
        await outbox.kick(queued)
    return len(tenants)


@blueprint.periodic(cron="*/5 * * * *")
@blueprint.task(name="billing.sweep", queue="billing", queueing_lock="billing.sweep")
async def sweep(timestamp: int) -> int:
    if not get_settings().billing_enabled:
        return 0
    return await sweep_once(datetime.now(UTC))
