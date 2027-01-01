"""The report job's first slice: report rows, present pricing and the gate (plan Task 15,
ADR-024 §4.1-§4.3, ADR-023 §8; S49, S50).

The three-tier account is profiled first through the profile job's CloudWatch stub
(``test_profile_job``), then ``report_run`` works out each confirmed application's report. The
report makes no AWS call (#172 review I3): ``price_source.default_fetch`` and ``ours_session``
are replaced by functions that fail the test if called. A present whose price is not cached
reads "couldn't price: price not cached yet", never 0, and the daily
``pricing.missing_refs`` job fetches it (through a fake ``fetch``) and queues the report again.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, get_args

import pytest
from deploy_helpers import EC2_T3_MEDIUM, card, ec2_rows, row, workload
from httpx import AsyncClient
from test_costmap_cost_routes import W
from test_profile_job import (
    DAY1,
    VERSION,
    accept,
    clear,
    cw,
    deploy_on,
    profiled_workspace,
    rate_row,
    run,
)

from cloudoptics.costmap import deploy_jobs, price_source
from cloudoptics.costmap.deploy.breakeven import BREAKEVEN_BUDGET_S
from cloudoptics.costmap.deploy.gate import GateStatus, PricedLine, WorkloadStatus
from cloudoptics.costmap.deploy.simulate import quantise
from cloudoptics.costmap.deploy_jobs import _Read, demand_over, lambda_memory, work_out
from cloudoptics.costmap.model import MapNodeRecord, ScalingRow
from cloudoptics.costmap.moves.catalogue import load_moves
from cloudoptics.costmap.options.catalogue import load_catalogue
from cloudoptics.costmap.profile.features import Features
from cloudoptics.costmap.profile.series import Series
from cloudoptics.platform import jobs as platform_jobs
from cloudoptics.platform.db import get_sessionmaker
from cloudoptics.platform.settings import get_settings

__all__ = ["cw"]  # the CloudWatch fixture, used by name

GATE_STATES = set(get_args(GateStatus))
WORKLOAD_STATES = set(get_args(WorkloadStatus))


#: Every call to our AWS account made during a test (#172 review I3; round 2: recorded and
#: checked after the test, so a swallowed exception can't hide one).
AWS_CALLS: list[str] = []


def _recording(name: str) -> Any:
    def call(*args: Any, **kw: Any) -> Any:
        AWS_CALLS.append(name)
        raise AssertionError("the report job must make no AWS call (#172 review I3)")

    return call


@pytest.fixture(autouse=True)
def _no_aws(monkeypatch: Any) -> Iterator[list[str]]:
    AWS_CALLS.clear()
    monkeypatch.setattr(price_source, "default_fetch", _recording("default_fetch"))
    monkeypatch.setattr(price_source, "ours_session", _recording("ours_session"))
    yield AWS_CALLS
    assert AWS_CALLS == [], f"AWS calls were made: {AWS_CALLS}"


def group_of(owner_sql, w: W) -> str:  # type: ignore[no-untyped-def]
    rows = owner_sql(
        "SELECT g.id FROM map_group g WHERE g.connection_id = %s AND g.status = 'confirmed' "
        "AND EXISTS (SELECT 1 FROM map_workload m WHERE m.group_id = g.id) ORDER BY g.id",
        w.connection,
    )
    assert rows, "the profile job wrote no workload for a confirmed application"
    return str(rows[0][0])


async def report(w: W, group: str, at: datetime = DAY1, **kw: Any) -> str:
    return await deploy_jobs.report_run(uuid.UUID(w.tenant), uuid.UUID(group), now=at, **kw)


def reports(owner_sql, group: str) -> list[tuple[Any, ...]]:  # type: ignore[no-untyped-def]
    return owner_sql(
        "SELECT id, status, wording_note, created_at FROM map_report WHERE group_id = %s "
        "ORDER BY created_at, id",
        group,
    )


async def profiled(client, login, owner_sql, monkeypatch) -> tuple[W, str]:  # type: ignore[no-untyped-def]
    w = await profiled_workspace(client, login, owner_sql, monkeypatch)
    accept(owner_sql, w)
    rate_row(owner_sql)
    assert await run(w, DAY1) == "built"
    return w, group_of(owner_sql, w)


def test_report_job_registered_with_deadline() -> None:
    assert platform_jobs.TASK_TIMEOUTS["costmap:costmap.report"] == 4 * 60
    assert deploy_jobs.REPORT_TIMEOUT_S == 120  # S50
    # The report's time box, then the wording request's own timeout (Task 26).
    narrative = get_settings().narrative_timeout_s
    assert platform_jobs.TASK_TIMEOUTS["costmap:costmap.report"] > (
        deploy_jobs.REPORT_TIMEOUT_S + narrative
    )
    assert any(name.endswith("costmap.report") for name in deploy_jobs.blueprint.tasks)


def test_demand_needs_the_whole_period() -> None:
    start = datetime(2026, 11, 1, tzinfo=UTC)
    s = Series(start - timedelta(hours=2), 3600, (1.0, 2.0, 3.0, 4.0))
    assert demand_over(s, start, 2) == (3.0, 4.0)
    # #172 review M4: the series ends before the period does. The simulator reads a missing
    # hour as no traffic (CloudWatch omits empty hours), so hours after the end would be
    # priced as 0: not enough data instead.
    assert demand_over(s, start, 3) is None
    late = Series(start + timedelta(hours=1), 3600, (1.0,))
    assert demand_over(late, start, 3) is None  # history after the period start: no answer
    assert demand_over(None, start, 3) is None


def test_lambda_memory_from_billed_gb_seconds() -> None:
    f = Features(req_month=1000.0, latency_avg_s=0.5)
    line = PricedLine("n", "USE1-Lambda-GB-Second", Decimal("1000"), Decimal("1"), True)
    assert lambda_memory([line], f) == pytest.approx(2.0)  # 1000 GB-s / 500 s
    assert lambda_memory([line], Features(req_month=1000.0)) is None
    assert lambda_memory([], f) is None


def fixed_asg_read(*, priced: bool = True) -> tuple[_Read, Any]:
    """Two days of a fixed Auto Scaling group of two t3.large (no scaling policy: the configured
    desired capacity) and a bill that matches it hour for hour."""
    w = workload(cost="7.9872", listed="7.9872")
    hours = 48
    qty = Decimal(2 * hours)
    listed = qty * Decimal("0.0832")
    begin = datetime(2026, 11, 1, tzinfo=UTC)
    group = {
        "MinSize": 1,
        "MaxSize": 4,
        "DesiredCapacity": 2,
        "Instances": [
            {"InstanceId": f"i-{n}", "InstanceType": "t3.large", "LifecycleState": "InService"}
            for n in (1, 2)
        ],
    }
    rates = card(*ec2_rows()) if priced else card(row("AmazonEC2", "X", "0.08", EC2_T3_MEDIUM))
    read = _Read(
        connection_id=uuid.uuid4(),
        snapshot_id=uuid.uuid4(),
        period=(begin.date(), (begin + timedelta(days=1)).date()),
        workloads=[w],
        app_list=listed,
        profiles={},
        nodes={},
        scaling=[
            ScalingRow(w.primary_node, "asg", group, "ok"),
            ScalingRow(w.primary_node, "asg_policies", {"items": []}, "ok"),
        ],
        answer=None,
        held=(),
        lines={
            w.workload_id: [PricedLine(w.primary_node, "USE1-BoxUsage:t3.large", qty, listed, True)]
        },
        series={w.workload_id: Series(begin, 3600, (100.0,) * hours)},
        regions=["us-east-1"],
    )
    return read, rates


def test_work_out_prices_the_present_and_gates_it() -> None:
    read, rates = fixed_asg_read()
    got = work_out(read, rates, load_catalogue(), load_moves())
    [wg] = got.workload_gates
    assert wg.status == "modeled"
    assert wg.simulated_list_usd == wg.billed_list_usd == Decimal("7.987200")
    assert (got.gate.status, got.gate.eps, got.gate.coverage) == (
        "pass",
        Decimal(0),
        Decimal("1.000000"),
    )
    [present] = got.present_rows
    assert (present.option_id, present.variant, present.status) == (
        "ec2_on_demand",
        "on_demand",
        "listed",
    )
    assert present.list_month_usd == Decimal("7.987200")
    [ctx] = got.contexts
    assert len(ctx.demand_h) == len(ctx.weekday_h) == 48


def test_work_out_coverage_is_the_gated_billed_cost() -> None:
    """X18 (#172 review I2): the workload's whole month (100) is mostly lines the gate does not
    compare; only the 7.9872 of instance hours is gated. Coverage counts that, so the
    application is not judged rather than passing on 8% of its bill."""
    read, rates = fixed_asg_read()
    [w] = read.workloads
    big = replace(w, month_list_usd=Decimal(100), month_cost_usd=Decimal(100))
    read = replace(read, workloads=[big], app_list=Decimal(100))
    got = work_out(read, rates, load_catalogue(), load_moves())
    assert got.workload_gates[0].status == "modeled"
    assert (got.gate.status, got.gate.reason_key) == ("not_judged", "coverage")
    assert got.gate.coverage == Decimal("0.079872")


def test_work_out_uncached_price_is_recorded_not_fetched() -> None:
    """#172 review I3: the t3.large price isn't cached. The report fetches nothing: the
    present reads couldn't price (price not cached yet) and the ref is recorded on the report
    for the daily price job."""
    read, rates = fixed_asg_read(priced=False)
    got = work_out(read, rates, load_catalogue(), load_moves())
    [present] = got.present_rows
    assert (present.status, present.reason_key) == ("couldnt_price", "price_not_cached")
    assert present.list_month_usd is None
    instance = [m for m in got.missing_prices if m["filters"].get("instanceType") == "t3.large"]
    assert [(m["service"], m["region"]) for m in instance] == [("AmazonEC2", "us-east-1")]
    assert got.missing_prices == sorted(
        got.missing_prices, key=lambda m: (m["service"], m["region"], str(m["filters"]))
    )


def test_work_out_missing_price_is_couldnt_price_never_zero() -> None:
    read, rates = fixed_asg_read(priced=False)
    got = work_out(read, rates, load_catalogue(), load_moves())
    [present] = got.present_rows
    assert present.status in ("couldnt_price", "couldnt_check")
    assert present.list_month_usd is None and present.reason_key
    assert got.gate.status == "not_judged" and got.gate.eps is None


def test_work_out_passes_the_bill_as_a_730_hour_month() -> None:
    """Task 25: the contexts carry the bill (read, the list cost and each driver's quantity
    scaled from the bill period to a 730-hour month) and the snapshot facts."""
    read, rates = fixed_asg_read()
    [ctx] = work_out(read, rates, load_catalogue(), load_moves()).contexts
    scale = Decimal(730) / Decimal(48)
    assert ctx.bill["read"] is True
    assert ctx.bill["list_cost_usd"] == quantise(Decimal(96) * Decimal("0.0832") * scale)
    assert ctx.bill["qty:instance_hours"] == quantise(Decimal(96) * scale)
    # The lines carry no effective cost: none is made up.
    assert "effective_cost_usd" not in ctx.bill
    facts = ctx.facts()
    assert facts["node.instance_type"] == "t3.large"
    assert "node.alb_sole_user" in facts and facts["node.alb_sole_user"] is None


def test_plan_says_why_there_is_no_day_rate() -> None:
    """Task 25: with no team day rate the plan carries the ``not_set`` reason (the screen says
    one-off costs show only what you pay AWS); a rate that couldn't be read keeps its own."""
    import time

    from cloudoptics.costmap.report.copy import DAY_RATE_REASON

    read, rates = fixed_asg_read()
    got = work_out(read, rates, load_catalogue(), load_moves())
    plan = deploy_jobs.plan_for(read, got, time.monotonic() + BREAKEVEN_BUDGET_S)
    assert plan.day_rate_reason == "not_set" and "not_set" in DAY_RATE_REASON


def test_plan_present_is_a_730_hour_month_of_the_bill_period() -> None:
    """Fix round 1, 1: the plan's present is the bill period's cost scaled to a 730-hour month
    by its days (two days here, so flagged as a short period), as the bill facts are."""
    import time

    from cloudoptics.costmap.deploy.plan import SHORT_PERIOD

    read, rates = fixed_asg_read()
    got = work_out(read, rates, load_catalogue(), load_moves())
    plan = deploy_jobs.plan_for(read, got, time.monotonic() + BREAKEVEN_BUDGET_S)
    assert (plan.period_days, plan.present_reason) == (2, SHORT_PERIOD)
    billed = sum((c.workload.month_cost_usd for c in got.contexts), Decimal(0))
    assert plan.present_month_usd == quantise(billed * Decimal(730) / Decimal(48))


async def test_report_noop_when_deploy_off(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, cw
) -> None:
    w, group = await profiled(client, login, owner_sql, monkeypatch)
    try:
        monkeypatch.setattr(get_settings(), "costmap_deploy_workspaces", str(uuid.uuid4()))
        assert await report(w, group) == "skipped"
        monkeypatch.setattr(get_settings(), "costmap_deploy", False)
        assert await report(w, group) == "skipped"
        assert await deploy_jobs.defer_reports(uuid.UUID(w.tenant), uuid.UUID(w.connection)) == 0
        assert reports(owner_sql, group) == []
    finally:
        clear(owner_sql, w)


async def test_report_row_records_versions_and_window(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, cw
) -> None:
    w, group = await profiled(client, login, owner_sql, monkeypatch)
    try:
        assert await report(w, group) == "ready"
        [row] = owner_sql(
            "SELECT status, options_version, vetoes_version, moves_version, catalogue_version, "
            "lower(metrics_window), upper(metrics_window), profile_ids, facts_hash, plan, "
            "snapshot_id FROM map_report WHERE group_id = %s",
            group,
        )
        cat, moves = load_catalogue(), load_moves()
        assert row[0] == "ready"
        assert (row[1], row[2], row[3]) == (
            cat.options_version,
            cat.vetoes_version,
            moves.moves_version,
        )
        assert row[4] == f"{cat.options_version}+{cat.vetoes_version}+{moves.moves_version}"
        assert row[5] is not None and row[6] is not None and row[5] < row[6]
        assert row[7] and len(bytes(row[8])) == 32
        # The plan (Task 25): its method and one entry per reported workload.
        plan = row[9]
        assert plan["method"]["simulator"] == deploy_jobs.SIMULATOR_VERSION
        assert float(plan["method"]["breakeven_budget_s"]) == BREAKEVEN_BUDGET_S
        assert str(row[10]) == str(w.snapshot)
        # The profiles it used are pinned, so profile retention keeps them.
        pinned = owner_sql("SELECT id FROM map_profile WHERE pinned AND id = ANY(%s)", row[7])
        assert len(pinned) == len(row[7])
        # One present row per workload: a list cost, or why not (never a 0 for a missing price).
        evals = owner_sql(
            "SELECT e.workload_id, e.status, e.list_month_usd, e.reason_key "
            "FROM map_option_eval e JOIN map_report r ON r.id = e.report_id "
            "WHERE r.group_id = %s",
            group,
        )
        workloads = owner_sql(
            "SELECT workload_id FROM map_workload WHERE snapshot_id = %s AND group_id = %s "
            "AND NOT over_limit",
            str(w.snapshot),
            group,
        )
        assert {e[0] for e in evals} == {x[0] for x in workloads}
        assert {p["workload_id"] for p in plan["workloads"]} == {x[0] for x in workloads}
        for _, status, list_usd, reason in evals:
            if status == "listed":
                assert list_usd is not None and list_usd > 0
            elif status in ("couldnt_price", "couldnt_check"):
                assert list_usd is None and reason
        # Same facts, same hash (S49).
        assert await report(w, group, DAY1 + timedelta(minutes=5)) == "ready"
        hashes = owner_sql("SELECT DISTINCT facts_hash FROM map_report WHERE group_id = %s", group)
        assert len(hashes) == 1
    finally:
        clear(owner_sql, w)


async def test_gate_stored_per_report(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, cw
) -> None:
    w, group = await profiled(client, login, owner_sql, monkeypatch)
    try:
        assert await report(w, group) == "ready"
        assert await report(w, group, DAY1 + timedelta(minutes=5)) == "ready"
        rows = owner_sql(
            "SELECT gate FROM map_report WHERE group_id = %s ORDER BY created_at", group
        )
        assert len(rows) == 2
        workloads = owner_sql(
            "SELECT count(*) FROM map_workload WHERE snapshot_id = %s AND group_id = %s "
            "AND NOT over_limit",
            str(w.snapshot),
            group,
        )[0][0]
        for (g,) in rows:
            assert g["status"] in GATE_STATES
            assert Decimal(g["coverage"]) >= 0
            if g["status"] == "not_judged":
                assert g["eps"] is None  # unknown is never a confident answer
            assert len(g["workloads"]) == workloads
            assert {x["status"] for x in g["workloads"]} <= WORKLOAD_STATES
    finally:
        clear(owner_sql, w)


async def test_report_timeout_saves_failed_status_and_keeps_previous(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, cw
) -> None:
    w, group = await profiled(client, login, owner_sql, monkeypatch)
    try:
        assert await report(w, group) == "ready"

        async def slow(*args: Any, **kw: Any) -> Any:
            await asyncio.sleep(5)

        monkeypatch.setattr(deploy_jobs, "_assemble", slow)
        later = DAY1 + timedelta(minutes=5)
        assert await report(w, group, later, timeout_s=0.05) == "timeout"
        got = reports(owner_sql, group)
        assert [r[1] for r in got] == ["ready", "failed"]
        assert got[1][2] == deploy_jobs.TIMEOUT_NOTE
        assert (
            owner_sql(
                "SELECT count(*) FROM map_option_eval e JOIN map_report r "
                "ON r.id = e.report_id WHERE r.id = %s",
                str(got[1][0]),
            )[0][0]
            == 0
        )

        async def broken(*args: Any, **kw: Any) -> Any:
            raise RuntimeError("boom")

        monkeypatch.setattr(deploy_jobs, "_assemble", broken)
        assert await report(w, group, later + timedelta(minutes=5)) == "failed"
        got = reports(owner_sql, group)
        assert [r[1] for r in got] == ["ready", "failed", "failed"]
        assert got[2][2] == deploy_jobs.FAILED_NOTE
    finally:
        clear(owner_sql, w)


async def test_report_retention(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, cw
) -> None:
    w, group = await profiled(client, login, owner_sql, monkeypatch)
    try:
        # An old ready report and seven failed ones after it.
        start = DAY1 - timedelta(days=20)
        owner_sql(
            "INSERT INTO map_report (id, tenant_id, group_id, snapshot_id, status, created_at) "
            "VALUES (gen_random_uuid(), %s, %s, %s, 'ready', %s)",
            w.tenant,
            group,
            str(w.snapshot),
            start,
        )
        for day in range(1, 8):
            owner_sql(
                "INSERT INTO map_report (id, tenant_id, group_id, snapshot_id, status, "
                "created_at) VALUES (gen_random_uuid(), %s, %s, %s, 'failed', %s)",
                w.tenant,
                group,
                str(w.snapshot),
                start + timedelta(days=day),
            )

        async def broken(*args: Any, **kw: Any) -> Any:
            raise RuntimeError("boom")

        with monkeypatch.context() as m:
            m.setattr(deploy_jobs, "_assemble", broken)
            assert await report(w, group) == "failed"
        got = reports(owner_sql, group)
        # The newest six stay, and the newest ready one however old.
        assert len(got) == 7
        assert got[0][1] == "ready" and got[0][3] == start
        # A ready run: the newest six, the new ready one among them.
        deploy_on(monkeypatch, w.tenant)
        assert await report(w, group, DAY1 + timedelta(minutes=5)) == "ready"
        got = reports(owner_sql, group)
        assert len(got) == 6
        assert got[-1][1] == "ready" and all(r[3] > start for r in got)
    finally:
        clear(owner_sql, w)


async def test_missing_refs_job_fetches_and_requeues(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, cw
) -> None:
    """#172 review I3: a ready report recorded a ref the cache could not answer. The daily job
    fetches it from our account (a fake ``fetch``), within its bound, and queues the report of
    that application again; a failure to reach our account fails nothing."""
    from test_price_source import products

    from cloudoptics.platform import jobs as jobs_module

    w, group = await profiled(client, login, owner_sql, monkeypatch)
    ref = {
        "service": "AmazonEC2",
        "region": "us-east-1",
        "filters": {"instanceType": "m7g.large", "operatingSystem": "Linux", "tenancy": "Shared"},
        "unit_convert": "none",
    }
    owner_sql(
        "INSERT INTO map_report (id, tenant_id, group_id, snapshot_id, status, created_at, "
        "missing_prices) VALUES (gen_random_uuid(), %s, %s, %s, 'ready', %s, %s)",
        w.tenant,
        group,
        str(w.snapshot),
        DAY1,
        json.dumps([ref]),
    )
    asked: list[tuple[str, str]] = []
    queued: list[tuple[str, str]] = []

    async def fetch(r: Any, region: str) -> list[str]:
        asked.append((r.service, region))
        return products("ec2_products.json")

    async def defer_once(app: Any, name: str, lock: str, **kw: str) -> None:
        queued.append((name, lock))

    monkeypatch.setattr(jobs_module, "defer_once", defer_once)
    try:
        # Our account can't be reached: nothing fails, nothing is queued. This is the job, not
        # the report: the one call it tried is taken off the record.
        assert await deploy_jobs.missing_refs_run(now=DAY1 + timedelta(hours=1)) == 0
        assert queued == []
        assert AWS_CALLS == ["default_fetch"]
        AWS_CALLS.clear()
        # The job reads every workspace's reports, and other tests leave ready reports in the
        # shared database: assert on this report's ref and group, not on the whole run.
        got = await deploy_jobs.missing_refs_run(fetch=fetch, now=DAY1 + timedelta(hours=1))
        assert got >= 1 and ("AmazonEC2", "us-east-1") in asked
        assert (deploy_jobs.REPORT_TASK, f"costmap-report:{group}") in queued
        # Off for the workspace: fetched prices are public, but no report is queued.
        queued.clear()
        monkeypatch.setattr(get_settings(), "costmap_deploy_workspaces", str(uuid.uuid4()))
        await deploy_jobs.missing_refs_run(fetch=fetch, now=DAY1 + timedelta(hours=2))
        assert queued == []
    finally:
        owner_sql(
            "DELETE FROM aws_price_rate WHERE service = 'AmazonEC2' "
            "AND attrs->>'instanceType' = 'm7g.large'"
        )
        clear(owner_sql, w)


# --- pricing.missing_refs: bound, order, "looked, none" and the re-queue (#172 round 2 I-2) ---

#: Far after the other tests' reports, so the job's 7-day window holds only this test's rows.
LATER = datetime(2030, 12, 20, 6, tzinfo=UTC)


def ec2_ref(instance_type: str) -> dict[str, Any]:
    return {
        "service": "AmazonEC2",
        "region": "us-east-1",
        "filters": {"instanceType": instance_type, "operatingSystem": "Linux"},
        "unit_convert": "none",
    }


def add_report(owner_sql, w: W, group: str, at: datetime, refs: list[dict[str, Any]]) -> None:  # type: ignore[no-untyped-def]
    owner_sql(
        "INSERT INTO map_report (id, tenant_id, group_id, snapshot_id, status, created_at, "
        "missing_prices) VALUES (gen_random_uuid(), %s, %s, %s, 'ready', %s, %s)",
        w.tenant,
        group,
        str(w.snapshot),
        at,
        json.dumps(refs),
    )


def second_group(owner_sql, group: str) -> str:  # type: ignore[no-untyped-def]
    [(got,)] = owner_sql(
        "INSERT INTO map_group (id, tenant_id, connection_id, seed_key, name, signal, rules, "
        "status, confirmed_by, confirmed_at, confirmed_without_edit) SELECT gen_random_uuid(), "
        "tenant_id, connection_id, seed_key || '-2', name, signal, rules, status, confirmed_by, "
        "confirmed_at, confirmed_without_edit FROM map_group WHERE id = %s RETURNING id",
        group,
    )
    return str(got)


def forget_misses(owner_sql, marker: str, w: W) -> None:  # type: ignore[no-untyped-def]
    """The job reads every workspace's reports: leave none of this test's behind."""
    owner_sql("DELETE FROM aws_price_miss WHERE filters_key LIKE %s", f"%{marker}%")
    owner_sql("DELETE FROM map_report WHERE tenant_id = %s", w.tenant)


class Recorder:
    """A fake ``fetch`` that answers no product, and a fake ``defer_once``."""

    def __init__(self) -> None:
        self.asked: list[str] = []
        self.queued: list[tuple[str, str, dict[str, str]]] = []

    async def fetch(self, r: Any, region: str) -> list[str]:
        self.asked.append(r.filters.get("instanceType", r.filters.get("usagetype", "")))
        return []

    async def defer_once(self, app: Any, name: str, lock: str, **kw: str) -> None:
        self.queued.append((name, lock, kw))


async def test_missing_refs_fetches_the_oldest_hundred(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, cw
) -> None:
    """S50: 120 refs wait; one run fetches exactly ``MISSING_REFS_MAX`` (100), those of the
    oldest report first, whatever their keys sort as."""
    from cloudoptics.platform import jobs as jobs_module

    w, group = await profiled(client, login, owner_sql, monkeypatch)
    old = [ec2_ref(f"zz-bound-old-{i:02d}") for i in range(60)]
    new = [ec2_ref(f"aa-bound-new-{i:02d}") for i in range(60)]
    rec = Recorder()
    monkeypatch.setattr(jobs_module, "defer_once", rec.defer_once)
    try:
        other = second_group(owner_sql, group)
        add_report(owner_sql, w, group, LATER - timedelta(days=2), old)
        add_report(owner_sql, w, other, LATER - timedelta(days=1), new)
        await deploy_jobs.missing_refs_run(fetch=rec.fetch, now=LATER)
        mine = [a for a in rec.asked if "-bound-" in a]
        assert len(mine) == deploy_jobs.MISSING_REFS_MAX == 100
        assert set(mine) == {r["filters"]["instanceType"] for r in old + new[:40]}
    finally:
        forget_misses(owner_sql, "-bound-", w)
        clear(owner_sql, w)


async def test_missing_refs_empty_fetch_is_remembered_not_requeued(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, cw
) -> None:
    """AWS lists no product for the ref: the report is not queued again, the ref is recorded
    as "looked, none" and is not fetched the next day, only a week later. A report made after
    that reads "AWS lists no price for this", not "not cached yet"."""
    from cloudoptics.platform import jobs as jobs_module

    w, group = await profiled(client, login, owner_sql, monkeypatch)
    ref = ec2_ref("none-listed-1")
    add_report(owner_sql, w, group, LATER - timedelta(hours=1), [ref])
    rec = Recorder()
    monkeypatch.setattr(jobs_module, "defer_once", rec.defer_once)
    try:
        await deploy_jobs.missing_refs_run(fetch=rec.fetch, now=LATER)
        assert "none-listed-1" in rec.asked
        assert not [q for q in rec.queued if q[1] == f"costmap-report:{group}"]
        [(reason,)] = owner_sql(
            "SELECT reason FROM aws_price_miss WHERE filters_key LIKE '%none-listed-1%'"
        )
        assert reason == "no_product"
        rec.asked.clear()
        await deploy_jobs.missing_refs_run(fetch=rec.fetch, now=LATER + timedelta(days=1))
        assert "none-listed-1" not in rec.asked
        add_report(owner_sql, w, group, LATER + timedelta(days=7), [ref])
        await deploy_jobs.missing_refs_run(fetch=rec.fetch, now=LATER + timedelta(days=7, hours=1))
        assert "none-listed-1" in rec.asked  # at most weekly, not never
    finally:
        forget_misses(owner_sql, "none-listed-1", w)
        clear(owner_sql, w)


async def test_missing_refs_requeues_a_tiered_ref_for_its_tenant(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, cw
) -> None:
    """A ref the cache now answers only as tiered is no longer "not cached": the report prices
    it its own way (tiered), so it is queued again, for the row's own workspace; nothing is
    fetched for it."""
    from cloudoptics.platform import jobs as jobs_module

    w, group = await profiled(client, login, owner_sql, monkeypatch)
    for begin, end, usd in (("0", "1000", "0.30"), ("1000", "Inf", "0.20")):
        owner_sql(
            "INSERT INTO aws_price_rate (service, region, sku, term, unit, usd, attrs, version, "
            "publication_date, effective_date, fetched_at) VALUES ('AmazonCloudWatch', "
            "'us-east-1', 'TIER-REQUEUE', %s, 'Metrics', %s, %s, %s, '2026-12-17T17:17:58Z', "
            "'2026-12-01T00:00:00Z', %s)",
            f"OnDemand/T/R/{begin}",
            usd,
            json.dumps({"usagetype": "CW:tier-requeue", "begin_range": begin, "end_range": end}),
            VERSION,
            LATER,
        )
    ref = {
        "service": "AmazonCloudWatch",
        "region": "us-east-1",
        "filters": {"usagetype": "CW:tier-requeue"},
        "unit_convert": "none",
    }
    add_report(owner_sql, w, group, LATER - timedelta(hours=1), [ref])
    rec = Recorder()
    monkeypatch.setattr(jobs_module, "defer_once", rec.defer_once)
    try:
        await deploy_jobs.missing_refs_run(fetch=rec.fetch, now=LATER)
        assert "CW:tier-requeue" not in rec.asked
        mine = [q for q in rec.queued if q[1] == f"costmap-report:{group}"]
        assert [(n, kw["tenant_id"], kw["group_id"]) for n, _, kw in mine] == [
            (deploy_jobs.REPORT_TASK, w.tenant, group)
        ]
    finally:
        owner_sql("DELETE FROM aws_price_rate WHERE sku = 'TIER-REQUEUE'")
        forget_misses(owner_sql, "tier-requeue", w)
        clear(owner_sql, w)


def test_work_out_reads_a_ref_aws_does_not_list() -> None:
    """A ref the daily job looked for and AWS listed no product for: the present reads "AWS
    lists no price for this" (``price_not_listed``), not "not cached yet"."""
    read, rates = fixed_asg_read(priced=False)
    first = work_out(read, rates, load_catalogue(), load_moves())
    refs = [deploy_jobs.ref_from_json(m) for m in first.missing_prices]
    keys = {price_source.ref_key(*r): "no_product" for r in refs if r is not None}
    got = work_out(read, rates, load_catalogue(), load_moves(), misses=keys)
    [present] = got.present_rows
    assert (present.status, present.reason_key) == ("couldnt_price", "price_not_listed")
    assert present.list_month_usd is None


def test_work_out_asks_for_an_aurora_clusters_m23_prices() -> None:
    """Review #262 S4: no present names a database's refs, so an Aurora cluster's M23 prices
    (its class under both storage configurations, the storage and I/O rows) are recorded on the
    report while the cache has none, for the daily price job to fetch and record as asked; once
    that job looked for them in vain, they are not asked for again."""
    read, rates = fixed_asg_read()
    acct, region = "111122223333", "us-east-1"
    cluster, member = (
        MapNodeRecord(f"aws:{acct}:{region}:{native}", kind, native, acct, region, attrs=attrs)
        for kind, native, attrs in (
            ("rds_cluster", "cluster:c-1", {"Engine": "aurora-mysql"}),
            ("rds_instance", "db:db-1", {"DBInstanceClass": "db.r6g.large"}),
        )
    )
    db = workload("db", cluster.node_id, nodes=(cluster.node_id, member.node_id))
    read = replace(
        read,
        workloads=[*read.workloads, db],
        nodes={cluster.node_id: cluster, member.node_id: member},
        lines={**read.lines, db.workload_id: []},
    )
    got = work_out(read, rates, load_catalogue(), load_moves())
    rds = [m for m in got.missing_prices if m["service"] == "AmazonRDS"]
    assert {m["region"] for m in rds} == {"us-east-1"}
    assert len(rds) == 5  # two instance rows, two storage rows, one I/O row
    instance = [m["filters"] for m in rds if "instanceType" in m["filters"]]
    assert sorted(f["usagetype__contains"] for f in instance) == [
        "InstanceUsage:",
        "InstanceUsageIOOptimized:",
    ]
    assert {(f["instanceType"], f["databaseEngine"]) for f in instance} == {
        ("db.r6g.large", "Aurora MySQL")
    }
    refs = [deploy_jobs.ref_from_json(m) for m in rds]
    keys = {price_source.ref_key(*r): "no_product" for r in refs if r is not None}
    again = work_out(read, rates, load_catalogue(), load_moves(), misses=keys)
    assert [m for m in again.missing_prices if m["service"] == "AmazonRDS"] == []


async def test_reports_queued_after_cost_and_profile(monkeypatch: Any) -> None:
    """#172 review M6 (plan Task 15): the report is queued after ``costmap.cost`` as well as
    after ``costmap.profile``, only when the run produced something new."""
    from cloudoptics.costmap import costs, profile_jobs, split_data
    from cloudoptics.costmap import jobs as costmap_jobs

    queued: list[tuple[uuid.UUID, uuid.UUID]] = []

    async def record(tenant: uuid.UUID, connection: uuid.UUID) -> int:
        queued.append((tenant, connection))
        return 1

    async def nothing(*args: Any, **kw: Any) -> None:
        return None

    results = iter(["costed", "no_bills"])

    async def compute(*args: Any, **kw: Any) -> str:
        return next(results)

    async def profile(*args: Any, **kw: Any) -> str:
        return "refreshed"

    monkeypatch.setattr(deploy_jobs, "defer_reports", record)
    monkeypatch.setattr(split_data, "daily_check", nothing)
    monkeypatch.setattr(costs, "compute_costs", compute)
    monkeypatch.setattr(profile_jobs, "profile_connection", profile)
    t, c = uuid.uuid4(), uuid.uuid4()
    assert await costmap_jobs.cost_run(str(t), str(c)) == "costed"
    assert await costmap_jobs.cost_run(str(t), str(c)) == "no_bills"
    assert await costmap_jobs.profile_run(str(t), str(c)) == "refreshed"
    assert queued == [(t, c), (t, c)]


def test_facts_hash_covers_costs_demand_and_simulator(monkeypatch: Any) -> None:
    """#172 review M7 (S49): a re-run gives the same plan only from the same facts, so the hash
    also covers the snapshot's cost version and period, the demand the simulator read and the
    simulator's own version (its tolerances and target utilisation)."""
    read, rates = fixed_asg_read()
    cat, moves = load_catalogue(), load_moves()
    rid, t, g = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()

    def digest(r: Any) -> bytes:
        return deploy_jobs.report_rows(r, work_out(r, rates, cat, moves), rid, t, g).facts_hash

    base = digest(read)
    assert digest(read) == base
    [w] = read.workloads
    busier = Series(read.series[w.workload_id].start, 3600, (101.0,) * 48)
    assert digest(replace(read, series={w.workload_id: busier})) != base
    assert digest(replace(read, cost_version="c-next")) != base
    later = (read.period[0], read.period[1] + timedelta(days=1))
    assert digest(replace(read, period=later)) != base
    monkeypatch.setattr(deploy_jobs, "SIMULATOR_VERSION", "sim-next")
    assert digest(read) != base


ECS_NODE = "aws:111122223333:us-east-1:ecs_service:web"


def _ecs_context(attrs: dict[str, Any]) -> Any:
    read, rates = fixed_asg_read()
    [w] = read.workloads
    ecs = replace(w, kind="ecs_service", primary_node=ECS_NODE, node_ids=(ECS_NODE,))
    node = MapNodeRecord(
        node_id=ECS_NODE,
        kind="ecs_service",
        native_id="web",
        account_id="111122223333",
        attrs=attrs,
    )
    read = replace(read, workloads=[ecs], nodes={ECS_NODE: node}, scaling=[])
    [ctx] = work_out(read, rates, load_catalogue(), load_moves()).contexts
    return ctx


def cp(*providers: str, weight: int = 1) -> list[dict[str, Any]]:
    return [{"capacityProvider": p, "weight": weight} for p in providers]


@pytest.mark.parametrize(
    "strategy,want",
    [
        # Only the Fargate capacity providers: the tasks run on Fargate.
        (cp("FARGATE"), "fargate"),
        (cp("FARGATE", "FARGATE_SPOT"), "fargate"),
        # A capacity provider of the customer's own (an Auto Scaling group or Managed
        # Instances): servers of theirs, which we can't tell apart, so unknown.
        (cp("FARGATE", "my-asg-provider"), None),
        (cp("my-asg-provider"), None),
        # A provider with weight 0 and no base places no task.
        (cp("FARGATE") + cp("my-asg-provider", weight=0), "fargate"),
        ([], None),
    ],
)
def test_work_out_maps_a_fargate_only_capacity_provider_strategy(
    strategy: list[dict[str, Any]], want: str | None
) -> None:
    """#174 review round 2, 2: a service created with a capacity provider strategy has no
    launchType (ECS API Reference, Service); FARGATE and FARGATE_SPOT are the Fargate ones
    (CapacityProviderStrategyItem, read 22 Dec 2026)."""
    facts = _ecs_context({"capacityProviderStrategy": strategy}).facts()
    assert facts["workload.launch_type"] == want
    assert facts["workload.launch_settings_read"] is bool(strategy)


def test_work_out_says_when_the_snapshot_holds_no_launch_settings() -> None:
    # A snapshot taken before the collector kept the strategy: a refresh reads it.
    assert _ecs_context({}).facts()["workload.launch_settings_read"] is False
    assert _ecs_context({"launchType": "EC2"}).facts()["workload.launch_settings_read"] is True


@pytest.mark.parametrize(
    "launch,want",
    [
        ("FARGATE", "fargate"),
        ("EC2", "ec2"),
        ("MANAGED_INSTANCES", "managed_instances"),
        ("EXTERNAL", None),
        (None, None),
    ],
)
def test_work_out_reads_the_ecs_launch_type(launch: str | None, want: str | None) -> None:
    """#174 review I5: V-LOCAL-STATE exempts ECS on Fargate, so the context carries the
    service's launch type from the snapshot (a capacity-provider service has none: unknown)."""
    read, rates = fixed_asg_read()
    [w] = read.workloads
    ecs = replace(w, kind="ecs_service", primary_node=ECS_NODE, node_ids=(ECS_NODE,))
    node = MapNodeRecord(
        node_id=ECS_NODE,
        kind="ecs_service",
        native_id="web",
        account_id="111122223333",
        attrs={} if launch is None else {"launchType": launch},
    )
    read = replace(read, workloads=[ecs], nodes={ECS_NODE: node}, scaling=[])
    [ctx] = work_out(read, rates, load_catalogue(), load_moves()).contexts
    assert ctx.facts()["workload.launch_type"] == want
    # An Auto Scaling group has no launch type.
    [asg] = work_out(fixed_asg_read()[0], rates, load_catalogue(), load_moves()).contexts
    assert asg.facts().get("workload.launch_type") is None


def test_work_out_says_whether_response_times_are_recorded_and_reads_paused() -> None:
    """#174 review I3: the contexts carry this month's read pause and whether anything in front
    of the workload records response times (an ASG with no load balancer never does)."""
    read, rates = fixed_asg_read()
    [ctx] = work_out(read, rates, load_catalogue(), load_moves()).contexts
    assert ctx.facts()["profile.read_paused"] is False
    assert ctx.facts()["node.latency_recorded"] is False
    paused = replace(read, paused=True)
    [ctx] = work_out(paused, rates, load_catalogue(), load_moves()).contexts
    assert ctx.facts()["profile.read_paused"] is True
    [w] = read.workloads
    alb = "aws:111122223333:us-east-1:alb:web"
    fronted = replace(
        read,
        workloads=[replace(w, front_door_ids=(alb,))],
        nodes={alb: MapNodeRecord(node_id=alb, kind="alb", native_id="web", account_id="1")},
    )
    [ctx] = work_out(fronted, rates, load_catalogue(), load_moves()).contexts
    assert ctx.facts()["node.latency_recorded"] is True


async def test_contexts_carry_this_months_read_pause(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, cw
) -> None:
    w, group = await profiled(client, login, owner_sql, monkeypatch)
    try:

        async def paused() -> set[object]:
            async with get_sessionmaker()() as db:
                ctxs, _ = await deploy_jobs.build_contexts(
                    db, uuid.UUID(group), now=DAY1, tenant_id=uuid.UUID(w.tenant)
                )
            assert ctxs
            return {c.facts()["profile.read_paused"] for c in ctxs}

        assert await paused() == {False}
        owner_sql(
            "INSERT INTO map_cw_budget (tenant_id, connection_id, month, cap_metrics, paused_at) "
            "VALUES (%s, %s, %s, 100, now()) ON CONFLICT (tenant_id, connection_id, month) "
            "DO UPDATE SET paused_at = now()",
            w.tenant,
            w.connection,
            DAY1.date().replace(day=1),
        )
        assert await paused() == {True}
    finally:
        clear(owner_sql, w)


@pytest.mark.timing
async def test_report_saves_the_plan_with_a_deadline_from_its_start(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch
) -> None:
    """Task 25: the break-even deadline is the report's start plus the budget (not the planner's
    start), the planner's stop is the start plus the job's timeout, and the plan's options and
    moves are saved as rows. The e2e application with B billed as simulated (ε 0), so the gate
    passes and the re-platform options are real rows (fix round 1, 8)."""
    import time

    from test_deploy_report_e2e import VERSION, seed

    got = await seed(client, login, owner_sql, monkeypatch, b_over=Decimal(1), hac=True)
    w, group = got.w, str(got.group)
    seen: dict[str, float] = {}
    assemble, plan_for = deploy_jobs._assemble, deploy_jobs.plan_for

    async def slow_assemble(*args: Any, **kwargs: Any) -> Any:
        out = await assemble(*args, **kwargs)
        await asyncio.sleep(0.2)
        seen["assembled"] = time.monotonic()
        return out

    def spy(read: Any, got: Any, deadline: float, stop_at: float | None = None) -> Any:
        seen["deadline"] = deadline
        assert stop_at is not None
        seen["stop_at"] = stop_at
        return plan_for(read, got, deadline, stop_at)

    monkeypatch.setattr(deploy_jobs, "_assemble", slow_assemble)
    monkeypatch.setattr(deploy_jobs, "plan_for", spy)
    try:
        before = time.monotonic()
        assert await report(w, group) == "ready"
        assert before + BREAKEVEN_BUDGET_S <= seen["deadline"]
        assert seen["deadline"] < seen["assembled"] + BREAKEVEN_BUDGET_S - 0.1
        start = seen["deadline"] - BREAKEVEN_BUDGET_S
        assert seen["stop_at"] == pytest.approx(start + deploy_jobs.REPORT_TIMEOUT_S)
        [(plan, gate)] = owner_sql("SELECT plan, gate FROM map_report WHERE group_id = %s", group)
        assert gate["status"] == "pass", gate
        want_moves = {
            (p["workload_id"], m["move_id"]) for p in plan["workloads"] for m in p["tune"]
        }
        got_moves = owner_sql(
            "SELECT e.workload_id, e.move_id, e.evidence FROM map_move_eval e "
            "JOIN map_report r ON r.id = e.report_id WHERE r.group_id = %s",
            group,
        )
        assert want_moves and {(m[0], m[1]) for m in got_moves} == want_moves
        assert all("before_you_move" in m[2] for m in got_moves)
        want_options = {
            (p["workload_id"], o["option_id"], o["variant"])
            for p in plan["workloads"]
            for o in p["options"]
        }
        got_options = owner_sql(
            "SELECT e.workload_id, e.option_id, e.variant FROM map_option_eval e "
            "JOIN map_report r ON r.id = e.report_id WHERE r.group_id = %s",
            group,
        )
        # The gate passed, so C's (M26) options were worked out: ECS on Fargate and Express
        # Mode, both variants (couldn't check until the application's questions are answered).
        assert {(o[1], o[2]) for o in want_options} == {
            (o, v) for o in ("ecs_fargate", "ecs_express_mode") for v in ("x86_64", "arm64")
        }
        rows = {tuple(o) for o in got_options}
        assert want_options <= rows
        # Besides them, only each workload's present (``plan_rows``).
        assert len(rows - want_options) <= len(plan["workloads"])
    finally:
        owner_sql("DELETE FROM aws_price_rate WHERE version = %s", VERSION)


async def test_planner_past_the_report_timeout_saves_a_timeout(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, cw
) -> None:
    """Fix round 1, 6: the planner thread stops itself at the job's timeout (``PlanTimeoutError``),
    and the report is saved with the timeout's note, not as an unexpected failure."""
    import time

    w, group = await profiled(client, login, owner_sql, monkeypatch)
    plan_for = deploy_jobs.plan_for

    def late(read: Any, got: Any, deadline: float, stop_at: float | None = None) -> Any:
        return plan_for(read, got, deadline, time.monotonic() - 1.0)  # already past it

    monkeypatch.setattr(deploy_jobs, "plan_for", late)
    try:
        assert await report(w, group) == "timeout"
        # Saved as a failed report with the timeout's note, as the job's own timeout is.
        assert [r[1:3] for r in reports(owner_sql, group)] == [("failed", deploy_jobs.TIMEOUT_NOTE)]
    finally:
        clear(owner_sql, w)


async def test_over_limit_workload_is_in_the_report_with_its_reason(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, cw
) -> None:
    """Fix round 1, 7: a workload stored over the profiling limit appears in the saved plan
    with ``profile_outdated_over_limit`` and no moves or options."""
    w, group = await profiled(client, login, owner_sql, monkeypatch)
    rows = owner_sql(
        "SELECT workload_id FROM map_workload WHERE group_id = %s ORDER BY workload_id", group
    )
    assert len(rows) >= 2
    over = rows[0][0]
    owner_sql(
        "UPDATE map_workload SET over_limit = true WHERE group_id = %s AND workload_id = %s",
        group,
        over,
    )
    try:
        assert await report(w, group) == "ready"
        [(plan,)] = owner_sql("SELECT plan FROM map_report WHERE group_id = %s", group)
        by_id = {p["workload_id"]: p for p in plan["workloads"]}
        assert set(by_id) == {r[0] for r in rows}
        assert by_id[over]["reason_key"] == "profile_outdated_over_limit"
        assert by_id[over]["tune"] == [] and by_id[over]["options"] == []
        assert all(p["reason_key"] != "profile_outdated_over_limit" for k, p in by_id.items()
                   if k != over)  # fmt: skip
    finally:
        clear(owner_sql, w)


def test_plan_rows_keep_the_present_and_the_first_of_two_moves_to_one_option() -> None:
    """Two moves may reach one option, whose (workload, option, variant) is the table's key: the
    first in the plan's order is saved; a present row is never replaced."""
    from cloudoptics.costmap.deploy.plan import Plan, WorkloadPlan
    from cloudoptics.costmap.deploy.replatform import OptionEval
    from cloudoptics.costmap.deploy.tune import MoveEval
    from cloudoptics.costmap.deploy.types import Range

    wid = "w-0123456789abcdef"

    def option(move: str, option_id: str, status: str) -> OptionEval:
        return OptionEval(
            wid, option_id, "", move, status, None, None, None,  # type: ignore[arg-type]
            Range(Decimal(1), Decimal(2), Decimal(3)), None, None, None, (), "medium", (), False,
        )  # fmt: skip

    tune = MoveEval("M13", wid, "listed", None, None, None, None, None, None, ("seen",), None, ())
    plan = Plan(
        method={},
        gate=deploy_jobs.GateResult("pass", Decimal(0), Decimal(1), None),
        workloads=(
            WorkloadPlan(
                wid,
                (tune,),
                (
                    option("M24", "lambda_event", "recommended"),
                    option("M25", "lambda_event", "listed"),
                    option("M24", "ec2_on_demand", "listed"),
                ),
                None,
            ),
        ),
        present_month_usd=Decimal(10),
        after_tune_month_usd=Decimal(10),
        couldnt_see=(),
    )
    present = deploy_jobs.OptionEvalRow(wid, "ec2_on_demand", "", "listed", Decimal(5))
    options, moves = deploy_jobs.plan_rows(plan, [present])
    assert [(o.option_id, o.status) for o in options] == [
        ("ec2_on_demand", "listed"),
        ("lambda_event", "recommended"),
    ]
    assert options[0] is present
    assert options[1].saving == Range(Decimal(1), Decimal(2), Decimal(3))
    [m] = moves
    assert (m.move_id, m.status) == ("M13", "listed")
    assert m.evidence is not None and m.evidence["lines"] == ["seen"]
