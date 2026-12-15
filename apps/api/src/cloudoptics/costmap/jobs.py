"""Background jobs for the application map (ADR-023). Task bodies arrive with the discovery."""

from __future__ import annotations

import procrastinate

from cloudoptics.platform.jobs import defer_once

DISCOVER_TASK = "costmap:costmap.discover"


async def defer_discover(app: procrastinate.App, tenant_id: str, connection_id: str) -> None:
    await defer_once(
        app,
        DISCOVER_TASK,
        f"costmap:{connection_id}",
        tenant_id=tenant_id,
        connection_id=connection_id,
    )
