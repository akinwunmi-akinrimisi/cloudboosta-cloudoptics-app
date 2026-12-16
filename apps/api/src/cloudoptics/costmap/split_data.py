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
demand from the split-data route (Task 8, rate-limited).
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any, Literal

from botocore.exceptions import BotoCoreError, ClientError
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.concurrency import run_in_threadpool

from cloudoptics.connectors.aws import STACK_REGION, session_name
from cloudoptics.connectors.service import get_connection, get_session_factory, read_external_id
from cloudoptics.platform.db import get_sessionmaker, scope
from cloudoptics.platform.settings import get_settings

log = logging.getLogger(__name__)

SplitExport = Literal["on", "off", "unknown"]
State = Literal["off", "waiting", "on", "unknown"]
SESSION_JOB = "map-split"
SERVICE = "bcm-data-exports"
CHECK_EVERY = "24 hours"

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
        external_id = (
            await read_external_id(session, conn, tenant_id)
            if conn.cur_export_arn and conn.role_arn and conn.external_id_enc
            else None
        )
    found: SplitExport = "unknown"
    if external_id is not None:
        factory = get_session_factory()

        def _read() -> SplitExport:
            try:
                aws = factory.assume(
                    conn.role_arn, external_id, session_name(tenant_id, SESSION_JOB)
                )
                client = aws.client(SERVICE, STACK_REGION)
                return export_includes_split(client.get_export(ExportArn=conn.cur_export_arn))
            except (ClientError, BotoCoreError) as exc:
                code = (
                    exc.response.get("Error", {}).get("Code", "ClientError")
                    if isinstance(exc, ClientError)
                    else type(exc).__name__
                )
                log.warning(
                    "costmap split data: connection %s export check (%s)", connection_id, code
                )
                return "unknown"

        found = await run_in_threadpool(_read)
    async with maker() as session, session.begin():
        await scope(session, tenant_id=tenant_id)
        before = (
            await session.execute(text(BEFORE_SQL), {"c": connection_id})
        ).scalar_one_or_none()
        await session.execute(text(STORE_SQL), {"c": connection_id, "export": found})
    if recost and before != found:
        await _start_cost(tenant_id, connection_id)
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
