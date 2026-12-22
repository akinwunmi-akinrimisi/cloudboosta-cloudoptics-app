"""The price check's bill lines read through the node join (plan Task 14, review I1).

The three-tier fixture account is ingested by the real CUR fixture and pipeline, built and costed;
``priced_lines`` must then give, per node and usage type, the same sums as a direct count of the
resources' ``cost_resource_daily`` rows, once each (``map_cost`` holds one row per usage group of
a resource, so a plain join would count an instance's lines twice)."""

from __future__ import annotations

import uuid
from decimal import Decimal

from costmap_bills import bill, three_tier_resources
from httpx import AsyncClient
from test_costmap_cost_routes import workspace

from cloudoptics.costmap import deploy_jobs
from cloudoptics.platform.db import get_sessionmaker, scope

WEB1 = "i-0a3tweb00000000001"
VOL1 = "vol-0a3tweb0000000001"


async def test_price_check_reads_resource_day_rows_through_node_join(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql
) -> None:
    w = await workspace(client, login, owner_sql, "three_tier", bill(three_tier_resources()))
    nodes = dict(
        owner_sql(
            "SELECT DISTINCT resource_id, node_id FROM map_cost WHERE snapshot_id = %s "
            "AND bucket = 'node' AND resource_id = ANY(%s)",
            str(w.snapshot),
            [WEB1, VOL1],
        )
    )
    assert set(nodes) == {WEB1, VOL1}
    groups = owner_sql(
        "SELECT count(DISTINCT usage_type_group) FROM map_cost WHERE snapshot_id = %s "
        "AND resource_id = %s",
        str(w.snapshot),
        WEB1,
    )
    assert groups[0][0] >= 2  # compute and data transfer: the join must not double them
    [(start, through)] = owner_sql(
        "SELECT lower(cost_period), upper(cost_period) - 1 FROM map_snapshot WHERE id = %s",
        str(w.snapshot),
    )
    async with get_sessionmaker()() as db, db.begin():
        await scope(db, tenant_id=uuid.UUID(w.tenant))
        lines = await deploy_jobs.priced_lines(
            db,
            tenant_id=uuid.UUID(w.tenant),
            connection_id=uuid.UUID(w.connection),
            snapshot_id=w.snapshot,
            nodes=[nodes[WEB1], nodes[VOL1]],
            start=start,
            through=through,
        )
    hand = owner_sql(
        "SELECT resource_id, usage_type, sum(usage_quantity), sum(list_cost_usd), "
        "count(list_cost_usd) = count(*) FROM cost_resource_daily WHERE connection_id = %s "
        "AND resource_id = ANY(%s) AND usage_date BETWEEN %s AND %s "
        "GROUP BY resource_id, usage_type",
        w.connection,
        [WEB1, VOL1],
        start,
        through,
    )
    want = {
        (nodes[rid], usage): (Decimal(qty), None if not whole else Decimal(lst), whole)
        for rid, usage, qty, lst, whole in hand
    }
    got = {
        (x.node_id, x.usage_type): (x.usage_quantity, x.list_cost_usd, x.list_complete)
        for x in lines
    }
    assert got == want
    assert len({x.node_id for x in lines}) == 2
    assert len({x.usage_type for x in lines}) == 3  # BoxUsage, data transfer, EBS
    # A node of another snapshot or connection reads nothing.
    async with get_sessionmaker()() as db, db.begin():
        await scope(db, tenant_id=uuid.UUID(w.tenant))
        none = await deploy_jobs.priced_lines(
            db,
            tenant_id=uuid.UUID(w.tenant),
            connection_id=uuid.uuid4(),
            snapshot_id=w.snapshot,
            nodes=[nodes[WEB1]],
            start=start,
            through=through,
        )
    assert none == []
