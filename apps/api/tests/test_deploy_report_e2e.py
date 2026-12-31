"""End to end: the report job judges a three-workload application (#172 review, required test).

A costed workspace gets one confirmed application with three workloads, seeded straight into
the tables the report reads (map_node, map_workload, map_profile, map_metric_series,
map_scaling_config, map_cost, cost_resource_daily) and Price List rows in aws_price_rate:

- **A**: an Auto Scaling group of t3.medium, coverage ok, CPU target tracking at 50%,
  calibrated (a = 360, b = 0.2), a full hourly series of 36,000 requests an hour, and BoxUsage
  lines priced at the list rate. Need 360 + 0.2 x 36,000 = 7,560 vCPU-s an hour, over 2 vCPU x
  0.5 x 3,600 = 3,600 a unit: 3 units every hour. Billed exactly that: **modeled**, ε 0.
- **B**: the same, with b = 1.0 (need 36,360: 11 units an hour), billed 7% above its simulation.
- **C**: a Lambda function whose request SKU has two tiers that disagree by more than 1%
  (highest price vs last tier): **not_judged** (``tiered``) until O5. The cache holds no
  GB-second SKU: its present is **couldn't price** (not cached), its list month NULL, and the
  ref is recorded on the report (#172 review round 2).
- A also bills a gp3 volume, which the gate does not compare: coverage counts the gated lines
  only (X18), not A's whole cost.

The application's ε is (sim - billed) / billed over A and B; B's 7% carries it past 5%, so the
gate **fails**. Coverage is the gated billed cost over the application's billed list cost
(X18). No AWS call is made (``_no_aws``).
"""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from costmap_bills import bill, three_tier_resources
from httpx import AsyncClient
from test_costmap_cost_routes import workspace
from test_deploy_report_job import _no_aws, report
from test_profile_job import DAY1, deploy_on

from cloudoptics.costmap import build, profile_jobs
from cloudoptics.costmap.collectors import network
from cloudoptics.costmap.deploy.simulate import quantise
from cloudoptics.costmap.deploy.workloads import Workload, workload_id
from cloudoptics.platform.db import get_sessionmaker, scope

__all__ = ["_no_aws"]  # the fixture, used by name

ACCT = "111122223333"
REGION = "us-east-1"
VERSION = "e2e-report-1"
RATE = Decimal("0.0416")  # t3.medium, a made-up list rate for the fake Price List row
REQ_HI, REQ_LAST = Decimal("0.0000002"), Decimal("0.00000018")
GBS = Decimal("0.0000166667")
R_H = 36000.0
D125 = Decimal(125)
#: The refs the report records as not cached (#172 review round 2), in ``ref_key`` order: C's
#: GB-seconds and provisioned concurrency (no rows), and A's and B's gp3 volume and public IPv4
#: terms (no gp3 row; no AmazonVPC rows at all).
EXPECTED_MISSING: list[tuple[str, dict[str, str]]] = [
    ("AWSLambda", {"group": "AWS-Lambda-Duration", "usagetype__bare": "Lambda-GB-Second"}),
    (
        "AWSLambda",
        {
            "group": "AWS-Lambda-Duration-Provisioned",
            "usagetype__bare": "Lambda-Provisioned-GB-Second",
        },
    ),
    (
        "AWSLambda",
        {
            "group": "AWS-Lambda-Provisioned-Concurrency",
            "usagetype__bare": "Lambda-Provisioned-Concurrency",
        },
    ),
    (
        "AmazonEC2",
        {
            "productFamily": "Storage",
            "usagetype__bare": "EBS:VolumeUsage.gp3",
            "volumeApiName": "gp3",
        },
    ),
    ("AmazonVPC", {"usagetype__contains": "PublicIPv4:InUseAddress"}),
]
ALB = (
    f"{ACCT}:{REGION}:arn:aws:elasticloadbalancing:{REGION}:{ACCT}:"
    "loadbalancer/app/shop-alb/50dc6c495c0c9188"
)


def node(kind: str, native: str, attrs: dict[str, Any], arn: str | None = None) -> dict[str, Any]:
    return {
        "node_id": f"{ACCT}:{REGION}:{native}",
        "kind": kind,
        "native": native.split(":")[-1],
        "arn": arn,
        "attrs": attrs,
    }


ASG_A = node("asg", "asg:shop-e2e-a", {"InstanceCount": 3})
ASG_B = node("asg", "asg:shop-e2e-b", {"InstanceCount": 11})
INST_A = node("ec2_instance", "i-0e2ea00000000001", {"InstanceType": "t3.medium"})
INST_B = node("ec2_instance", "i-0e2eb00000000001", {"InstanceType": "t3.medium"})
FN_ARN = f"arn:aws:lambda:{REGION}:{ACCT}:function:shop-fn"
FN = node("lambda", "lambda:shop-fn", {"MemorySize": 512}, FN_ARN)


def price_rows(owner_sql: Any) -> None:  # type: ignore[no-untyped-def]
    # This test's own version is the one the card reads: the newest published (review #239 S1:
    # the card reads the latest publicationDate, not the latest write), so its rows carry the
    # insert time as their publication time, after every fixture's.
    def add(
        service: str,
        sku: str,
        unit: str,
        usd: Decimal,
        attrs: dict[str, str],
        begin: str = "0",
        end: str = "Inf",
    ) -> None:
        owner_sql(
            "INSERT INTO aws_price_rate (service, region, sku, term, unit, usd, attrs, version, "
            "publication_date, effective_date, fetched_at) VALUES (%s, %s, %s, %s, %s, %s, %s, "
            "%s, now(), '2026-12-01T00:00:00Z', now())",
            service,
            REGION,
            sku,
            f"OnDemand/T/R/{begin}",
            unit,
            usd,
            json.dumps({**attrs, "begin_range": begin, "end_range": end}),
            VERSION,
        )

    add(
        "AmazonEC2",
        "E2E-T3M",
        "Hrs",
        RATE,
        {
            "instanceType": "t3.medium",
            "operatingSystem": "Linux",
            "tenancy": "Shared",
            "preInstalledSw": "NA",
            "capacitystatus": "Used",
            "usagetype": "BoxUsage:t3.medium",
            "vcpu": "2",
            "memory": "4 GiB",
        },
    )
    req = {"group": "AWS-Lambda-Requests", "usagetype": "Request"}
    add("AWSLambda", "E2E-REQ", "Requests", REQ_HI, req, end="1000000000")
    add("AWSLambda", "E2E-REQ", "Requests", REQ_LAST, req, begin="1000000000")
    # No GB-second row: C's present can't be priced from the cache (#172 review round 2).


@dataclass
class Seeded:
    """The seeded application (``seed``) and the figures its tests check."""

    w: Any
    group: Any
    wa: Workload
    wb: Workload
    wc: Workload
    qty_a: Decimal
    qty_b: Decimal
    hours: int
    ebs: Decimal
    month_list: dict[str, Decimal]


async def seed(  # type: ignore[no-untyped-def]
    client: AsyncClient,
    login,
    owner_sql,
    monkeypatch,
    *,
    b_over: Decimal = Decimal("1.07"),
    hac: bool = False,
) -> Seeded:
    """The three-workload application of the module docstring, with its prices. ``b_over``: B's
    bill over its simulation (1.07 fails the gate; 1 passes it, ε 0). ``hac``: the calibrations
    carry their Newey-West error, so the planner can draw (else ``profile_outdated``)."""
    w = await workspace(client, login, owner_sql, "three_tier", bill(three_tier_resources()))
    deploy_on(monkeypatch, w.tenant)
    t, snap = uuid.UUID(w.tenant), uuid.UUID(str(w.snapshot))
    [(group,)] = owner_sql(
        "SELECT id FROM map_group WHERE connection_id = %s ORDER BY id LIMIT 1", w.connection
    )
    owner_sql(
        "UPDATE map_group SET status = 'confirmed', confirmed_at = now() WHERE id = %s", group
    )
    [(start, end)] = owner_sql(
        "SELECT lower(cost_period), upper(cost_period) FROM map_snapshot WHERE id = %s", str(snap)
    )
    hours = (end - start).days * 24
    owner_sql("DELETE FROM map_workload WHERE snapshot_id = %s", str(snap))
    for n in (ASG_A, ASG_B, INST_A, INST_B, FN):
        owner_sql(
            "INSERT INTO map_node (tenant_id, snapshot_id, node_id, kind, arn, native_id, "
            "account_id, region, attrs) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
            w.tenant,
            str(snap),
            n["node_id"],
            n["kind"],
            n["arn"],
            n["native"],
            ACCT,
            REGION,
            json.dumps(n["attrs"]),
        )

    def workload(
        kind: str, primary: dict[str, Any], nodes: list[str], doors: list[str]
    ) -> Workload:
        return Workload(
            workload_id=workload_id(kind, primary["node_id"]),
            group_id=uuid.UUID(str(group)),
            kind=kind,  # type: ignore[arg-type]
            primary_node=primary["node_id"],
            node_ids=tuple(nodes),
            front_door_ids=tuple(doors),
            data_store_ids=(),
            region=REGION,
            month_cost_usd=Decimal(0),
            month_list_usd=None,
        )

    wa = workload("asg", ASG_A, [ASG_A["node_id"], INST_A["node_id"]], [ALB])
    wb = workload("asg", ASG_B, [ASG_B["node_id"], INST_B["node_id"]], [ALB])
    wc = workload("lambda_fn", FN, [FN["node_id"]], [])

    # The bill over the cost period (one resource-day row each, list cost = quantity x rate).
    units_a, units_b = 3, 11
    qty_a = Decimal(units_a * hours)
    qty_b = Decimal(units_b * hours) * b_over  # 1.07: billed 7% above the simulation
    requests = Decimal(int(1000 * hours))
    gb_s = requests * Decimal("0.1") * Decimal("0.5")  # 100 ms at 0.5 GB
    ebs = Decimal("12.5")  # a 125 GB gp3 volume at $0.10 a GB-month: billed, not gated
    lines = [
        (wa, INST_A, "vol-0e2ea00000000001", "AmazonEC2", "USE1-EBS:VolumeUsage.gp3", D125, ebs),
        (
            wa,
            INST_A,
            "i-0e2ea00000000001",
            "AmazonEC2",
            "USE1-BoxUsage:t3.medium",
            qty_a,
            qty_a * RATE,
        ),
        (
            wb,
            INST_B,
            "i-0e2eb00000000001",
            "AmazonEC2",
            "USE1-BoxUsage:t3.medium",
            qty_b,
            qty_b * RATE,
        ),
        (wc, FN, FN_ARN, "AWSLambda", "USE1-Request", requests, requests * REQ_HI),
        (wc, FN, FN_ARN, "AWSLambda", "USE1-Lambda-GB-Second", gb_s, gb_s * GBS),
    ]
    month_list: dict[str, Decimal] = {}
    for wl, n, resource, service, usage, qty, listed in lines:
        month_list[wl.workload_id] = month_list.get(wl.workload_id, Decimal(0)) + listed
        owner_sql(
            "INSERT INTO cost_resource_daily (tenant_id, connection_id, usage_date, "
            "billing_period, provider_account_id, service_code, region_id, usage_type, "
            "resource_id, "
            "effective_cost_usd, usage_quantity, effective_cost, list_cost_usd) VALUES "
            "(%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
            w.tenant,
            w.connection,
            start,
            start.replace(day=1),
            ACCT,
            service,
            REGION,
            usage,
            resource,
            listed,
            qty,
            listed,
            listed,
        )
        owner_sql(
            "INSERT INTO map_cost (tenant_id, snapshot_id, bucket, node_id, resource_id, "
            "account_id, region, service_code, usage_type_group, source, cost_usd, list_cost_usd) "
            "VALUES (%s, %s, 'node', %s, %s, %s, %s, %s, %s, 'bill', %s, %s)",
            w.tenant,
            str(snap),
            n["node_id"],
            resource,
            ACCT,
            REGION,
            service,
            "storage" if "EBS:" in usage else "compute",
            listed,
            listed,
        )
    for wl in (wa, wb, wc):
        owner_sql(
            "INSERT INTO map_workload (tenant_id, snapshot_id, workload_id, group_id, kind, "
            "primary_node, region, node_ids, front_door_ids, month_cost_usd, month_list_usd) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
            w.tenant,
            str(snap),
            wl.workload_id,
            group,
            wl.kind,
            wl.primary_node,
            REGION,
            list(wl.node_ids),
            list(wl.front_door_ids),
            month_list[wl.workload_id],
            month_list[wl.workload_id],
        )

    # Scaling settings: 1-20 instances of t3.medium, CPU target tracking at 50%.
    for asg in (ASG_A, ASG_B):
        group_cfg = {
            "MinSize": 1,
            "MaxSize": 20,
            "DesiredCapacity": 2,
            "Instances": [{"InstanceId": "i-x", "InstanceType": "t3.medium"}],
        }
        policies = {
            "items": [
                {
                    "PolicyType": "TargetTrackingScaling",
                    "Enabled": True,
                    "TargetTrackingConfiguration": {
                        "TargetValue": 50.0,
                        "PredefinedMetricSpecification": {
                            "PredefinedMetricType": "ASGAverageCPUUtilization"
                        },
                    },
                }
            ]
        }
        for source, cfg in (("asg", group_cfg), ("asg_policies", policies)):
            owner_sql(
                "INSERT INTO map_scaling_config (tenant_id, snapshot_id, node_id, source, config, "
                "coverage, fetched_at) VALUES (%s, %s, %s, %s, %s, 'ok', now())",
                w.tenant,
                str(snap),
                asg["node_id"],
                source,
                json.dumps(cfg),
            )

    # Profiles: A and B calibrated; C with its mean Duration and requests a month.
    calib: dict[str, float] = {"a": 360.0, "r2": 0.95, "se_b": 0.01, "n": 672}
    steady: dict[str, float] = {}
    if hac:
        calib["se_b_hac"] = 0.02
        # C busy all day, every hour: M26 (Lambda to steady compute) is detected.
        steady = {"busy_share": 0.6, "zero_hour_share": 0.0, "quiet_hour_share": 0.0}
    for wl, cal, feats in (
        (wa, {**calib, "b": 0.2}, {}),
        (wb, {**calib, "b": 1.0}, {}),
        (wc, None, {"latency_avg_s": 0.1, "req_month": float(requests), **steady}),
    ):
        owner_sql(
            "INSERT INTO map_profile (id, tenant_id, connection_id, workload_id, snapshot_id, "
            "computed_at, window_h, features, calibration, coverage, metrics_requested, "
            "facts_hash) VALUES (gen_random_uuid(), %s, %s, %s, %s, %s, "
            "tstzrange(%s, %s), %s, %s, '{}', 0, '\\x00')",
            w.tenant,
            w.connection,
            wl.workload_id,
            str(snap),
            DAY1,
            DAY1 - timedelta(days=365),
            DAY1,
            json.dumps(feats),
            None if cal is None else json.dumps(cal),
        )

    # The demand series, under the keys the profile plan reads for each workload.
    async with get_sessionmaker()() as db, db.begin():
        await scope(db, tenant_id=t)
        nodes = {
            n.node_id: n
            for n in (build._record(r) for r in await db.execute(build.SELECT_NODES, {"s": snap}))
        }
    series_start = datetime(2026, 10, 1, tzinfo=UTC)
    n_hours = int((DAY1 - series_start).total_seconds() // 3600)
    seeded: set[str] = set()
    for wl, metric, value in (
        (wa, "RequestCount", R_H),
        (wb, "RequestCount", R_H),
        (wc, "Invocations", 1000.0),
    ):
        keys = [
            q.metric_key
            for q in profile_jobs.plan_queries([wl], nodes, now=DAY1, tiers=frozenset({"H"}))
            if q.period_s == 3600
            and f"|{metric}|" in q.metric_key
            and q.metric_key.endswith("|Sum")
        ]
        assert keys, f"no {metric} key planned for {wl.kind}"
        for key in keys:
            if key in seeded:
                continue
            seeded.add(key)
            owner_sql(
                "INSERT INTO map_metric_series (tenant_id, connection_id, metric_key, period_s, "
                "start_at, values, fetched_at) VALUES (%s, %s, %s, 3600, %s, %s, now())",
                w.tenant,
                w.connection,
                key,
                series_start,
                [value] * n_hours,
            )
    price_rows(owner_sql)
    return Seeded(w, group, wa, wb, wc, qty_a, qty_b, hours, ebs, month_list)


async def test_report_job_judges_three_tier_application(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch
) -> None:
    got = await seed(client, login, owner_sql, monkeypatch)
    w, group, wa, wb, wc = got.w, got.group, got.wa, got.wb, got.wc
    qty_a, qty_b, hours, ebs, month_list = got.qty_a, got.qty_b, got.hours, got.ebs, got.month_list
    units_b = 11
    try:
        assert await report(w, str(group)) == "ready"
        [(gate_json, missing)] = owner_sql(
            "SELECT gate, missing_prices FROM map_report WHERE group_id = %s", group
        )
        status = {x["workload_id"]: (x["status"], x["reason_key"]) for x in gate_json["workloads"]}
        assert status == {
            wa.workload_id: ("modeled", None),
            wb.workload_id: ("modeled", None),
            wc.workload_id: ("not_judged", "tiered"),
        }
        by_id = {x["workload_id"]: x for x in gate_json["workloads"]}
        sim_a, billed_a = qty_a * RATE, qty_a * RATE
        sim_b, billed_b = Decimal(units_b * hours) * RATE, qty_b * RATE
        assert Decimal(by_id[wa.workload_id]["simulated_list_usd"]) == quantise(sim_a)
        assert Decimal(by_id[wa.workload_id]["billed_list_usd"]) == quantise(billed_a)
        assert Decimal(by_id[wb.workload_id]["simulated_list_usd"]) == quantise(sim_b)
        eps = quantise((sim_a + sim_b - billed_a - billed_b) / (billed_a + billed_b))
        assert eps < Decimal("-0.05")  # B's 7% carries the application past 5%
        app_list = sum(month_list.values(), Decimal(0))
        coverage = quantise((billed_a + billed_b) / app_list)  # X18: the gated billed cost
        # The old numerator (the modeled workloads' whole list cost, A's volume included)
        # would read higher: the assertion tells the two apart.
        assert quantise((billed_a + ebs + billed_b) / app_list) != coverage
        assert gate_json["status"] == "fail" and gate_json["reason_key"] == "eps"
        assert Decimal(gate_json["eps"]) == eps
        assert Decimal(gate_json["coverage"]) == coverage
        # Couldn't price is never a 0: its list month is NULL.
        evals = owner_sql(
            "SELECT e.status, e.list_month_usd FROM map_option_eval e JOIN map_report r "
            "ON r.id = e.report_id WHERE r.group_id = %s",
            group,
        )
        assert len(evals) == 3
        assert any(s == "couldnt_price" for s, _ in evals)  # C, so the next line tests something
        assert all(v is None for s, v in evals if s == "couldnt_price")
        assert all(v is not None and v > 0 for s, v in evals if s == "listed")
        # No AWS call was made (``_no_aws``); the refs the cache lacked are recorded instead.
        assert [(m["service"], m["filters"]) for m in missing] == EXPECTED_MISSING
    finally:
        owner_sql("DELETE FROM aws_price_rate WHERE version = %s", VERSION)


@pytest.mark.parametrize(
    ("details", "detected"), [("Linux/UNIX", True), ("Red Hat Enterprise Linux", False)]
)
async def test_m24_detected_from_the_scanned_platform(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, details, detected
) -> None:
    """``node.platform`` and ``node.gpu_family`` come from the scan: A's and B's instances
    recorded by the network collector from a DescribeInstances instance (EC2 API Reference
    shape: ``"PlatformDetails": "Linux/UNIX"``, t3.medium) make them Linux with no GPU, so M24
    (servers to containers) is detected for A, whose CPU p95 is low. Without those fields the
    move is never detected (``test_report_saves_the_plan_with_a_deadline_from_its_start`` in
    test_deploy_report_job sees only M26). #186 review: a licence-included Red Hat instance
    is not plain Linux, so neither M24 nor M25 is detected for it."""
    got = await seed(client, login, owner_sql, monkeypatch, b_over=Decimal(1), hac=True)
    w, group = got.w, str(got.group)
    try:
        for inst in (INST_A, INST_B):
            scanned = {
                "InstanceId": inst["native"],
                "InstanceType": "t3.medium",
                "Architecture": "x86_64",
                "PlatformDetails": details,
                "State": {"Code": 16, "Name": "running"},
            }
            owner_sql(
                "UPDATE map_node SET attrs = %s WHERE node_id = %s AND tenant_id = %s",
                json.dumps(network.instance_attrs(scanned)),
                inst["node_id"],
                w.tenant,
            )
        owner_sql(
            "UPDATE map_profile SET features = %s WHERE workload_id = %s AND tenant_id = %s",
            json.dumps({"cpu_p95": 30.0}),
            got.wa.workload_id,
            w.tenant,
        )
        assert await report(w, group) == "ready"
        [(plan, gate)] = owner_sql("SELECT plan, gate FROM map_report WHERE group_id = %s", group)
        assert gate["status"] == "pass", gate
        moves = {
            (p["workload_id"], o.get("move_id")) for p in plan["workloads"] for o in p["options"]
        }
        if detected:
            assert (got.wa.workload_id, "M24") in moves, moves
        else:
            ids = {m for wid, m in moves if wid in (got.wa.workload_id, got.wb.workload_id)}
            assert not ids & {"M24", "M25"}, moves
    finally:
        owner_sql("DELETE FROM aws_price_rate WHERE version = %s", VERSION)
