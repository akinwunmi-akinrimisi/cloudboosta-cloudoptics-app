"""AWS split cost allocation lines (cost map stage 3, Task 2; Review Focus 1).

Split lines are extra rows in the export: "The shared resource's own line item keeps its total
usage and cost, and additional line items show how the usage and cost are allocated", and in
the networking example "Adding them to the unblended cost total counts that cost twice"
(split-cost-allocation-data.html and example-split-cost-allocation-data-networking.html, read
16 Dec 2026). Ingestion keeps them out of ``cost_daily`` and ``cost_resource_daily`` and stores
them in ``cost_split_daily``.

The DB tests call ``service._store`` with an export loaded in memory, so they run on every
platform (the export-folder tests fail on Windows only; CI on Linux runs those).
"""

from __future__ import annotations

import hashlib
import uuid
from collections.abc import Callable
from dataclasses import astuple, dataclass
from datetime import date
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pyarrow as pa
import pyarrow.compute as pc
from httpx import AsyncClient
from test_data_deletion import account_id, connection, disconnect, workspace

from cloudoptics.ingestion import service
from cloudoptics.ingestion.aggregate import DailyAggregator, split_kind
from cloudoptics.ingestion.focus import MAPPING_VERSION, normalise
from cloudoptics.ingestion.pipeline import LoadedExport
from cloudoptics.ingestion.source import Manifest
from cloudoptics.platform.db import get_sessionmaker, scope
from cur_fixture import BillingPeriod, generate

Sql = Callable[..., list[tuple[Any, ...]]]
SEPT = BillingPeriod(2026, 9)


@dataclass(frozen=True)
class ResourceDailyCost:
    """``aggregate.ResourceDailyCost`` as it was at 882939b (its repr is in ``MAIN_DIGEST``)."""

    usage_date: date
    account_id: str
    service_code: str
    region_id: str | None
    usage_type: str
    resource_id: str
    tag_set_hash: bytes | None
    effective_cost: Decimal
    usage_quantity: Decimal


# finish() and resource_rows() of generate(SEPT), before split support: a mapping change for
# exports without split columns would change this digest. 882939b: c3143b33...61182 (mapping
# cur2-focus-1). cur2-focus-2 (review #227 round 2 N8) sets a SavingsPlanNegation line's usage
# amount and list cost to 0 (no usage, no list cost of its own): SEPT's 30 negation lines then
# add no hours to their usage type and no list cost, and every billed and effective cost is
# unchanged (the totals check below). FIXTURE-SP (negations in AWS's shape: negative usage, no
# resource ID) moved nothing here: under cur2-focus-2 a negation is no usage either way, and the
# covered instance's resource rows only lose a line of 0 usage, 0 effective and 0 list cost.
MAIN_DIGEST = "77e2798078fc7ee82934dde95d0b004525ef533c67660c73cfdfc38dbc074860"


def aggregate(table: pa.Table) -> DailyAggregator:
    agg = DailyAggregator()
    for batch in table.to_batches(max_chunksize=1000):
        agg.update(normalise(batch))
    return agg


def test_split_rows_do_not_change_daily_totals() -> None:
    plain = aggregate(generate(SEPT).table)
    split = aggregate(generate(SEPT, split=True).table)
    assert split.finish() == plain.finish()
    assert split.resource_rows() == plain.resource_rows()
    assert plain.split_rows() == []
    assert split.split_rows()


def test_a_split_row_with_its_own_cost_stays_in_the_totals() -> None:
    """Review of #148: only a split row with no cost of its own (UnblendedCost 0, as AWS writes
    them) leaves the totals. A split row that carries cost is a charge: it is counted in the
    daily and resource totals (and still stored as a split line), so nothing billed is lost."""
    table = generate(SEPT, split=True).table
    parents = table["split_line_item_parent_resource_id"].to_pylist()
    i = next(k for k, v in enumerate(parents) if v)
    costs = table["line_item_unblended_cost"].to_pylist()
    costs[i] = 2.5
    for name in ("line_item_unblended_cost", "line_item_net_unblended_cost"):
        idx = table.schema.get_field_index(name)
        table = table.set_column(idx, name, pa.array(costs, pa.float64()))
    plain = aggregate(generate(SEPT).table)
    agg = aggregate(table)

    def total(rows: Any) -> Decimal:
        return sum((Decimal(str(r.effective_cost)) for r in rows), Decimal(0))

    assert total(agg.finish()) - total(plain.finish()) == Decimal("2.5")
    assert len(agg.split_rows()) == len(aggregate(generate(SEPT, split=True).table).split_rows())


def test_split_rows_are_collected_with_kind() -> None:
    rows = aggregate(generate(SEPT, split=True).table).split_rows()
    kinds = {r.kind for r in rows}
    assert kinds == {"container", "networking"}
    container = [r for r in rows if r.kind == "container"]
    assert {r.parent_resource_id for r in container} == {"i-0devapi0000000001"}
    assert all(
        r.resource_id.startswith("arn:aws:ecs:af-south-1:333333333333:task/web/") for r in container
    )
    assert all(r.service_code == "AmazonECS" for r in container)
    networking = [r for r in rows if r.kind == "networking"]
    nat_arn = "arn:aws:ec2:af-south-1:222222222222:natgateway/nat-0busy00000000001"
    assert {r.parent_resource_id for r in networking} == {nat_arn}
    assert {r.resource_id for r in networking} == {
        "i-0prodweb000000001",
        "eni-0prodapp00000001",
        nat_arn,
    }
    # Every day of the month, sorted (date, account, parent, resource, usage type).
    keys = [
        (r.usage_date, r.account_id, r.parent_resource_id, r.resource_id, r.usage_type)
        for r in rows
    ]
    assert keys == sorted(keys)
    assert len({r.usage_date for r in rows}) == SEPT.days
    # Container split + unused over the tasks is the instance's billed cost per day.
    plain = aggregate(generate(SEPT).table).resource_rows()
    instance = {
        r.usage_date: r.effective_cost for r in plain if r.resource_id == "i-0devapi0000000001"
    }
    for day, cost in instance.items():
        moved = sum(
            (r.split_cost + r.unused_cost for r in container if r.usage_date == day), Decimal(0)
        )
        assert abs(moved - cost) <= Decimal("0.00002"), day
    # Tags reach the split rows (the join reads aws:ecs:serviceName).
    agg = aggregate(generate(SEPT, split=True).table)
    services = {
        agg.tag_sets[r.tag_set_hash].get("aws_ecs_service_name")
        for r in agg.split_rows()
        if r.kind == "container" and r.tag_set_hash
    }
    assert services == {"api", "worker"}


def test_split_kind() -> None:
    nat = "arn:aws:ec2:us-east-1:111122223333:natgateway/nat-1"
    assert split_kind(nat, "AmazonEC2") == "networking"
    assert split_kind("pcx-1", "AmazonVPC", "USE1-DataTransfer-Regional-Bytes") == "networking"
    assert split_kind("i-1", "AmazonEC2", "USE1-DataTransfer-Out-Bytes") == "networking"
    assert split_kind("i-1", "AmazonECS", "USE1-ECS-EC2-vCPU-Hours") == "container"
    assert split_kind("i-1", "AmazonEKS", "USE1-EKS-EC2-GB-Hours") == "container"
    assert split_kind("arn:aws:s3:::bucket/prefix", "AmazonS3") == "other"


def test_unused_cost_defaults_to_zero() -> None:
    table = generate(SEPT, split=True).table
    idx = table.schema.get_field_index("split_line_item_unused_cost")
    table = table.set_column(
        idx, "split_line_item_unused_cost", pa.nulls(table.num_rows, pa.float64())
    )
    rows = aggregate(table).split_rows()
    assert rows and all(r.unused_cost == Decimal(0) for r in rows)


def test_export_without_split_columns_is_unchanged() -> None:
    table = generate(SEPT).table
    assert not any(n.startswith("split_line_item") for n in table.schema.names)
    focus = normalise(table.to_batches()[0])
    for column in ("x_SplitParentResourceId", "x_SplitCost", "x_SplitUnusedCost"):
        assert focus[column].null_count == focus.num_rows
    agg = aggregate(table)
    # Migration 0062 added list and commitment cost to the resource rows (ADR-024 A1, X9): the
    # digest covers the fields that existed at 882939b, in their repr of then.
    then = [ResourceDailyCost(*astuple(r)[:9]) for r in agg.resource_rows()]
    digest = hashlib.sha256(repr((agg.finish(), then)).encode()).hexdigest()
    assert digest == MAIN_DIGEST
    assert MAPPING_VERSION == "cur2-focus-2"
    # The totals are still the invoice: unblended cost of every row.
    billed = sum(r.billed_cost for r in agg.finish())
    assert abs(float(billed) - pc.sum(table["line_item_unblended_cost"]).as_py()) < 0.01


def _loaded(split: bool, period: BillingPeriod = SEPT, version: str = "v1") -> LoadedExport:
    agg = aggregate(generate(period, split=split).table)
    manifest = Manifest(
        key=f"cloudoptics/metadata/{period.label}/m.json",
        billing_period=period.start.date(),
        export_version=version,
        data_keys=(),
        num_rows=None,
    )
    return LoadedExport(
        manifest,
        files=[],
        checks=[],
        rows=agg.finish(),
        resource_rows=agg.resource_rows(),
        split_rows=agg.split_rows(),
        tag_sets=agg.tag_sets,
        accounts={},
    )


async def _store(tenant: str, conn: str, loaded: LoadedExport) -> None:
    async with get_sessionmaker()() as session, session.begin():
        await scope(session, tenant_id=uuid.UUID(tenant))
        row = SimpleNamespace(
            id=uuid.UUID(conn), provider="aws", account_type="standalone", aws_account_id=None
        )
        await service._store(session, uuid.UUID(tenant), row, loaded)


def _totals(owner_sql: Sql, conn: str) -> tuple[Any, ...]:
    return owner_sql(
        "SELECT (SELECT sum(effective_cost_usd) FROM cost_daily WHERE connection_id = %s), "
        "(SELECT sum(effective_cost_usd) FROM cost_resource_daily WHERE connection_id = %s), "
        "(SELECT count(*) FROM cost_split_daily WHERE connection_id = %s)",
        conn,
        conn,
        conn,
    )[0]


async def test_ingest_writes_and_replaces_cost_split_daily(
    client: AsyncClient, login, owner_sql: Sql
) -> None:
    tenant, headers = await workspace(client, login, "Split Ltd")
    conn = await connection(client, tenant, headers, account_id())
    await _store(tenant, conn, _loaded(split=False))
    daily, resource, splits = _totals(owner_sql, conn)
    assert splits == 0

    await _store(tenant, conn, _loaded(split=True, version="v2"))
    assert _totals(owner_sql, conn) == (daily, resource, len(_loaded(split=True).split_rows))
    stored = owner_sql(
        "SELECT kind, parent_resource_id, split_cost_usd, unused_cost_usd, "
        "tag_set_hash IS NOT NULL FROM cost_split_daily "
        "WHERE connection_id = %s AND kind = 'container' LIMIT 1",
        conn,
    )
    assert stored[0][0] == "container" and stored[0][1] == "i-0devapi0000000001"
    assert stored[0][2] > 0 and stored[0][4] is True
    # Every split row's tag set is stored with the period's tags.
    assert owner_sql(
        "SELECT count(*) FROM cost_split_daily s WHERE connection_id = %s AND tag_set_hash "
        "IS NOT NULL AND NOT EXISTS (SELECT 1 FROM tag_set t WHERE t.tenant_id = s.tenant_id "
        "AND t.hash = s.tag_set_hash)",
        conn,
    ) == [(0,)]

    # A restatement without split data (the customer turned it off) replaces the period.
    await _store(tenant, conn, _loaded(split=False, version="v3"))
    assert _totals(owner_sql, conn) == (daily, resource, 0)
    # Another period is left alone.
    await _store(tenant, conn, _loaded(split=True, version="v4"))
    await _store(tenant, conn, _loaded(split=False, period=BillingPeriod(2026, 10)))
    assert _totals(owner_sql, conn)[2] == len(_loaded(split=True).split_rows)


async def test_split_daily_deleted_with_connection(
    client: AsyncClient, login, owner_sql: Sql
) -> None:
    tenant, headers = await workspace(client, login, "Split Gone Ltd")
    acct = account_id()
    conn = await connection(client, tenant, headers, acct)
    await _store(tenant, conn, _loaded(split=True))
    assert _totals(owner_sql, conn)[2] > 0
    await disconnect(client, tenant, headers, conn)
    r = await client.post(
        f"/v1/tenants/{tenant}/connections/{conn}/delete-data",
        json={"confirm": acct},
        headers=headers,
    )
    assert r.status_code == 200, r.text
    assert r.json()["verification"]["tables"]["cost_split_daily"]["after"] == 0
    assert owner_sql("SELECT count(*) FROM cost_split_daily WHERE connection_id = %s", conn) == [
        (0,)
    ]
