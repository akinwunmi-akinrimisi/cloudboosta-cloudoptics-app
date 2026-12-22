"""Lock order between the report job, snapshot retention and a regroup (#172 review I4).

The report job takes the connection's group lock (``build.lock_connection``) first, in the
transaction that inserts its running row and in the one that saves it; snapshot retention takes
the same lock before it deletes. Round 2 I-4: both tests go through ``report_run`` and were
mutation-checked on 22 Dec 2026. Deleting the report's first ``lock_connection`` fails
``test_retention_never_cascades_away_a_report_inserted_meanwhile`` and
``test_report_inserts_its_row_only_under_the_group_lock``; deleting the lock in
``snapshots.finish`` fails the retention test.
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
from httpx import AsyncClient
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
    client: AsyncClient, login, owner_sql, monkeypatch, cw
) -> None:
    """Through ``report_run`` (#172 review round 2 I-4): the report has read its snapshot and
    not yet inserted its row when a build finishes and runs retention, which would delete that
    snapshot (three newer runs and a newer good one). Retention waits for the group lock the
    report holds, then sees the committed report and keeps the snapshot. Without either lock
    retention deletes the snapshot first and the report's row has nothing to point to."""
    from cloudoptics.costmap import costs

    w, group = await profiled(client, login, owner_sql, monkeypatch)
    t, c = uuid.UUID(w.tenant), uuid.UUID(w.connection)
    try:
        for minutes in (1, 2, 3):
            owner_sql(
                "INSERT INTO map_snapshot (id, tenant_id, connection_id, status, "
                "collector_version, started_at) VALUES (gen_random_uuid(), %s, %s, 'failed', "
                "'v', now() + %s * interval '1 minute')",
                w.tenant,
                w.connection,
                minutes,
            )
        running = uuid.uuid4()
        owner_sql(
            "INSERT INTO map_snapshot (id, tenant_id, connection_id, status, collector_version, "
            "started_at) VALUES (%s, %s, %s, 'running', 'v', now() + interval '4 minutes')",
            str(running),
            w.tenant,
            w.connection,
        )
        newest = costs.newest_costed_snapshot
        finished: list[asyncio.Task[None]] = []

        async def read_then_retention(db: Any, connection_id: uuid.UUID) -> Any:
            got = await newest(db, connection_id)
            finish = asyncio.create_task(
                snapshots.finish(
                    t, c, running, nodes=[], status="succeeded", regions=[], coverage={}
                )
            )
            finished.append(finish)
            # Give retention its chance before the report inserts its row.
            await asyncio.wait({finish}, timeout=2.0)
            return got

        monkeypatch.setattr(costs, "newest_costed_snapshot", read_then_retention)
        assert await asyncio.wait_for(report(w, group), 60) == "ready"
        await asyncio.wait_for(finished[0], WAIT_S)
        [(snapshot,)] = owner_sql(
            "SELECT snapshot_id FROM map_report WHERE group_id = %s AND status = 'ready'", group
        )
        assert str(snapshot) == str(w.snapshot)
        assert owner_sql("SELECT count(*) FROM map_snapshot WHERE id = %s", str(snapshot)) == [(1,)]
    finally:
        owner_sql("DELETE FROM map_report WHERE tenant_id = %s", w.tenant)
        clear(owner_sql, w)


async def test_report_inserts_its_row_only_under_the_group_lock(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, cw, database
) -> None:
    """#172 review round 2 I-4: while a regroup holds the group lock, the report has not
    inserted its running row; once the lock is released, it has (and stays running until its
    work goes on here)."""
    w, group = await profiled(client, login, owner_sql, monkeypatch)
    go = asyncio.Event()
    assemble = deploy_jobs._assemble

    async def held_assemble(*args: Any, **kw: Any) -> Any:
        await go.wait()
        return await assemble(*args, **kw)

    monkeypatch.setattr(deploy_jobs, "_assemble", held_assemble)

    def running_rows() -> int:
        return int(
            owner_sql(
                "SELECT count(*) FROM map_report WHERE group_id = %s AND status = 'running'",
                group,
            )[0][0]
        )

    try:
        async with holding(database, w.connection):
            run = asyncio.create_task(report(w, group))
            assert await waiting_on_the_lock(owner_sql), "the report did not take the group lock"
            await asyncio.sleep(0.5)
            assert running_rows() == 0
        for _ in range(int(WAIT_S * 10)):
            if running_rows() == 1:
                break
            await asyncio.sleep(0.1)
        assert running_rows() == 1
        go.set()
        assert await asyncio.wait_for(run, 60) == "ready"
    finally:
        go.set()
        owner_sql("DELETE FROM map_report WHERE tenant_id = %s", w.tenant)
        clear(owner_sql, w)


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


async def test_report_skips_quietly_when_a_regroup_dropped_the_group(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, cw
) -> None:
    """#172 review round 2: a regroup that held the lock removed the application before the
    report got it. The report reads the group again under the lock and skips, never an FK
    error outside its try."""
    w, group = await profiled(client, login, owner_sql, monkeypatch)
    lock = build.lock_connection
    calls: list[str] = []

    async def lock_then_regroup(db: Any, connection_id: uuid.UUID) -> None:
        await lock(db, connection_id)
        if not calls:
            owner_sql("DELETE FROM map_group WHERE id = %s", group)
        calls.append(str(connection_id))

    monkeypatch.setattr(build, "lock_connection", lock_then_regroup)
    try:
        assert await asyncio.wait_for(report(w, group), 60) == "skipped"
        assert owner_sql("SELECT count(*) FROM map_report WHERE group_id = %s", group) == [(0,)]
    finally:
        clear(owner_sql, w)


async def test_finish_writes_its_nodes_before_it_waits_for_the_group_lock(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, cw, database
) -> None:
    """#172 review round 2: ``snapshots.finish`` holds the group lock only for the verdict and
    retention, not through the node batches. While a regroup holds the lock, the finishing
    session has already written its nodes (it holds ROW EXCLUSIVE on ``map_node``) and waits
    for the lock; then it finishes."""
    from cloudoptics.platform.db import get_sessionmaker, scope

    w, _ = await profiled(client, login, owner_sql, monkeypatch)
    t, c = uuid.UUID(w.tenant), uuid.UUID(w.connection)
    async with get_sessionmaker()() as db, db.begin():
        await scope(db, tenant_id=t)
        nodes = [
            build._record(r)
            for r in await db.execute(build.SELECT_NODES, {"s": uuid.UUID(str(w.snapshot))})
        ]
    assert nodes
    running = uuid.uuid4()
    owner_sql(
        "INSERT INTO map_snapshot (id, tenant_id, connection_id, status, collector_version, "
        "started_at) VALUES (%s, %s, %s, 'running', 'v', now() + interval '1 minute')",
        str(running),
        w.tenant,
        w.connection,
    )
    try:
        async with holding(database, w.connection):
            finish = asyncio.create_task(
                snapshots.finish(
                    t, c, running, nodes=nodes, status="succeeded", regions=[], coverage={}
                )
            )
            assert await waiting_on_the_lock(owner_sql), "finish did not take the group lock"
            wrote = owner_sql(
                "SELECT count(*) FROM pg_locks l JOIN pg_locks a ON a.pid = l.pid "
                "WHERE l.relation = 'map_node'::regclass AND l.mode = 'RowExclusiveLock' "
                "AND l.granted AND a.locktype = 'advisory' AND NOT a.granted"
            )
            assert wrote == [(1,)], "the nodes were not written before the lock"
        await asyncio.wait_for(finish, WAIT_S)
        assert owner_sql(
            "SELECT status, node_count FROM map_snapshot WHERE id = %s", str(running)
        ) == [("succeeded", len(nodes))]
    finally:
        clear(owner_sql, w)
