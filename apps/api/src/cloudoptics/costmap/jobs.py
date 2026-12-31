"""Background jobs for the application map (ADR-023): one discovery per connection, daily,
then one build of the snapshot it stored (stage 2), then its costs (stage 3) and, where S5b
deployment advice is on, its scaling settings (ADR-024 S5b.1) and, once an admin accepted the
CloudWatch charge, its daily workload profile (S5b.2, ``costmap/profile_jobs.py``) followed
20 minutes after its slot by the daily drift check (S5b.9, ``costmap/drift_jobs.py``), and an
hourly re-check of unbuilt and out-of-date snapshots.

Both tasks run on the ``costmap`` queue, which the worker serves (``cloudoptics.worker``). A
deferred job on a queue nobody serves would wait forever holding its ``costmap:<connection>``
lock, and every later request for the same connection would be dropped as a duplicate.
"""

from __future__ import annotations

import asyncio
import html
import logging
import os
import uuid
from collections.abc import Callable, Coroutine
from datetime import UTC, date, datetime, time, timedelta
from typing import Any

import procrastinate
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import AsyncSession

from cloudoptics.costmap import alb_metrics, costs, profile_jobs, scaling, split_data
from cloudoptics.costmap import build as builds
from cloudoptics.costmap.discovery import discover_connection
from cloudoptics.costmap.graph import GRAPH_VERSION
from cloudoptics.costmap.profile import plan
from cloudoptics.inventory.scanner import USABLE
from cloudoptics.notifications.email import Email, get_mailer
from cloudoptics.platform.db import get_sessionmaker, scheduler_scope, scope
from cloudoptics.platform.jobs import defer_once
from cloudoptics.platform.settings import get_settings

log = logging.getLogger(__name__)
blueprint = procrastinate.Blueprint()

DISCOVER_TASK = "costmap:costmap.discover"
REGROUP_TASK = "costmap:costmap.regroup"
COST_TASK = "costmap:costmap.cost"
ALB_TASK = "costmap:costmap.alb_requests"
SCALING_TASK = "costmap:costmap.scaling"
PROFILE_TASK = "costmap:costmap.profile"
DRIFT_TASK = "costmap:costmap.drift"
#: X8: the drift check runs this long after the connection's profile slot, so it reads what
#: the day's profile wrote.
DRIFT_AFTER_SLOT = timedelta(minutes=20)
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

# Each mapped connection's visible snapshot (the newest built good one) with its cost state
# (scheduler_read on map_snapshot, migration 0054). One costed with another COST_VERSION, or
# never, is re-costed; for the others the sweep checks, inside the workspace's own scope,
# whether bills newer than the costed period have arrived (cost_daily has no cross-workspace
# policy, and gets none).
COST_STATE = text(
    "SELECT tenant_id, connection_id, cost_version, upper(cost_period) AS after "
    "FROM (SELECT DISTINCT ON (s.connection_id) s.tenant_id, s.connection_id, s.cost_version, "
    "s.cost_period FROM map_snapshot s JOIN cloud_connection c ON c.id = s.connection_id "
    "AND c.tenant_id = s.tenant_id WHERE s.status IN ('succeeded', 'partial') "
    "AND s.graph_version IS NOT NULL AND c.provider = 'aws' AND c.status = ANY(:ok) "
    "AND c.map_access = 'on' ORDER BY s.connection_id, s.started_at DESC, s.id DESC) visible"
)
# Bills for a day after the costed period's last day plus the day still filling (:after is
# the day after the period; the period ends a day before the newest bill day).
NEWER_BILLS = text(
    "SELECT EXISTS (SELECT 1 FROM cost_daily WHERE connection_id = :c "
    "AND billing_period >= date_trunc('month', CAST(:after AS date))::date "
    "AND usage_date > :after)"
)
# Connections whose profile may run: AWS, usable, map on, CloudWatch accepted (Q14). Listed
# through cloud_connection's scheduler_read policy; each job then works in its tenant's scope.
PROFILED_CONNECTIONS = text(
    "SELECT tenant_id, id FROM cloud_connection WHERE provider = 'aws' "
    "AND status = ANY(:ok) AND map_access = 'on' AND cw_accepted_at IS NOT NULL"
)
MAP_ON = text("SELECT provider = 'aws' AND map_access = 'on' FROM cloud_connection WHERE id = :c")
ANY_BILLS = text("SELECT EXISTS (SELECT 1 FROM cost_daily WHERE connection_id = :c)")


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


async def defer_cost(app: procrastinate.App, tenant_id: str, connection_id: str) -> None:
    """Queue one cost run per connection (queued twice: once), under the discovery's run lock:
    one writer of a connection's map at a time."""
    await defer_once(
        app,
        COST_TASK,
        f"costmap-cost:{connection_id}",
        run_lock=f"costmap:{connection_id}",
        tenant_id=tenant_id,
        connection_id=connection_id,
    )


async def defer_alb_requests(app: procrastinate.App, tenant_id: str, connection_id: str) -> None:
    await defer_once(
        app,
        ALB_TASK,
        f"costmap-alb:{connection_id}",
        run_lock=f"costmap:{connection_id}",
        tenant_id=tenant_id,
        connection_id=connection_id,
    )


async def start_cost(tenant_id: uuid.UUID, connection_id: uuid.UUID) -> str:
    """Cost now (inline jobs) or queue it (``queued``). Call it after the commit that changed
    what costing reads (a build, new bills)."""
    if get_settings().jobs_mode == "inline":
        return await costs.compute_costs(tenant_id, connection_id)
    from cloudoptics.platform.jobs import get_job_app

    await defer_cost(get_job_app(), str(tenant_id), str(connection_id))
    return "queued"


async def defer_scaling(
    app: procrastinate.App, tenant_id: str, connection_id: str, snapshot_id: str
) -> None:
    """Queue one scaling read per snapshot (queued twice: once; a newer snapshot is never
    dropped while an older one waits), under the discovery's run lock: one writer of a
    connection's map at a time."""
    await defer_once(
        app,
        SCALING_TASK,
        f"costmap-scaling:{connection_id}:{snapshot_id}",
        run_lock=f"costmap:{connection_id}",
        tenant_id=tenant_id,
        connection_id=connection_id,
        snapshot_id=snapshot_id,
    )


async def start_scaling(
    tenant_id: uuid.UUID, connection_id: uuid.UUID, snapshot_id: uuid.UUID
) -> str:
    """Read a newly built snapshot's scaling settings now (inline jobs) or queue it. Nothing is
    queued where deployment advice is off for the workspace (the job would be a no-op)."""
    if not get_settings().deploy_enabled(tenant_id):
        return "skipped"
    if get_settings().jobs_mode == "inline":
        return await scaling.scale_snapshot(tenant_id, connection_id, snapshot_id)
    from cloudoptics.platform.jobs import get_job_app

    await defer_scaling(get_job_app(), str(tenant_id), str(connection_id), str(snapshot_id))
    return "queued"


async def defer_profile(app: procrastinate.App, tenant_id: str, connection_id: str) -> None:
    """Queue one profile run per connection (queued twice: once)."""
    await defer_once(
        app,
        PROFILE_TASK,
        f"costmap-profile:{connection_id}",
        tenant_id=tenant_id,
        connection_id=connection_id,
    )


def profile_after_commit(
    session: AsyncSession, tenant_id: uuid.UUID, connection_id: uuid.UUID
) -> None:
    """Queue the first profile build once the acceptance commits (queued jobs only: with
    inline jobs the daily tick runs it, so a request never waits on CloudWatch)."""
    if get_settings().jobs_mode != "queue":
        return

    async def queue() -> None:
        from cloudoptics.platform.jobs import get_job_app

        try:
            await defer_profile(get_job_app(), str(tenant_id), str(connection_id))
        except Exception as exc:
            # The type only: a message or traceback can carry app output (public CI logs).
            log.error(
                "costmap profile: could not queue connection %s (%s)",
                connection_id,
                type(exc).__name__,
            )

    _after_commit_run(session, queue)


@blueprint.task(name="costmap.profile", queue=QUEUE, retry=1)
async def profile(tenant_id: str, connection_id: str) -> str:
    return await profile_run(tenant_id, connection_id)


async def profile_run(tenant_id: str, connection_id: str) -> str:
    tenant, connection = uuid.UUID(tenant_id), uuid.UUID(connection_id)
    status = await profile_jobs.profile_connection(tenant, connection)
    if status in ("built", "refreshed"):
        await _defer_reports(tenant, connection)
    return status


def drift_at(connection_id: uuid.UUID, day: date) -> datetime:
    """When ``day``'s drift check runs: 04:00 UTC plus the connection's slot plus 20 minutes
    (X8; ADR-024 §10)."""
    start = datetime.combine(day, time(plan.SLOT_START_HOUR), UTC)
    return start + timedelta(minutes=plan.slot_minute(connection_id)) + DRIFT_AFTER_SLOT


async def defer_drift(
    app: procrastinate.App, tenant_id: str, connection_id: str, at: datetime
) -> None:
    """Queue the connection's drift check for ``at`` (queued twice: once). It shares the
    profile's run lock, so it waits while that connection's profile runs; as a ``mutex`` job
    it holds nothing while it waits for its time (a profile queued meanwhile runs first).
    ``at`` is read in UTC; a naive time is UTC (N1)."""
    at = at.replace(tzinfo=UTC) if at.tzinfo is None else at.astimezone(UTC)
    await defer_once(
        app,
        DRIFT_TASK,
        f"costmap-drift:{connection_id}",
        f"costmap-profile:{connection_id}",
        schedule_at=at,
        lock_mode="mutex",
        tenant_id=tenant_id,
        connection_id=connection_id,
    )


def due_now(connection_id: uuid.UUID, now: datetime) -> bool:
    """The tick (every 10 minutes, 04:00-07:59 UTC) whose 10 minutes hold the connection's slot."""
    minute = (now.hour - plan.SLOT_START_HOUR) * 60 + now.minute
    return 0 <= minute < plan.SLOT_MINUTES and minute // 10 == plan.slot_minute(connection_id) // 10


@blueprint.periodic(cron="*/10 4-7 * * *")
@blueprint.task(name="costmap.profile_tick", queue=QUEUE, queueing_lock="costmap.profile_tick")
async def profile_tick(timestamp: int) -> int:
    """Queue the profile of every connection whose slot falls in these ten minutes, and its
    drift check 20 minutes after the slot (X8)."""
    now = datetime.fromtimestamp(timestamp, UTC)
    async with get_sessionmaker()() as session, session.begin():
        await scheduler_scope(session)
        rows = (await session.execute(PROFILED_CONNECTIONS, {"ok": list(USABLE)})).all()
    due = [(t, c) for t, c in rows if get_settings().deploy_enabled(t) and due_now(c, now)]
    if not due:
        return 0
    from cloudoptics.platform.jobs import get_job_app

    app = get_job_app()
    for tenant_id, connection_id in due:
        await defer_profile(app, str(tenant_id), str(connection_id))
        at = drift_at(connection_id, now.date())
        await defer_drift(app, str(tenant_id), str(connection_id), at)
    return len(due)


@blueprint.task(name="costmap.scaling", queue=QUEUE, retry=1)
async def scaling_settings(tenant_id: str, connection_id: str, snapshot_id: str) -> str:
    return await scaling.scale_snapshot(
        uuid.UUID(tenant_id), uuid.UUID(connection_id), uuid.UUID(snapshot_id)
    )


async def start_alb_requests(tenant_id: uuid.UUID, connection_id: uuid.UUID) -> str:
    if get_settings().jobs_mode == "inline":
        return await read_requests(tenant_id, connection_id)
    from cloudoptics.platform.jobs import get_job_app

    await defer_alb_requests(get_job_app(), str(tenant_id), str(connection_id))
    return "queued"


async def read_requests(tenant_id: uuid.UUID, connection_id: uuid.UUID) -> str:
    """Read the ALB request counts the newest costed snapshot lacks, then cost again with
    them. ``cached``: nothing to read; ``skipped``: nothing costed yet."""
    async with get_sessionmaker()() as session, session.begin():
        await scope(session, tenant_id=tenant_id)
        snapshot_id = await costs.newest_costed_snapshot(session, connection_id)
        if snapshot_id is None:
            return "skipped"
        row = (await session.execute(costs.SNAPSHOT_PERIOD, {"s": snapshot_id})).one()
        period = (row.start, row.through)
        counts = await alb_metrics.request_counts(session, connection_id, snapshot_id, period)
    if all(status == "ok" for status in counts.statuses.values()):
        return "cached"
    result = await alb_metrics.pull_requests(tenant_id, connection_id, snapshot_id, period)
    await costs.compute_costs(tenant_id, connection_id, read_requests=False)
    return result


@blueprint.task(name="costmap.cost", queue=QUEUE, retry=1)
async def cost(tenant_id: str, connection_id: str) -> str:
    return await cost_run(tenant_id, connection_id)


async def cost_run(tenant_id: str, connection_id: str) -> str:
    tenant, connection = uuid.UUID(tenant_id), uuid.UUID(connection_id)
    # Once a day, while the split data offer is on: does the export carry split data (Q5)?
    await split_data.daily_check(tenant, connection)
    status = await costs.compute_costs(tenant, connection)
    if status == "costed":
        await _defer_reports(tenant, connection)
    return status


async def _defer_reports(tenant: uuid.UUID, connection: uuid.UUID) -> None:
    """Each confirmed application's report reads the new costs or profiles (plan Task 15; #172
    review M6). Lazy: the report job imports the pure deploy package and numpy."""
    from cloudoptics.costmap import deploy_jobs

    await deploy_jobs.defer_reports(tenant, connection)


@blueprint.task(name="costmap.alb_requests", queue=QUEUE, retry=1)
async def alb_requests(tenant_id: str, connection_id: str) -> str:
    return await read_requests(uuid.UUID(tenant_id), uuid.UUID(connection_id))


async def _map_on(tenant_id: uuid.UUID, connection_id: uuid.UUID) -> bool:
    async with get_sessionmaker()() as session, session.begin():
        await scope(session, tenant_id=tenant_id)
        return bool((await session.execute(MAP_ON, {"c": connection_id})).scalar_one_or_none())


async def defer_cost_after_new_bills(tenant_id: str, connection_id: str) -> None:
    """New bills (ingestion): queue a cost run when the connection's map is on."""
    if not await _map_on(uuid.UUID(tenant_id), uuid.UUID(connection_id)):
        return
    from cloudoptics.platform.jobs import get_job_app

    await defer_cost(get_job_app(), tenant_id, connection_id)


async def cost_after_reload_inline(tenant_id: uuid.UUID, connection_id: uuid.UUID) -> str:
    """Reloaded bills (inline jobs): cost the map now when it is on, so ``map_cost`` gets the
    reloaded months' list, SP and RI cost (owner action O12; PR 2 review M4), then queue each
    confirmed application's S5b report as the queued cost run does (``cost_run``): its price
    check and Lambda memory read the reloaded quantities (MAP-RELOAD). Queued reloads reach
    ``defer_cost_after_new_bills`` through ``ingestion.jobs._after_new_bills``."""
    if not await _map_on(tenant_id, connection_id):
        return "none"
    try:
        status = await costs.compute_costs(tenant_id, connection_id)
    except Exception as exc:  # the reload's analysis must still run; the sweep re-costs later
        log.warning(
            "costmap cost after reload of %s failed (%s)", connection_id, type(exc).__name__
        )
        return "failed"
    if status == "costed":
        try:
            await _defer_reports(tenant_id, connection_id)
        except Exception as exc:  # the analysis must still run; the next cost run queues them
            log.warning(
                "costmap reports after reload of %s not queued (%s)",
                connection_id,
                type(exc).__name__,
            )
    return status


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

    Request transactions commit after the route returns (``db.transaction_dependency``, before
    the response), so the run is an asyncio task started by SQLAlchemy's ``after_commit`` event.
    """
    _after_commit_run(session, lambda: _start_logged(tenant_id, connection_id))


def regroup_after_commit(
    session: AsyncSession, tenant_id: uuid.UUID, connection_id: uuid.UUID
) -> None:
    """``start_regroup`` once ``session``'s transaction commits; nothing if it rolls back."""
    _after_commit_run(session, lambda: _regroup_logged(tenant_id, connection_id))


def report_after_commit(session: AsyncSession, tenant_id: uuid.UUID, group_id: uuid.UUID) -> None:
    """Queue the application's report once ``session``'s transaction commits (questions 5 and
    6 changed, plan Task 22); nothing if it rolls back or deployment advice is off. Queued jobs
    only, as ``profile_after_commit``: with inline jobs the next profile run queues it."""
    settings = get_settings()
    if settings.jobs_mode != "queue" or not settings.deploy_enabled(tenant_id):
        return

    async def queue() -> None:
        from cloudoptics.costmap import deploy_jobs

        try:
            await deploy_jobs.defer_report(tenant_id, group_id)
        except Exception as exc:  # nobody awaits this task: say what failed, ids only (S13)
            log.warning("costmap report of %s not queued (%s)", group_id, type(exc).__name__)

    _after_commit_run(session, queue)


#: The staff email for a new build request (plan Task 28, FQ3 = a, S48): the request's number
#: and the staff link, nothing else (no workspace, application, resource name, option or amount).
BUILD_REQUEST_SUBJECT = "New build request"
BUILD_REQUEST_TAG = "costmap-build-request"


def build_request_email(request_id: uuid.UUID, to: list[str], app_url: str) -> Email:
    """The link-only email: two lines, ``Request <id>`` and the staff page's address."""
    url = f"{app_url.rstrip('/')}/staff/build-requests/{request_id}"
    safe = html.escape(url, quote=True)
    return Email(
        to=to,
        subject=BUILD_REQUEST_SUBJECT,
        text=f"Request {request_id}\n{url}",
        html=f'<p>Request {request_id}</p><p><a href="{safe}">{safe}</a></p>',
        tag=BUILD_REQUEST_TAG,
    )


def build_request_email_after_commit(session: AsyncSession, request_id: uuid.UUID) -> None:
    """Email every Cloudoptics staff address (``platform_admin_emails``) the link to a new build
    request once ``session``'s transaction commits; nothing if it rolls back or the setting
    (``costmap_build_request_email``) is off. A failure is logged with the request id and the
    error's type only: never the address, the content or the provider's message (S13)."""
    if not get_settings().costmap_build_request_email:
        return

    async def send() -> None:
        settings = get_settings()
        to = sorted(settings.platform_admins)
        if not to:
            log.warning("costmap build request %s: no staff address to email", request_id)
            return
        try:
            await get_mailer().send(build_request_email(request_id, to, settings.app_url))
        except Exception as exc:  # nobody awaits this task: say what failed, ids only (S13)
            log.warning(
                "costmap build request %s email not sent (%s)", request_id, type(exc).__name__
            )

    _after_commit_run(session, send)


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


async def settle(timeout: float = 60) -> None:
    """Wait for the runs ``_after_commit_run`` started (tests and shutdown), at most ``timeout``
    seconds in all. A run still going then is cancelled and named with its stack in the
    TimeoutError, so a hang fails fast and says where it waits (CI hung 6 h in #163)."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while _after_commit:
        left = deadline - loop.time()
        pending = list(_after_commit)
        _, not_done = await asyncio.wait(pending, timeout=max(left, 0))
        if not not_done:
            continue
        stacks = []
        for task in not_done:
            frames = task.get_stack()
            where = " <- ".join(
                f"{f.f_code.co_name} ({os.path.basename(f.f_code.co_filename)}:{f.f_lineno})"
                for f in reversed(frames)
            )
            stacks.append(f"{task.get_coro()!r}: {where or 'no frames'}")
            task.cancel()
        await asyncio.gather(*not_done, return_exceptions=True)
        raise TimeoutError(f"inline runs still going after {timeout} s: " + "; ".join(stacks))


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
    a regroup of every connection whose map settings are newer than its visible map, and a
    cost run of every visible map costed with another COST_VERSION (or never) or before newer
    bills arrived. Returns how many jobs it queued."""
    async with get_sessionmaker()() as session, session.begin():
        await scheduler_scope(session)
        params = {"v": GRAPH_VERSION, "max": builds.MAX_BUILD_ATTEMPTS, "ok": list(USABLE)}
        rows = (await session.execute(UNBUILT, params)).all()
        stale = (await session.execute(SETTINGS_NEWER, {"ok": list(USABLE)})).all()
        visible = (await session.execute(COST_STATE, {"ok": list(USABLE)})).all()
    recost = [(t, c) for t, c, version, _ in visible if version != costs.COST_VERSION]
    for t, c, version, after in visible:
        if version == costs.COST_VERSION and await _newer_bills(t, c, after):
            recost.append((t, c))
    from cloudoptics.platform.jobs import get_job_app

    app = get_job_app()
    for tenant_id, connection_id, snapshot_id in rows:
        await builds.defer_build(app, str(tenant_id), str(connection_id), str(snapshot_id))
    for tenant_id, connection_id in stale:
        await defer_regroup(app, str(tenant_id), str(connection_id))
    for tenant_id, connection_id in recost:
        await defer_cost(app, str(tenant_id), str(connection_id))
    return len(rows) + len(stale) + len(recost)


async def _newer_bills(tenant_id: uuid.UUID, connection_id: uuid.UUID, after: Any) -> bool:
    """Inside the workspace's own scope: bills newer than the costed period (or, for a map
    costed while there were none, any bills)."""
    async with get_sessionmaker()() as session, session.begin():
        await scope(session, tenant_id=tenant_id)
        if after is None:
            return bool((await session.execute(ANY_BILLS, {"c": connection_id})).scalar())
        found = await session.execute(NEWER_BILLS, {"c": connection_id, "after": after})
        return bool(found.scalar())
