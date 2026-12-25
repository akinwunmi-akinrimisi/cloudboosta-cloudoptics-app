"""Retention purges (ADR-027 §2; UK GDPR Art 5(1)(e); docs/legal/decisions-for-pm.md R-rows).

One class per kind of data the decisions list names. Each class's period, and whether its
purge is enabled or only counts, is a row of ``retention_policy`` (migration 0079): seeded with
every class disabled, readable by the app, changed only by a reviewed migration, with a floor
per class in the database. The database functions read the period from that table; nothing
here passes one. Two switches must both be on before anything is removed: the class in the
table, and ``retention_purge_enabled`` here. A dry run (``retention_purge_dry_run`` here, or
the class's ``dry_run`` in the table) only counts.

The daily job ``privacy:retention.run`` logs one line per class: its decision id, the period,
the cutoff, the count, whether it was a dry run, and ids only (chains, accounts), never
content. A class that fails is logged with the exception type only, and the others still run.

The cutoff is ``now - period``; an entry exactly at the cutoff is kept, anything older goes.

- ``audit`` (R4): each audit chain behind an anchor (``cloudoptics.audit.log.purge``).
- ``accounts`` (R5): accounts that belong to no workspace and have made no signed-in request
  since the cutoff (``last_seen_at``) are erased like a deleted account
  (``cloudoptics.identity.account``); staff (``platform_admin_emails``) never are.
- ``sign_in_hashes`` (R5): the hash of an erased person's sign-in ID goes once the provider
  confirmed the sign-in's deletion longer ago than the period (``retention_purge()``).
- ``email_log`` (R8), ``invites`` and ``connect_invites`` (R11), ``signups`` (R12),
  ``site_visits`` (R6), ``exports`` and ``metrics`` (R3): one statement each in
  ``retention_purge()``.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal

from sqlalchemy import text

from cloudoptics.audit import log as audit
from cloudoptics.platform.db import get_sessionmaker, scope
from cloudoptics.platform.settings import Settings, get_settings
from cloudoptics.support import service as support

log = logging.getLogger(__name__)

# In the order the job runs them.
CLASSES: tuple[str, ...] = (
    "audit",
    "accounts",
    "sign_in_hashes",
    "email_log",
    "invites",
    "connect_invites",
    "signups",
    "site_visits",
    "exports",
    "metrics",
)

POLICIES = text(
    "SELECT data_class, decision, enabled, period_days, dry_run, now() AS now FROM retention_policy"
)
PURGE = text("SELECT outcome, period_days, cutoff, affected FROM retention_purge(:c, :apply)")
AUDIT_CHAINS = text("SELECT tenant_id FROM audit_retention_chains()")
ACCOUNT_CANDIDATES = text("SELECT id, auth_subject FROM retention_account_candidates(:keep, :n)")
#: Accounts erased per run at most (each is its own transaction).
ACCOUNTS_PER_RUN = 200

Status = Literal["disabled", "counted", "removed", "failed"]


@dataclass(frozen=True)
class Policy:
    name: str
    decision: str
    enabled: bool
    days: int
    dry_run: bool
    cutoff: datetime


@dataclass(frozen=True)
class Outcome:
    name: str
    decision: str
    status: Status
    days: int | None = None
    cutoff: datetime | None = None
    count: int = 0
    ids: tuple[str, ...] = ()

    @property
    def dry_run(self) -> bool:
        return self.status == "counted"


async def policies() -> dict[str, Policy]:
    """``retention_policy`` as the database holds it, with each cutoff at the database's now."""
    async with get_sessionmaker()() as session, session.begin():
        rows = (await session.execute(POLICIES)).all()
    return {
        r.data_class: Policy(
            r.data_class,
            r.decision,
            r.enabled,
            r.period_days,
            r.dry_run,
            r.now - timedelta(days=r.period_days),
        )
        for r in rows
    }


async def _simple(policy: Policy, apply: bool) -> Outcome:
    async with get_sessionmaker()() as session, session.begin():
        row = (await session.execute(PURGE, {"c": policy.name, "apply": apply})).one()
    return Outcome(
        policy.name, policy.decision, row.outcome, row.period_days, row.cutoff, int(row.affected)
    )


async def _audit(policy: Policy, apply: bool) -> Outcome:
    """Each chain in its own transaction: the workspace's scope, or the staff console for the
    platform chain (``tenant_id`` NULL)."""
    async with get_sessionmaker()() as session, session.begin():
        chains = [r.tenant_id for r in await session.execute(AUDIT_CHAINS)]
    total, ids = 0, []
    status: Status = "removed" if apply else "counted"
    for tenant_id in sorted(chains, key=lambda t: str(t)):
        async with get_sessionmaker()() as session, session.begin():
            if tenant_id is None:
                await session.execute(support.CONSOLE_SCOPE)
            else:
                await scope(session, tenant_id=tenant_id)
            result = await audit.purge(session, tenant_id, apply=apply)
        label = str(tenant_id) if tenant_id else "platform"
        if result.status == "not_verified":
            log.error("retention audit: chain %s does not verify; nothing removed", label)
            continue
        if result.status == "disabled":
            status = "disabled"  # switched off in the table since the chains were listed
            continue
        if result.status == "counted":
            status = "counted"
        total += result.count
        if result.count:
            ids.append(label)
    return Outcome(
        policy.name, policy.decision, status, policy.days, policy.cutoff, total, tuple(ids)
    )


async def _accounts(policy: Policy, apply: bool, settings: Settings) -> Outcome:
    from cloudoptics.identity import account

    keep = sorted(settings.platform_admins)
    async with get_sessionmaker()() as session, session.begin():
        rows = (
            await session.execute(ACCOUNT_CANDIDATES, {"keep": keep, "n": ACCOUNTS_PER_RUN})
        ).all()
    if not apply:
        return Outcome(
            policy.name,
            policy.decision,
            "counted",
            policy.days,
            policy.cutoff,
            len(rows),
            tuple(str(r.id) for r in rows),
        )
    erased = [str(r.id) for r in rows if await account.erase_idle(r.id, r.auth_subject, keep)]
    return Outcome(
        policy.name,
        policy.decision,
        "removed",
        policy.days,
        policy.cutoff,
        len(erased),
        tuple(erased),
    )


async def _one(policy: Policy, dry_run: bool, settings: Settings) -> Outcome:
    if not policy.enabled:
        return Outcome(policy.name, policy.decision, "disabled", policy.days)
    apply = not (dry_run or policy.dry_run)
    if policy.name == "audit":
        return await _audit(policy, apply)
    if policy.name == "accounts":
        return await _accounts(policy, apply, settings)
    return await _simple(policy, apply)


async def run(settings: Settings | None = None) -> list[Outcome]:
    """One pass over every class. Returns what it did (or would do) per class."""
    settings = settings or get_settings()
    if not settings.retention_purge_enabled:
        log.info("retention: purges are off (retention_purge_enabled)")
        return []
    table = await policies()
    outcomes: list[Outcome] = []
    for name in CLASSES:
        policy = table.get(name)
        if policy is None:
            log.error("retention %s: no row in retention_policy; skipped", name)
            continue
        try:
            outcome = await _one(policy, settings.retention_purge_dry_run, settings)
        except Exception as exc:  # one class failing must not stop the others
            log.error("retention %s (%s): failed: %s", name, policy.decision, type(exc).__name__)
            outcome = Outcome(name, policy.decision, "failed", policy.days)
        outcomes.append(outcome)
    for o in outcomes:
        log.info(
            "retention %s (%s): %s days=%s cutoff=%s %s=%d ids=%s",
            o.name,
            o.decision,
            o.status,
            o.days,
            o.cutoff.astimezone(UTC).isoformat() if o.cutoff else None,
            "removed" if o.status == "removed" else "would_remove",
            o.count,
            ",".join(o.ids),
        )
    return outcomes
