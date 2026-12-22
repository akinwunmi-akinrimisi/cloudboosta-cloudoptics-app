"""The monthly judge job end to end (ADR-024 §8; plan Task 38; #180 review).

The three-tier account is profiled through the profile job's CloudWatch stub
(``test_deploy_report_job.profiled``); the judge then reads it. No AWS call is made by the
back-test (``_no_aws``).
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from typing import Any

import pytest
from httpx import AsyncClient
from test_deploy_report_job import _no_aws, profiled
from test_deploy_report_locks import holding
from test_profile_job import DAY1, clear, cw

from cloudoptics.costmap import costs, deploy_jobs
from cloudoptics.platform.db import get_sessionmaker
from cloudoptics.platform.settings import get_settings

__all__ = ["_no_aws", "cw"]  # fixtures, used by name

# This test database only: other runs may share the cluster.
ADVISORY_HELD = (
    "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND granted "
    "AND database = (SELECT oid FROM pg_database WHERE datname = current_database())"
)


@pytest.fixture
async def app(client: AsyncClient, login, owner_sql, monkeypatch, cw) -> AsyncIterator[Any]:  # type: ignore[no-untyped-def]
    """The profiled three-tier workspace and its confirmed application (cleared afterwards)."""
    w, group = await profiled(client, login, owner_sql, monkeypatch)
    try:
        yield w, group
    finally:
        clear(owner_sql, w)


async def backtest_group(w: Any, group: str) -> list[dict[str, Any]]:
    async with get_sessionmaker()() as db:
        return await deploy_jobs._backtest_group(db, uuid.UUID(w.tenant), uuid.UUID(group), DAY1)


# --- M1: the group lock covers the reads only --------------------------------------------------


async def test_backtest_computes_after_releasing_the_group_lock(  # type: ignore[no-untyped-def]
    app, owner_sql, monkeypatch
) -> None:
    """The series and bill lines are read under the connection's group lock; the CPU work (the
    simulator over a year) runs after it is released, so builds and regroups never wait on it."""
    w, group = app
    real = deploy_jobs._backtest_compute
    held: list[int] = []

    def spy(*args: Any, **kw: Any) -> dict[str, Any]:
        held.append(owner_sql(ADVISORY_HELD)[0][0])
        return real(*args, **kw)

    monkeypatch.setattr(deploy_jobs, "_backtest_compute", spy)
    got = await backtest_group(w, group)
    assert held and len(held) == len(got)  # one compute per workload
    assert held == [0] * len(held)


async def test_backtest_rechecks_the_group_under_the_lock(  # type: ignore[no-untyped-def]
    app, owner_sql, monkeypatch
) -> None:
    """A regroup between the report read and the lock leaves the application unconfirmed: the
    back-test reads nothing for it and says so."""
    w, group = app
    real = deploy_jobs._assemble

    async def regrouped(*args: Any, **kw: Any) -> Any:
        got = await real(*args, **kw)
        owner_sql("UPDATE map_group SET status = 'rejected' WHERE id = %s", group)
        return got

    monkeypatch.setattr(deploy_jobs, "_assemble", regrouped)
    computed: list[Any] = []
    monkeypatch.setattr(deploy_jobs, "_backtest_compute", lambda *a, **k: computed.append(a))
    got = await backtest_group(w, group)
    assert [g["status"] for g in got] == ["not_ready"]
    assert computed == []


# --- M5: every entry names its application and workload; a timeout keeps what was done -----


async def test_backtest_timeout_keeps_partial_results(  # type: ignore[no-untyped-def]
    app, owner_sql, monkeypatch
) -> None:
    w, group = app
    real = deploy_jobs._backtest_compute
    clock = {"now": 0.0}
    monkeypatch.setattr(deploy_jobs, "_clock", lambda: clock["now"])

    def first_then_late(*args: Any, **kw: Any) -> dict[str, Any]:
        clock["now"] = 100.0  # the deadline passes during the first workload
        return real(*args, **kw)

    monkeypatch.setattr(deploy_jobs, "_backtest_compute", first_then_late)
    async with get_sessionmaker()() as db:
        got = await deploy_jobs._backtest_group(
            db, uuid.UUID(w.tenant), uuid.UUID(group), DAY1, deadline=50.0
        )
    assert len(got) == 2
    assert all(g["group_id"] == group and g["workload_id"].startswith("w-") for g in got)
    assert [g["status"] for g in got] == ["not_modelled", "timeout"]


# --- I2: the bill lines and billed days of each month ------------------------------------------


async def test_backtest_reads_lines_and_first_billed_days(  # type: ignore[no-untyped-def]
    app, owner_sql
) -> None:
    """``_backtest_read`` reads each month's lines between its own bounds and, for each
    instance, its first billed day of the year. The account's bill is November 2026
    (month 12 of a run on 21 December); month 11 has no line."""
    from dataclasses import replace

    from test_deploy_backtest import context

    from cloudoptics.platform.db import scope

    w, group = app
    t = uuid.UUID(w.tenant)
    start, months = deploy_jobs.year_months(DAY1)
    bounds = deploy_jobs.month_bounds(start, months)
    assert bounds[11].date().isoformat() == "2026-11-01"
    async with get_sessionmaker()() as db:
        read, got = await deploy_jobs._assemble(db, t, uuid.UUID(group), now=DAY1)
        [asg] = [c for c in got.contexts if c.workload.kind == "asg"]
        modelled = replace(asg, present=context().present)
        async with db.begin():
            await scope(db, tenant_id=t)
            inp = await deploy_jobs._backtest_read(db, t, read, modelled, bounds, DAY1)
    instances = sorted(n for n in asg.workload.node_ids if ":i-" in n)
    # #180 re-review 2: each instance's first billed day of the year (the bill starts in
    # November, so to the back-test they all arrived in month 12).
    assert sorted(inp.first_billed) == instances
    for node in instances:
        resource = node.rsplit(":", 1)[1]
        [(first,)] = owner_sql(
            "SELECT min(usage_date) FROM cost_resource_daily WHERE resource_id = %s "
            "AND tenant_id = %s AND usage_date >= %s AND usage_date < '2026-12-01'",
            resource,
            w.tenant,
            bounds[0].date(),
        )
        assert first is not None and first.isoformat() >= "2026-11-01"
        assert inp.first_billed[node] == first
    # Another instance the snapshot maps to the same node, first billed on 2 December, after
    # the back-test's year (round 4 N1: no upper limit): the node's day is the latest of its
    # resources' (it arrived then).
    node = instances[0]
    resource = node.rsplit(":", 1)[1]
    owner_sql(
        "INSERT INTO map_cost SELECT (jsonb_populate_record(NULL::map_cost, to_jsonb(c) "
        "|| jsonb_build_object('resource_id', 'i-0late'))).* FROM map_cost c "
        "WHERE c.snapshot_id = %s AND c.node_id = %s AND c.resource_id = %s LIMIT 1",
        read.snapshot_id,
        node,
        resource,
    )
    owner_sql(
        "INSERT INTO cost_resource_daily SELECT (jsonb_populate_record(NULL::cost_resource_daily, "
        "to_jsonb(d) || jsonb_build_object('resource_id', 'i-0late', 'usage_date', "
        "'2026-12-02'))).* FROM cost_resource_daily d WHERE d.tenant_id = %s "
        "AND d.resource_id = %s LIMIT 1",
        w.tenant,
        resource,
    )
    async with get_sessionmaker()() as db, db.begin():
        await scope(db, tenant_id=t)
        again = await deploy_jobs._backtest_read(db, t, read, modelled, bounds, DAY1)
    assert again.first_billed[node].isoformat() == "2026-12-02"  # type: ignore[union-attr]
    # One more resource mapped to the node with no bill since the year began: the node arrived
    # after the year (None), whatever its other resources say.
    owner_sql(
        "INSERT INTO map_cost SELECT (jsonb_populate_record(NULL::map_cost, to_jsonb(c) "
        "|| jsonb_build_object('resource_id', 'i-0never'))).* FROM map_cost c "
        "WHERE c.snapshot_id = %s AND c.node_id = %s AND c.resource_id = %s LIMIT 1",
        read.snapshot_id,
        node,
        resource,
    )
    async with get_sessionmaker()() as db, db.begin():
        await scope(db, tenant_id=t)
        never = await deploy_jobs._backtest_read(db, t, read, modelled, bounds, DAY1)
    assert never.first_billed[node] is None
    assert inp.lines[11] == [] and inp.lines[12]
    # #180 re-review 3: the last complete bill day, as the report's cost period sees it.
    async with get_sessionmaker()() as db, db.begin():
        await scope(db, tenant_id=t)
        period = await costs.cost_period(db, read.connection_id)
    assert period is not None and inp.complete_through == period.through
    # Round 4 N2: the snapshot's cost period end, the newest day the map can see.
    assert inp.map_through == read.period[1]
    assert {line.node_id for line in inp.lines[12]} >= set(instances)
    # #180 re-review 1: the nodes the snapshot maps bill lines to, with their kinds.
    assert {n: k for n, k in inp.mapped.items() if k == "ec2_instance"} == dict.fromkeys(
        instances, "ec2_instance"
    )
    assert set(inp.mapped) <= set(asg.workload.node_ids)


async def test_backtest_reads_the_months_the_counts_were_left_out(  # type: ignore[no-untyped-def]
    app, owner_sql
) -> None:
    """The months the profile job left the group counts out for the read limit
    (``map_cw_budget.counts_skipped``) reach the back-test, so it can say so."""
    from dataclasses import replace
    from datetime import date

    from test_deploy_backtest import context

    from cloudoptics.platform.db import scope

    w, group = app
    t = uuid.UUID(w.tenant)
    start, months = deploy_jobs.year_months(DAY1)
    bounds = deploy_jobs.month_bounds(start, months)
    async with get_sessionmaker()() as db:
        read, got = await deploy_jobs._assemble(db, t, uuid.UUID(group), now=DAY1)
    [asg] = [c for c in got.contexts if c.workload.kind == "asg"]
    modelled = replace(asg, present=context().present)
    owner_sql(
        "INSERT INTO map_cw_budget (tenant_id, connection_id, month, cap_metrics, "
        "counts_skipped) VALUES (%s, %s, '2026-11-01', 1000, true), "
        "(%s, %s, '2026-10-01', 1000, false) ON CONFLICT (tenant_id, connection_id, month) "
        "DO UPDATE SET counts_skipped = EXCLUDED.counts_skipped",
        w.tenant,
        w.connection,
        w.tenant,
        w.connection,
    )
    async with get_sessionmaker()() as db, db.begin():
        await scope(db, tenant_id=t)
        inp = await deploy_jobs._backtest_read(db, t, read, modelled, bounds, DAY1)
    assert inp.counts_skipped == frozenset({date(2026, 11, 1)})


async def test_backtest_reads_workload_nodes_billed_but_not_mapped(  # type: ignore[no-untyped-def]
    app, owner_sql
) -> None:
    """#180 round 4 N8: an instance of the workload whose bill rows the snapshot doesn't map
    (here: its map_cost rows removed) but whose id has lines in month 12 is found."""
    from dataclasses import replace

    from test_deploy_backtest import context

    from cloudoptics.platform.db import scope

    w, group = app
    t = uuid.UUID(w.tenant)
    start, months = deploy_jobs.year_months(DAY1)
    bounds = deploy_jobs.month_bounds(start, months)
    async with get_sessionmaker()() as db:
        read, got = await deploy_jobs._assemble(db, t, uuid.UUID(group), now=DAY1)
    [asg] = [c for c in got.contexts if c.workload.kind == "asg"]
    modelled = replace(asg, present=context().present)
    node = sorted(n for n in asg.workload.node_ids if ":i-" in n)[0]

    async def read_it() -> Any:
        async with get_sessionmaker()() as db, db.begin():
            await scope(db, tenant_id=t)
            return await deploy_jobs._backtest_read(db, t, read, modelled, bounds, DAY1)

    assert (await read_it()).unmapped_billed.get(12, frozenset()) == frozenset()
    owner_sql(
        "DELETE FROM map_cost WHERE snapshot_id = %s AND node_id = %s", read.snapshot_id, node
    )
    inp = await read_it()
    assert node not in inp.mapped
    assert inp.unmapped_billed[12] == frozenset({node})
    assert inp.unmapped_billed.get(11, frozenset()) == frozenset()


async def test_lambda_unmapped_finds_lines_under_a_qualified_id(  # type: ignore[no-untyped-def]
    app, owner_sql
) -> None:
    """#180 re-review 1: a month's line under ``<arn>:<qualifier>`` that the snapshot maps to
    no node is found; the mapped id itself is not. (Run on an instance id as the "ARN": the
    query only compares ids.)"""
    from cloudoptics.platform.db import scope

    w, group = app
    t = uuid.UUID(w.tenant)
    async with get_sessionmaker()() as db:
        read, got = await deploy_jobs._assemble(db, t, uuid.UUID(group), now=DAY1)
    [asg] = [c for c in got.contexts if c.workload.kind == "asg"]
    node = sorted(n for n in asg.workload.node_ids if ":i-" in n)[0]
    resource = node.rsplit(":", 1)[1]

    async def unmapped() -> list[str]:
        async with get_sessionmaker()() as db, db.begin():
            await scope(db, tenant_id=t)
            rows = await db.execute(
                deploy_jobs.LAMBDA_UNMAPPED,
                {
                    "nodes": [node],
                    "arns": [resource],
                    "accounts": [str(read.nodes[node].account_id).strip()],
                    "snapshot": read.snapshot_id,
                    "tenant": t,
                    "connection": read.connection_id,
                    "start": DAY1.replace(year=2026, month=11, day=1).date(),
                    "through": DAY1.replace(year=2026, month=11, day=30).date(),
                },
            )
            return [r.node_id for r in rows]

    assert await unmapped() == []
    owner_sql(
        "INSERT INTO cost_resource_daily SELECT (jsonb_populate_record(NULL::cost_resource_daily, "
        "to_jsonb(d) || jsonb_build_object('resource_id', d.resource_id || ':7'))).* "
        "FROM cost_resource_daily d WHERE d.tenant_id = %s AND d.resource_id = %s "
        "AND d.usage_date >= '2026-11-01' AND d.usage_date < '2026-12-01' LIMIT 1",
        w.tenant,
        resource,
    )
    assert await unmapped() == [node]


async def test_backtest_gives_every_workload_its_series_facts(  # type: ignore[no-untyped-def]
    app,
) -> None:
    """#180 review I3: judge (c)'s facts come from the series read for the back-test, for every
    workload (modelled or not)."""
    w, group = app
    facts: dict[str, Any] = {}
    async with get_sessionmaker()() as db:
        got = await deploy_jobs._backtest_group(
            db, uuid.UUID(w.tenant), uuid.UUID(group), DAY1, facts=facts
        )
    assert sorted(facts) == sorted(g["workload_id"] for g in got)
    asg = [f for wid, f in facts.items() if wid in {g["workload_id"] for g in got}]
    assert any(f.window_change is not None for f in asg)  # the ALB's request count


# --- I5: the group lock (S49) -------------------------------------------------------------------

WAITING = (
    "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND NOT granted "
    "AND database = (SELECT oid FROM pg_database WHERE datname = current_database())"
)


async def blocks_on_the_group_lock(owner_sql: Any, database: Any, w: Any, run: Any) -> Any:
    """Run ``run()`` while another session holds the connection's group lock: it must wait
    for it (seen in pg_locks, not finished), then finish once the lock is released."""
    async with holding(database, w.connection):
        task = asyncio.create_task(run())
        waited = False
        for _ in range(100):
            if owner_sql(WAITING)[0][0]:
                waited = True
                break
            if task.done():
                break
            await asyncio.sleep(0.1)
        assert waited, "it did not wait for the group lock"
        assert not task.done()
    return await asyncio.wait_for(task, 60)


async def test_backtest_waits_for_the_group_lock(  # type: ignore[no-untyped-def]
    app, owner_sql, database
) -> None:
    """The series and bill lines are read under the connection's group lock, as builds, regroups
    and the report job take it (S49)."""
    w, group = app
    got = await blocks_on_the_group_lock(owner_sql, database, w, lambda: backtest_group(w, group))
    assert got and all(g["group_id"] == group for g in got)


async def test_judge_run_reads_under_the_group_lock(  # type: ignore[no-untyped-def]
    app, owner_sql, database, monkeypatch
) -> None:
    """judge_run reads the applications, effort and Compute Optimizer targets under the same
    lock. The back-test and Compute Optimizer are stubbed: only judge_run's own lock is
    tested here."""
    w, _ = app
    monkeypatch.setattr(get_settings(), "costmap_deploy_judges", True)

    async def nothing(*args: Any, **kw: Any) -> list[dict[str, Any]]:
        return []

    async def no_co(*args: Any, **kw: Any) -> dict[str, Any]:
        return {"schema": "co-1", "enrolment": {}}

    monkeypatch.setattr(deploy_jobs, "_backtests", nothing)
    monkeypatch.setattr(deploy_jobs, "_compute_optimizer", no_co)

    async def run() -> str:
        return await deploy_jobs.judge_run(uuid.UUID(w.tenant), uuid.UUID(w.connection), now=DAY1)

    assert await blocks_on_the_group_lock(owner_sql, database, w, run) == "judged"
