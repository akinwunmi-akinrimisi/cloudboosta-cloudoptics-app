"""Background jobs for the guardrail check (PRD v2 GRD AC1 and AC5; ADR-026): on connect
(``connectors.jobs.validate_connection`` defers ``guardrails.check``) and daily."""

from __future__ import annotations

import uuid

import procrastinate
from sqlalchemy import text

from cloudoptics.guardrails import service
from cloudoptics.platform.db import get_sessionmaker, scheduler_scope
from cloudoptics.platform.jobs import defer_once
from cloudoptics.platform.settings import get_settings
from cloudoptics.providers import capability_for

blueprint = procrastinate.Blueprint()

CHECK_TASK = "guardrails:guardrails.check"

POLL_CONNECTIONS = text(
    "SELECT tenant_id, id FROM cloud_connection WHERE provider = 'aws' AND status = ANY(:statuses)"
)


async def defer_check(app: procrastinate.App, tenant_id: str, connection_id: str) -> None:
    await defer_once(
        app,
        CHECK_TASK,
        f"guardrails:{connection_id}",
        tenant_id=tenant_id,
        connection_id=connection_id,
    )


@blueprint.task(name="guardrails.check", queue="connections", retry=1)
async def check(tenant_id: str, connection_id: str) -> str:
    guardrails = await capability_for(tenant_id, connection_id, "guardrails")
    if guardrails is None:
        return "unsupported"  # GCP, Azure and DigitalOcean: Phase 7
    return await guardrails.check(uuid.UUID(tenant_id), uuid.UUID(connection_id))


@blueprint.periodic(cron="23 7 * * *")
@blueprint.task(name="guardrails.poll", queue="connections", queueing_lock="guardrails.poll")
async def poll(timestamp: int) -> int:
    """Daily: every working or failed AWS connection (a failed one is stored as "couldn't
    check", keeping its last answer)."""
    if not get_settings().guardrail_check:
        return 0
    async with get_sessionmaker()() as session, session.begin():
        await scheduler_scope(session)
        rows = (
            await session.execute(
                POLL_CONNECTIONS, {"statuses": [*service.USABLE, *service.BROKEN]}
            )
        ).all()
    from cloudoptics.platform.jobs import get_job_app

    app = get_job_app()
    for tenant_id, connection_id in rows:
        await defer_check(app, str(tenant_id), str(connection_id))
    return len(rows)
