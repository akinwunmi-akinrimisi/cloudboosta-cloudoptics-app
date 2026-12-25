"""Background jobs for credits alerts (PRD v2 CRD AC5, ADR-003, ADR-030 §6)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

import procrastinate
from sqlalchemy import text

from cloudoptics.platform.db import get_sessionmaker, scheduler_scope
from cloudoptics.platform.jobs import defer_once

blueprint = procrastinate.Blueprint()

ALERTS_TASK = "credits:credits.alerts"
LIVE_TENANTS = text(
    "SELECT DISTINCT tenant_id FROM cloud_connection WHERE status <> 'disconnected'"
)


# One try per job, no Procrastinate retry: the outbox row (credit_alert) carries the backoff,
# and the next hourly poll sends what is due again.
@blueprint.task(name="credits.alerts", queue="notifications")
async def alerts(tenant_id: str) -> int:
    """Look at one workspace's runway and send the credits alerts that are due."""
    from cloudoptics.credits import alerts as credit_alerts

    done = await credit_alerts.run(uuid.UUID(tenant_id), datetime.now(UTC))
    return done.sent


@blueprint.periodic(cron="23 * * * *")
@blueprint.task(name="credits.alerts_poll", queue="notifications", queueing_lock="credits.poll")
async def poll(timestamp: int) -> int:
    """Hourly: every workspace with a connection is looked at (bills land once a day; a failed
    email is tried again from the next hour)."""
    async with get_sessionmaker()() as session, session.begin():
        await scheduler_scope(session)
        tenant_ids = [str(t) for t in (await session.execute(LIVE_TENANTS)).scalars()]
    from cloudoptics.platform.jobs import get_job_app

    app = get_job_app()
    for tenant_id in tenant_ids:
        await defer_once(app, ALERTS_TASK, f"credit-alerts:{tenant_id}", tenant_id=tenant_id)
    return len(tenant_ids)
