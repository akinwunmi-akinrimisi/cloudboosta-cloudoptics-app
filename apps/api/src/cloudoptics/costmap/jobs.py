"""Background jobs for the application map (ADR-023): one discovery per connection, daily.

Both tasks run on the ``costmap`` queue, which the worker serves (``cloudoptics.worker``). A
deferred job on a queue nobody serves would wait forever holding its ``costmap:<connection>``
lock, and every later request for the same connection would be dropped as a duplicate.
"""

from __future__ import annotations

import uuid

import procrastinate
from sqlalchemy import text

from cloudoptics.costmap.discovery import discover_connection
from cloudoptics.inventory.scanner import USABLE
from cloudoptics.platform.db import get_sessionmaker, scheduler_scope
from cloudoptics.platform.jobs import defer_once
from cloudoptics.platform.settings import get_settings

blueprint = procrastinate.Blueprint()

DISCOVER_TASK = "costmap:costmap.discover"
QUEUE = "costmap"
MAPPED_CONNECTIONS = text(
    "SELECT tenant_id, id FROM cloud_connection WHERE provider = 'aws' "
    "AND status = ANY(:ok) AND map_access = 'on'"
)


async def defer_discover(app: procrastinate.App, tenant_id: str, connection_id: str) -> None:
    await defer_once(
        app,
        DISCOVER_TASK,
        f"costmap:{connection_id}",
        tenant_id=tenant_id,
        connection_id=connection_id,
    )


async def start_discover(tenant_id: uuid.UUID, connection_id: uuid.UUID) -> str:
    """Discover now (inline jobs: the discovery's status) or queue it (``queued``).

    Call it outside any open transaction that changed the connection: an inline discovery
    reads the connection in its own transaction.
    """
    if get_settings().jobs_mode == "inline":
        return await discover_connection(tenant_id, connection_id)
    from cloudoptics.platform.jobs import get_job_app

    await defer_discover(get_job_app(), str(tenant_id), str(connection_id))
    return "queued"


@blueprint.task(name="costmap.discover", queue=QUEUE, retry=1)
async def discover(tenant_id: str, connection_id: str) -> str:
    return await discover_connection(uuid.UUID(tenant_id), uuid.UUID(connection_id))


@blueprint.periodic(cron="23 3 * * *")
@blueprint.task(name="costmap.poll", queue=QUEUE, queueing_lock="costmap.poll")
async def poll(timestamp: int) -> int:
    """Daily: discover every usable AWS connection with the map on (never a disconnected one)."""
    async with get_sessionmaker()() as session, session.begin():
        await scheduler_scope(session)
        rows = (await session.execute(MAPPED_CONNECTIONS, {"ok": list(USABLE)})).all()
    from cloudoptics.platform.jobs import get_job_app

    app = get_job_app()
    for tenant_id, connection_id in rows:
        await defer_discover(app, str(tenant_id), str(connection_id))
    return len(rows)
