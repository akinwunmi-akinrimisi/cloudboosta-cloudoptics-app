"""Background jobs for the application map (ADR-023): one discovery per connection, daily,
then one build of the snapshot it stored (stage 2), and an hourly re-check of unbuilt snapshots.

Both tasks run on the ``costmap`` queue, which the worker serves (``cloudoptics.worker``). A
deferred job on a queue nobody serves would wait forever holding its ``costmap:<connection>``
lock, and every later request for the same connection would be dropped as a duplicate.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Callable, Coroutine
from typing import Any

import procrastinate
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import AsyncSession

from cloudoptics.costmap import build as builds
from cloudoptics.costmap.discovery import discover_connection
from cloudoptics.costmap.graph import GRAPH_VERSION
from cloudoptics.inventory.scanner import USABLE
from cloudoptics.platform.db import get_sessionmaker, scheduler_scope
from cloudoptics.platform.jobs import defer_once
from cloudoptics.platform.settings import get_settings

log = logging.getLogger(__name__)
blueprint = procrastinate.Blueprint()

DISCOVER_TASK = "costmap:costmap.discover"
REGROUP_TASK = "costmap:costmap.regroup"
QUEUE = "costmap"
MAPPED_CONNECTIONS = text(
    "SELECT tenant_id, id FROM cloud_connection WHERE provider = 'aws' "
    "AND status = ANY(:ok) AND map_access = 'on'"
)
# Each connection's newest good snapshot not built with this GRAPH_VERSION: a build that failed,
# or one from before a version bump (scheduler_read on map_snapshot, migration 0054). A snapshot
# that failed MAX_BUILD_ATTEMPTS times for this version is left until the version changes. Only
# connections the daily poll would discover: AWS, usable, map on (MAPPED_CONNECTIONS).
UNBUILT = text(
    "SELECT tenant_id, connection_id, id FROM (SELECT DISTINCT ON (s.connection_id) "
    "s.tenant_id, s.connection_id, s.id, s.graph_version, s.build_attempts, "
    "s.build_attempted_version FROM map_snapshot s JOIN cloud_connection c "
    "ON c.id = s.connection_id AND c.tenant_id = s.tenant_id "
    "WHERE s.status IN ('succeeded', 'partial') AND c.provider = 'aws' "
    "AND c.status = ANY(:ok) AND c.map_access = 'on' "
    "ORDER BY s.connection_id, s.started_at DESC, s.id DESC) newest "
    "WHERE graph_version IS DISTINCT FROM :v "
    "AND NOT (build_attempted_version IS NOT DISTINCT FROM :v AND build_attempts >= :max)"
)


# Connections whose map settings changed after their visible snapshot (the newest built good
# one) was last regrouped: the settings route's after-commit job was lost. Same connections as
# the poll (AWS, usable, map on).
SETTINGS_NEWER = text(
    "SELECT visible.tenant_id, visible.connection_id FROM (SELECT DISTINCT ON (s.connection_id) "
    "s.tenant_id, "
    "s.connection_id, COALESCE(s.regrouped_at, s.built_at) AS grouped_at FROM map_snapshot s "
    "JOIN cloud_connection c ON c.id = s.connection_id AND c.tenant_id = s.tenant_id "
    "WHERE s.status IN ('succeeded', 'partial') AND s.graph_version IS NOT NULL "
    "AND c.provider = 'aws' AND c.status = ANY(:ok) AND c.map_access = 'on' "
    "ORDER BY s.connection_id, s.started_at DESC, s.id DESC) visible "
    "JOIN map_setting m ON m.tenant_id = visible.tenant_id "
    "WHERE m.updated_at > visible.grouped_at"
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

    The one entry point for "discover this connection": the map turning on (through
    ``discover_after_commit``) and Task 8's refresh route use it. Call it only once the
    transaction that changed the connection has committed: a discovery reads the connection in
    its own transaction, and a queued job can start at once.
    """
    if get_settings().jobs_mode == "inline":
        return await discover_connection(tenant_id, connection_id)
    from cloudoptics.platform.jobs import get_job_app

    await defer_discover(get_job_app(), str(tenant_id), str(connection_id))
    return "queued"


async def defer_regroup(app: procrastinate.App, tenant_id: str, connection_id: str) -> None:
    """Queue one regroup per connection (queued twice: once). It shares the discovery's run
    lock, as builds do, so it never runs while the same connection is discovered."""
    await defer_once(
        app,
        REGROUP_TASK,
        f"costmap-regroup:{connection_id}",
        run_lock=f"costmap:{connection_id}",
        tenant_id=tenant_id,
        connection_id=connection_id,
    )


async def start_regroup(tenant_id: uuid.UUID, connection_id: uuid.UUID) -> str:
    """Regroup now (inline jobs) or queue it (``queued``). Call it after the commit that
    changed what grouping reads (the map settings): the regroup reads it in its own
    transaction."""
    if get_settings().jobs_mode == "inline":
        return "regrouped" if await builds.regroup_connection(tenant_id, connection_id) else "none"
    from cloudoptics.platform.jobs import get_job_app

    await defer_regroup(get_job_app(), str(tenant_id), str(connection_id))
    return "queued"


@blueprint.task(name="costmap.regroup", queue=QUEUE, retry=1)
async def regroup(tenant_id: str, connection_id: str) -> bool:
    return await builds.regroup_connection(uuid.UUID(tenant_id), uuid.UUID(connection_id))


# Inline runs started after a commit, kept so they are not garbage-collected mid-run and so
# tests can wait for them (``settle``).
_after_commit: set[asyncio.Task[Any]] = set()


async def _start_logged(tenant_id: uuid.UUID, connection_id: uuid.UUID) -> None:
    try:
        await start_discover(tenant_id, connection_id)
    except Exception as exc:  # nobody awaits this task: say what failed, ids only (S13)
        log.warning("costmap discovery of %s not started (%s)", connection_id, type(exc).__name__)


async def _regroup_logged(tenant_id: uuid.UUID, connection_id: uuid.UUID) -> None:
    try:
        await start_regroup(tenant_id, connection_id)
    except Exception as exc:  # nobody awaits this task: say what failed, ids only (S13)
        log.warning("costmap regroup of %s not started (%s)", connection_id, type(exc).__name__)


def discover_after_commit(
    session: AsyncSession, tenant_id: uuid.UUID, connection_id: uuid.UUID
) -> None:
    """``start_discover`` once ``session``'s transaction commits; nothing if it rolls back.

    Request transactions commit after the route returns (and after FastAPI's background
    tasks), so the run is an asyncio task started by SQLAlchemy's ``after_commit`` event.
    """
    _after_commit_run(session, lambda: _start_logged(tenant_id, connection_id))


def regroup_after_commit(
    session: AsyncSession, tenant_id: uuid.UUID, connection_id: uuid.UUID
) -> None:
    """``start_regroup`` once ``session``'s transaction commits; nothing if it rolls back."""
    _after_commit_run(session, lambda: _regroup_logged(tenant_id, connection_id))


def _after_commit_run(session: AsyncSession, run: Callable[[], Coroutine[Any, Any, None]]) -> None:

    root = session.sync_session.get_transaction()  # the outermost transaction
    started = False

    def committed(_: Any) -> None:
        nonlocal started
        # after_commit also fires when a savepoint (begin_nested) is released: wait for the
        # outermost transaction, which is no longer active once it has committed.
        if started or (root is not None and root.is_active):
            return
        started = True
        task = asyncio.get_running_loop().create_task(run())
        _after_commit.add(task)
        task.add_done_callback(_after_commit.discard)

    event.listen(session.sync_session, "after_commit", committed)


async def settle() -> None:
    """Wait for the discoveries ``discover_after_commit`` started (tests and shutdown)."""
    while _after_commit:
        await asyncio.gather(*list(_after_commit), return_exceptions=True)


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


@blueprint.task(name="costmap.build", queue=QUEUE, retry=1)
async def build(tenant_id: str, snapshot_id: str) -> str:
    return await builds.derive_snapshot(uuid.UUID(tenant_id), uuid.UUID(snapshot_id))


@blueprint.periodic(cron="41 * * * *")
@blueprint.task(name="costmap.build_sweep", queue=QUEUE, queueing_lock="costmap.build_sweep")
async def build_sweep(timestamp: int) -> int:
    """Hourly: queue a build of every newest good snapshot not built with this GRAPH_VERSION,
    and a regroup of every connection whose map settings are newer than its visible map.
    Returns how many jobs it queued."""
    async with get_sessionmaker()() as session, session.begin():
        await scheduler_scope(session)
        params = {"v": GRAPH_VERSION, "max": builds.MAX_BUILD_ATTEMPTS, "ok": list(USABLE)}
        rows = (await session.execute(UNBUILT, params)).all()
        stale = (await session.execute(SETTINGS_NEWER, {"ok": list(USABLE)})).all()
    from cloudoptics.platform.jobs import get_job_app

    app = get_job_app()
    for tenant_id, connection_id, snapshot_id in rows:
        await builds.defer_build(app, str(tenant_id), str(connection_id), str(snapshot_id))
    for tenant_id, connection_id in stale:
        await defer_regroup(app, str(tenant_id), str(connection_id))
    return len(rows) + len(stale)
