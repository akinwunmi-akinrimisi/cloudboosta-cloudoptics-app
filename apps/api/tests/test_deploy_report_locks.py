"""Lock order between the report job, snapshot retention and a regroup (#172 review I4).

The report job takes the connection's group lock (``build.lock_connection``) first, in the
transaction that inserts its running row and in the one that saves it; snapshot retention takes
the same lock before it deletes. A second database session holds the lock here to show each
side waits for it (``pg_locks``), and that nothing deadlocks.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import timedelta
from typing import Any

import psycopg
from conftest import ADMIN_URL, _with_db
from costmap_bills import bill, three_tier_resources
from httpx import AsyncClient
from test_costmap_cost_routes import workspace
from test_deploy_report_job import _no_aws, profiled, report
from test_profile_job import DAY1, clear, cw

from cloudoptics.costmap import build, deploy_jobs, snapshots

__all__ = ["_no_aws", "cw"]  # fixtures, used by name

WAIT_S = 10.0


@asynccontextmanager
async def holding(database: dict[str, str], connection: str) -> AsyncIterator[Any]:
    """Another session holding the connection's group lock until the block ends (committed)."""
    conn = await psycopg.AsyncConnection.connect(_with_db(ADMIN_URL, database["name"]))
    try:
        await conn.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
            (f"costmap-groups:{connection}",),
        )
        yield conn
        await conn.commit()
    finally:
        await conn.close()


async def waiting_on_the_lock(owner_sql: Any) -> bool:  # type: ignore[no-untyped-def]
    """Some session is waiting for an advisory lock (within WAIT_S)."""
    for _ in range(int(WAIT_S * 10)):
        rows = owner_sql(
            "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND NOT granted"
        )
        if rows[0][0]:
            return True
        await asyncio.sleep(0.1)
    return False


async def test_retention_never_cascades_away_a_report_inserted_meanwhile(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, database
) -> None:
    """A report is being inserted (the lock is held) for an old snapshot that retention would
    delete. Retention waits for the lock, then sees the committed report and keeps the
    snapshot; without the lock its NOT EXISTS could miss the row and cascade it away."""
    w = await workspace(client, login, owner_sql, "three_tier", bill(three_tier_resources()))
    t, c = uuid.UUID(w.tenant), uuid.UUID(w.connection)
    [(group,)] = owner_sql(
        "SELECT id FROM map_group WHERE connection_id = %s ORDER BY id LIMIT 1", w.connection
    )
    old = uuid.uuid4()
    owner_sql(
        "INSERT INTO map_snapshot (id, tenant_id, connection_id, status, collector_version, "
        "started_at) VALUES (%s, %s, %s, 'partial', 'v', now() - interval '30 days')",
        str(old),
        w.tenant,
        w.connection,
    )
    for _ in range(3):
        owner_sql(
            "INSERT INTO map_snapshot (id, tenant_id, connection_id, status, collector_version, "
            "started_at) VALUES (gen_random_uuid(), %s, %s, 'failed', 'v', now())",
            w.tenant,
            w.connection,
        )
    running = uuid.uuid4()
    owner_sql(
        "INSERT INTO map_snapshot (id, tenant_id, connection_id, status, collector_version, "
        "started_at) VALUES (%s, %s, %s, 'running', 'v', now() + interval '1 minute')",
        str(running),
        w.tenant,
        w.connection,
    )
    report_id = uuid.uuid4()
    async with holding(database, w.connection) as conn:
        finish = asyncio.create_task(
            snapshots.finish(t, c, running, nodes=[], status="succeeded", regions=[], coverage={})
        )
        assert await waiting_on_the_lock(owner_sql), "retention did not take the group lock"
        assert not finish.done()
        await conn.execute(
            "INSERT INTO map_report (id, tenant_id, group_id, snapshot_id, status) "
            "VALUES (%s, %s, %s, %s, 'ready')",
            (report_id, t, group, old),
        )
    await asyncio.wait_for(finish, WAIT_S)
    assert owner_sql("SELECT count(*) FROM map_report WHERE id = %s", str(report_id))[0][0] == 1
    assert owner_sql("SELECT count(*) FROM map_snapshot WHERE id = %s", str(old))[0][0] == 1


async def test_report_takes_the_group_lock_and_a_regroup_does_not_deadlock(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, cw, database
) -> None:
    w, group = await profiled(client, login, owner_sql, monkeypatch)
    try:
        # A regroup holds the lock: the report waits for it, then finishes.
        async with holding(database, w.connection):
            run = asyncio.create_task(report(w, group))
            assert await waiting_on_the_lock(owner_sql), "the report did not take the group lock"
            assert not run.done()
        assert await asyncio.wait_for(run, 60) == "ready"
        # A regroup started while the report saves: both finish, nothing deadlocks.
        save = deploy_jobs.save_report
        regroups: list[bool] = []

        async def save_during_regroup(db: Any, rows: Any) -> Any:
            regroup = asyncio.create_task(
                build.regroup_connection(uuid.UUID(w.tenant), uuid.UUID(w.connection))
            )
            await asyncio.sleep(0.2)
            try:
                return await save(db, rows)
            finally:
                regroups.append(await asyncio.wait_for(regroup, WAIT_S))

        monkeypatch.setattr(deploy_jobs, "save_report", save_during_regroup)
        got = await asyncio.wait_for(report(w, group, DAY1 + timedelta(minutes=5)), 60)
        assert got == "ready" and len(regroups) == 1
    finally:
        clear(owner_sql, w)
