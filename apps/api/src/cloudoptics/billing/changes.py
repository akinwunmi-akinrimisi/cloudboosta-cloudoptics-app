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
- refused, or the last attempt (failed, out of time or out of attempts): the old subscription
  is enabled again, and before the outcome is chosen the old subscription is read again and
  the new one looked for (review round 3, F1). One found while the old one no longer renews
  is the change, made late: it is recorded (``adopted_late``). One found while the old one
  renews again is ended. With none found the guard is ``failed`` and audited, and staff are
  told unless the old one still renews (``change_not_undone``). When the look gets no answer
  the outcome is unknown and staff are told to check both subscriptions (``change_unknown``),
  never to enable the old one (with a new one there, that charges twice).

Paystack may commit a create after the change looked for it (review round 3, F2). The stray
is found with the same rules and ended, the recorded subscription kept: when the change is
recorded (``_record``), by the sweep before the start date (``reconcile``), and by the stray's
own webhook (``service``). A stray of a failed change is ended while the old plan renews; if
the old plan will end, staff are told to check both.

At the start date the new subscription's events and the old one's end come in any order; the
state machine binds the new one once the old one's period is over, and the sweep applies a due
change with no event at all (``apply_due``).
"""

from __future__ import annotations

import contextlib
import logging
import uuid
from collections.abc import Iterable
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import text

from cloudoptics.audit import log as audit
from cloudoptics.billing import outbox, service, state
from cloudoptics.billing.catalogue import RANK, Price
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
#: The sweep looks for a change's strays (review round 3, F2(b)) twice before its start date:
#: an hour after the change was recorded, when the outbox has long finished with it (eight
#: attempts, two minutes apart, under a five-minute lease each: under an hour), and again in
#: the hour before it starts, as every stray first charges at the start date. A look that
#: gets no answer is tried again at the next sweep.
LOOK_AFTER = timedelta(hours=1)
LOOK_BEFORE = timedelta(hours=1)
TO_RECONCILE = text(
    "SELECT tenant_id, id, provider FROM billing_checkout "
    "WHERE kind = 'change' AND provider = 'paystack' AND status IN ('scheduled', 'failed') "
    "AND starts_at > :now AND ("
    "(checked_at IS NULL AND :now >= LEAST(updated_at + :after, starts_at - :before)) "
    "OR (checked_at < starts_at - :before AND :now >= starts_at - :before)"
    ") ORDER BY starts_at LIMIT 50"
)
CHECKED = text("UPDATE billing_checkout SET checked_at = :now WHERE id = :id")
#: How many subscriptions a change passes over (not its own to take) before it tries later.
MAX_PASSED = 3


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
        customer = stored.customer_ref or current.customer_ref
        # A subscription found to reuse that is not this change's to take (another
        # workspace holds it, or a payment may still bind it) is passed over and a new one
        # made (review round 4, P6). Each round passes over one more.
        passed: list[str] = []
        while True:
            change = await provider.subscriptions.change(
                current,
                price,
                upgrade=upgrade,
                key=f"change-{checkout_id}",
                since=guard.created_at,
                final=final,
                starts_at=starts,
                exclude=tuple(passed),
            )
            # Anything else this change made (a create Paystack committed late): ended on
            # recording.
            found = await _look(provider, customer, price, starts, guard.created_at)
            made = change.scheduled_ref
            if not change.reused or made is None:
                break
            if found is None:
                # Reused, but the look that says whether it is this change's to take got no
                # answer: unknown, never "not taken" (review round 5, R5-a). Nothing is made
                # meanwhile: the attempt is tried again, and the last one's look decides.
                raise ProviderError("the change's subscriptions were not read", retry=True)
            if not await _taken(owner, row.provider, made, found):
                break
            if len(passed) >= MAX_PASSED:
                raise ProviderError("Paystack's subscriptions are not this change's", retry=True)
            log.warning("billing: a change passed over a subscription not its own")
            passed.append(made)
        old = await provider.subscriptions.fetch(row.ref)
    except ProviderError as exc:
        if exc.retry and not final:
            raise
        log.warning("billing: a Paystack change failed (%s)", type(exc).__name__)
        outcome = await _not_made(owner, checkout_id, row.ref, provider, exc.undone)
        return ("done" if outcome == "adopted_late" else "failed"), outcome
    return "done", await _record(
        owner, checkout_id, row.provider, guard, change, old, found=found or ()
    )


async def _keep_start(owner: uuid.UUID, checkout_id: uuid.UUID, starts: datetime) -> None:
    async with get_sessionmaker()() as session, session.begin():
        await scope(session, tenant_id=owner)
        await session.execute(SET_STARTS, {"id": checkout_id, "starts": starts})


async def _look(
    provider: Any,
    customer_ref: str | None,
    price: Price | None,
    starts: datetime | None,
    since: datetime,
) -> list[SubscriptionReading] | None:
    """What the change made, as Paystack holds it now: nothing when no start date was kept (no
    create was ever sent), ``None`` when the look gets no answer (unknown, never "none")."""
    if starts is None:
        return []
    if price is None or customer_ref is None:
        return None
    try:
        found: list[SubscriptionReading] = await provider.subscriptions.made_by_change(
            customer_ref, price, starts, since
        )
    except ProviderError as exc:
        log.warning("billing: a change's subscriptions were not read (%s)", type(exc).__name__)
        return None
    return found


async def _not_made(
    owner: uuid.UUID,
    checkout_id: uuid.UUID,
    old_ref: str,
    provider: Any,
    undone: bool | None,
) -> str:
    """The last attempt failed (or Paystack refused): before the outcome is chosen, the old
    subscription is read again and what the change made is looked for (review round 3, F1).

    - a new one found, the old one read and no longer renewing: the change was made after
      all, and is recorded (``adopted_late``; nothing to tell staff);
    - a new one found while the old one renews again (read so, or its enable confirmed): it
      is ended, and the outcome says whether the old one was enabled again
      (``change_undone``) or never stopped (``change_not_made``);
    - none found: as before, staff are told unless the old one renews (``change_not_undone``);
    - the look gets no answer, or a new one is found beside an old one that cannot be read:
      ``change_unknown``, and staff are told to check both subscriptions, never to enable."""
    async with get_sessionmaker()() as session, session.begin():
        await scope(session, tenant_id=owner)
        guard = await service.get_checkout(session, checkout_id)
        stored = await service.load(session, owner)
    if guard is None or guard.kind != "change" or guard.status != "starting":
        return "not_pending"
    price = service.cat().by_ref(guard.provider, guard.price_ref)
    old_now: SubscriptionReading | None = None
    with contextlib.suppress(ProviderError):  # unread: not known to renew
        old_now = await provider.subscriptions.fetch(old_ref)
    customer = stored.customer_ref or (old_now.customer_ref if old_now is not None else None)
    found = await _look(provider, customer, price, guard.starts_at, guard.created_at)
    if found:
        # Never one another workspace holds or a payment may still bind (review round 4).
        found = [
            f for f in found if not await _taken(owner, guard.provider, f.subscription_ref, found)
        ]
    # Enabled again and confirmed, though the read after it failed: it renews.
    renews = _renewing(old_now) or (undone is True and old_now is None)
    if found and old_now is not None and not renews:
        change = PlanChange(
            reading=None, scheduled_ref=found[0].subscription_ref, starts_at=guard.starts_at
        )
        log.warning("billing: a change Paystack made late is taken as the change")
        return await _record(
            owner, checkout_id, guard.provider, guard, change, old_now, found=found, adopted=True
        )
    strays: list[SubscriptionReading] = []
    if found is None or (found and not renews):
        outcome = "change_unknown"
    elif renews:
        outcome = "change_undone" if undone else "change_not_made"
        strays = found
    else:
        outcome = "change_not_undone"
    cleared = await service.lapsed_unpaid(guard.provider, strays)
    await _close_guard(
        owner, checkout_id, outcome, old=old_now, old_ref=old_ref, strays=strays, cleared=cleared
    )
    return outcome


async def _record(
    owner: uuid.UUID,
    checkout_id: uuid.UUID,
    provider_name: str,
    guard: service.CheckoutRow,
    change: PlanChange,
    old: SubscriptionReading | None,
    *,
    found: Iterable[SubscriptionReading] = (),
    adopted: bool = False,
) -> str:
    """Record the change made, once. A run that loses the record (another run past the lease
    recorded its own subscription) ends the one it made; a record gone with its workspace
    (deleted while the calls were made) leaves a tombstone and ends it (review round 2, R1).
    Anything else ``found`` that the change made (Paystack committed a create late) is ended
    too, the recorded subscription kept (review round 3, F2(a)), unless it is not this
    change's alone to end (``_strays``). ``adopted``: the change was found by the last attempt
    after it failed (review round 3, F1)."""
    made = change.scheduled_ref
    assert made is not None
    found = list(found)
    cleared = await service.lapsed_unpaid(provider_name, found)
    async with get_sessionmaker()() as session, session.begin():
        await scope(session, tenant_id=owner)
        won = (
            await session.execute(
                SCHEDULE, {"id": checkout_id, "sub": made, "starts": change.starts_at}
            )
        ).first()
        kept: str | None = made
        if won is not None:
            outcome = "adopted_late" if adopted else "scheduled"
            await audit.record(
                session,
                tenant_id=owner,
                actor=service.SYSTEM,
                action="billing.plan_change_adopted_late"
                if adopted
                else "billing.plan_change_scheduled",
                target_type="billing_account",
                target_id=str(owner),
                after={
                    "plan": guard.plan,
                    "startsAt": change.starts_at.isoformat() if change.starts_at else None,
                },
            )
            if old is not None:
                await service.apply_reading(
                    session, guard.provider, Reading(subscription=old), tenant_id=owner
                )
        else:
            now_row = await service.get_checkout(session, checkout_id)
            if now_row is None:
                outcome = "no_workspace_ended"
                log.warning("billing: a change's subscription outlived its workspace")
                strays, _ = await _strays(session, provider_name, checkout_id, found, made, cleared)
                await _end_with_workspace(session, provider_name, checkout_id, [made, *strays])
            elif now_row.subscription_ref == made:
                outcome = "already_scheduled"
            else:
                outcome = "duplicate_ended"
                log.warning("billing: a change run twice made a second subscription")
                kept = now_row.subscription_ref
        if outcome != "no_workspace_ended":
            strays, _ = await _strays(session, provider_name, checkout_id, found, kept, cleared)
            ours = [made] if made != kept else []
            await _end_strays(session, owner, provider_name, guard.plan, [*ours, *strays])
        queued = outbox.take(session)
    await outbox.kick(queued)
    return outcome


async def _held(session: Any, provider_name: str, ref: str) -> bool:
    """Whether a workspace holds the subscription (its plan, or a change or checkout of it)."""
    found = await session.execute(
        service.OWNER, {"provider": provider_name, "kind": "subscription", "ref": ref}
    )
    return found.scalar() is not None


async def _taken(
    owner: uuid.UUID, provider_name: str, ref: str, found: list[SubscriptionReading] | None
) -> bool:
    """Whether a subscription a change found is not the change's to take (review round 4, P6):
    another workspace holds it, or a payment may still bind it (``service.payment_may_bind``,
    with its reading from ``found``, the look's answer). Paystack charges every subscription
    at one time of day, so one payer's subscriptions due the same day look alike to a
    change's rules. Not in the look's answer: whether a payment may bind it is unknown, so it
    is taken as not the change's (review round 5, R5-a)."""
    reading = next((f for f in found or () if f.subscription_ref == ref), None)
    if reading is None:
        return True
    cleared = await service.lapsed_unpaid(provider_name, [reading])
    async with get_sessionmaker()() as session, session.begin():
        await scope(session, tenant_id=owner)
        holder = await service._owner(session, provider_name, "subscription", ref)
        if holder is not None and holder != owner:
            return True
        return await service.payment_may_bind(session, provider_name, reading, cleared)


async def _strays(
    session: Any,
    provider_name: str,
    change_id: uuid.UUID,
    found: Iterable[SubscriptionReading],
    kept: str | None,
    cleared: service.Cleared | None = None,
) -> tuple[list[str], bool]:
    """Which of what a change found are its strays to end: not the one ``kept``, not one a
    workspace holds, not one a payment may still bind (review round 4, P5: left, and looked
    at again), and not one another change is like (``service.changes_like``: two of one
    payer's changes alike are not ours to choose between; its webhook reports it). One no
    other change is like is this change's, also when its record went with its deleted
    workspace (review round 5, R5-b). ``cleared``: what Verify Transaction said of lapsed
    checkouts, asked before the transaction (``service.lapsed_unpaid``; review round 7).
    Returns them and whether any was left for a payment."""
    strays: list[str] = []
    waiting = False
    for sub in found:
        ref = sub.subscription_ref
        if ref == kept or ref in strays or await _held(session, provider_name, ref):
            continue
        if await service.payment_may_bind(session, provider_name, sub, cleared):
            log.warning("billing: a subscription a payment may still bind is left to it")
            waiting = True
            continue
        alike = [c for _, c in await service.changes_like(session, provider_name, sub)]
        if any(c != change_id for c in alike):
            log.warning("billing: a subscription alike to another change is left")
            continue
        strays.append(ref)
    return strays, waiting


async def _end_strays(
    session: Any,
    owner: uuid.UUID,
    provider_name: str,
    plan: str,
    refs: Iterable[str],
) -> int:
    """End each of a change's subscriptions given (``_strays``) that no workspace holds, each
    audited (``billing.plan_change_duplicate_ended``). Returns how many."""
    ended = 0
    for ref in dict.fromkeys(refs):
        if await _held(session, provider_name, ref):
            continue
        await audit.record(
            session,
            tenant_id=owner,
            actor=service.SYSTEM,
            action="billing.plan_change_duplicate_ended",
            target_type="billing_account",
            target_id=str(owner),
            after={"plan": plan},
        )
        await outbox.enqueue(session, "end_subscription", provider_name, ref, "duplicate_change")
        ended += 1
    return ended


async def _end_with_workspace(
    session: Any, provider_name: str, checkout_id: uuid.UUID, refs: Iterable[str]
) -> None:
    """A deleted workspace's change made these: each keeps a tombstone and is ended."""
    found = (
        await session.execute(
            service.TOMBSTONED,
            {"provider": provider_name, "sub": "", "checkout": str(checkout_id), "session": ""},
        )
    ).first()
    for ref in dict.fromkeys(refs):
        if await _held(session, provider_name, ref):
            continue
        await session.execute(
            service.TOMBSTONE,
            {
                "provider": provider_name,
                "kind": "subscription",
                "ref": ref,
                "deletion": found.deletion_id if found is not None else checkout_id,
            },
        )
        await outbox.enqueue(session, "end_subscription", provider_name, ref, "workspace_deleted")


async def _close_guard(
    owner: uuid.UUID,
    checkout_id: uuid.UUID,
    outcome: str,
    *,
    old: Any = None,
    old_ref: str = "",
    strays: Iterable[SubscriptionReading] = (),
    cleared: service.Cleared | None = None,
) -> None:
    """The change did not happen: its record is failed (another change may start), audited,
    and the old subscription's state as Paystack holds it now is applied. Any subscription it
    made is ended (``strays``: the old one renews again). Staff are told when the old one may
    not renew (``change_not_undone``) or the outcome is unknown (``change_unknown``)."""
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
        to_end, _ = await _strays(session, guard.provider, checkout_id, strays, None, cleared)
        await _end_strays(session, owner, guard.provider, guard.plan, to_end)
        if outcome in ("change_not_undone", "change_unknown"):
            ref = old.subscription_ref if old is not None else old_ref
            await outbox.alert(session, outcome, guard.provider, ref, checkout_id=checkout_id)
        queued = outbox.take(session)
    await outbox.kick(queued)


async def abandon(checkout_id: uuid.UUID, provider_name: str, old_ref: str) -> str | None:
    """A change task out of attempts or out of time on its last one (which may have been cut
    off after Paystack made the new subscription): as on a failed last attempt, the old
    subscription is read again and the new one looked for first (review round 3, F1), and the
    record is closed, so the workspace is not left unable to change its plan. Returns the
    outcome; ``None`` when the workspace is gone (its deletion ended its subscriptions)."""
    owner = await _owner(checkout_id, provider_name)
    if owner is None:
        return None
    return await _not_made(owner, checkout_id, old_ref, registry.get(provider_name), None)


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


async def reconcile(now: datetime) -> int:
    """The sweep's look for a change's strays before its start date (review round 3, F2(b);
    when, ``TO_RECONCILE``): what the change made is listed with the change's own rules, and
    any the workspace does not hold is a stray. A recorded change keeps its subscription and
    the strays are ended. A failed change's strays are ended while the workspace's plan
    renews; if it will end, staff are told to check both. Returns how many were looked at."""
    async with get_sessionmaker()() as session, session.begin():
        await scheduler_scope(session)
        due = list(
            await session.execute(
                TO_RECONCILE, {"now": now, "after": LOOK_AFTER, "before": LOOK_BEFORE}
            )
        )
    for row in due:
        provider = registry.get(row.provider)
        async with get_sessionmaker()() as session, session.begin():
            await scope(session, tenant_id=row.tenant_id)
            guard = await service.get_checkout(session, row.id)
            stored = await service.load(session, row.tenant_id)
        if guard is None:
            continue
        price = service.cat().by_ref(guard.provider, guard.price_ref)
        found = await _look(provider, stored.customer_ref, price, guard.starts_at, guard.created_at)
        if found is None:
            continue  # looked for again at the next sweep
        found = [f for f in found if f.subscription_ref != guard.subscription_ref]
        old: SubscriptionReading | None = None
        if guard.status == "failed" and found and stored.account.subscription_ref:
            try:
                old = await provider.subscriptions.fetch(stored.account.subscription_ref)
            except ProviderError as exc:
                log.warning("billing: a change's old plan was not read (%s)", type(exc).__name__)
                continue
        cleared = await service.lapsed_unpaid(provider.name, found)
        async with get_sessionmaker()() as session, session.begin():
            await scope(session, tenant_id=row.tenant_id)
            strays, waiting = await _strays(
                session, provider.name, guard.id, found, guard.subscription_ref, cleared
            )
            if strays and (guard.status == "scheduled" or _renewing(old)):
                log.warning("billing: a change's stray subscription is ended")
                await _end_strays(session, row.tenant_id, provider.name, guard.plan, strays)
            elif strays:
                await outbox.alert(
                    session, "change_unknown", provider.name, strays[0], checkout_id=guard.id
                )
            if not waiting:  # one a payment may still bind: looked at again next sweep
                await session.execute(CHECKED, {"id": row.id, "now": now})
            queued = outbox.take(session)
        await outbox.kick(queued)
    return len(due)
