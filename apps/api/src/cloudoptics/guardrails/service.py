"""Run, store and read the guardrail check (PRD v2 GRD AC1, AC5 and AC6; ADR-026).

One row per connection in ``guardrail_check`` (migration 0078), replaced by each check: on
connect (``connectors.jobs.validate_connection``) and daily (``guardrails.jobs.poll``). A
``couldnt_check`` keeps the last complete answer (``verdict``, ``verdict_at``) so a temporary
failure destroys nothing; the next complete read replaces it, which clears a warning as soon as
a guardrail appears (AC5).

Reading never shows a gap as "covered": an AWS connection the check runs for (healthy,
degraded or failed) with no check yet is listed as ``couldnt_check`` / ``not_checked_yet``, and
a check older than ``STALE_AFTER`` (the daily poll missed twice) as ``couldnt_check`` /
``stale``, keeping when it was last checked.

Logs carry the connection id, the status, the reason and AWS's error code or the exception's
class name: never budget names, addresses, messages or tracebacks (ASVS 5.0 V16.2.5).
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.concurrency import run_in_threadpool

from cloudoptics.connectors import aws as connectors_aws
from cloudoptics.connectors.crypto import get_encryptor
from cloudoptics.connectors.service import (
    ConnectionNotFoundError,
    get_connection,
    get_session_factory,
)
from cloudoptics.guardrails import aws
from cloudoptics.platform.db import get_sessionmaker, scope
from cloudoptics.platform.settings import get_settings

log = logging.getLogger(__name__)

USABLE = ("healthy", "degraded")
# A connection that stopped working is checked, and says it could not be: the last answer is
# kept but not repeated as current. One not yet working (pending, validating) is not checked.
BROKEN = ("failed",)
# The poll runs daily: a check older than two days means two runs did not store an answer.
STALE_AFTER = timedelta(hours=48)

UPSERT = text(
    "INSERT INTO guardrail_check (tenant_id, connection_id, provider, status, reason, "
    "budget_count, alerting, has_action, caveats, template_version, checked_at, status_since, "
    "verdict, verdict_at) "
    "SELECT :t, :c, 'aws', :status, :reason, :budgets, :alerting, :has_action, :caveats, "
    ":version, :now, :now, :verdict, :verdict_at "
    "WHERE EXISTS (SELECT 1 FROM cloud_connection WHERE id = :c AND status <> 'disconnected') "
    "ON CONFLICT (tenant_id, connection_id) DO UPDATE SET status = EXCLUDED.status, "
    "reason = EXCLUDED.reason, budget_count = EXCLUDED.budget_count, "
    "alerting = EXCLUDED.alerting, has_action = EXCLUDED.has_action, "
    "caveats = EXCLUDED.caveats, "
    "template_version = EXCLUDED.template_version, checked_at = EXCLUDED.checked_at, "
    "status_since = CASE WHEN guardrail_check.status = EXCLUDED.status "
    "THEN guardrail_check.status_since ELSE EXCLUDED.checked_at END, "
    "verdict = COALESCE(EXCLUDED.verdict, guardrail_check.verdict), "
    "verdict_at = COALESCE(EXCLUDED.verdict_at, guardrail_check.verdict_at)"
)

# Every AWS connection that is working or stopped working (the ones check() runs for), with
# its check when there is one. Pending and validating connections are left out: check() skips
# them, so an abandoned one would otherwise say "not checked yet" for ever.
LIST_CHECKS = text(
    "SELECT c.id AS connection_id, c.provider, c.provider_account_id AS account_id, g.status, "
    "g.reason, g.budget_count, g.alerting, g.has_action, g.caveats, g.checked_at, "
    "g.status_since, g.verdict, g.verdict_at, c.stack_name, c.stack_version "
    "FROM cloud_connection c LEFT JOIN guardrail_check g "
    "ON g.tenant_id = c.tenant_id AND g.connection_id = c.id "
    "WHERE c.provider = 'aws' AND c.status IN ('healthy', 'degraded', 'failed') "
    "ORDER BY c.created_at, c.id"
)
# Missing first, then couldn't check, then ok.
ORDER = {"missing": 0, "couldnt_check": 1, "ok": 2}


def _collect(factory: Any, conn: Any, tenant_id: uuid.UUID) -> aws.Result:
    """Decrypt the external ID, assume the billing role and run the collector (in a worker
    thread). Any failure, the decrypt included, is "couldn't check"."""
    on_access = conn.stack_name == connectors_aws.ACCESS_STACK_NAME
    try:
        external_id = get_encryptor().decrypt(bytes(conn.external_id_enc), tenant_id)
        session = factory.assume(
            conn.role_arn, external_id, connectors_aws.session_name(tenant_id, "guardrails")
        )
        return aws.check(
            session,
            conn.aws_account_id,
            read_actions=aws.reads_actions(
                conn.stack_name, conn.stack_version if on_access else None
            ),
        )
    except Exception as exc:  # fail closed: any failure at all is "couldn't check"
        failed = aws.classify(exc)
        return aws.Result("couldnt_check", failed.reason, error_code=failed.code)


async def check(tenant_id: uuid.UUID, connection_id: uuid.UUID) -> str:
    """Check one AWS connection and store the result. Returns its status, or why it did not
    run: ``off`` (the setting), ``skipped`` (not yet working, disconnected or deleted)."""
    if not get_settings().guardrail_check:
        return "off"
    maker = get_sessionmaker()
    async with maker() as session, session.begin():
        await scope(session, tenant_id=tenant_id)
        try:
            conn = await get_connection(session, connection_id)
        except ConnectionNotFoundError:
            return "skipped"  # deleted after the job was queued
    if conn.status in BROKEN:
        result = aws.Result("couldnt_check", "not_connected")
    elif conn.status not in USABLE:
        return "skipped"
    else:
        result = await run_in_threadpool(_collect, get_session_factory(), conn, tenant_id)
    on_access = conn.stack_name == connectors_aws.ACCESS_STACK_NAME
    now = datetime.now(UTC)
    complete = result.status != "couldnt_check"
    async with maker() as session, session.begin():
        await scope(session, tenant_id=tenant_id)
        await session.execute(
            UPSERT,
            {
                "t": tenant_id,
                "c": connection_id,
                "status": result.status,
                "reason": result.reason,
                "budgets": result.budget_count,
                "alerting": result.alerting,
                "has_action": result.has_action,
                "caveats": list(result.caveats),
                "version": conn.stack_version if on_access else None,
                "now": now,
                "verdict": result.status if complete else None,
                "verdict_at": now if complete else None,
            },
        )
    log.info(
        "guardrail check %s: %s (%s%s)",
        connection_id,
        result.status,
        result.reason,
        f", {result.error_code}" if result.error_code else "",
    )
    return result.status


@dataclass(frozen=True)
class CheckRow:
    connection_id: uuid.UUID
    provider: str
    account_id: str | None
    status: str
    reason: str
    budget_count: int | None
    alerting: bool | None
    has_action: bool | None
    caveats: tuple[str, ...]
    checked_at: datetime | None
    status_since: datetime | None
    verdict: str | None
    verdict_at: datetime | None
    update_available: bool


def update_offered() -> bool:
    """Whether an access update can add the budget-action read: 2.4.0 is published (owner
    action) and this build knows it. With the check on, a stack that cannot read actions is
    then offered an update in Settings by ``connectors.routes._setup``: required for the older
    billing-role.yaml and access stacks below 2.1.0, optional from 2.1.0 (and then it may also
    change the map role). Settings says which; the Overview only links there (second review,
    SHOULD-FIX 2)."""
    latest = min(
        connectors_aws.version_tuple(connectors_aws.ACCESS_TEMPLATE_VERSION),
        connectors_aws.version_tuple(get_settings().access_template_published),
    )
    return latest >= connectors_aws.version_tuple(connectors_aws.GUARDRAIL_TEMPLATE_VERSION)


async def checks(session: AsyncSession, now: datetime | None = None) -> list[CheckRow]:
    """The workspace's AWS connections and their latest checks, missing first (RLS scopes the
    read to the workspace). No check yet is ``not_checked_yet``; an old one is ``stale``."""
    offered = update_offered()
    now = now or datetime.now(UTC)
    rows = (await session.execute(LIST_CHECKS)).all()
    out: list[CheckRow] = []
    for r in rows:
        on_access = r.stack_name == connectors_aws.ACCESS_STACK_NAME
        reads = aws.reads_actions(r.stack_name, r.stack_version if on_access else None)
        status, reason = r.status, r.reason
        if status is None:
            status, reason = "couldnt_check", "not_checked_yet"
        elif now - r.checked_at > STALE_AFTER:
            status, reason = "couldnt_check", "stale"
        current = status == r.status
        out.append(
            CheckRow(
                connection_id=r.connection_id,
                provider=r.provider,
                account_id=r.account_id,
                status=status,
                reason=reason,
                budget_count=r.budget_count,
                alerting=r.alerting,
                has_action=r.has_action,
                # Notes belong to the answer they came with.
                caveats=tuple(r.caveats or ()) if current else (),
                checked_at=r.checked_at,
                status_since=r.status_since if current else None,
                verdict=r.verdict,
                verdict_at=r.verdict_at,
                update_available=offered and not reads,
            )
        )
    out.sort(key=lambda row: ORDER[row.status])  # stable: oldest connection first within each
    return out
