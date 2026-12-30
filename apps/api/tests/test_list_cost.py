# ruff: noqa: F811 - pytest fixtures imported from other test modules
"""List cost and Savings Plan / RI covered cost on the bill rows (ADR-024 A1, X9; S5b PR 2).

``cost_resource_daily`` and ``map_cost`` keep, beside the effective cost:

- ``list_cost_usd``: Σ FOCUS ``ListCost`` (CUR 2.0 ``pricing_public_on_demand_cost``, "The total
  cost for the line item based on public On-Demand Instance rates", table-dictionary-cur2-
  pricing.html, read 20 Dec 2026). Null when no row of the group has it (the ``ListCost_count``
  rule ``cost_daily`` already follows);
- ``sp_effective_usd`` / ``ri_effective_usd``: Σ ``EffectiveCost`` by ``CommitmentDiscountType``
  (FOCUS 1.2: "MUST NOT be null when a charge is related to a commitment discount", read
  20 Dec 2026). ADR-024 §4.6's utilisation check reads it.

The grouping keys do not change, so no row count and no effective total changes.
"""

from __future__ import annotations

import dataclasses
import hashlib
import uuid
from datetime import date
from decimal import Decimal
from typing import Any

import costmap_accounts
import pyarrow as pa
import pyarrow.compute as pc
import pytest
from costmap_bills import ACCOUNT, bill, res, three_tier_resources
from httpx import AsyncClient
from test_costmap_costjoin import ADMIN_API, _container_bill
from test_costmap_costs import WEB1, costed, store_bill
from test_data_deletion import account_id, connection, workspace
from test_ingestion import SEPT, bucket, connected, ingest  # noqa: F401 - fixture
from test_ingestion_split import aggregate
from test_reconcile import FakeCostExplorer, aws  # noqa: F401 - fixture
from test_reload import allow_again, reload_bills

from cloudoptics.costmap import costs
from cloudoptics.costmap.costjoin import BillLine, _scale, join
from cloudoptics.ingestion.aggregate import DailyAggregator
from cur_fixture import generate, write_export

A = ACCOUNT[0]
DAY = date(2026, 11, 3)
SP_ARN = "arn:aws:savingsplans::111111111111:savingsplan/0f0e0d0c-demo-compute-sp"


def _table(rows: list[dict[str, Any]]) -> pa.Table:
    """The columns ``_update_resources`` reads, as ``DailyAggregator.update`` hands them over."""
    base = {
        "ChargeDate": DAY,
        "SubAccountId": A,
        "x_ServiceCode": "AmazonEC2",
        "RegionId": "us-east-1",
        "x_UsageType": "USE1-BoxUsage:m5.large",
        "ResourceId": "i-0listcost00000001",
        "_tag_hash": None,
        "ChargeCategory": "Usage",
        "EffectiveCost": 0.0,
        "ConsumedQuantity": 1.0,
        "ListCost": None,
        "CommitmentDiscountId": None,
        "CommitmentDiscountType": None,
        "x_CapacityReservationStatus": None,
        "x_CapacityReservationType": None,
    }
    full = [base | r for r in rows]
    schema = pa.schema(
        [
            ("ChargeDate", pa.date32()),
            ("SubAccountId", pa.string()),
            ("x_ServiceCode", pa.string()),
            ("RegionId", pa.string()),
            ("x_UsageType", pa.string()),
            ("ResourceId", pa.string()),
            ("_tag_hash", pa.binary()),
            ("ChargeCategory", pa.string()),
            ("EffectiveCost", pa.float64()),
            ("ConsumedQuantity", pa.float64()),
            ("ListCost", pa.float64()),
            ("CommitmentDiscountId", pa.string()),
            ("CommitmentDiscountType", pa.string()),
            ("x_CapacityReservationStatus", pa.string()),
            ("x_CapacityReservationType", pa.string()),
        ]
    )
    return pa.Table.from_pylist(full, schema=schema)


def test_update_resources_sums_list_and_commitment() -> None:
    """Review I2: the resource path itself sums the two (``SUM_COLUMNS`` feeds only
    ``cost_daily``)."""
    agg = DailyAggregator()
    agg._update_resources(
        _table(
            [
                {
                    "EffectiveCost": 0.0691,
                    "ListCost": 0.096,
                    "CommitmentDiscountId": SP_ARN,
                    "CommitmentDiscountType": "Savings Plan",
                },
                {"EffectiveCost": 0.096, "ListCost": 0.096},
            ]
        )
    )
    [row] = agg.resource_rows()
    assert row.effective_cost == Decimal("0.165100")
    assert row.list_cost == Decimal("0.192000")
    assert row.sp_effective == Decimal("0.069100")
    assert row.usage_quantity == Decimal("2.000000")


def test_list_cost_null_when_no_row_has_it() -> None:
    agg = DailyAggregator()
    agg._update_resources(_table([{"EffectiveCost": 1.0}, {"EffectiveCost": 2.0}]))
    [row] = agg.resource_rows()
    assert row.list_cost is None
    assert row.effective_cost == Decimal("3.000000")
    # Review I2: a partial sum would pass for the whole. A row with a list cost added later
    # (another batch) leaves the resource-day null: couldn't check, not 1.5.
    agg._update_resources(_table([{"EffectiveCost": 1.0, "ListCost": 1.5}]))
    [row] = agg.resource_rows()
    assert row.list_cost is None


def test_mixed_lines_in_one_resource_day_have_no_list_cost() -> None:
    """Review I2: one batch, one resource-day, one line with a list cost and one without."""
    agg = DailyAggregator()
    agg._update_resources(_table([{"EffectiveCost": 1.0, "ListCost": 1.5}, {"EffectiveCost": 2.0}]))
    [row] = agg.resource_rows()
    assert row.list_cost is None
    assert row.effective_cost == Decimal("3.000000")
    complete = DailyAggregator()
    complete._update_resources(_table([{"ListCost": 1.5}]))
    complete._update_resources(_table([{"ListCost": 0.5}]))
    assert complete.resource_rows()[0].list_cost == Decimal("2.000000")


def test_join_list_cost_null_when_any_line_lacks_it() -> None:
    """Review I2: two bill lines on one node row, one without list or commitment cost (a day
    loaded before 0062): the row's list and commitment cost are null, never the partial sum."""
    messy = costmap_accounts.load("messy")
    paid = _free_tier_line(cost_usd=Decimal(2), list_usd=Decimal(3), sp_usd=Decimal(1))
    old = _free_tier_line(cost_usd=Decimal(2), list_usd=None, sp_usd=None)
    for lines in ([paid, old], [old, paid]):
        [row] = join(messy, lines, []).node_costs
        assert (row.cost_usd, row.list_usd, row.sp_usd) == (Decimal(4), None, None)
    [row] = join(messy, [paid, paid], []).node_costs
    assert (row.list_usd, row.sp_usd) == (Decimal(6), Decimal(2))


async def test_map_cost_list_null_when_a_day_lacks_it(
    client: AsyncClient, login, owner_sql
) -> None:  # type: ignore[no-untyped-def]
    """Review I2: over the cost period, one day of a resource has no list cost (loaded before
    0062): the map row's list and commitment cost are null."""
    tenant, connection, snap = await costed(
        client, login, owner_sql, "three_tier", bill(three_tier_resources())
    )
    owner_sql(
        "UPDATE cost_resource_daily SET list_cost_usd = NULL, sp_effective_usd = NULL, "
        "ri_effective_usd = NULL "
        "WHERE connection_id = %s AND resource_id = 'i-0a3tweb00000000001' "
        "AND usage_date = '2026-11-05'",
        str(connection),
    )
    assert await costs.compute_costs(tenant, connection) == "costed"
    rows = owner_sql(
        "SELECT usage_type_group, list_cost_usd, sp_effective_usd FROM map_cost "
        "WHERE snapshot_id = %s AND node_id = %s ORDER BY 1",
        str(snap),
        WEB1,
    )
    assert rows == [("compute", None, None), ("data_transfer", None, None)]
    vol = owner_sql(
        "SELECT list_cost_usd FROM map_cost WHERE snapshot_id = %s AND node_id = %s",
        str(snap),
        WEB1.replace("i-0a3tweb00000000001", "vol-0a3tweb0000000001"),
    )
    assert vol == [(Decimal("0.25") * 29,)]


def test_sp_effective_only_covered_rows() -> None:
    """One Savings Plan covered row and one on-demand row of the same resource and day: only
    the covered row's effective cost is commitment cost. Through ``normalise`` the fixture's
    covered usage is 72% of on demand and its negation row carries the ARN with cost 0."""
    agg = DailyAggregator()
    agg._update_resources(
        _table(
            [
                {
                    "EffectiveCost": 0.5,
                    "ListCost": 0.7,
                    "CommitmentDiscountId": SP_ARN,
                    "CommitmentDiscountType": "Savings Plan",
                },
                {"EffectiveCost": 0.7, "ListCost": 0.7},
            ]
        )
    )
    [row] = agg.resource_rows()
    assert row.sp_effective == Decimal("0.500000")

    covered = dataclasses.replace(
        res("web-1", "AmazonEC2", "USE1-BoxUsage:t3.medium", "i-0a3tweb00000000001", 1.0),
        sp_covered=True,
    )
    plain = res("web-2", "AmazonEC2", "USE1-BoxUsage:t3.medium", "i-0a3tweb00000000002", 1.0)
    rows = {r.resource_id: r for r in bill([covered, plain]).agg.resource_rows()}
    assert rows["i-0a3tweb00000000001"].sp_effective == Decimal("0.720000")
    assert rows["i-0a3tweb00000000001"].list_cost == Decimal("1.000000")
    assert rows["i-0a3tweb00000000002"].sp_effective == Decimal(0)
    assert rows["i-0a3tweb00000000002"].list_cost == Decimal("1.000000")


async def test_list_cost_summed_per_resource_day(client: AsyncClient, login, owner_sql) -> None:  # type: ignore[no-untyped-def]
    """End to end through ingestion: one resource billed under two usage types gives one
    ``cost_resource_daily`` row per usage type and day, with its list and commitment cost."""
    tenant, headers = await workspace(client, login, "List Cost Ltd")
    conn = await connection(client, tenant, headers, account_id())
    covered = dataclasses.replace(
        res("web-1", "AmazonEC2", "USE1-BoxUsage:t3.medium", "i-0a3tweb00000000001", 1.0),
        sp_covered=True,
    )
    dt = res("dt", "AmazonEC2", "USE1-DataTransfer-Regional-Bytes", "i-0a3tweb00000000001", 0.03)
    b = bill([covered, dt])
    await store_bill(uuid.UUID(tenant), uuid.UUID(conn), b)
    rows = owner_sql(
        "SELECT usage_type, effective_cost_usd, list_cost_usd, sp_effective_usd "
        "FROM cost_resource_daily WHERE connection_id = %s AND usage_date = '2026-11-03' "
        "ORDER BY usage_type",
        conn,
    )
    assert rows == [
        ("USE1-BoxUsage:t3.medium", Decimal("0.72"), Decimal("1"), Decimal("0.72")),
        ("USE1-DataTransfer-Regional-Bytes", Decimal("0.03"), Decimal("0.03"), Decimal(0)),
    ]
    [(n,)] = owner_sql("SELECT count(*) FROM cost_resource_daily WHERE connection_id = %s", conn)
    assert n == len(b.agg.resource_rows())


async def test_map_cost_carries_list_and_commitment(client: AsyncClient, login, owner_sql) -> None:  # type: ignore[no-untyped-def]
    resources = [
        dataclasses.replace(r, sp_covered=True) if r.resource_id == "i-0a3tweb00000000001" else r
        for r in three_tier_resources()
        if r.scenario != "dt-id"
    ]
    _, _, snap = await costed(client, login, owner_sql, "three_tier", bill(resources))
    rows = owner_sql(
        "SELECT usage_type_group, cost_usd, list_cost_usd, sp_effective_usd "
        "FROM map_cost WHERE snapshot_id = %s AND node_id = %s",
        str(snap),
        WEB1,
    )
    days = Decimal(29)
    assert rows == [("compute", Decimal("0.72") * days, days, Decimal("0.72") * days)]
    # Bill lines for a resource the map does not hold carry theirs too.
    [gone] = owner_sql(
        "SELECT cost_usd, list_cost_usd, sp_effective_usd FROM map_cost "
        "WHERE snapshot_id = %s AND bucket = 'costed_not_discovered' AND resource_id = %s",
        str(snap),
        "i-0gone000000000001",
    )
    assert gone == (Decimal(2) * days, Decimal(2) * days, Decimal(0))
    # Rows that are not bill lines (data transfer with no resource id, costs with no
    # resource) have neither: null, never a guess.
    assert owner_sql(
        "SELECT DISTINCT list_cost_usd, sp_effective_usd FROM map_cost "
        "WHERE snapshot_id = %s AND bucket IN ('region_unattributed', 'no_resource')",
        str(snap),
    ) == [(None, None)]


def test_container_split_moves_list_and_commitment_with_the_cost() -> None:
    """An AWS container split moves part of an instance's cost to a service. The list and
    commitment cost move in the same proportion, scaled once so the instance's totals are
    kept to the micro-dollar; the moved row is dropped only when its own cost is 0."""
    messy = costmap_accounts.load("messy")
    b = _container_bill()
    web = f"{A}:us-east-1:i-0c0mweb0000000001"
    lines = b.lines()
    before = join(messy, lines, [])
    after = join(messy, lines, b.splits())

    def total(result: Any, node: str, field: str) -> Decimal:
        return sum(
            (getattr(c, field) or Decimal(0) for c in result.node_costs if c.node_id == node),
            Decimal(0),
        )

    for field in ("cost_usd", "list_usd", "sp_usd"):
        assert total(after, web, field) + total(after, ADMIN_API, field) == total(
            before, web, field
        ), field
    moved = total(after, ADMIN_API, "cost_usd")
    assert moved > 0
    # Same proportion as the cost (the fixture bills at list: rate 1, no discount).
    assert total(after, ADMIN_API, "list_usd") == moved
    assert all(c.list_usd is not None for c in after.node_costs)


async def test_reload_of_pre_change_month_is_reloaded(
    client: AsyncClient, login, owner_sql, bucket, aws
) -> None:  # type: ignore[no-untyped-def]
    """A month loaded before 0062 has null list and commitment cost on every resource row: a
    reload stores it again (``reloaded``, not ``unchanged``), so owner action O12 fills it."""
    aws.clients["ce"] = FakeCostExplorer({})
    tenant, conn, headers = await connected(client, login, owner_sql)
    write_export(generate(SEPT), bucket / "cloudoptics")
    await ingest(client, tenant, conn, headers)
    owner_sql(
        "UPDATE cost_resource_daily SET list_cost_usd = NULL, sp_effective_usd = NULL, "
        "ri_effective_usd = NULL "
        "WHERE connection_id = %s",
        conn,
    )
    body = await reload_bills(client, tenant, conn, headers, "2026-09")
    assert [p["outcome"] for p in body["periods"]] == ["reloaded"]
    [(missing, filled)] = owner_sql(
        "SELECT count(*) FILTER (WHERE list_cost_usd IS NULL OR sp_effective_usd IS NULL "
        "OR ri_effective_usd IS NULL), count(*) FROM cost_resource_daily WHERE connection_id = %s",
        conn,
    )
    assert missing == 0 and filled > 0
    # A second reload of the same version finds nothing new.
    allow_again(owner_sql, conn)
    body = await reload_bills(client, tenant, conn, headers, "2026-09")
    assert [p["outcome"] for p in body["periods"]] == ["unchanged"]


# The fixture bills' resource and daily rows, projected on the fields that existed before
# 0062, on main at bf8c8d0 (before this change): no row and no effective cost may move.
# bf8c8d0: 66198a33...a6dd9. Mapping cur2-focus-2 (review #227 round 2 N8) moved one field on
# purpose: a SavingsPlanNegation line is no usage, so the Savings-Plan-covered instance
# i-0prodweb000000001 is 24 hours a day, not 48: 60 rows moved in usage quantity only (its 30
# resource rows and the 30 daily AFS1-BoxUsage:m5.xlarge rows). No row count, no billed,
# effective or list cost and no split row moved. FIXTURE-SP (the fixture's negations in AWS's
# shape: negative usage, no resource ID) moved nothing: the 48 was the old fixture's positive
# negation read as usage; on the new fixture cur2-focus-1 would read 0 hours, as on AWS's bills.
BEFORE_DIGEST = "ade88d159a35280e2c1a9935c5b93544be8b8e64ca405988d080d894c15b1d8a"


def test_existing_totals_unchanged() -> None:
    def proj(agg: DailyAggregator) -> Any:
        return (
            [
                (r.usage_date, r.account_id, r.service_code, r.region_id, r.usage_type,
                 r.resource_id, r.tag_set_hash, r.effective_cost, r.usage_quantity)
                for r in agg.resource_rows()
            ],
            [
                (r.usage_date, r.account_id, r.service_code, r.usage_type, r.charge_category,
                 r.tag_set_hash, r.effective_cost, r.billed_cost, r.list_cost)
                for r in agg.finish()
            ],
        )  # fmt: skip

    aggs = [
        aggregate(generate(SEPT).table),
        aggregate(generate(SEPT, split=True).table),
        bill(three_tier_resources()).agg,
        _container_bill().agg,
    ]
    digest = hashlib.sha256(repr([proj(a) for a in aggs]).encode()).hexdigest()
    assert digest == BEFORE_DIGEST


def _free_tier_line(**changes: Any) -> BillLine:
    line = BillLine(
        account_id=A,
        region="us-east-1",
        service_code="AmazonEC2",
        usage_type="USE1-BoxUsage:m5.large",
        resource_id="i-0c0mweb0000000001",
        cost_usd=Decimal(0),
        tags={},
        list_usd=Decimal("7.3"),
        sp_usd=Decimal(0),
    )
    return dataclasses.replace(line, **changes)


def test_free_tier_row_keeps_its_list_cost() -> None:
    """Review I1: free-tier usage costs 0 but has a list cost (CUR 2.0 shows the highest
    tier's equivalent in pricing_public_on_demand_cost). The row stays so the gate's list
    total holds it; a row with neither cost, list nor commitment is still dropped."""
    messy = costmap_accounts.load("messy")
    web = f"{A}:us-east-1:i-0c0mweb0000000001"
    result = join(messy, [_free_tier_line()], [])
    [row] = result.node_costs
    assert (row.node_id, row.cost_usd, row.list_usd) == (web, Decimal(0), Decimal("7.3"))
    empty = _free_tier_line(list_usd=Decimal(0))
    assert join(messy, [empty], []).node_costs == ()


def test_free_tier_row_keeps_its_list_cost_with_container_splits() -> None:
    """With splits on a parent that billed 0, the moves clamp to 0 and are dropped; the list
    cost stays on the instance instead of vanishing."""
    messy = costmap_accounts.load("messy")
    web = f"{A}:us-east-1:i-0c0mweb0000000001"
    result = join(messy, [_free_tier_line()], _container_bill().splits())
    assert result.stats.clamped == 1
    listed = sum((c.list_usd or Decimal(0) for c in result.node_costs), Decimal(0))
    assert listed == Decimal("7.3")
    assert [c.node_id for c in result.node_costs if c.list_usd] == [web]
    assert all(c.cost_usd == 0 for c in result.node_costs)


RI_ARN = "arn:aws:ec2:us-east-1:111122223333:reserved-instances/0a1b2c3d-ri"


def test_savings_plan_and_ri_cost_kept_apart() -> None:
    """Review I3: ADR-024 §4.6 carries a Savings Plan and an RI to different targets (Task 17's
    portability table), so their covered cost is kept apart, never mixed."""
    agg = DailyAggregator()
    agg._update_resources(
        _table(
            [
                {
                    "EffectiveCost": 0.5,
                    "ListCost": 0.7,
                    "CommitmentDiscountId": SP_ARN,
                    "CommitmentDiscountType": "Savings Plan",
                },
                {
                    "EffectiveCost": 0.4,
                    "ListCost": 0.7,
                    "CommitmentDiscountId": RI_ARN,
                    "CommitmentDiscountType": "Reservation",
                },
                {"EffectiveCost": 0.7, "ListCost": 0.7},
            ]
        )
    )
    [row] = agg.resource_rows()
    assert (row.sp_effective, row.ri_effective) == (Decimal("0.500000"), Decimal("0.400000"))
    assert row.effective_cost == Decimal("1.600000")


def test_ri_covered_cur_line_is_ri_cost() -> None:
    """Through ``normalise``: a CUR 2.0 DiscountedUsage line with a reservation ARN carries its
    ``reservation_effective_cost`` as RI cost (table-dictionary-cur2-reservation.html)."""
    table = generate(
        SEPT,
        resources=[res("ri", "AmazonEC2", "USE1-BoxUsage:m5.large", "i-0ri0000000000001", 2.0)],
        tasks=(),
        nats=(),
    ).table
    usage = pc.equal(table["line_item_line_item_type"], "Usage")
    n = table.num_rows
    table = table.set_column(
        table.schema.get_field_index("line_item_line_item_type"),
        "line_item_line_item_type",
        pc.if_else(usage, pa.scalar("DiscountedUsage"), table["line_item_line_item_type"]),
    )
    table = table.append_column(
        "reservation_reservation_a_r_n",
        pc.if_else(usage, pa.scalar(RI_ARN), pa.scalar("")),
    ).append_column("reservation_effective_cost", pa.array([1.25] * n, pa.float64()))
    rows = [r for r in aggregate(table).resource_rows() if r.resource_id == "i-0ri0000000000001"]
    assert rows and all(
        (r.effective_cost, r.ri_effective, r.sp_effective, r.list_cost)
        == (Decimal("1.250000"), Decimal("1.250000"), Decimal(0), Decimal("2.000000"))
        for r in rows
    )


def test_scale_is_largest_remainder_apportionment() -> None:
    """Review M2: Hamilton apportionment. Each part is its exact share rounded down to the
    micro-dollar, and the micro-dollars left go one each to the largest fractional remainders
    (first by position on a tie): every part is within 1 µ$ of its exact share, none goes
    negative, and the parts add up to the total exactly."""
    micro = Decimal("0.000001")
    # Ten equal parts of 15 µ$: 1.5 µ$ each. Rounding each half-even to 2 µ$ and putting the
    # -5 µ$ remainder on one part made it -3 µ$.
    parts = _scale([Decimal(1)] * 10, Decimal("0.000015"))
    assert sum(parts, Decimal(0)) == Decimal("0.000015")
    assert parts == [2 * micro] * 5 + [micro] * 5
    # Three equal parts of 2 µ$: the first two by position.
    assert _scale([Decimal(1)] * 3, 2 * micro) == [micro, micro, Decimal(0)]
    # Largest fractional remainder first: 7/12, 3/12, 2/12 of 10 µ$ = 5.83, 2.5, 1.67.
    assert _scale([Decimal(7), Decimal(3), Decimal(2)], 10 * micro) == [
        6 * micro,
        2 * micro,
        2 * micro,
    ]
    assert _scale([Decimal(0), Decimal(0)], Decimal(0)) == [Decimal(0), Decimal(0)]


def test_scale_never_loses_money_when_the_weights_sum_to_zero() -> None:
    """#159 re-review: weights summing to 0 with a non-zero total (a net-refund instance
    line, or +x and -x parts) used to return all zeros and lose the total. It is now spread
    evenly by the same rule; with no part to put it on, it fails loudly."""
    micro = Decimal("0.000001")
    assert _scale([Decimal(0), Decimal(0)], Decimal(5)) == [Decimal("2.5"), Decimal("2.5")]
    parts = _scale([Decimal(0)] * 3, Decimal("-0.000010"))
    assert sum(parts, Decimal(0)) == Decimal("-0.000010")
    assert max(parts) - min(parts) <= micro
    parts = _scale([Decimal(2), Decimal(-2)], Decimal("1.000001"))
    assert sum(parts, Decimal(0)) == Decimal("1.000001")
    with pytest.raises(ValueError, match="no part"):
        _scale([], Decimal(1))


WEB_C = f"{A}:us-east-1:i-0c0mweb0000000001"


def _parent(cost: str, list_usd: str | None, sp: str, ri: str = "0") -> BillLine:
    return _free_tier_line(
        cost_usd=Decimal(cost),
        list_usd=None if list_usd is None else Decimal(list_usd),
        sp_usd=Decimal(sp),
        ri_usd=Decimal(ri),
    )


def _rows(result: Any) -> dict[tuple[str, Any], Any]:
    return {
        (c.node_id, c.first_split_day): (c.cost_usd, c.list_usd, c.sp_usd, c.ri_usd)
        for c in result.node_costs
    }


def _conserved(result: Any, parent: BillLine) -> None:
    for i, want in enumerate((parent.cost_usd, parent.list_usd, parent.sp_usd, parent.ri_usd)):
        got = [v[i] for v in _rows(result).values()]
        if want is None:
            assert all(v is None for v in got), i
        else:
            assert sum(got, Decimal(0)) == want, i


def test_split_partial_move_of_sp_covered_parent_with_list_above_cost() -> None:
    """Review M1: list ≠ cost, a Savings Plan covered parent; the 72 moved of 144 take half of
    the list and SP cost."""
    messy = costmap_accounts.load("messy")
    parent = _parent("144", "200", "100", "4")
    result = join(messy, [parent], _container_bill().splits())
    rows = _rows(result)
    nov1 = date(2026, 11, 1)
    assert rows[(ADMIN_API, nov1)] == (Decimal(72), Decimal(100), Decimal(50), Decimal(2))
    assert rows[(WEB_C, None)] == (Decimal(72), Decimal(100), Decimal(50), Decimal(2))
    _conserved(result, parent)


def test_split_whole_parent_moves_and_clamped_move() -> None:
    """Review M1: the splits want the whole instance (0.5 + 0.25 + unused), and more than it
    billed (shares 0.9 and 0.4, clamped): every figure moves, the instance row goes."""
    messy = costmap_accounts.load("messy")
    parent = _parent("72", "90", "50")
    for shares, clamped in (((0.5, 0.25), 0), ((0.9, 0.4), 1)):
        result = join(messy, [parent], _container_bill(shares=shares).splits())
        assert result.stats.clamped == clamped
        rows = _rows(result)
        assert (WEB_C, None) not in rows
        assert rows[(ADMIN_API, date(2026, 11, 1))] == (
            Decimal(72),
            Decimal(90),
            Decimal(50),
            Decimal(0),
        )
        _conserved(result, parent)


def test_split_three_targets_share_a_micro_dollar_remainder() -> None:
    """Review M1: three equal moves share 2 µ$ of list cost: 1, 1 and 0 µ$ (by position), the
    total exact."""
    messy = costmap_accounts.load("messy")
    [split] = [s for s in _container_bill().splits() if s.kind == "container"][:1]
    splits = [
        dataclasses.replace(split, cost_usd=Decimal(1), first_day=date(2026, 11, d))
        for d in (1, 2, 3)
    ]
    parent = _parent("3", "0.000002", "3")
    result = join(messy, [parent], splits)
    rows = _rows(result)
    micro = Decimal("0.000001")
    assert [rows[(ADMIN_API, date(2026, 11, d))][1] for d in (1, 2, 3)] == [
        micro,
        micro,
        Decimal(0),
    ]
    assert [rows[(ADMIN_API, date(2026, 11, d))][2] for d in (1, 2, 3)] == [Decimal(1)] * 3
    _conserved(result, parent)


def test_split_parent_without_list_cost_passes_none_on() -> None:
    """Review M1: a parent whose list cost couldn't be checked: its moves can't be either."""
    messy = costmap_accounts.load("messy")
    parent = _parent("144", None, "100")
    result = join(messy, [parent], _container_bill().splits())
    rows = _rows(result)
    assert rows[(ADMIN_API, date(2026, 11, 1))] == (Decimal(72), None, Decimal(50), Decimal(0))
    assert rows[(WEB_C, None)] == (Decimal(72), None, Decimal(50), Decimal(0))
    _conserved(result, parent)


async def test_inline_reload_recosts_a_mapped_connection(
    client: AsyncClient, login, owner_sql, monkeypatch
) -> None:  # type: ignore[no-untyped-def]
    """Review M4: after the O12 reload the map is costed again at once, so map_cost gets the
    list, SP and RI cost without waiting for the hourly sweep. Map off: no cost run."""
    from test_costmap_discovery import mapped

    import cloudoptics.analysis.engine as engine
    import cloudoptics.providers as providers
    from cloudoptics.ingestion import reload as reload_module

    async def nothing(*_: Any, **__: Any) -> None:
        return None

    calls: list[tuple[uuid.UUID, uuid.UUID]] = []

    async def compute(tenant_id: uuid.UUID, connection_id: uuid.UUID, **_: Any) -> str:
        calls.append((tenant_id, connection_id))
        return "costed"

    monkeypatch.setattr(providers, "capability_for", nothing)
    monkeypatch.setattr(engine, "run_analysis", nothing)
    monkeypatch.setattr(costs, "compute_costs", compute)
    tenant, connection, _ = await mapped(client, login, owner_sql)
    off, off_connection, _ = await mapped(client, login, owner_sql)
    owner_sql("UPDATE cloud_connection SET map_access = 'off' WHERE id = %s", str(off_connection))
    for t, c in ((tenant, connection), (off, off_connection)):
        await reload_module.after_reload_inline(t, c, [date(2026, 11, 1)])
    assert calls == [(tenant, connection)]


async def test_queued_reload_defers_a_cost_run(
    app, client: AsyncClient, login, owner_sql, monkeypatch
) -> None:  # type: ignore[no-untyped-def]
    """Review M4, queue mode: a reload that stored a month queues costmap.cost (through
    ``_after_new_bills``) for a mapped connection."""
    from test_costmap_discovery import mapped, registered

    from cloudoptics.costmap import jobs as costmap_jobs
    from cloudoptics.ingestion import jobs as ingestion_jobs
    from cloudoptics.ingestion.reload import PeriodResult, ReloadResult

    class Source:
        async def reload(self, *_: Any) -> ReloadResult:
            return ReloadResult(
                "succeeded", periods=[PeriodResult(date(2026, 11, 1), "reloaded", "v2")]
            )

    async def source(*_: Any) -> Source:
        return Source()

    monkeypatch.setattr(costmap_jobs, "COST_TASK", registered(costmap_jobs.COST_TASK).name)
    monkeypatch.setattr(ingestion_jobs, "capability_for", source)
    tenant, connection, _ = await mapped(client, login, owner_sql)
    try:
        assert await ingestion_jobs.reload(str(tenant), str(connection), "2026-11") == "succeeded"
        rows = owner_sql(
            "SELECT args->>'connection_id' FROM procrastinate_jobs "
            "WHERE task_name LIKE %s AND args->>'tenant_id' = %s",
            "%costmap.cost",
            str(tenant),
        )
        assert rows == [(str(connection),)]
    finally:
        owner_sql("DELETE FROM procrastinate_jobs WHERE args->>'tenant_id' = %s", str(tenant))


async def test_a_failed_cost_after_reload_does_not_stop_the_reload(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """#159 re-review: the inline reload costs the map before run_analysis; a costing error
    is logged with ids and the exception type only (S13) and the reload goes on."""
    import uuid

    from cloudoptics.costmap import jobs

    async def on(*_: object) -> bool:
        return True

    async def boom(*_: object) -> str:
        raise RuntimeError("secret-customer-detail")

    monkeypatch.setattr(jobs, "_map_on", on)
    monkeypatch.setattr(costs, "compute_costs", boom)
    connection = uuid.uuid4()
    assert await jobs.cost_after_reload_inline(uuid.uuid4(), connection) == "failed"
    assert str(connection) in caplog.text and "RuntimeError" in caplog.text
    assert "secret-customer-detail" not in caplog.text
