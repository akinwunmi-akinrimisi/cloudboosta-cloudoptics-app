"""The spike warning's jobs (ADR-039 §8): an hourly poll and one check per workspace."""

from __future__ import annotations

import uuid

import procrastinate
from sqlalchemy import text

from cloudoptics.platform.db import get_sessionmaker, scheduler_scope
from cloudoptics.platform.jobs import defer_once
from cloudoptics.platform.settings import get_settings
from cloudoptics.spikes import service

blueprint = procrastinate.Blueprint()

CHECK_TASK = "spikes:spikes.check"
# The workspaces whose admin turned the warning on, with an AWS connection whose CloudWatch
# charge an admin accepted (spike_setting's scheduler_read policy, 0099). The check reads the
# rest of its setting in its own workspace.
ACCEPTED = text(
    "SELECT DISTINCT c.tenant_id FROM cloud_connection c "
    "JOIN spike_setting s ON s.tenant_id = c.tenant_id AND s.enabled "
    "WHERE c.provider = 'aws' AND c.status <> 'disconnected' AND c.cw_accepted_at IS NOT NULL "
    "ORDER BY c.tenant_id"
)


async def defer_check(app: procrastinate.App, tenant_id: str) -> bool:
    """Queue one workspace's check; one waits at a time, and one runs at a time."""
    return await defer_once(app, CHECK_TASK, f"spikes:{tenant_id}", tenant_id=tenant_id)


@blueprint.task(name="spikes.check", queue="analysis", retry=2)
async def check(tenant_id: str) -> str:
    """One hourly check of a workspace (``service.check_tenant``); its retries never send an
    email twice (``notifications.once``)."""
    return await service.check_tenant(uuid.UUID(tenant_id), now=service.clock())


async def poll_run() -> int:
    """Queue a check for each workspace that may have one. Returns how many were queued."""
    if not get_settings().spike_warning:
        return 0
    async with get_sessionmaker()() as session, session.begin():
        await scheduler_scope(session)
        tenants = [str(t) for t in (await session.execute(ACCEPTED)).scalars()]
    from cloudoptics.platform.jobs import get_job_app

    app = get_job_app()
    queued = 0
    for tenant_id in tenants:
        queued += await defer_check(app, tenant_id)
    return queued


# At 25 past: the hour before ended 25 minutes ago, past ``detect.DELAY`` (20 minutes).
@blueprint.periodic(cron="25 * * * *")
@blueprint.task(name="spikes.poll", queue="analysis", queueing_lock="spikes.poll")
async def poll(timestamp: int) -> int:
    return await poll_run()
