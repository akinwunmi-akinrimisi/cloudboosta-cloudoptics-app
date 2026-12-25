"""A Paystack plan change, made as an outbox task (PR #228 review round 1, S3 and S4).

Paystack has no in-place change: the current subscription is disabled first (founder decision
D6, still open: the customer is never charged twice) and a new one on the new plan is created
to start on the next payment date. The request only records the change (its guard row, a
``billing_checkout`` of kind ``change``, status ``starting``) and queues this task; the task
makes the calls with no database connection held, and records what Paystack then holds:

- done: the guard is ``scheduled`` with the new subscription and its start date, and the old
  subscription's state (set to end) is applied;
- no answer (a 5xx, a timeout): tried again later, the old subscription left disabled (the
  retry reuses a subscription it already made, ``providers.paystack``);
- refused, or the last attempt: the old subscription is enabled again, the guard is
  ``failed`` and audited; if enabling fails too, staff are told.

At the start date the new subscription's events and the old one's end come in any order; the
state machine binds the new one once the old one's period is over, and the sweep applies a due
change with no event at all (``apply_due``).
"""

from __future__ import annotations

import contextlib
import logging
import uuid
from datetime import datetime
from typing import Any, get_args

from sqlalchemy import text

from cloudoptics.audit import log as audit
from cloudoptics.billing import catalogue, outbox, service
from cloudoptics.billing.catalogue import RANK
from cloudoptics.billing.providers import registry
from cloudoptics.billing.providers.base import ProviderError, Reading
from cloudoptics.platform.db import get_sessionmaker, scheduler_scope, scope

log = logging.getLogger(__name__)

SET_STARTS = text("UPDATE billing_checkout SET starts_at = :starts WHERE id = :id")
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


async def run(row: Any, final: bool) -> tuple[str, str]:
    """The ``change_plan`` task: ``row.ref`` is the old subscription, ``row.checkout_id`` the
    guard. Returns the task's status and outcome; raises ``ProviderError`` to retry."""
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
        await _close_guard(owner, checkout_id, undone=None)
        return "failed", "stale"
    provider = registry.get(row.provider)
    upgrade = RANK[guard.plan] > RANK[stored.account.plan]
    try:
        current = await provider.subscriptions.fetch(row.ref)
        change = await provider.subscriptions.change(
            current,
            price,
            upgrade=upgrade,
            key=f"change-{checkout_id}",
            since=guard.created_at,
            final=final,
        )
        old = await provider.subscriptions.fetch(row.ref)
    except ProviderError as exc:
        if exc.retry and not final:
            raise
        log.warning("billing: a Paystack change failed (%s)", type(exc).__name__)
        old_now = None
        with contextlib.suppress(ProviderError):  # then only the guard is closed
            old_now = await provider.subscriptions.fetch(row.ref)
        await _close_guard(owner, checkout_id, undone=exc.undone, old=old_now)
        return "failed", "change_undone" if exc.undone is not False else "change_not_undone"
    async with get_sessionmaker()() as session, session.begin():
        await scope(session, tenant_id=owner)
        await service.update_checkout(
            session, checkout_id, "scheduled", subscription_ref=change.scheduled_ref
        )
        await session.execute(SET_STARTS, {"id": checkout_id, "starts": change.starts_at})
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
            session, provider.name, Reading(subscription=old), tenant_id=owner
        )
        queued = outbox.take(session)
    await outbox.kick(queued)
    return "done", "scheduled"


async def _close_guard(
    owner: uuid.UUID, checkout_id: uuid.UUID, *, undone: bool | None, old: Any = None
) -> None:
    """The change did not happen: its guard is failed (another change may start), audited,
    and the old subscription's state as Paystack holds it now is applied."""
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
            after={"plan": guard.plan, "undone": undone},
        )
        if old is not None:
            await service.apply_reading(
                session, guard.provider, Reading(subscription=old), tenant_id=owner
            )
        if undone is False:
            await outbox.alert(
                session,
                "change_not_undone",
                guard.provider,
                old.subscription_ref if old is not None else str(checkout_id),
                checkout_id=checkout_id,
            )
        queued = outbox.take(session)
    await outbox.kick(queued)


async def abandon(checkout_id: uuid.UUID) -> None:
    """A change task that ran out of attempts: its guard is failed, so the workspace is not
    left unable to change its plan."""
    for provider in get_args(catalogue.ProviderName):
        owner = await _owner(checkout_id, provider)
        if owner is not None:
            await _close_guard(owner, checkout_id, undone=None)
            return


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
