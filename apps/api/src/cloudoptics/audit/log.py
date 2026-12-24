"""Append-only, hash-chained audit log (docs/09 §1.5, threat T6).

Each tenant (and the platform, tenant ``NULL``) has its own chain:
``row_hash = sha256(prev_hash || canonical_json(record))``. A transaction-scoped advisory
lock serialises appends per chain, so concurrent writers cannot fork it. The app role has
INSERT and SELECT only, so rows cannot be edited; ``verify_chain`` detects tampering by a
privileged user.

Invariant: a row's ``prev_hash`` is the ``row_hash`` of the newest earlier row of the same
chain, whatever the writer's RLS scope. A tenant row can only be written in that tenant's
scope (``audit_append``), which also shows the tenant's rows, so a plain SELECT finds the
head. Platform rows are visible to no ordinary app session, so their head comes from
``audit_platform_head()`` (SECURITY DEFINER, migration 0037), which returns the hash only.

Platform rows written before migration 0037 were all stored unlinked (``prev_hash`` NULL);
their hashes are kept. ``verify_chain`` accepts that unlinked prefix, checking each row's
hash on its own, and from the first linked row on requires every row to link.

Retention (ADR-027 §3, decision R4): ``audit_purge()`` (migration 0079) removes a chain's
oldest entries without breaking verification, and only while the ``audit`` class is enabled
in ``retention_policy`` (at least 365 days; the period comes from that table, never from the
caller). It appends an anchor first, an entry with the action ``audit.purged`` whose ``after``
holds ``throughId`` (the last entry removed), ``throughHash`` (its ``row_hash``), ``count``,
``totalPurged`` and ``olderThan``; the database hashes and links it like any entry (the same
canonical form as ``_canonical``), then deletes the entries up to ``throughId``. The app role
cannot write an ``audit.purged`` entry itself (a restrictive policy). ``verify_chain`` starts
from the newest anchor: no entry at or before its ``throughId`` may remain, the first kept
entry must link to ``throughHash``, and every entry from there on, the anchor included, is
checked as before. Changing a kept entry or the anchor is detected; so is deleting the anchor
(the first kept entry then links to nothing).
"""

from __future__ import annotations

import hashlib
import json
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

# ``connect_invite``: a step taken through a connect invite (ADR-022); ``id`` is the invite.
ActorType = Literal["user", "system", "staff", "connect_invite"]

TENANT_HEAD = text("SELECT row_hash FROM audit_log WHERE tenant_id = :t ORDER BY id DESC LIMIT 1")
PLATFORM_HEAD = text("SELECT audit_platform_head()")

PURGE_ACTION = "audit.purged"
CHAIN_LOCK = text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))")
CHAIN_ROWS = text(
    "SELECT id, tenant_id, actor_type, actor_id, action, target_type, target_id, before, "
    "after, occurred_at, prev_hash, row_hash FROM audit_log "
    "WHERE tenant_id IS NOT DISTINCT FROM :t AND id > :after ORDER BY id"
)
LATEST_ANCHOR = text(
    "SELECT id, after FROM audit_log WHERE tenant_id IS NOT DISTINCT FROM :t "
    "AND action = :a ORDER BY id DESC LIMIT 1"
)
COUNT_THROUGH = text(
    "SELECT count(*) FROM audit_log WHERE tenant_id IS NOT DISTINCT FROM :t AND id <= :through"
)
PURGE = text("SELECT outcome, affected, through_id FROM audit_purge(:t, :apply)")


@dataclass(frozen=True)
class Actor:
    type: ActorType
    id: uuid.UUID | None = None
    ip: str | None = None
    user_agent: str | None = None


def _canonical(record: dict[str, Any]) -> bytes:
    return json.dumps(record, sort_keys=True, separators=(",", ":"), default=str).encode()


def _row_hash(prev_hash: bytes | None, record: dict[str, Any]) -> bytes:
    return hashlib.sha256((prev_hash or b"") + _canonical(record)).digest()


async def record(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID | None,
    actor: Actor,
    action: str,
    target_type: str | None = None,
    target_id: str | None = None,
    before: dict[str, Any] | None = None,
    after: dict[str, Any] | None = None,
) -> None:
    await _lock(session, tenant_id)
    prev = await _head(session, tenant_id)
    occurred_at = (await session.execute(text("SELECT now()"))).scalar_one()
    rec = {
        "tenant_id": str(tenant_id) if tenant_id else None,
        "actor_type": actor.type,
        "actor_id": str(actor.id) if actor.id else None,
        "action": action,
        "target_type": target_type,
        "target_id": target_id,
        "before": before,
        "after": after,
        "occurred_at": occurred_at.astimezone(UTC).isoformat(),
    }
    await session.execute(
        text(
            "INSERT INTO audit_log (tenant_id, actor_type, actor_id, action, target_type, "
            "target_id, before, after, ip, user_agent, occurred_at, prev_hash, row_hash) "
            "VALUES (:tenant_id, :actor_type, :actor_id, :action, :target_type, :target_id, "
            "CAST(:before AS jsonb), CAST(:after AS jsonb), CAST(:ip AS inet), :ua, "
            ":occurred_at, :prev_hash, :row_hash)"
        ),
        {
            "tenant_id": tenant_id,
            "actor_type": actor.type,
            "actor_id": actor.id,
            "action": action,
            "target_type": target_type,
            "target_id": target_id,
            "before": json.dumps(before, default=str) if before is not None else None,
            "after": json.dumps(after, default=str) if after is not None else None,
            "ip": actor.ip,
            "ua": actor.user_agent,
            "occurred_at": occurred_at,
            "prev_hash": prev,
            "row_hash": _row_hash(prev, rec),
        },
    )


async def _lock(session: AsyncSession, tenant_id: uuid.UUID | None) -> None:
    """Serialise appends (and purges) per chain until the transaction ends."""
    chain = str(tenant_id) if tenant_id else "platform"
    await session.execute(CHAIN_LOCK, {"k": f"audit:{chain}"})


async def _head(session: AsyncSession, tenant_id: uuid.UUID | None) -> bytes | None:
    """The chain's newest ``row_hash`` (see the invariant in the module docstring)."""
    if tenant_id is None:
        head = (await session.execute(PLATFORM_HEAD)).scalar_one()
    else:
        head = (await session.execute(TENANT_HEAD, {"t": tenant_id})).scalar_one_or_none()
    return bytes(head) if head is not None else None


@dataclass(frozen=True)
class AuditEntry:
    id: int
    actor_type: str
    actor_id: uuid.UUID | None
    action: str
    target_type: str | None
    target_id: str | None
    before: dict[str, Any] | None
    after: dict[str, Any] | None
    occurred_at: datetime


async def list_entries(
    session: AsyncSession, tenant_id: uuid.UUID, limit: int = 50
) -> list[AuditEntry]:
    rows = await session.execute(
        text(
            "SELECT id, actor_type, actor_id, action, target_type, target_id, before, after, "
            "occurred_at FROM audit_log WHERE tenant_id = :t ORDER BY id DESC LIMIT :n"
        ),
        {"t": tenant_id, "n": limit},
    )
    return [AuditEntry(**r._mapping) for r in rows]


@dataclass(frozen=True)
class Anchor:
    """Where the kept part of a chain starts: after ``through_id``, linked to ``through_hash``."""

    through_id: int
    through_hash: bytes | None
    total_purged: int


NO_ANCHOR = Anchor(0, None, 0)


def _anchor(after: Any) -> Anchor | None:
    """The anchor's fields, or None if they are not what ``audit_purge()`` writes."""
    try:
        through, digest, total = after["throughId"], after["throughHash"], after["totalPurged"]
        if not (isinstance(through, int) and isinstance(total, int) and isinstance(digest, str)):
            return None
        return Anchor(through, bytes.fromhex(digest), total)
    except (KeyError, TypeError, ValueError):
        return None


async def _start(session: AsyncSession, tenant_id: uuid.UUID | None) -> Anchor | None:
    """The newest anchor, NO_ANCHOR for a chain never purged, None for a broken one (a bad
    anchor, or entries left at or before the anchor's ``throughId``)."""
    row = (await session.execute(LATEST_ANCHOR, {"t": tenant_id, "a": PURGE_ACTION})).one_or_none()
    if row is None:
        return NO_ANCHOR
    anchor = _anchor(row.after)
    if anchor is None or anchor.through_id >= row.id:
        return None
    left = await session.execute(COUNT_THROUGH, {"t": tenant_id, "through": anchor.through_id})
    return anchor if left.scalar_one() == 0 else None


async def verify_chain(session: AsyncSession, tenant_id: uuid.UUID | None) -> bool:
    """Recompute every hash in a chain; False if any row was altered, removed or reordered,
    or if the session cannot see the whole chain (the head, read first, must be among the
    rows it checks; rows appended meanwhile are checked too). The platform chain is visible
    to the staff console only (``app.support_console``). A purged chain is checked from its
    newest anchor (module docstring)."""
    head = await _head(session, tenant_id)
    anchor = await _start(session, tenant_id)
    if anchor is None:
        return False
    rows = await session.execute(CHAIN_ROWS, {"t": tenant_id, "after": anchor.through_id})
    seen_head = head is None
    prev: bytes | None = anchor.through_hash
    linked = False  # platform rows before migration 0037 are unlinked
    for r in rows:
        stored = bytes(r.prev_hash) if r.prev_hash is not None else None
        if tenant_id is None and stored is None and not linked:
            prev = None
        elif stored != prev:
            return False
        else:
            linked = linked or stored is not None
        rec = {
            "tenant_id": str(r.tenant_id) if r.tenant_id else None,
            "actor_type": r.actor_type,
            "actor_id": str(r.actor_id) if r.actor_id else None,
            "action": r.action,
            "target_type": r.target_type,
            "target_id": r.target_id,
            "before": r.before,
            "after": r.after,
            "occurred_at": r.occurred_at.astimezone(UTC).isoformat(),
        }
        if _row_hash(prev, rec) != bytes(r.row_hash):
            return False
        prev = bytes(r.row_hash)
        seen_head = seen_head or prev == head
    return seen_head


@dataclass(frozen=True)
class PurgeResult:
    """One chain's purge: ``status`` is ``disabled`` (the audit class is not enabled in
    ``retention_policy``), ``nothing`` (no entry older than the period), ``counted`` (dry run),
    ``removed``, or ``not_verified`` (the chain did not verify, so nothing was removed: the
    evidence is kept for investigation)."""

    status: Literal["disabled", "nothing", "counted", "removed", "not_verified"]
    count: int = 0
    through_id: int | None = None


async def purge(session: AsyncSession, tenant_id: uuid.UUID | None, *, apply: bool) -> PurgeResult:
    """Remove the chain's entries older than the audit period (its oldest unbroken stretch),
    behind an anchor the database writes. The session must see the chain: the workspace's
    scope, or the staff console for the platform chain. Runs in the caller's transaction,
    under the chain's lock, after the chain verifies."""
    await _lock(session, tenant_id)
    if not await verify_chain(session, tenant_id):
        return PurgeResult("not_verified")
    row = (await session.execute(PURGE, {"t": tenant_id, "apply": apply})).one()
    return PurgeResult(row.outcome, int(row.affected), row.through_id)
