"""One "What we couldn't see" list for every map (cost map stage 4 Task 3; ADR-023 section 11,
AC7). The builder is pure; ``cost_facts`` reads a costed snapshot. The route test checks the
review screen uses the builder."""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from costmap_accounts import account
from costmap_bills import bill, three_tier_resources
from httpx import AsyncClient
from test_costmap_cost_routes import app_costs, member_group, workspace
from test_costmap_costs import messy_bill
from test_costmap_routes import COVERAGE

from cloudoptics.costmap import cost_routes, couldnt_see
from cloudoptics.costmap.couldnt_see import CostFacts, for_application
from cloudoptics.costmap.routes import couldnt_see as coverage_lines

FACTS = CostFacts(
    costed=True,
    days=29,
    not_discovered_count=3,
    not_discovered_usd=Decimal("58.000000"),
    data_transfer_not_tied_usd=Decimal("11.600000"),
    split_state="off",
    nat_estimates=("shop-nat-a",),
)
ALL_KINDS = {"lambda", "cloudfront", "sns_topic", "ecs_service", "ec2_instance"}

# The S1/S2 texts, byte for byte (the review screen and coverage card show them as they are).
S1_FIXED = {
    "Lambda VPC placement": "Not read, because these settings can hold secrets.",
    "CloudFront origins and API Gateway integrations": (
        "Not read, because these settings can hold secrets."
    ),
    "SNS subscribers": "Not offered, because subscribers can be personal data.",
    "Actual traffic between resources": (
        "Needs VPC Flow Logs, which Cloudoptics does not ask for yet."
    ),
}
S2_SUBNETS = ("Subnet types", "Couldn't check, because we could not read your route tables.")


def build(coverage: Any = None, **kw: Any) -> list[Any]:
    args: dict[str, Any] = {
        "kinds": ALL_KINDS,
        "subnets_unknown": True,
        "possible_uses": 2,
        "not_drawn": 4,
        "costs": FACTS,
    }
    args.update(kw)
    return for_application(COVERAGE if coverage is None else coverage, **args)


def test_lines_in_order_with_keys() -> None:
    lines = build()
    keys = [line.key for line in lines]
    assert keys == [
        "denied",
        "unchecked",
        "unchecked",
        "explorer",
        "accounts_no_role",
        "accounts_unreachable",
        "s3_other_regions",
        "uncovered",
        "uncovered",
        "subnets_unknown",
        "lambda_vpc",
        "origins",
        "sns",
        "traffic",
        "costed_not_discovered",
        "containers",
        "nat_estimate",
        "data_transfer",
        "possible_uses",
        "not_drawn",
    ], keys
    assert all(k in couldnt_see.KEYS for k in keys)


def test_traffic_line_always_present() -> None:
    lines = for_application(
        {}, kinds=(), subnets_unknown=False, possible_uses=0, not_drawn=0, costs=None
    )
    assert [line.key for line in lines] == ["traffic"]
    assert lines[0].item == "Actual traffic between resources"


def test_fixed_lines_only_for_kinds_present() -> None:
    keys = {line.key for line in build(kinds={"ec2_instance"})}
    assert not keys & {"lambda_vpc", "origins", "sns", "containers"}
    assert "origins" in {line.key for line in build(kinds={"apigw_http"})}
    assert "sns" in {line.key for line in build(kinds={"sns_topic"})}
    assert "lambda_vpc" in {line.key for line in build(kinds={"lambda"})}


def test_coverage_lines_kept_from_snapshot() -> None:
    lines = {line.item: line for line in build()}
    assert lines["EC2 (denied)"].key == "denied"
    assert lines["Accounts without the map role"].link == "map_role"
    # The snapshot's own fixed lines are not repeated: each item once.
    items = [line.item for line in build()]
    assert len(items) == len(set(items))


def test_cost_lines_with_amounts_and_links() -> None:
    lines = {line.key: line for line in build()}
    nd = lines["costed_not_discovered"]
    assert nd.item == "Costed resources not found on the map"
    assert nd.cost_usd == Decimal("58.000000")
    assert nd.detail.startswith("3 resources in the last 29 days")
    assert "whole account" in nd.detail
    assert "$" not in nd.detail  # money is in cost_usd, shown in the viewer's currency
    dt = lines["data_transfer"]
    assert (dt.item, dt.cost_usd) == ("Data transfer not tied to a resource", Decimal("11.600000"))
    assert "not shared out" in dt.detail
    assert lines["containers"].link == "split_data"
    nat = lines["nat_estimate"]
    assert nat.item == "NAT gateway traffic split is an estimate" and "shop-nat-a" in nat.detail
    assert lines["possible_uses"].detail.startswith("2 possible uses")
    assert lines["not_drawn"].detail.startswith("4 resources")


def test_container_line_only_when_split_not_on() -> None:
    on = CostFacts(**{**FACTS.__dict__, "split_state": "on"})
    assert "containers" not in {line.key for line in build(costs=on)}
    waiting = CostFacts(**{**FACTS.__dict__, "split_state": "waiting"})
    assert "containers" in {line.key for line in build(costs=waiting)}
    assert "containers" not in {line.key for line in build(kinds={"lambda"})}


def test_no_cost_lines_before_costing() -> None:
    keys = {line.key for line in build(costs=None)}
    assert not keys & {"costed_not_discovered", "containers", "nat_estimate", "data_transfer"}
    assert all(line.cost_usd is None for line in build(costs=None))


def test_existing_line_texts_unchanged() -> None:
    lines = {line.item: line.detail for line in build()}
    for item, detail in S1_FIXED.items():
        assert lines[item] == detail
    assert lines[S2_SUBNETS[0]] == S2_SUBNETS[1]
    # The coverage card keeps its lines and texts, now with keys.
    card = coverage_lines(COVERAGE)
    assert {c.item: c.detail for c in card if c.item in S1_FIXED} == S1_FIXED
    assert [c.key for c in card][-4:] == ["lambda_vpc", "origins", "sns", "traffic"]


async def test_group_detail_uses_builder(client: AsyncClient, login, owner_sql) -> None:  # type: ignore[no-untyped-def]
    w = await workspace(client, login, owner_sql, "messy", messy_bill())
    ecs = next(n for n in account("messy").nodes if n.kind == "ecs_service").node_id
    gid = member_group(owner_sql, w, ecs)
    r = await client.get(f"{w.base}/applications/{gid}", headers=w.headers)
    assert r.status_code == 200, r.text
    lines = {line["key"]: line for line in r.json()["couldntSee"]}
    assert "traffic" in lines
    assert lines["containers"]["link"] == "split_data"
    assert Decimal(lines["data_transfer"]["costUsd"]) > 0
    assert all(
        set(line) == {"key", "item", "detail", "costUsd", "costShown", "link"}
        for line in lines.values()
    )
    # The amount as the reader sees it: a USD reader's figure rounded once.
    shown = lines["data_transfer"]["costShown"]
    assert (shown["currency"], shown["amount"]) == (
        "USD",
        str(Decimal(lines["data_transfer"]["costUsd"]).quantize(Decimal("0.01"))),
    )
    # The same lines as the builder over the same facts.
    assert lines["traffic"]["detail"] == S1_FIXED["Actual traffic between resources"]


async def test_group_detail_reads_only_what_the_lines_need(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch
) -> None:
    """The review screen's list does not run the costs route's full line query, and its NAT
    estimate lines are the costs route's own (a NAT with AWS split data has none)."""
    w = await workspace(client, login, owner_sql, "three_tier", bill(three_tier_resources()))
    nats = {n.name: n.node_id for n in account("three_tier").nodes if n.kind == "nat_gateway"}
    [(n,)] = owner_sql(
        "WITH u AS (UPDATE map_cost SET source = 'aws_split' WHERE snapshot_id = %s "
        "AND bucket = 'node' AND node_id = %s RETURNING 1) SELECT count(*) FROM u",
        str(w.snapshot),
        nats["shop-nat-a"],
    )
    assert n > 0
    groups = [
        str(r[0])
        for r in owner_sql(
            "SELECT DISTINCT group_id FROM map_membership WHERE snapshot_id = %s ORDER BY 1",
            str(w.snapshot),
        )
    ]
    expected: dict[str, list[str]] = {}
    for gid in groups:
        lines = (await app_costs(client, w, gid))["lines"]
        expected[gid] = [
            line["name"]
            for line in lines
            if line["kind"] == "nat_gateway" and line["source"] != "aws_split"
        ]
    names = {name for found in expected.values() for name in found}
    assert names == {"shop-nat-b"}

    async def refuse(*_: Any, **__: Any) -> Any:
        raise AssertionError("group detail ran cost_routes.line_costs")

    monkeypatch.setattr(cost_routes, "line_costs", refuse)
    for gid in groups:
        r = await client.get(f"{w.base}/applications/{gid}", headers=w.headers)
        assert r.status_code == 200, r.text
        found = [
            c["detail"].split(":", 1)[0]
            for c in r.json()["couldntSee"]
            if c["key"] == "nat_estimate"
        ]
        assert found == expected[gid], gid
