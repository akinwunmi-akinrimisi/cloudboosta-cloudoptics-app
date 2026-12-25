"""AWS split cost allocation data: is the customer's bill export carrying it (founder Q5)?

The customer opts in with their own steps (ADR-023, Q5): the Cost Management preference, then
template 2.2.0's ``IncludeSplitCostAllocationData=true``. Cloudoptics never changes the
preference, the export or a NAT gateway's cost allocation policy; it only reads the export
definition with the billing role it already has (``bcm-data-exports:GetExport``,
``permissions.ROLE_OPERATIONS["billing"]``) and stores what it found on the connection.

Response shape: Data Exports API reference, GetExport, read 16 Dec 2026:
``Export.DataQuery.TableConfigurations.COST_AND_USAGE_REPORT.INCLUDE_SPLIT_COST_ALLOCATION_DATA``
is ``"TRUE"`` or ``"FALSE"``. Data Exports runs in us-east-1.

Checks run once a day from the cost job (``daily_check``, only while the offer is on) and on
demand from the split-data route (Task 8, rate-limited; ``check_now``, which makes its AWS calls
with no database connection held, ADR-029 §8).
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime
from functools import partial
from typing import Any, Literal

import anyio
from botocore.exceptions import BotoCoreError, ClientError
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.concurrency import run_in_threadpool

from cloudoptics.connectors.aws import CHECK_CONFIG, STACK_REGION, session_name
from cloudoptics.connectors.service import (
    get_connection,
    get_session_factory,
    open_external_id,
    read_external_id,
    store_external_id,
)
from cloudoptics.platform import db
from cloudoptics.platform.db import get_sessionmaker, scope
from cloudoptics.platform.settings import get_settings

log = logging.getLogger(__name__)

SplitExport = Literal["on", "off", "unknown"]
State = Literal["off", "waiting", "on", "unknown"]
SESSION_JOB = "map-split"
SERVICE = "bcm-data-exports"
CHECK_EVERY = "24 hours"
#: The route's outside calls (the External ID's decryption, AssumeRole, GetExport) end within
#: this many seconds, the scan check's budget (connectors/routes.py CHECK_DEADLINE_S, ADR-029 §8).
CHECK_DEADLINE_S = 8.0

STATE_SQL = (
    "SELECT c.split_export, c.split_checked_at, "
    "(SELECT min(usage_date) FROM cost_split_daily s WHERE s.connection_id = c.id "
    "AND s.kind = 'container') AS containers_since, "
    "(SELECT min(usage_date) FROM cost_split_daily s WHERE s.connection_id = c.id "
    "AND s.kind = 'networking') AS networking_since "
    "FROM cloud_connection c WHERE c.id = :c"
)
DUE_SQL = (
    "SELECT split_checked_at IS NULL OR split_checked_at < now() - CAST(:every AS interval) "
    "FROM cloud_connection WHERE id = :c"
)
BEFORE_SQL = "SELECT split_export FROM cloud_connection WHERE id = :c FOR UPDATE"
STORE_SQL = (
    "UPDATE cloud_connection SET split_export = :export, split_checked_at = now() WHERE id = :c"
)


@dataclass(frozen=True)
class SplitStatus:
    export: SplitExport | None  # None: never checked
    checked_at: datetime | None
    containers_since: date | None  # first day of container split lines in cost_split_daily
    networking_since: date | None
    # off: the export lacks split data (or was never checked); waiting: the export has it, no
    # split lines yet; on: split lines seen; unknown: the export could not be read.
    state: State


def export_includes_split(export: Mapping[str, Any]) -> SplitExport:
    """``on`` or ``off`` from a GetExport response (the documented shape, see the module)."""
    try:
        value = export["Export"]["DataQuery"]["TableConfigurations"]["COST_AND_USAGE_REPORT"].get(
            "INCLUDE_SPLIT_COST_ALLOCATION_DATA", "FALSE"
        )
    except (KeyError, TypeError, AttributeError):
        return "unknown"
    return "on" if str(value).upper() == "TRUE" else "off"


def _state(export: SplitExport | None, seen: bool) -> State:
    if export == "off" or (export is None and not seen):
        return "off"
    if seen:
        return "on"
    return "unknown" if export == "unknown" else "waiting"


async def status(session: AsyncSession, connection_id: uuid.UUID) -> SplitStatus:
    row = (await session.execute(text(STATE_SQL), {"c": connection_id})).one()
    seen = row.containers_since is not None or row.networking_since is not None
    return SplitStatus(
        export=row.split_export,
        checked_at=row.split_checked_at,
        containers_since=row.containers_since,
        networking_since=row.networking_since,
        state=_state(row.split_export, seen),
    )


async def due_for_check(session: AsyncSession, connection_id: uuid.UUID) -> bool:
    """Not checked in the last 24 hours."""
    due = (
        await session.execute(text(DUE_SQL), {"c": connection_id, "every": CHECK_EVERY})
    ).scalar_one_or_none()
    return bool(due)


async def _start_cost(tenant_id: uuid.UUID, connection_id: uuid.UUID) -> None:
    from cloudoptics.costmap import jobs  # jobs imports costs, which this module must not

    await jobs.start_cost(tenant_id, connection_id)


def _read_export(
    factory: Any, conn: Any, external_id: str, tenant_id: uuid.UUID, *, bounded: bool = False
) -> SplitExport:
    """The export definition read with the billing role (blocking: run it in a thread). Any
    AWS error (AccessDenied, ResourceNotFound, unreachable, ...) is ``unknown``. ``bounded``:
    a person waits, so both calls use ``CHECK_CONFIG`` (the job keeps its defaults)."""
    bound: dict[str, Any] = {"config": CHECK_CONFIG} if bounded else {}
    try:
        aws = factory.assume(
            conn.role_arn, external_id, session_name(tenant_id, SESSION_JOB), **bound
        )
        client = aws.client(SERVICE, STACK_REGION, **bound)
        return export_includes_split(client.get_export(ExportArn=conn.cur_export_arn))
    except (ClientError, BotoCoreError) as exc:
        code = (
            exc.response.get("Error", {}).get("Code", "ClientError")
            if isinstance(exc, ClientError)
            else type(exc).__name__
        )
        log.warning("costmap split data: connection %s export check (%s)", conn.id, code)
        return "unknown"


def _readable(conn: Any) -> bool:
    return bool(conn.cur_export_arn and conn.role_arn and conn.external_id_enc)


async def _store(session: AsyncSession, connection_id: uuid.UUID, found: SplitExport) -> bool:
    """Store what was found; True when it changed."""
    before = (await session.execute(text(BEFORE_SQL), {"c": connection_id})).scalar_one_or_none()
    await session.execute(text(STORE_SQL), {"c": connection_id, "export": found})
    return before != found


async def check_export(
    tenant_id: uuid.UUID, connection_id: uuid.UUID, *, recost: bool = True
) -> SplitExport:
    """Read the export definition with the billing role and store whether it has split data.

    A connection without an export or a billing role, a role that cannot be assumed and any
    AWS error (AccessDenied, ResourceNotFound, ...) are ``unknown``. When the stored value
    changed, the map is costed again (``recost``; the cost job passes False, it costs next).
    """
    maker = get_sessionmaker()
    async with maker() as session, session.begin():
        await scope(session, tenant_id=tenant_id)
        conn = await get_connection(session, connection_id)
        external_id = await read_external_id(session, conn, tenant_id) if _readable(conn) else None
    found: SplitExport = "unknown"
    if external_id is not None:
        found = await run_in_threadpool(
            _read_export, get_session_factory(), conn, external_id, tenant_id
        )
    async with maker() as session, session.begin():
        await scope(session, tenant_id=tenant_id)
        changed = await _store(session, connection_id, found)
    if recost and changed:
        await _start_cost(tenant_id, connection_id)
    return found


def _read_now(factory: Any, conn: Any, tenant_id: uuid.UUID) -> tuple[SplitExport, bytes | None]:
    """``check_now``'s outside calls, every one bounded (``CHECK_CONFIG``): the External ID
    (KMS with the request's client), AssumeRole, GetExport. Also the External ID's new
    ciphertext when the stored one predates KMS."""
    external_id, upgraded = open_external_id(conn, tenant_id, waited=True)
    found = _read_export(factory, conn, external_id, tenant_id, bounded=True)
    return found, upgraded


async def check_now(
    session: AsyncSession, tenant_id: uuid.UUID, connection_id: uuid.UUID
) -> SplitExport:
    """The split-data route's check, while a person waits (ADR-029 §8). The connection is
    read in the request's transaction, which then commits and gives its connection back
    (``db.release``; it has only read, so a "busy" 503 at ``resume`` leaves nothing half
    done); the outside calls run in a thread within ``CHECK_DEADLINE_S`` with no connection
    held (past it the export is ``unknown``, as botocore's own timeouts were); the result is
    stored in the request's second transaction with the same context (``db.resume``). When
    it changed, the map is costed again once that transaction has committed
    (``db.after_commit``, as ``jobs.start_cost`` requires): costing then reads the new value,
    and the row's lock is not held while the job is queued. KMS refusing the External ID
    still fails the request, as it did."""
    conn = await get_connection(session, connection_id)
    await db.release(session)
    found: SplitExport = "unknown"
    upgraded: bytes | None = None
    if _readable(conn):
        try:
            async with asyncio.timeout(CHECK_DEADLINE_S):
                found, upgraded = await anyio.to_thread.run_sync(
                    partial(_read_now, get_session_factory(), conn, tenant_id),
                    abandon_on_cancel=True,
                )
        except TimeoutError:
            log.warning("costmap split data: connection %s export check (Timeout)", conn.id)
    await db.resume(session)
    # Rewritten only while the row still holds the ciphertext that was decrypted.
    await store_external_id(session, conn, upgraded)
    if await _store(session, connection_id, found):

        async def recost(_: AsyncSession) -> None:
            await _start_cost(tenant_id, connection_id)

        db.after_commit(session, recost, ids=f"connection {connection_id}, tenant {tenant_id}")
    return found


async def daily_check(tenant_id: uuid.UUID, connection_id: uuid.UUID) -> SplitExport | None:
    """From the cost job: check at most once a day, only while the offer is on. Never fails."""
    if not get_settings().costmap_split_offer:
        return None
    try:
        async with get_sessionmaker()() as session, session.begin():
            await scope(session, tenant_id=tenant_id)
            if not await due_for_check(session, connection_id):
                return None
        return await check_export(tenant_id, connection_id, recost=False)
    except Exception as exc:  # the cost run goes on with what is stored
        log.warning(
            "costmap split data: daily check of %s failed (%s)", connection_id, type(exc).__name__
        )
        return None
