"""Costs per resource and application (cost map stage 3 Task 6; ADR-023 sections 4, 5 and 8).

Snapshots are the fixture accounts stored for a real connection (``test_costmap_build.stored``)
and built by the real build. Bills are made by ``tools/cur-fixture`` and real ingestion
aggregation (``costmap_bills``) and stored with ingestion's own ``service._store``, so
``cost_daily``, ``cost_resource_daily`` and ``cost_split_daily`` hold what an export would
give. The fixture bills November 2026 (latest day 30 Nov), so the cost period is 1-29 Nov.
Rows a test writes to shared tables (``procrastinate_jobs``, ``fx_rate``, ``aws_api_usage``)
are deleted in ``finally``.
"""

from __future__ import annotations

import json
import time
import uuid
from collections import defaultdict
from datetime import date
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest
from costmap_accounts import ACCOUNT, REGION, account
from costmap_bills import Bill, bill, res, three_tier_resources
from httpx import AsyncClient
from test_costmap_alb_metrics import CloudWatch, Factory
from test_costmap_build import clones, stored
from test_costmap_discovery import mapped, registered

from cloudoptics.connectors import service as connectors
from cloudoptics.costmap import build, costs
from cloudoptics.costmap.costs import COST_VERSION, Period
from cloudoptics.ingestion import service
from cloudoptics.ingestion.pipeline import LoadedExport
from cloudoptics.ingestion.source import Manifest
from cloudoptics.platform.db import get_sessionmaker, scope
from cur_fixture import NatAllocation

P = f"{ACCOUNT}:{REGION}:"
NOV = Period(date(2026, 11, 1), date(2026, 11, 29))
DAYS = Decimal(29)


async def store_bill(
    tenant: uuid.UUID, connection: uuid.UUID, b: Bill, version: str = "v1"
) -> None:
    manifest = Manifest(
        key=f"cloudoptics/metadata/{b.period.label}/{version}.json",
        billing_period=b.period.start.date(),
        export_version=version,
        data_keys=(),
        num_rows=None,
    )
    loaded = LoadedExport(
        manifest,
        files=[],
        checks=[],
        rows=b.agg.finish(),
        resource_rows=b.agg.resource_rows(),
        split_rows=b.agg.split_rows(),
        tag_sets=b.agg.tag_sets,
        accounts={},
    )
    async with get_sessionmaker()() as session, session.begin():
        await scope(session, tenant_id=tenant)
        row = SimpleNamespace(
            id=connection, provider="aws", account_type="standalone", aws_account_id=None
        )
        await service._store(session, tenant, row, loaded)


async def costed(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, name: str, b: Bill | None
) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
    """A built snapshot of fixture account ``name`` with bill ``b`` stored, costed."""
    tenant, connection, _ = await mapped(client, login, owner_sql)
    snap = await stored(tenant, connection, name)
    assert await build.derive_snapshot(tenant, snap) == "built"
    if b is not None:
        await store_bill(tenant, connection, b)
        assert await costs.compute_costs(tenant, connection) == "costed"
    return tenant, connection, snap


def map_cost(owner_sql, snap: uuid.UUID) -> list[tuple[Any, ...]]:  # type: ignore[no-untyped-def]
    return owner_sql(
        "SELECT bucket, node_id, resource_id, account_id, region, service_code, detail, "
        "usage_type_group, source, first_split_day, cost_usd FROM map_cost WHERE snapshot_id = %s "
        "ORDER BY bucket, node_id NULLS FIRST, resource_id NULLS FIRST, account_id, region, "
        "service_code, detail, usage_type_group, source, cost_usd",
        str(snap),
    )


def node_costs(owner_sql, snap: uuid.UUID) -> dict[str, dict[str, Decimal]]:  # type: ignore[no-untyped-def]
    out: dict[str, dict[str, Decimal]] = defaultdict(dict)
    for node, group, cost in owner_sql(
        "SELECT node_id, usage_type_group, sum(cost_usd) FROM map_cost WHERE snapshot_id = %s "
        "AND bucket = 'node' GROUP BY 1, 2",
        str(snap),
    ):
        out[str(node)][str(group)] = Decimal(str(cost))
    return out


def snapshot_costs(owner_sql, snap: uuid.UUID) -> tuple[Any, ...]:  # type: ignore[no-untyped-def]
    [row] = owner_sql(
        "SELECT cost_version, lower(cost_period), upper(cost_period), cost_total_usd, "
        "cost_reconciled, cost_stats, costed_at FROM map_snapshot WHERE id = %s",
        str(snap),
    )
    return row


def shares(owner_sql, snap: uuid.UUID) -> list[tuple[Any, ...]]:  # type: ignore[no-untyped-def]
    return owner_sql(
        "SELECT group_id, node_id, share, allocation_rule, allocation_note FROM map_membership "
        "WHERE snapshot_id = %s ORDER BY group_id, node_id",
        str(snap),
    )


def cost_daily_rows(  # type: ignore[no-untyped-def]
    owner_sql,
    tenant: uuid.UUID,
    connection: uuid.UUID,
    start: date,
    through: date,
    amount: str = "1",
    category: str = "Usage",
    usage_type: str = "USE1-BoxUsage:t3.micro",
) -> None:
    owner_sql(
        "INSERT INTO cost_daily (tenant_id, connection_id, provider, usage_date, billing_period, "
        "provider_account_id, service_code, service_name, service_category, region_id, "
        "usage_type, charge_category, billed_cost_usd, effective_cost_usd, net_cost_usd, "
        "data_version) SELECT %s, %s, 'aws', d::date, date_trunc('month', d)::date, %s, "
        "'AmazonEC2', 'EC2', 'Compute', %s, %s, %s, %s, %s, %s, 'v1' "
        "FROM generate_series(%s::date, %s::date, interval '1 day') AS d",
        str(tenant),
        str(connection),
        ACCOUNT,
        REGION,
        usage_type,
        category,
        amount,
        amount,
        amount,
        start,
        through,
    )


# Period -------------------------------------------------------------------------------------


async def period_of(tenant: uuid.UUID, connection: uuid.UUID) -> Period | None:
    async with get_sessionmaker()() as session, session.begin():
        await scope(session, tenant_id=tenant)
        return await costs.cost_period(session, connection)


async def test_period_is_last_30_complete_days(client: AsyncClient, login, owner_sql) -> None:  # type: ignore[no-untyped-def]
    tenant, connection, _ = await mapped(client, login, owner_sql)
    assert await period_of(tenant, connection) is None
    cost_daily_rows(owner_sql, tenant, connection, date(2026, 9, 1), date(2026, 11, 30))
    got = await period_of(tenant, connection)
    # The newest day is still filling: through = 29 Nov; 30 days back from there.
    assert got == Period(date(2026, 10, 31), date(2026, 11, 29))
    assert got is not None and got.days == 30


async def test_period_shorter_when_bills_are_new(client: AsyncClient, login, owner_sql) -> None:  # type: ignore[no-untyped-def]
    tenant, connection, _ = await mapped(client, login, owner_sql)
    cost_daily_rows(owner_sql, tenant, connection, date(2026, 11, 20), date(2026, 11, 30))
    got = await period_of(tenant, connection)
    assert got == Period(date(2026, 11, 20), date(2026, 11, 29)) and got.days == 10
    # One day of bills only: no complete day yet.
    other, conn2, _ = await mapped(client, login, owner_sql)
    cost_daily_rows(owner_sql, other, conn2, date(2026, 11, 30), date(2026, 11, 30))
    assert await period_of(other, conn2) is None


# The three-tier account, by hand ------------------------------------------------------------

NAT_A = P + "nat-0a3t00000000000a"
WEB1 = P + "i-0a3tweb00000000001"
VOL1 = P + "vol-0a3tweb0000000001"


async def test_costs_three_tier_hand_computed(client: AsyncClient, login, owner_sql) -> None:  # type: ignore[no-untyped-def]
    _, connection, snap = await costed(
        client, login, owner_sql, "three_tier", bill(three_tier_resources())
    )
    version, start, upper, total, reconciled, stats, costed_at = snapshot_costs(owner_sql, snap)
    assert (version, start, upper) == (COST_VERSION, date(2026, 11, 1), date(2026, 11, 30))
    assert reconciled is True and costed_at is not None
    got = node_costs(owner_sql, snap)
    # The NAT gateway is billed on its ARN (ADR section 5): hours and bytes land on it.
    assert got[NAT_A] == {
        "compute": Decimal("1.08") * DAYS,
        "data_processing": Decimal("0.5") * DAYS,
    }
    # The EBS volume carries its own storage (the roll-up under its instance is display only).
    assert got[VOL1] == {"storage": Decimal("0.25") * DAYS}
    # Data transfer with the instance's id lands on the instance.
    assert got[WEB1]["data_transfer"] == Decimal("0.03") * DAYS
    # The total is the Overview's: every charge category over the period.
    [(expected,)] = owner_sql(
        "SELECT sum(effective_cost_usd) FROM cost_daily WHERE connection_id = %s "
        "AND usage_date BETWEEN '2026-11-01' AND '2026-11-29'",
        str(connection),
    )
    assert total == expected
    assert stats["buckets"]["total"] == str(expected)
    assert stats["join"]["by_rule"]["arn"] > 0


async def test_region_unattributed_data_transfer(client: AsyncClient, login, owner_sql) -> None:  # type: ignore[no-untyped-def]
    _, _, snap = await costed(client, login, owner_sql, "three_tier", bill(three_tier_resources()))
    rows = [r for r in map_cost(owner_sql, snap) if r[0] == "region_unattributed"]
    # Only the blank-id data transfer: the line with web-1's id is on web-1.
    assert rows == [
        (
            "region_unattributed",
            None,
            None,
            ACCOUNT,
            REGION,
            None,
            None,
            "data_transfer",
            "bill",
            None,
            Decimal("0.4") * DAYS,
        )
    ]


async def test_no_resource_by_charge_category_includes_credits(
    client: AsyncClient, login, owner_sql
) -> None:  # type: ignore[no-untyped-def]
    tenant, connection, snap = await costed(client, login, owner_sql, "three_tier", None)
    cost_daily_rows(owner_sql, tenant, connection, date(2026, 11, 1), date(2026, 11, 30), "10")
    cost_daily_rows(
        owner_sql, tenant, connection, date(2026, 11, 1), date(2026, 11, 30), "-2", "Credit"
    )
    cost_daily_rows(
        owner_sql, tenant, connection, date(2026, 11, 29), date(2026, 11, 29), "5", "Tax"
    )
    assert await costs.compute_costs(tenant, connection) == "costed"
    rows = {r[6]: r[10] for r in map_cost(owner_sql, snap) if r[0] == "no_resource"}
    assert rows == {"Usage": Decimal(290), "Credit": Decimal(-58), "Tax": Decimal(5)}
    assert snapshot_costs(owner_sql, snap)[3] == Decimal(290 - 58 + 5)
    assert snapshot_costs(owner_sql, snap)[4] is True


async def test_costed_not_discovered_rows(client: AsyncClient, login, owner_sql) -> None:  # type: ignore[no-untyped-def]
    _, _, snap = await costed(client, login, owner_sql, "three_tier", bill(three_tier_resources()))
    rows = [r for r in map_cost(owner_sql, snap) if r[0] == "costed_not_discovered"]
    gone = [r for r in rows if r[2] == "i-0gone000000000001"]
    assert len(gone) == 1
    assert gone[0][3:6] == (ACCOUNT, REGION, "AmazonEC2")
    assert gone[0][10] > 0


def billed(nodes: list[Any]) -> list[Any]:
    """A bill for every billable node of an account: compute by id, the rest by ARN."""
    out = []
    for n in nodes:
        rid = n.arn or n.native_id
        if n.kind == "ec2_instance":
            out.append(res(n.node_id, "AmazonEC2", "USE1-BoxUsage:t3.small", n.native_id, 0.5))
        elif n.kind == "nat_gateway":
            arn = f"arn:aws:ec2:{n.region}:{n.account_id}:natgateway/{n.native_id}"
            out.append(res(n.node_id + "h", "AmazonEC2", "USE1-NatGateway-Hours", arn, 1.08))
            out.append(res(n.node_id + "b", "AmazonEC2", "USE1-NatGateway-Bytes", arn, 0.7))
        elif n.kind in ("ebs_volume", "s3_bucket", "dynamodb_table", "sqs_queue", "sns_topic"):
            out.append(res(n.node_id, "AmazonEC2", "USE1-EBS:VolumeUsage.gp3", rid, 0.1))
        elif n.kind in ("alb", "rds_instance", "lambda", "elasticache"):
            out.append(res(n.node_id, "AWSELB", "USE1-LoadBalancerUsage", rid, 0.3))
    out.append(res("blank-dt", "AWSDataTransfer", "USE1-DataTransfer-Out-Bytes", "", 0.2))
    out.append(res("unknown", "AmazonEC2", "USE1-BoxUsage:t3.large", "i-0unknown000000001", 0.9))
    return out


@pytest.mark.parametrize("name", ["three_tier", "serverless", "messy"])
@pytest.mark.parametrize("split", [False, True])
async def test_reconciliation_within_one_percent(
    client: AsyncClient, login, owner_sql, name: str, split: bool
) -> None:  # type: ignore[no-untyped-def]
    nodes = list(account(name).nodes)
    nats = tuple(
        NatAllocation(n.native_id, r, s)
        for n in nodes
        if n.kind == "nat_gateway"
        for r, s in (("i-0c0mweb0000000001", 0.6), ("", 0.4))
    )
    b = bill(billed(nodes), split=split, nats=nats, split_from_day=10)
    _, connection, snap = await costed(client, login, owner_sql, name, b)
    _, _, _, total, reconciled, stats, _ = snapshot_costs(owner_sql, snap)
    assert reconciled is True
    parts = stats["buckets"]
    summed = sum(
        Decimal(parts[k])
        for k in (
            "applications",
            "shared",
            "not_in_application",
            "region_unattributed",
            "no_resource",
            "costed_not_discovered",
        )
    )
    assert abs(summed - total) <= max(Decimal("0.01") * abs(total), Decimal("0.01"))
    # Every node with a membership has shares summing to exactly 1.
    per_node: dict[str, Decimal] = defaultdict(Decimal)
    for _, node, share, rule, note in shares(owner_sql, snap):
        assert share is not None and rule.endswith(":a1") and note
        per_node[node] += share
    assert set(per_node.values()) <= {Decimal("1.00000")}
    # Split rows never change the account total.
    [(daily,)] = owner_sql(
        "SELECT sum(effective_cost_usd) FROM cost_daily WHERE connection_id = %s "
        "AND usage_date BETWEEN '2026-11-01' AND '2026-11-29'",
        str(connection),
    )
    assert total == daily


async def test_reconciliation_false_is_stored_not_hidden(
    client: AsyncClient, login, owner_sql
) -> None:  # type: ignore[no-untyped-def]
    tenant, connection, snap = await costed(client, login, owner_sql, "three_tier", None)
    cost_daily_rows(owner_sql, tenant, connection, date(2026, 11, 1), date(2026, 11, 30), "1")
    # A resource row the daily totals do not hold (an inconsistent load).
    owner_sql(
        "INSERT INTO cost_resource_daily (tenant_id, connection_id, provider, usage_date, "
        "billing_period, provider_account_id, service_code, region_id, usage_type, resource_id, "
        "effective_cost_usd, usage_quantity) VALUES (%s, %s, 'aws', '2026-11-05', '2026-11-01', "
        "%s, 'AmazonEC2', %s, 'USE1-BoxUsage:t3.micro', 'i-0a3tweb00000000001', 500, 1)",
        str(tenant),
        str(connection),
        ACCOUNT,
        REGION,
    )
    assert await costs.compute_costs(tenant, connection) == "costed"
    _, _, _, total, reconciled, stats, _ = snapshot_costs(owner_sql, snap)
    assert reconciled is False
    assert total == Decimal(29)
    assert node_costs(owner_sql, snap)[WEB1]["compute"] == Decimal(500)
    assert stats["no_resource_negative"] == 1


def test_reconcile_rule() -> None:
    assert costs.reconcile({"a": Decimal("99.0")}, Decimal(100))
    assert not costs.reconcile({"a": Decimal("98.9")}, Decimal(100))
    assert costs.reconcile({"a": Decimal("0.009")}, Decimal(0))
    assert not costs.reconcile({"a": Decimal("0.02")}, Decimal(0))
    assert costs.reconcile({"a": Decimal(-99)}, Decimal(-100))


# Shares --------------------------------------------------------------------------------------


def messy_bill() -> Bill:
    return bill(billed(list(account("messy").nodes)))


async def test_apply_shares_noop_before_costing(client: AsyncClient, login, owner_sql) -> None:  # type: ignore[no-untyped-def]
    tenant, _, snap = await costed(client, login, owner_sql, "messy", None)
    assert {r[2:] for r in shares(owner_sql, snap)} == {(None, None, None)}
    async with get_sessionmaker()() as session, session.begin():
        await scope(session, tenant_id=tenant)
        await costs.apply_shares(session, tenant, snap)
    assert {r[2:] for r in shares(owner_sql, snap)} == {(None, None, None)}


async def test_regroup_recomputes_shares(client: AsyncClient, login, owner_sql) -> None:  # type: ignore[no-untyped-def]
    tenant, connection, snap = await costed(client, login, owner_sql, "messy", messy_bill())
    before = shares(owner_sql, snap)
    assert before and all(r[2] is not None for r in before)
    # A shared node with two users: the customer's override applies on the next regroup.
    users: dict[str, list[str]] = defaultdict(list)
    for gid, node, *_ in owner_sql(
        "SELECT group_id, node_id FROM map_membership WHERE snapshot_id = %s "
        "AND role = 'shared_use' AND confidence IS DISTINCT FROM 'low' ORDER BY 1",
        str(snap),
    ):
        users[str(node)].append(str(gid))
    node = P + "nat-0c0m000000000001"
    first, *others = users[node]
    assert len(others) == 3
    split = {first: "0.7", **dict.fromkeys(others, "0.1")}
    owner_sql(
        "INSERT INTO map_split_override (tenant_id, connection_id, node_id, shares) "
        "VALUES (%s, %s, %s, %s)",
        str(tenant),
        str(connection),
        node,
        json.dumps(split),
    )
    owner_sql(
        "UPDATE map_membership SET share = NULL, allocation_rule = NULL WHERE snapshot_id = %s",
        str(snap),
    )
    async with get_sessionmaker()() as session, session.begin():
        await scope(session, tenant_id=tenant)
        assert await build.regroup(session, tenant, snap)
    after = {(str(r[0]), r[1]): r[2:4] for r in shares(owner_sql, snap)}
    assert after[(first, node)] == (Decimal("0.70000"), "custom:a1")
    assert {after[(o, node)] for o in others} == {(Decimal("0.10000"), "custom:a1")}
    assert all(v[0] is not None for v in after.values())


async def test_compute_costs_idempotent(client: AsyncClient, login, owner_sql) -> None:  # type: ignore[no-untyped-def]
    tenant, connection, snap = await costed(client, login, owner_sql, "messy", messy_bill())
    rows, split = map_cost(owner_sql, snap), shares(owner_sql, snap)
    stats = snapshot_costs(owner_sql, snap)[5]
    assert await costs.compute_costs(tenant, connection) == "costed"
    assert map_cost(owner_sql, snap) == rows
    assert shares(owner_sql, snap) == split
    assert snapshot_costs(owner_sql, snap)[5] == stats


async def test_list_reads_newest_costed_snapshot_while_new_one_pending(
    client: AsyncClient, login, owner_sql
) -> None:  # type: ignore[no-untyped-def]
    tenant, connection, snap = await costed(
        client, login, owner_sql, "three_tier", bill(three_tier_resources())
    )
    newer = await stored(tenant, connection, "three_tier")  # discovered, not built or costed
    async with get_sessionmaker()() as session, session.begin():
        await scope(session, tenant_id=tenant)
        assert await costs.newest_costed_snapshot(session, connection) == snap
    assert snapshot_costs(owner_sql, newer)[0] is None
    # Once built, the build's tail costs it, and it becomes the one the list reads.
    assert await build.derive_snapshot(tenant, newer) == "built"
    async with get_sessionmaker()() as session, session.begin():
        await scope(session, tenant_id=tenant)
        assert await costs.newest_costed_snapshot(session, connection) == newer


async def test_no_bills_and_no_map(client: AsyncClient, login, owner_sql) -> None:  # type: ignore[no-untyped-def]
    tenant, connection, _ = await mapped(client, login, owner_sql)
    assert await costs.compute_costs(tenant, connection) == "no_map"
    snap = await stored(tenant, connection, "three_tier")
    assert await build.derive_snapshot(tenant, snap) == "built"
    assert await costs.compute_costs(tenant, connection) == "no_bills"
    assert snapshot_costs(owner_sql, snap)[0] == COST_VERSION


# Jobs ----------------------------------------------------------------------------------------


async def test_new_bills_defer_cost_for_mapped_connections_only(  # type: ignore[no-untyped-def]
    app, client: AsyncClient, login, owner_sql, monkeypatch
) -> None:
    from cloudoptics.costmap import jobs
    from cloudoptics.ingestion import jobs as ingestion_jobs

    monkeypatch.setattr(jobs, "COST_TASK", registered(jobs.COST_TASK).name)
    tenant, connection, _ = await mapped(client, login, owner_sql)
    off, off_connection, _ = await mapped(client, login, owner_sql)
    owner_sql("UPDATE cloud_connection SET map_access = 'off' WHERE id = %s", str(off_connection))
    try:
        for t, c in ((tenant, connection), (off, off_connection)):
            await ingestion_jobs._after_new_bills(str(t), str(c), [date(2026, 11, 1)])
        rows = owner_sql(
            "SELECT args->>'connection_id', lock FROM procrastinate_jobs "
            "WHERE task_name LIKE %s AND args->>'tenant_id' IN (%s, %s)",
            "%costmap.cost",
            str(tenant),
            str(off),
        )
        assert rows == [(str(connection), f"costmap:{connection}")]
    finally:
        owner_sql(
            "DELETE FROM procrastinate_jobs WHERE args->>'tenant_id' IN (%s, %s)",
            str(tenant),
            str(off),
        )


async def test_sweep_recosts_on_version_bump_and_newer_bills(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch
) -> None:
    import cloudoptics.platform.jobs as platform_jobs
    from cloudoptics.costmap import jobs

    tenant, connection, snap = await costed(
        client, login, owner_sql, "three_tier", bill(three_tier_resources())
    )
    queued: list[str] = []

    async def fake_cost(app: Any, tenant_id: str, connection_id: str) -> None:
        queued.append(connection_id)

    async def nothing(*_: Any) -> None:
        return None

    monkeypatch.setattr(jobs, "defer_cost", fake_cost)
    monkeypatch.setattr(jobs, "defer_regroup", nothing)
    monkeypatch.setattr(build, "defer_build", nothing)
    monkeypatch.setattr(platform_jobs, "get_job_app", lambda: None)
    await jobs.build_sweep(0)
    assert str(connection) not in queued
    owner_sql("UPDATE map_snapshot SET cost_version = 'c0' WHERE id = %s", str(snap))
    await jobs.build_sweep(0)
    assert queued.count(str(connection)) == 1
    owner_sql("UPDATE map_snapshot SET cost_version = %s WHERE id = %s", COST_VERSION, str(snap))
    cost_daily_rows(owner_sql, tenant, connection, date(2026, 12, 1), date(2026, 12, 1))
    await jobs.build_sweep(0)
    assert queued.count(str(connection)) == 2


async def test_alb_job_recosts_after_storing_counts(client: AsyncClient, login, owner_sql) -> None:  # type: ignore[no-untyped-def]
    from cloudoptics.costmap import jobs

    cw = CloudWatch()
    cw.page_size = 10
    connectors.set_session_factory(Factory(cw))
    try:
        tenant, connection, snap = await costed(client, login, owner_sql, "messy", None)
        owner_sql(
            "INSERT INTO cloud_account (id, tenant_id, connection_id, provider_account_id, "
            "account_type, resource_access) VALUES (gen_random_uuid(), %s, %s, %s, 'member', true)",
            str(tenant),
            str(connection),
            ACCOUNT,
        )
        cw.days = {"targetgroup/web-tg/0000aaaa00000001": [(date(2026, 11, 3), 10.0)]}
        await store_bill(tenant, connection, messy_bill())
        # Inline jobs: the cost run reads the counts it lacks, then costs again with them.
        assert await jobs.cost(str(tenant), str(connection)) == "costed"
        assert len(cw.calls) == 1
        stored_counts = owner_sql(
            "SELECT status, count(*) FROM map_metric_sum WHERE connection_id = %s GROUP BY 1",
            str(connection),
        )
        assert stored_counts == [("ok", 3)]
        first = snapshot_costs(owner_sql, snap)[6]
        # Counts cached: the next run makes no call and costs once.
        assert await jobs.alb_requests(str(tenant), str(connection)) == "cached"
        assert len(cw.calls) == 1
        assert snapshot_costs(owner_sql, snap)[6] == first
    finally:
        connectors.set_session_factory(None)
        owner_sql(
            "DELETE FROM aws_api_usage WHERE tenant_id IN "
            "(SELECT tenant_id FROM cloud_connection WHERE id = %s)",
            str(connection),
        )


async def test_cost_and_discovery_share_run_lock(app, owner_sql, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    from cloudoptics.costmap import jobs
    from cloudoptics.platform.jobs import get_job_app

    monkeypatch.setattr(jobs, "COST_TASK", registered(jobs.COST_TASK).name)
    monkeypatch.setattr(jobs, "ALB_TASK", registered(jobs.ALB_TASK).name)
    tenant, connection = str(uuid.uuid4()), str(uuid.uuid4())
    try:
        await jobs.defer_cost(get_job_app(), tenant, connection)
        await jobs.defer_cost(get_job_app(), tenant, connection)  # queued once
        await jobs.defer_alb_requests(get_job_app(), tenant, connection)
        rows = owner_sql(
            "SELECT queue_name, queueing_lock, lock FROM procrastinate_jobs "
            "WHERE args->>'tenant_id' = %s ORDER BY id",
            tenant,
        )
        assert rows == [
            ("costmap", f"costmap-cost:{connection}", f"costmap:{connection}"),
            ("costmap", f"costmap-alb:{connection}", f"costmap:{connection}"),
        ]
    finally:
        owner_sql("DELETE FROM procrastinate_jobs WHERE args->>'tenant_id' = %s", tenant)


def test_tasks_registered(app) -> None:  # type: ignore[no-untyped-def]
    from cloudoptics.costmap import jobs
    from cloudoptics.platform.jobs import task_timeout

    for name in (jobs.COST_TASK, jobs.ALB_TASK):
        task = registered(name)
        assert task.queue == "costmap"
        assert task.retry_strategy is not None and task.retry_strategy.max_attempts == 1
        assert task_timeout(name) == 10 * 60


# Viewer currency -------------------------------------------------------------------------------


async def rate_of(tenant: uuid.UUID, currency: str, by_day: dict[date, Decimal]) -> Any:
    async with get_sessionmaker()() as session, session.begin():
        await scope(session, tenant_id=tenant)
        return await costs.period_rate(session, currency, by_day)


def manual_rate(owner_sql, currency: str, day: date, rate: str) -> None:  # type: ignore[no-untyped-def]
    owner_sql(
        "INSERT INTO fx_rate (id, currency, rate_date, basis, rate, source, entered_by) "
        "VALUES (gen_random_uuid(), %s, %s, 'official', %s, 'manual', "
        "(SELECT id FROM app_user ORDER BY created_at LIMIT 1))",
        currency,
        day,
        rate,
    )


async def test_period_rate_weighted_by_daily_spend(client: AsyncClient, login, owner_sql) -> None:  # type: ignore[no-untyped-def]
    tenant, _, _ = await mapped(client, login, owner_sql)
    try:
        manual_rate(owner_sql, "XQA", date(2026, 11, 1), "1000")
        manual_rate(owner_sql, "XQA", date(2026, 11, 2), "1600")
        got = await rate_of(
            tenant, "XQA", {date(2026, 11, 1): Decimal(1), date(2026, 11, 2): Decimal(3)}
        )
        assert got.currency == "XQA" and got.rate == Decimal(1450) and got.estimated is False
        # A day carried forward from an earlier rate is an estimate.
        got = await rate_of(tenant, "XQA", {date(2026, 11, 4): Decimal(1)})
        assert got.rate == Decimal(1600) and got.estimated is True
    finally:
        owner_sql("DELETE FROM fx_rate WHERE currency = 'XQA'")


async def test_period_rate_none_when_a_day_has_no_rate(
    client: AsyncClient, login, owner_sql
) -> None:  # type: ignore[no-untyped-def]
    tenant, _, _ = await mapped(client, login, owner_sql)
    try:
        manual_rate(owner_sql, "XQB", date(2026, 11, 1), "1000")
        days = {date(2026, 11, 1): Decimal(1), date(2026, 11, 20): Decimal(1)}  # > 5 days later
        assert await rate_of(tenant, "XQB", days) is None
        # A day without spend needs no rate.
        days = {date(2026, 11, 1): Decimal(1), date(2026, 11, 20): Decimal("0.001")}
        assert (await rate_of(tenant, "XQB", days)).rate == Decimal(1000)
    finally:
        owner_sql("DELETE FROM fx_rate WHERE currency = 'XQB'")


async def test_period_rate_usd_is_one(client: AsyncClient, login, owner_sql) -> None:  # type: ignore[no-untyped-def]
    tenant, _, _ = await mapped(client, login, owner_sql)
    got = await rate_of(tenant, "USD", {date(2026, 11, 1): Decimal(5)})
    assert (got.currency, got.rate, got.estimated) == ("USD", Decimal(1), False)


# Scale (S30) ----------------------------------------------------------------------------------


async def test_compute_costs_5000_nodes_200k_lines_under_budget(
    client: AsyncClient, login, owner_sql
) -> None:  # type: ignore[no-untyped-def]
    """S30: 5,000 nodes and 200,000 bill lines cost in under 5 s (CI)."""
    tenant, connection, _ = await mapped(client, login, owner_sql)
    nodes = clones(67)
    assert len(nodes) >= 5000
    snap = await stored(tenant, connection, "messy", nodes)
    assert await build.derive_snapshot(tenant, snap) == "built"
    ids = sorted({(n.account_id, n.native_id) for n in nodes if not n.native_id.startswith("arn:")})
    # 200,000 distinct (resource, usage type) lines over the period, plus the daily totals.
    per = -(-200_000 // len(ids))
    owner_sql(
        "INSERT INTO cost_resource_daily (tenant_id, connection_id, provider, usage_date, "
        "billing_period, provider_account_id, service_code, region_id, usage_type, resource_id, "
        "effective_cost_usd, usage_quantity) SELECT %s, %s, 'aws', '2026-11-10', '2026-11-01', "
        "a, 'AmazonEC2', 'us-east-1', 'USE1-BoxUsage:t' || u, r, 0.01, 1 "
        "FROM unnest(%s::text[], %s::text[]) AS x(a, r), generate_series(1, %s) AS u",
        str(tenant),
        str(connection),
        [a for a, _ in ids],
        [r for _, r in ids],
        per,
    )
    cost_daily_rows(owner_sql, tenant, connection, date(2026, 11, 1), date(2026, 11, 30), "100")
    [(lines,)] = owner_sql(
        "SELECT count(*) FROM cost_resource_daily WHERE connection_id = %s", str(connection)
    )
    assert lines >= 200_000
    # Planner statistics as autovacuum keeps them in production (earlier tests leave the
    # shared test tables analysed while tiny).
    for table in ("cost_daily", "cost_resource_daily", "map_node", "map_edge", "map_membership"):
        owner_sql(f"ANALYZE {table}")
    started = time.perf_counter()
    # One run (inline jobs would follow it with the request-count read and a second run).
    assert await costs.compute_costs(tenant, connection, read_requests=False) == "costed"
    elapsed = time.perf_counter() - started
    assert elapsed < 5, elapsed


def test_period_days() -> None:
    assert NOV.days == 29
    assert Period(date(2026, 11, 1), date(2026, 11, 1)).days == 1
