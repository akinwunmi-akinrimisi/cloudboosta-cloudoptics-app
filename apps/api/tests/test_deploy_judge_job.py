"""The monthly judge job end to end (ADR-024 §8; plan Task 38; #180 review).

The three-tier account is profiled through the profile job's CloudWatch stub
(``test_deploy_report_job.profiled``); the judge then reads it. No AWS call is made by the
back-test (``_no_aws``).
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from typing import Any

import pytest
from httpx import AsyncClient
from test_deploy_report_job import _no_aws, profiled
from test_profile_job import DAY1, clear, cw

from cloudoptics.costmap import deploy_jobs
from cloudoptics.platform.db import get_sessionmaker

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
