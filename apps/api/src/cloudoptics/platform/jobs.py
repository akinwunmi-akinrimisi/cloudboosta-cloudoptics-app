"""Procrastinate app (ADR-003). Business modules register tasks on blueprints; this module
assembles them so the queue can be swapped without touching those modules.

One worker serves every tenant, so no job may hold it for long:

- the worker runs ``worker_concurrency`` jobs at a time (``cloudoptics.worker``);
- every job has a deadline (``TASK_TIMEOUTS``, else ``DEFAULT_TIMEOUT``) after which it is
  cancelled and fails (its task's ``retry`` then applies). Cancelling stops the job at its
  next ``await``: work already handed to a thread finishes in that thread, which is why the
  heavy steps also have limits of their own (bill file caps, the pattern time limit);
- ``platform:jobs.recover_stalled`` (every 10 minutes) puts back in the queue the jobs a
  worker was running when it died (no heartbeat), at most ``STALLED_MAX_ATTEMPTS`` times;
  after that the job is marked failed, so a job that kills its worker cannot loop.

Jobs queued through ``defer_once`` also take a Procrastinate ``lock`` (``run_lock``, by
default the queueing lock), so with several slots the same work never runs twice at once,
and work that writes the same rows (a connection's bill loads and reloads, a tenant's
analysis and verification) runs one job at a time as it did with one slot. A job queued
again after a stall re-reads what it needs from the database, as it does on its own retry.
"""

from __future__ import annotations

import asyncio
import logging
import weakref
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime
from functools import lru_cache
from typing import Any, Literal

import procrastinate
from procrastinate.exceptions import (
    AlreadyEnqueued,
    AppNotOpen,
    ConnectorException,
    UniqueViolation,
)
from procrastinate.jobs import Status
from psycopg_pool import PoolTimeout

from cloudoptics.platform.db import _connect_args
from cloudoptics.platform.logs import OwnWords
from cloudoptics.platform.settings import Settings, get_settings

log = logging.getLogger(__name__)

#: Seconds a job may run, by task. Bill loads and scans of an Organization take longest.
DEFAULT_TIMEOUT = 15 * 60
TASK_TIMEOUTS: dict[str, int] = {
    "ingestion:cur.ingest": 60 * 60,
    "ingestion:cur.reload": 60 * 60,
    "inventory:inventory.scan": 60 * 60,
    "metrics:metrics.pull": 30 * 60,
    "commitments:commitments.refresh": 30 * 60,
    # Discovery stops starting Regions at 15 minutes (costmap.discovery); this leaves room
    # for the Regions still running and the snapshot write.
    "costmap:costmap.discover": 30 * 60,
    # Reads the map-on connections and queues one job each: no AWS calls.
    "costmap:costmap.poll": 5 * 60,
    # Reads one snapshot from the database and writes its graph and groups: no AWS calls.
    "costmap:costmap.build": 10 * 60,
    # Reads the period's bills and one snapshot from the database and writes its costs and
    # shares: no AWS calls (S30: 5,000 nodes and 200,000 lines in seconds).
    "costmap:costmap.cost": 10 * 60,
    # At most a few GetMetricData calls per account and Region, then a cost run.
    "costmap:costmap.alb_requests": 10 * 60,
    "costmap:costmap.build_sweep": 5 * 60,
    # Regroups one connection's newest built snapshot after the map settings changed.
    "costmap:costmap.regroup": 10 * 60,
    # S5b: the map role's scaling reads for one snapshot, a few calls per Auto Scaling group,
    # container service and Region (ADR-024 section 1.2), then one write.
    "costmap:costmap.scaling": 10 * 60,
    # S5b: one connection's CloudWatch reads (at most 3 calls a second per account and Region,
    # each reserved first), then the profiles of at most 50 workloads.
    "costmap:costmap.profile": 20 * 60,
    # Lists the accepted connections and queues the ones whose slot is due: no AWS calls.
    "costmap:costmap.profile_tick": 5 * 60,
    # S5b: one application's report. The work stops itself at 120 s (S50) and marks the report
    # failed; this leaves room for the fetch of missing prices and the write, then the wording
    # request (Task 26), which has its own timeout (``narrative_timeout_s``, 60 s).
    "costmap:costmap.report": 4 * 60,
    # S5b: paced Price List reads from our account (5 a second) for every catalogue ref and
    # cached Region, then one check row per option and Region.
    "costmap:catalogue.verify_prices": 30 * 60,
    "costmap:catalogue.freshness": 5 * 60,
    "costmap:pricing.spot_history": 15 * 60,
    # S5b: at most 100 refs a run from our account (#172 review I3), then the re-queues.
    "costmap:pricing.missing_refs": 15 * 60,
    # The region planner's missing prices (ADR-035): at most 100 refs a run, the same pacing.
    "location:location.prices": 15 * 60,
    # 4b-ALR (ADR-039): one workspace's hourly check. Per AWS connection, ListMetrics and a few
    # GetMetricData calls per account, Region and source (each reserved against the accepted
    # limit first), at most one Price List fetch of the missing prices, then one email.
    "spikes:spikes.check": 10 * 60,
    # Lists the workspaces with an accepted AWS connection and queues them: no AWS calls.
    "spikes:spikes.poll": 5 * 60,
    # S5b judges (plan Task 38): one connection's back-test and its Compute Optimizer reads (3 a
    # second per account and Region), under one 15-minute job deadline (deploy_jobs.
    # JUDGE_DEADLINE_S, #180 review I1). The monthly tick only lists connections and queues them.
    "costmap:costmap.judge": 20 * 60,
    "costmap:costmap.judge_month": 5 * 60,
    # S5b.9 (plan Task 37): one connection's daily drift check, from what the profile job
    # stored (no AWS calls). The work stops itself at 240 s (drift_jobs.DRIFT_TIMEOUT_S, S50);
    # this leaves room for the reads before it and the write after it.
    "costmap:costmap.drift": 10 * 60,
    # 5b-MOVES: at most 40 refs from our account, paced at 5 a second (arch_jobs.MAX_REFS).
    "costmap:costmap.arch_prices": 5 * 60,
    # 4b-JIRA (ADR-033): at most one token renewal and one or two Atlassian calls, each with a
    # 10 s deadline, between two short transactions.
    "integrations:jira.create_issue": 2 * 60,
    # Lists due and stale issue links (ids only) and queues them: no Atlassian calls.
    "integrations:jira.sweep": 5 * 60,
    # One read of the rates in force, one email per rate owner (each at most 8 s,
    # notifications.email) and one audit row. The sends stop themselves after
    # fx.stale.SEND_BUDGET_S (4 minutes), so the audit row is always written in time.
    "fx:fx.stale_alert": 5 * 60,
    # OURSIDE-ALERT (docs/11g RB-34): one STS GetCallerIdentity (CHECK_CONFIG: seconds), a few
    # short reads and writes, then at most one email per staff address and stage (each at most
    # 8 s). The sends stop after ourside.SEND_BUDGET_S (4 minutes), so the audit row is always
    # written in time.
    "connectors:ourside.sweep": 5 * 60,
}
#: A worker with no heartbeat for this long is gone (it beats every 10 s).
STALLED_AFTER_SECONDS = 120
#: Runs a job may have had before a stall is no longer retried.
STALLED_MAX_ATTEMPTS = 2

blueprint = procrastinate.Blueprint()


class JobDeadlineError(OwnWords, TimeoutError):
    """A job ran past its task's deadline. Its message is the task's name and the seconds:
    logged with its type (docs/11g RB-12 looks for it)."""


def task_timeout(task_name: str) -> int:
    return TASK_TIMEOUTS.get(task_name, DEFAULT_TIMEOUT)


#: The id in the queue of the job being run (``deadline_middleware`` sets it; None outside a
#: worker's job): the staff alert records which queued check saw our own access fail, and counts
#: their workspaces from the queue (``connectors.ourside``, #272 review N5).
running_job: ContextVar[int | None] = ContextVar("running_job", default=None)


async def deadline_middleware(
    call_next: Callable[[], Awaitable[Any]], context: Any, worker: Any
) -> Any:
    """Worker middleware: fail a job that runs past its task's deadline. While it runs,
    ``running_job`` is its id."""
    name = context.job.task_name
    seconds = task_timeout(name)
    token = running_job.set(context.job.id)
    try:
        return await asyncio.wait_for(call_next(), timeout=seconds)
    except TimeoutError as exc:
        raise JobDeadlineError(f"{name} ran for more than {seconds} s and was stopped") from exc
    finally:
        running_job.reset(token)


async def recover_stalled_jobs(app: procrastinate.App) -> int:
    """Queue again the jobs of dead workers; fail those that already stalled too often.
    Returns how many were queued again."""
    manager = app.job_manager
    retried = 0
    for job in await manager.get_stalled_jobs(seconds_since_heartbeat=STALLED_AFTER_SECONDS):
        assert job.id is not None
        if job.attempts >= STALLED_MAX_ATTEMPTS:
            log.warning("Stalled job %s (%s) failed: stalled too often", job.id, job.task_name)
            await manager.finish_job_by_id_async(job.id, status=Status.FAILED, delete_job=False)
            continue
        try:
            await manager.retry_job(job)
        except UniqueViolation:
            # The same work is queued again already (queueing lock): that copy runs.
            await manager.finish_job_by_id_async(job.id, status=Status.FAILED, delete_job=False)
            continue
        log.warning("Stalled job %s (%s) queued again", job.id, job.task_name)
        retried += 1
    return retried


@blueprint.periodic(cron="*/10 * * * *")
@blueprint.task(
    name="jobs.recover_stalled",
    queue="connections",
    queueing_lock="jobs.recover_stalled",
    pass_context=True,
)
async def recover_stalled(context: procrastinate.JobContext, timestamp: int) -> int:
    return await recover_stalled_jobs(context.app)


def _conninfo(sqlalchemy_url: str) -> str:
    return sqlalchemy_url.replace("postgresql+psycopg://", "postgresql://", 1)


#: Seconds the worker's jobs and its own fetching wait for a connection of its pool
#: (psycopg_pool's default): background work waits rather than fails.
WORKER_POOL_TIMEOUT_S = 30.0


def job_pool_kwargs(settings: Settings) -> dict[str, Any]:
    """psycopg_pool sizes where jobs are only queued: the API and scripts (ADR-029 §7).
    Procrastinate's default would be psycopg_pool's: 4 connections, all opened up front."""
    return {
        "min_size": settings.jobs_pool_min_size,
        "max_size": settings.jobs_pool_max_size,
        "timeout": settings.jobs_pool_timeout,
        "kwargs": _connect_args(),
    }


def worker_pool_kwargs(settings: Settings) -> dict[str, Any]:
    """The worker's Procrastinate pool: one connection per job slot (ADR-029 §2).

    Procrastinate's docs size it by job length: "The shorter your average job execution time,
    the more your pool will need to contain as many connections as your concurrency (plus
    one)" and "the longer your job time, the smaller your pool may be". Each of its calls
    (fetch a job, finish or retry one, the 10 s heartbeat, abort polling, periodic defers, a
    job queueing another) holds a connection for one statement; no job holds one while it
    runs (jobs' own queries use the main pool). Our jobs run for seconds to minutes, so the
    plus one only shortens rare waits of milliseconds, and a wait has 30 s. The LISTEN
    connection is outside the pool."""
    return {
        "min_size": 1,
        "max_size": settings.worker_concurrency,
        "timeout": WORKER_POOL_TIMEOUT_S,
        "kwargs": _connect_args(),
    }


def worker_connector() -> procrastinate.PsycopgConnector:
    """The connector the worker runs with (``App.replace_connector``), sized to its jobs."""
    settings = get_settings()
    return procrastinate.PsycopgConnector(
        conninfo=_conninfo(settings.app_database_url), **worker_pool_kwargs(settings)
    )


@lru_cache
def get_job_app() -> procrastinate.App:
    from cloudoptics.analysis.jobs import blueprint as analysis_jobs
    from cloudoptics.anomalies.jobs import blueprint as anomaly_jobs
    from cloudoptics.billing.jobs import blueprint as billing_jobs
    from cloudoptics.budgets.jobs import blueprint as budget_jobs
    from cloudoptics.commitments.jobs import blueprint as commitment_jobs
    from cloudoptics.connectors.jobs import blueprint as connector_jobs
    from cloudoptics.connectors.ourside import blueprint as ourside_jobs
    from cloudoptics.costmap.arch_jobs import blueprint as costmap_arch_jobs
    from cloudoptics.costmap.deploy_jobs import blueprint as costmap_deploy_jobs
    from cloudoptics.costmap.jobs import blueprint as costmap_jobs
    from cloudoptics.credits.jobs import blueprint as credit_jobs
    from cloudoptics.exports.jobs import blueprint as export_jobs
    from cloudoptics.fx.feed import blueprint as fx_jobs
    from cloudoptics.fx.stale import blueprint as fx_stale_jobs
    from cloudoptics.guardrails.jobs import blueprint as guardrail_jobs
    from cloudoptics.ingestion.jobs import blueprint as ingestion_jobs
    from cloudoptics.integrations.jira.jobs import blueprint as jira_jobs
    from cloudoptics.inventory.jobs import blueprint as inventory_jobs
    from cloudoptics.location.jobs import blueprint as location_jobs
    from cloudoptics.metrics.jobs import blueprint as metrics_jobs
    from cloudoptics.notifications.jobs import blueprint as notification_jobs
    from cloudoptics.privacy.jobs import blueprint as privacy_jobs
    from cloudoptics.recommendations.jobs import blueprint as recommendation_jobs
    from cloudoptics.reporting.jobs import blueprint as reporting_jobs
    from cloudoptics.spikes.jobs import blueprint as spike_jobs

    settings = get_settings()
    app = procrastinate.App(
        connector=procrastinate.PsycopgConnector(
            conninfo=_conninfo(settings.app_database_url), **job_pool_kwargs(settings)
        )
    )
    app.add_tasks_from(connector_jobs, namespace="connectors")
    app.add_tasks_from(ourside_jobs, namespace="connectors")
    app.add_tasks_from(ingestion_jobs, namespace="ingestion")
    app.add_tasks_from(fx_jobs, namespace="fx")
    app.add_tasks_from(fx_stale_jobs, namespace="fx")
    app.add_tasks_from(inventory_jobs, namespace="inventory")
    app.add_tasks_from(metrics_jobs, namespace="metrics")
    app.add_tasks_from(analysis_jobs, namespace="analysis")
    app.add_tasks_from(notification_jobs, namespace="notifications")
    app.add_tasks_from(budget_jobs, namespace="budgets")
    app.add_tasks_from(anomaly_jobs, namespace="anomalies")
    app.add_tasks_from(reporting_jobs, namespace="reporting")
    app.add_tasks_from(recommendation_jobs, namespace="recommendations")
    app.add_tasks_from(commitment_jobs, namespace="commitments")
    app.add_tasks_from(credit_jobs, namespace="credits")
    app.add_tasks_from(guardrail_jobs, namespace="guardrails")
    app.add_tasks_from(billing_jobs, namespace="billing")
    app.add_tasks_from(privacy_jobs, namespace="privacy")
    app.add_tasks_from(export_jobs, namespace="exports")
    app.add_tasks_from(costmap_jobs, namespace="costmap")
    app.add_tasks_from(costmap_deploy_jobs, namespace="costmap")
    app.add_tasks_from(costmap_arch_jobs, namespace="costmap")
    app.add_tasks_from(location_jobs, namespace="location")
    app.add_tasks_from(spike_jobs, namespace="spikes")
    app.add_tasks_from(jira_jobs, namespace="integrations")
    app.add_tasks_from(blueprint, namespace="platform")
    return app


class JobQueueBusyError(Exception):
    """Every connection of the job queue's pool stayed taken for its whole timeout. The API
    answers 503 with Retry-After (main.py), as for a full request pool."""


@dataclass
class _Lease:
    """The callers using a job app opened for them (a process that never opened it)."""

    users: int = 0
    opened: bool = False
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


_leases: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, _Lease] = weakref.WeakKeyDictionary()


def _lease() -> _Lease:
    loop = asyncio.get_running_loop()
    lease = _leases.get(loop)
    if lease is None:
        lease = _leases[loop] = _Lease()
    return lease


def _pool(app: procrastinate.App) -> Any:
    """The app's psycopg pool, or None (another connector, or not opened)."""
    connector = app.connector
    if not isinstance(connector, procrastinate.PsycopgConnector):
        return None
    try:
        return connector.pool  # raises AppNotOpen until the app is opened
    except AppNotOpen:
        return None


def _is_open(app: procrastinate.App) -> bool:
    pool = _pool(app)
    return pool is not None and not pool.closed


def _closed_pool(app: procrastinate.App) -> bool:
    """A pool closed under the app (Procrastinate drops its own when it closes it)."""
    pool = _pool(app)
    return pool is not None and pool.closed


async def _defer_or_busy(task: Any, **kwargs: Any) -> None:
    try:
        await task.defer_async(**kwargs)
    except ConnectorException as exc:
        if isinstance(exc.__cause__, PoolTimeout):
            raise JobQueueBusyError from exc
        raise


async def defer_task(app: procrastinate.App, task: Any, **kwargs: Any) -> None:
    """Queue ``task`` (a Procrastinate task, or one from ``app.configure_task``).

    The worker and the API open the app once for the whole process (``cloudoptics.worker``,
    the API's lifespan in main.py) and every job goes through that pool. Anywhere else (a
    script, a test) the jobs queued at the same moment share one pool of the API's size,
    opened for the first and closed after the last (ADR-029 §7): never a pool per job.
    """
    lease = _lease()
    # While a pool of ours is open, opening or closing (users > 0), go through the lease:
    # otherwise the pool is the process's own, or there is none (AppNotOpen).
    if not lease.users and not _closed_pool(app):
        try:
            await _defer_or_busy(task, **kwargs)
            return
        except AppNotOpen:
            pass
    async with lease.lock:
        lease.users += 1  # before opening: a caller arriving meanwhile waits for this pool
        if lease.users == 1 and not _is_open(app):
            try:
                if _closed_pool(app):
                    await app.close_async()  # psycopg_pool cannot reopen a closed pool
                await app.open_async()
            except BaseException:
                lease.users -= 1
                raise
            lease.opened = True
    try:
        await _defer_or_busy(task, **kwargs)
    finally:
        async with lease.lock:
            # The last one closes the pool, and counts itself out only once it is closed.
            try:
                if lease.users == 1 and lease.opened:
                    lease.opened = False
                    await app.close_async()
            finally:
                lease.users -= 1


async def defer_once(
    app: procrastinate.App,
    name: str,
    lock: str,
    run_lock: str | None = None,
    *,
    schedule_at: datetime | None = None,
    lock_mode: Literal["ordered", "mutex"] | None = None,
    **kwargs: str,
) -> bool:
    """Queue a task once; a second request while one is queued is a no-op. Jobs with the
    same ``run_lock`` (default ``lock``) run one at a time.

    True if this call queued the job; False if one with the same queueing lock was already
    waiting, so this request is folded into it (Procrastinate, "Ensure tasks don't accumulate
    in the queue", read 25 Dec 2026: "``queueing_lock`` allows a single job in ``todo``
    status"; "Trying to defer a task when the ``queueing_lock`` is active will result in an
    ``AlreadyEnqueued`` exception").

    ``schedule_at`` (timezone-aware) runs it at the first opportunity after that time.
    ``lock_mode`` "mutex" makes a job scheduled for later step aside until it is due, instead
    of holding the run lock while it waits (Procrastinate's "ordered", the default).

    Works from a worker or the API (the app is open) and from anywhere else (``defer_task``).
    """
    options: dict[str, Any] = {"queueing_lock": lock, "lock": run_lock or lock}
    if schedule_at is not None:
        options["schedule_at"] = schedule_at
    if lock_mode is not None:
        options["lock_mode"] = lock_mode
    task = app.configure_task(name, **options)
    try:
        await defer_task(app, task, **kwargs)
    except AlreadyEnqueued:
        return False
    return True
