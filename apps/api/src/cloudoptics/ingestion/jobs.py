"""Background jobs for billing ingestion (ADR-003, docs/11c §1.1 F1). Each job runs the
connection's provider plug-in (ADR-018); a provider without the capability is skipped.

After a mapping change the poll also queues, per AWS connection, an automatic reload of the
months loaded under the older mapping (``ingestion/reload.py``, MAP-RELOAD).

A load or a reload that is stopped (the database, the job's deadline) after it stored some
months still queues their follow-ups, then fails (CUR-CONTINUE): its retry, or the next run,
skips those months, so nothing else would reconcile them (review #273, P5)."""

from __future__ import annotations

import asyncio
import logging
import uuid
from datetime import date

import procrastinate
from sqlalchemy import text

from cloudoptics.ingestion import reload as bills
from cloudoptics.ingestion.reload import parse_month
from cloudoptics.ingestion.service import INGESTABLE
from cloudoptics.platform.db import get_sessionmaker, scheduler_scope
from cloudoptics.platform.jobs import defer_once
from cloudoptics.platform.logs import error_summary
from cloudoptics.providers import capability_for
from cloudoptics.providers.base import ReloadOutcome

log = logging.getLogger(__name__)
blueprint = procrastinate.Blueprint()

UNSUPPORTED = "unsupported"

INGEST_TASK = "ingestion:cur.ingest"
SNAPSHOT_TASK = "ingestion:ce.snapshot"
RECONCILE_TASK = "ingestion:cost.reconcile"
RELOAD_TASK = "ingestion:cur.reload"
#: How long queuing the follow-ups of a stopped run may take, in seconds. After the deadline
#: nothing else bounds it (as ``service.RECORD_S``); ``TimeoutError`` is an Exception, logged.
FOLLOW_UPS_S = 30


async def defer_ingest(app: procrastinate.App, tenant_id: str, connection_id: str) -> None:
    """Queue one ingest per connection."""
    await defer_once(
        app,
        INGEST_TASK,
        f"ingest:{connection_id}",
        run_lock=f"bills:{connection_id}",  # not at the same time as a reload
        tenant_id=tenant_id,
        connection_id=connection_id,
    )


async def defer_snapshot(app: procrastinate.App, tenant_id: str, connection_id: str) -> None:
    """Queue one Cost Explorer snapshot per connection."""
    await defer_once(
        app,
        SNAPSHOT_TASK,
        f"ce:{connection_id}",
        tenant_id=tenant_id,
        connection_id=connection_id,
    )


async def defer_reload(
    app: procrastinate.App,
    tenant_id: str,
    connection_id: str,
    period: str | None,
    reason: str | None = None,
) -> bool:
    """Queue a reload of one connection's bills (``period``: YYYY-MM, or every month;
    ``reason`` ``mapping_change``: the poll's automatic reload). False when a reload of the
    connection already waits in the queue."""
    if reason:
        return await defer_once(
            app,
            RELOAD_TASK,
            f"reload:{connection_id}",
            run_lock=f"bills:{connection_id}",  # not at the same time as an ingest
            tenant_id=tenant_id,
            connection_id=connection_id,
            period=period or "",
            reason=reason,
        )
    return await defer_once(
        app,
        RELOAD_TASK,
        f"reload:{connection_id}",
        run_lock=f"bills:{connection_id}",
        tenant_id=tenant_id,
        connection_id=connection_id,
        period=period or "",
    )


async def _after_new_bills(
    tenant_id: str, connection_id: str, periods: list[date], *, analysis: bool = False
) -> None:
    from cloudoptics.platform.jobs import get_job_app

    app = get_job_app()
    for period in sorted(set(periods)):
        await defer_once(
            app,
            RECONCILE_TASK,
            f"reconcile:{connection_id}:{period:%Y-%m}",
            tenant_id=tenant_id,
            connection_id=connection_id,
            billing_period=period.isoformat(),
        )
    # New bills: budgets and anomalies are checked now, not at the next hourly run
    # (PRD US-6.2, US-6.3).
    from cloudoptics.anomalies.jobs import defer_detect
    from cloudoptics.budgets.jobs import defer_evaluate

    await defer_evaluate(app, tenant_id)
    await defer_detect(app, tenant_id)
    # Cost map stage 3: the application costs follow the new bills (map on only).
    from cloudoptics.costmap.jobs import defer_cost_after_new_bills

    await defer_cost_after_new_bills(tenant_id, connection_id)
    if analysis:
        from cloudoptics.analysis.jobs import defer_analysis

        await defer_analysis(app, tenant_id)


def _stopped(outcome: object) -> BaseException | None:
    """What stopped a run, when the plug-in hands it back (AWS: ``IngestResult.stopped``,
    ``ReloadResult.stopped``); the others raise it themselves."""
    stopped = getattr(outcome, "stopped", None)
    return stopped if isinstance(stopped, BaseException) else None


async def _follow_up(
    job: str,
    tenant_id: str,
    connection_id: str,
    periods: list[date],
    stopped: BaseException | None,
    *,
    analysis: bool = False,
) -> None:
    """Queue what follows the months a run stored, then raise what stopped the run, if it was
    stopped: the job fails and its retry runs, and those months are still checked, though the
    retry skips them (CUR-CONTINUE). Once stopped, queuing has a limit of its own and its
    failure is logged (ids and the error's type), so the original error is the one the job
    reports."""
    if stopped is None:
        if periods:
            await _after_new_bills(tenant_id, connection_id, periods, analysis=analysis)
        return
    if periods:
        try:
            async with asyncio.timeout(FOLLOW_UPS_S):  # works in a cancelled task (3.11+)
                await _after_new_bills(tenant_id, connection_id, periods, analysis=analysis)
        except Exception as exc:
            log.warning(
                "%s: the follow-ups of %s were not queued (%s)",
                job,
                connection_id,
                error_summary(exc),
            )
    raise stopped


@blueprint.task(name="cur.ingest", queue="ingestion", retry=2)
async def ingest(tenant_id: str, connection_id: str) -> str:
    source = await capability_for(tenant_id, connection_id, "billing_source")
    if source is None:
        return UNSUPPORTED
    result = await source.ingest(uuid.UUID(tenant_id), uuid.UUID(connection_id))
    await _follow_up(
        "cur.ingest", tenant_id, connection_id, result.loaded_periods, _stopped(result)
    )
    return result.status


@blueprint.task(name="cur.reload", queue="ingestion")
async def reload(tenant_id: str, connection_id: str, period: str, reason: str = "") -> str:
    """An admin's reload, or (``reason`` ``mapping_change``) the poll's automatic one after a
    mapping change (AWS); then reconciliation, budgets, anomalies, the map's costs (and its S5b
    reports) and the analysis (the rules that read resource costs, R6b and R10, and
    verification need the new rows)."""
    result: ReloadOutcome
    if reason == bills.MAPPING_CHANGE:
        result = await bills.run_reload(
            uuid.UUID(tenant_id), uuid.UUID(connection_id), reason=bills.MAPPING_CHANGE
        )
    else:
        source = await capability_for(tenant_id, connection_id, "billing_source")
        if source is None:
            return UNSUPPORTED
        result = await source.reload(
            uuid.UUID(tenant_id),
            uuid.UUID(connection_id),
            parse_month(period) if period else None,
        )
    await _follow_up(
        "cur.reload", tenant_id, connection_id, result.reloaded, _stopped(result), analysis=True
    )
    return result.status


@blueprint.task(name="cost.reconcile", queue="ingestion", retry=1)
async def reconcile(tenant_id: str, connection_id: str, billing_period: str) -> str:
    check = await capability_for(tenant_id, connection_id, "reconcile")
    if check is None:
        return UNSUPPORTED
    return str(
        await check.reconcile(
            uuid.UUID(tenant_id), uuid.UUID(connection_id), date.fromisoformat(billing_period)
        )
    )


async def _connections(with_export: bool) -> list[tuple[str, str]]:
    async with get_sessionmaker()() as session, session.begin():
        await scheduler_scope(session)
        rows = (
            await session.execute(
                text(
                    "SELECT tenant_id, id FROM cloud_connection WHERE status = ANY(:ok) "
                    "AND (cur_bucket IS NOT NULL OR provider <> 'aws' OR NOT :with_export)"
                ),
                {"ok": list(INGESTABLE), "with_export": with_export},
            )
        ).all()
    return [(str(t), str(c)) for t, c in rows]


@blueprint.periodic(cron="17 */6 * * *")
@blueprint.task(name="cur.poll", queue="ingestion", queueing_lock="cur.poll")
async def poll(timestamp: int) -> int:
    """Every 6 hours: queue an ingest for each connection with an export (docs/11c §3.1), then,
    for each AWS one with months loaded under an older mapping, an automatic reload of them
    (``reload.queue_mapping_reload``): queued after the ingest, so the ingest runs first."""
    rows = await _connections(with_export=True)
    from cloudoptics.platform.jobs import get_job_app

    app = get_job_app()
    for tenant_id, connection_id in rows:
        await defer_ingest(app, tenant_id, connection_id)
    for tenant_id, connection_id in rows:
        try:
            await bills.queue_mapping_reload(uuid.UUID(tenant_id), uuid.UUID(connection_id))
        except Exception as exc:  # one connection never stops the others: ids and type only
            log.warning(
                "cur.poll: no mapping reload queued for %s (%s)", connection_id, type(exc).__name__
            )
    return len(rows)


@blueprint.task(name="ce.snapshot", queue="ingestion", retry=1)
async def snapshot(tenant_id: str, connection_id: str) -> str:
    check = await capability_for(tenant_id, connection_id, "reconcile")
    if check is None:
        return UNSUPPORTED
    return str(await check.snapshot(uuid.UUID(tenant_id), uuid.UUID(connection_id)))


@blueprint.periodic(cron="41 6 * * *")
@blueprint.task(name="ce.poll", queue="ingestion", queueing_lock="ce.poll")
async def poll_explorer(timestamp: int) -> int:
    """Daily: refresh provisional costs; connections with this month's CUR skip the call."""
    rows = await _connections(with_export=False)
    from cloudoptics.platform.jobs import get_job_app

    app = get_job_app()
    for tenant_id, connection_id in rows:
        await defer_snapshot(app, tenant_id, connection_id)
    return len(rows)
