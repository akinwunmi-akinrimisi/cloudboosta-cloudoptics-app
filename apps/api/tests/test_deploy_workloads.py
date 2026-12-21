"""Workloads from the graph and the profiling ceiling (ADR-024 §2.1, plan Task 4)."""

from __future__ import annotations

import itertools
import random
import uuid
from decimal import Decimal

import costmap_accounts

from cloudoptics.costmap import graph
from cloudoptics.costmap.allocation import MembershipRow, Share
from cloudoptics.costmap.costjoin import NodeCost
from cloudoptics.costmap.deploy.workloads import (
    WORKLOAD_CEILING,
    BillResource,
    Workload,
    apply_ceiling,
    derive,
    workload_id,
)
from cloudoptics.costmap.model import MEMBER_KINDS, MapNodeRecord

G = uuid.UUID("0190a000-0000-7000-8000-000000000001")


def _graph(name: str) -> tuple[list[MapNodeRecord], list[graph.Edge]]:
    nodes = costmap_accounts.load(name)
    built = graph.derive(nodes, "s1", {})
    return [*nodes, *built.synthetic], list(built.edges)


def _everything(
    nodes: list[MapNodeRecord], cost: Decimal = Decimal("10")
) -> tuple[list[MembershipRow], list[Share], list[NodeCost]]:
    """Every member-kind node in application G, each its own (share 1) at ``cost`` a month."""
    mine = [n for n in nodes if n.kind in MEMBER_KINDS]
    members = [MembershipRow(str(G), n.node_id, "member", None, False) for n in mine]
    shares = [Share(str(G), n.node_id, Decimal(1), "own:a1", "") for n in mine]
    costs = [NodeCost(n.node_id, "compute", "bill", n.native_id, cost, list_usd=cost) for n in mine]
    return members, shares, costs


def _by_kind(ws: list[Workload], kind: str) -> list[Workload]:
    return [w for w in ws if w.kind == kind]


def test_three_tier_asg_with_alb_front_door_and_rds_store() -> None:
    nodes, edges = _graph("three_tier")
    members, shares, costs = _everything(nodes)
    ws = derive(nodes, edges, members, shares, costs, G)
    [asg] = _by_kind(ws, "asg")
    assert asg.primary_node.endswith("asg:shop-web-asg")
    assert asg.workload_id == workload_id("asg", asg.primary_node)
    assert len([n for n in asg.node_ids if ":i-" in n]) == 2
    assert len([n for n in asg.node_ids if ":vol-" in n]) == 2
    assert any("targetgroup/shop-web-tg" in f for f in asg.front_door_ids)
    assert any("loadbalancer/app/shop-alb" in f for f in asg.front_door_ids)
    assert [d.rsplit(":", 1)[-1] for d in asg.data_store_ids] == ["shop-db"]
    # The group node, two instances and two volumes, 10 a month each, share 1.
    assert asg.month_cost_usd == Decimal("50.000000")
    assert asg.month_list_usd == Decimal("50.000000")
    assert asg.region == "us-east-1"
    [db] = _by_kind(ws, "db")
    assert db.primary_node.endswith("db:shop-db")
    assert not _by_kind(ws, "ec2_set")  # both instances are in the group


def test_serverless_lambda_fn_from_bill_and_tags() -> None:
    nodes, edges = _graph("serverless")
    members, shares, costs = _everything(nodes)
    ws = derive(nodes, edges, members, shares, costs, G)
    fns = {w.primary_node.rsplit(":", 1)[-1]: w for w in _by_kind(ws, "lambda_fn")}
    # orders-replay is seen only through its event source mapping, the others through tags.
    assert sorted(fns) == ["orders-create", "orders-indexer", "orders-replay", "orders-worker"]
    assert [f.rsplit(":", 1)[-1] for f in fns["orders-worker"].front_door_ids] == ["orders-jobs"]
    assert [f.rsplit(":", 1)[-1] for f in fns["orders-replay"].front_door_ids] == [
        "orders-jobs-dlq"
    ]
    # The table's stream invokes the indexer: the table is its data store.
    assert [d.rsplit("/", 1)[-1] for d in fns["orders-indexer"].data_store_ids] == ["orders"]
    assert [w.primary_node.rsplit("/", 1)[-1] for w in _by_kind(ws, "db")] == ["orders"]


def test_single_instances_are_ec2_set_flagged() -> None:
    nodes, edges = _graph("messy")
    members, shares, costs = _everything(nodes)
    ws = derive(nodes, edges, members, shares, costs, G)
    sets = _by_kind(ws, "ec2_set")
    by_size = sorted((len(w.compute_ids), w.single_instance) for w in sets)
    # web-1 and web-2 share web-tg; shop-dev-1 and batch-worker stand alone.
    assert by_size == [(1, True), (1, True), (2, False)]
    [web] = [w for w in sets if len(w.compute_ids) == 2]
    assert any("targetgroup/web-tg" in f for f in web.front_door_ids)
    assert sorted(d.rsplit(":", 1)[-1] for d in web.data_store_ids) == ["sessions", "shop-db"]


def test_eks_cluster_is_one_workload() -> None:
    nodes, edges = _graph("messy")
    members, shares, costs = _everything(nodes)
    ws = derive(nodes, edges, members, shares, costs, G)
    [eks] = _by_kind(ws, "eks_cluster")
    assert sorted(n.rsplit(":", 1)[-1] for n in eks.node_ids) == ["analytics", "analytics/ng-1"]
    assert eks.month_cost_usd == Decimal("20.000000")
    # The Aurora cluster with its instance is one database; the other RDS instance another.
    assert len(_by_kind(ws, "db")) == 2
    [svc] = _by_kind(ws, "ecs_service")
    assert any("admin-tg" in f for f in svc.front_door_ids)
    hook = [w for w in _by_kind(ws, "lambda_fn") if w.primary_node.endswith("admin-hook")]
    assert any("hooks-tg" in f for f in hook[0].front_door_ids)


def test_apprunner_and_static_from_bill_only() -> None:
    nodes, edges = _graph("serverless")
    members, shares, costs = _everything(nodes)
    uploads = next(n for n in nodes if n.name == "orders-uploads")
    costs.append(NodeCost(uploads.node_id, "data_transfer", "bill", "orders-uploads", Decimal(4)))
    arn = "arn:aws:apprunner:us-east-1:111122223333:service/orders-api/abc"
    bill = [
        BillResource(G, "apprunner_svc", arn, "us-east-1", Decimal("31.5"), Decimal("31.5")),
        BillResource(uuid.uuid4(), "apprunner_svc", arn + "x", "us-east-1", Decimal(1)),
    ]
    ws = derive(nodes, edges, members, shares, costs, G, bill=bill)
    [app] = _by_kind(ws, "apprunner_svc")
    assert app.primary_node == arn and app.node_ids == ()
    assert app.month_cost_usd == Decimal("31.500000")
    [site] = _by_kind(ws, "static_site")
    assert site.primary_node == uploads.node_id
    assert [f.rsplit("/", 1)[-1] for f in site.front_door_ids] == ["E2ORDERS00001"]
    # No egress on the bill for the other bucket: not a site.
    assert site.month_list_usd is None  # the data transfer line carried no list cost


def test_shared_node_keeps_its_share_and_missing_share_counts_zero() -> None:
    nodes, edges = _graph("three_tier")
    members, shares, costs = _everything(nodes)
    db = next(n for n in nodes if n.kind == "rds_instance")
    shares = [
        s if s.node_id != db.node_id else Share(str(G), db.node_id, Decimal("0.25"), "a2:x", "")
        for s in shares
    ]
    ws = derive(nodes, edges, members, shares, costs, G)
    assert _by_kind(ws, "db")[0].month_cost_usd == Decimal("2.500000")
    no_shares = derive(nodes, edges, members, [], costs, G)
    assert all(w.month_cost_usd == 0 for w in no_shares)


def _synthetic(n: int) -> list[Workload]:
    out = []
    for i in range(n):
        primary = f"111122223333:us-east-1:fn-{i:03d}"
        out.append(
            Workload(
                workload_id=workload_id("lambda_fn", primary),
                group_id=G,
                kind="lambda_fn",
                primary_node=primary,
                node_ids=(primary,),
                front_door_ids=(),
                data_store_ids=(),
                region="us-east-1",
                # Pairs of equal cost, so ties are broken by id.
                month_cost_usd=Decimal(i // 2),
                month_list_usd=None,
            )
        )
    return out


def test_ceiling_keeps_costliest_fifty() -> None:
    ws = _synthetic(60)
    kept, over = apply_ceiling(ws)
    assert WORKLOAD_CEILING == 50
    assert len(kept) == 50 and len(over) == 10
    assert min(w.month_cost_usd for w in kept) >= max(w.month_cost_usd for w in over)
    for a, b in itertools.pairwise(kept):
        assert (a.month_cost_usd, b.workload_id) >= (b.month_cost_usd, a.workload_id)
    shuffled = list(ws)
    random.Random(7).shuffle(shuffled)  # noqa: S311 - a seeded test order
    assert apply_ceiling(shuffled) == (kept, over)


def test_workload_ids_stable_under_shuffle() -> None:
    nodes, edges = _graph("messy")
    members, shares, costs = _everything(nodes)
    expected = derive(nodes, edges, members, shares, costs, G)
    assert all(w.workload_id.startswith("w-") and len(w.workload_id) == 18 for w in expected)
    assert len({w.workload_id for w in expected}) == len(expected)
    rng = random.Random(20261221)  # noqa: S311 - a seeded test order
    for _ in range(50):
        n, e, m, s, c = list(nodes), list(edges), list(members), list(shares), list(costs)
        for part in (n, e, m, s, c):
            rng.shuffle(part)
        assert derive(n, e, m, s, c, G) == expected
