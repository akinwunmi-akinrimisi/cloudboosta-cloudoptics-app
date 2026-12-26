"""A Paystack plan change, made as an outbox task (PR #228 review round 1, S3 and S4).

Paystack has no in-place change: the current subscription is disabled first (founder decision
D6, still open: the customer is never charged twice) and a new one on the new plan is created
to start on the next payment date. The request only records the change (its guard row, a
``billing_checkout`` of kind ``change``, status ``starting``) and queues this task; the task
makes the calls with no database connection held, and records what Paystack then holds:

- the start date is read once, at the first attempt while the old subscription still renews,
  and kept on the guard (``starts_at``): a retry never reads it from a disabled subscription
  (review round 2, R2);
- done: the guard moves from ``starting`` to ``scheduled`` with the new subscription, once:
  a second run of the same change (one past its lease) ends the subscription it made, and a
  guard gone with its workspace leaves a tombstone and ends it (review round 2, R1 and 4(b));
  the old subscription's state (set to end) is applied;
- no answer (a 5xx, a timeout, the attempt out of time): tried again later, the old
  subscription left disabled (the retry reuses a subscription it already made,
  ``providers.paystack``);
- refused, or the last attempt: the old subscription is enabled again, the guard is
  ``failed`` and audited, and the old subscription is read again; unless it still renews,
  staff are told (``change_not_undone``).

At the start date the new subscription's events and the old one's end come in any order; the
state machine binds the new one once the old one's period is over, and the sweep applies a due
change with no event at all (``apply_due``).
"""

from __future__ import annotations

import contextlib
import logging
import uuid
from datetime import datetime
from types import SimpleNamespace
from typing import Any

from sqlalchemy import text

from cloudoptics.audit import log as audit
from cloudoptics.billing import outbox, service, state
from cloudoptics.billing.catalogue import RANK
from cloudoptics.billing.providers import registry
from cloudoptics.billing.providers.base import (
    PlanChange,
    ProviderError,
    Reading,
    SubscriptionReading,
)
from cloudoptics.platform.db import get_sessionmaker, scheduler_scope, scope

log = logging.getLogger(__name__)

SET_STARTS = text(
    "UPDATE billing_checkout SET starts_at = :starts, updated_at = now() "
    "WHERE id = :id AND status = 'starting' AND starts_at IS NULL"
)
#: The change record moves to ``scheduled`` once, by the run that wins (review round 2, R1).
SCHEDULE = text(
    "UPDATE billing_checkout SET status = 'scheduled', subscription_ref = :sub, "
    "starts_at = :starts, updated_at = now() WHERE id = :id AND status = 'starting' RETURNING id"
)
DUE_CHANGES = text(
    "SELECT tenant_id, id, provider, subscription_ref FROM billing_checkout "
    "WHERE kind = 'change' AND status = 'scheduled' AND starts_at <= :now "
    "ORDER BY starts_at LIMIT 100"
)


async def _owner(checkout_id: uuid.UUID, provider: str) -> uuid.UUID | None:
    async with get_sessionmaker()() as session, session.begin():
        found = (
            await session.execute(
                service.OWNER, {"provider": provider, "kind": "checkout", "ref": str(checkout_id)}
            )
        ).scalar()
    return uuid.UUID(str(found)) if found is not None else None


def _renewing(reading: SubscriptionReading | None) -> bool:
    return (
        reading is not None
        and reading.status in state.LIVE_STATUSES
        and not reading.cancel_at_period_end
    )


async def run(row: Any, final: bool) -> tuple[str, str]:
    """The ``change_plan`` task: ``row.ref`` is the old subscription, ``row.checkout_id`` the
    change record. Returns the task's status and outcome; raises ``ProviderError`` to retry."""
    checkout_id: uuid.UUID = row.checkout_id
    owner = await _owner(checkout_id, row.provider)
    if owner is None:
        return "done", "no_workspace"  # deleted meanwhile: its subscriptions were ended
    async with get_sessionmaker()() as session, session.begin():
        await scope(session, tenant_id=owner)
        guard = await service.get_checkout(session, checkout_id)
        stored = await service.load(session, owner)
    if guard is None or guard.kind != "change" or guard.status != "starting":
        return "done", "not_pending"
    price = service.cat().by_ref(guard.provider, guard.price_ref)
    if price is None or stored.account.subscription_ref != row.ref:
        await _close_guard(owner, checkout_id, "stale")
        return "failed", "stale"
    provider = registry.get(row.provider)
    upgrade = RANK[guard.plan] > RANK[stored.account.plan]
    starts = guard.starts_at
    try:
        current = await provider.subscriptions.fetch(row.ref)
        if starts is None:
            # The first attempt keeps the start date, read while the old subscription still
            # renews: a retry never reads it from one already disabled (review round 2, R2).
            starts = current.period_end
            if starts is None:
                raise ProviderError("the Paystack subscription has no next payment", retry=False)
            await _keep_start(owner, checkout_id, starts)
        change = await provider.subscriptions.change(
            current,
            price,
            upgrade=upgrade,
            key=f"change-{checkout_id}",
            since=guard.created_at,
            final=final,
            starts_at=starts,
        )
        old = await provider.subscriptions.fetch(row.ref)
    except ProviderError as exc:
        if exc.retry and not final:
            raise
        log.warning("billing: a Paystack change failed (%s)", type(exc).__name__)
        outcome = await _not_made(owner, checkout_id, row, provider, exc.undone)
        return "failed", outcome
    return "done", await _record(owner, checkout_id, row.provider, guard, change, old)


async def _keep_start(owner: uuid.UUID, checkout_id: uuid.UUID, starts: datetime) -> None:
    async with get_sessionmaker()() as session, session.begin():
        await scope(session, tenant_id=owner)
        await session.execute(SET_STARTS, {"id": checkout_id, "starts": starts})


async def _not_made(
    owner: uuid.UUID, checkout_id: uuid.UUID, row: Any, provider: Any, undone: bool | None
) -> str:
    """The last attempt failed (or Paystack refused): read the old subscription again. If it
    still renews nothing is lost; otherwise staff are told (review round 2, R2). The outcome
    says what happened: ``change_undone`` only when the old one was enabled again."""
    old_now: SubscriptionReading | None = None
    with contextlib.suppress(ProviderError):  # unread: not known to renew, so staff are told
        old_now = await provider.subscriptions.fetch(row.ref)
    if _renewing(old_now):
        outcome = "change_undone" if undone else "change_not_made"
    elif undone is True and old_now is None:
        outcome = "change_undone"  # enabled again; only the read after it failed
    else:
        outcome = "change_not_undone"
    await _close_guard(owner, checkout_id, outcome, old=old_now)
    return outcome


async def _record(
    owner: uuid.UUID,
    checkout_id: uuid.UUID,
    provider_name: str,
    guard: service.CheckoutRow,
    change: PlanChange,
    old: SubscriptionReading,
) -> str:
    """Record the change made, once. A run that loses the record (another run past the lease
    recorded its own subscription) ends the one it made; a record gone with its workspace
    (deleted while the calls were made) leaves a tombstone and ends it (review round 2, R1)."""
    made = change.scheduled_ref
    assert made is not None
    async with get_sessionmaker()() as session, session.begin():
        await scope(session, tenant_id=owner)
        won = (
            await session.execute(
                SCHEDULE, {"id": checkout_id, "sub": made, "starts": change.starts_at}
            )
        ).first()
        if won is not None:
            outcome = "scheduled"
            await audit.record(
                session,
                tenant_id=owner,
                actor=service.SYSTEM,
                action="billing.plan_change_scheduled",
                target_type="billing_account",
                target_id=str(owner),
                after={
                    "plan": guard.plan,
                    "startsAt": change.starts_at.isoformat() if change.starts_at else None,
                },
            )
            await service.apply_reading(
                session, guard.provider, Reading(subscription=old), tenant_id=owner
            )
        else:
            now_row = await service.get_checkout(session, checkout_id)
            if now_row is None:
                outcome = "no_workspace_ended"
                log.warning("billing: a change's subscription outlived its workspace")
                found = (
                    await session.execute(
                        service.TOMBSTONED,
                        {
                            "provider": provider_name,
                            "sub": "",
                            "checkout": str(checkout_id),
                            "session": "",
                        },
                    )
                ).first()
                await session.execute(
                    service.TOMBSTONE,
                    {
                        "provider": provider_name,
                        "kind": "subscription",
                        "ref": made,
                        "deletion": found.deletion_id if found is not None else checkout_id,
                    },
                )
                await outbox.enqueue(
                    session, "end_subscription", provider_name, made, "workspace_deleted"
                )
            elif now_row.subscription_ref == made:
                outcome = "already_scheduled"
            else:
                outcome = "duplicate_ended"
                log.warning("billing: a change run twice made a second subscription")
                await audit.record(
                    session,
                    tenant_id=owner,
                    actor=service.SYSTEM,
                    action="billing.plan_change_duplicate_ended",
                    target_type="billing_account",
                    target_id=str(owner),
                    after={"plan": guard.plan},
                )
                await outbox.enqueue(
                    session, "end_subscription", provider_name, made, "duplicate_change"
                )
        queued = outbox.take(session)
    await outbox.kick(queued)
    return outcome


async def _close_guard(
    owner: uuid.UUID, checkout_id: uuid.UUID, outcome: str, *, old: Any = None
) -> None:
    """The change did not happen: its record is failed (another change may start), audited,
    and the old subscription's state as Paystack holds it now is applied. Staff are told when
    the old one may not renew (``change_not_undone``)."""
    async with get_sessionmaker()() as session, session.begin():
        await scope(session, tenant_id=owner)
        guard = await service.get_checkout(session, checkout_id)
        if guard is None or guard.status != "starting":
            return
        await service.update_checkout(session, checkout_id, "failed")
        await audit.record(
            session,
            tenant_id=owner,
            actor=service.SYSTEM,
            action="billing.plan_change_failed",
            target_type="billing_account",
            target_id=str(owner),
            after={"plan": guard.plan, "outcome": outcome},
        )
        if old is not None:
            await service.apply_reading(
                session, guard.provider, Reading(subscription=old), tenant_id=owner
            )
        if outcome == "change_not_undone":
            await outbox.alert(
                session,
                "change_not_undone",
                guard.provider,
                old.subscription_ref if old is not None else guard.subscription_ref or "",
                checkout_id=checkout_id,
            )
        queued = outbox.take(session)
    await outbox.kick(queued)


async def abandon(checkout_id: uuid.UUID, provider_name: str, old_ref: str) -> None:
    """A change task out of attempts or out of time on its last one: the old subscription is
    read again as on a failed last attempt (staff told unless it still renews), and its record
    failed, so the workspace is not left unable to change its plan."""
    owner = await _owner(checkout_id, provider_name)
    if owner is None:
        return
    row = SimpleNamespace(ref=old_ref)
    await _not_made(owner, checkout_id, row, registry.get(provider_name), None)


async def apply_due(now: datetime) -> int:
    """The sweep: each scheduled change whose start date has passed is read from the provider
    (the old subscription, then the new one) and applied, so the workspace moves to the new
    plan even if no event about it ever arrives. Returns how many were read."""
    async with get_sessionmaker()() as session, session.begin():
        await scheduler_scope(session)
        due = list(await session.execute(DUE_CHANGES, {"now": now}))
    for row in due:
        provider = registry.get(row.provider)
        async with get_sessionmaker()() as session, session.begin():
            await scope(session, tenant_id=row.tenant_id)
            stored = await service.load(session, row.tenant_id)
        try:
            readings = []
            old_ref = stored.account.subscription_ref
            if old_ref and old_ref != row.subscription_ref:
                readings.append(await provider.subscriptions.fetch(old_ref))
            readings.append(await provider.subscriptions.fetch(row.subscription_ref))
        except ProviderError as exc:
            log.warning("billing: a due change was not read (%s)", type(exc).__name__)
            continue
        async with get_sessionmaker()() as session, session.begin():
            await scope(session, tenant_id=row.tenant_id)
            for reading in readings:
                await service.apply_reading(
                    session, provider.name, Reading(subscription=reading), tenant_id=row.tenant_id
                )
            queued = outbox.take(session)
        await outbox.kick(queued)
    return len(due)
