"""Graph edges from configuration, and subnet types (ADR-023 section 3; stage 2 Task 3).

Every test runs ``graph.derive`` over a fixture account the real collectors produced
(``costmap_accounts``). One rule, the strongest-provenance merge, is tested on its own.
"""

from __future__ import annotations

from typing import Any

import pytest
from costmap_accounts import ACCOUNT, REGION, Account, account
from hypothesis import given, settings
from hypothesis import strategies as st

from cloudoptics.costmap import graph
from cloudoptics.costmap.graph import Edge, Graph, derive
from cloudoptics.costmap.model import MapNodeRecord, node_id

SNAP = "0193aaaa-0000-7000-8000-000000000001"


def built(name: str, **kw: Any) -> tuple[Account, Graph]:
    acct = account(name, **kw)
    return acct, derive(acct.nodes, SNAP, acct.coverage)


def nid(native: str, region: str | None = REGION) -> str:
    return node_id(ACCOUNT, region, native)


def edge(g: Graph, src: str, dst: str, kind: str) -> Edge:
    [found] = [e for e in g.edges if (e.src, e.dst, e.kind) == (src, dst, kind)]
    return found


def edges_from(g: Graph, src: str, kind: str) -> set[str]:
    return {e.dst for e in g.edges if e.src == src and e.kind == kind}


def node(acct: Account, kind: str, name: str) -> str:
    return acct.named(kind, name).node_id


# Route tables -------------------------------------------------------------------------------


def test_subnet_routes_to_its_associated_table() -> None:
    _, g = built("three_tier")
    e = edge(g, nid("subnet-0a3tpub000000000a"), nid("rtb-0a3tpub0000000001"), "routes_to")
    assert e.provenance == "config"
    assert e.confidence is None
    assert e.evidence == (
        "ec2:DescribeRouteTables#RouteTables[rtb-0a3tpub0000000001].Associations[0].SubnetId"
        f"@{SNAP}"
    )


def test_unassociated_subnet_uses_main_table() -> None:
    _, g = built("messy")
    pb = nid("subnet-0c0mpub00000000b")
    e = edge(g, pb, nid("rtb-0c0mmain000000001"), "routes_to")
    assert e.provenance == "derived"
    assert "Main" in e.evidence and e.evidence.endswith(f"@{SNAP}")
    # The main table still routes to the internet gateway, so the subnet is public.
    assert g.subnet_types[pb] == "public"
    # An associated subnet does not also get the main table.
    assert edges_from(g, nid("subnet-0c0mpub00000000a"), "routes_to") == {
        nid("rtb-0c0mpub0000000001")
    }


def test_route_table_routes_to_its_gateways() -> None:
    _, g = built("messy")
    assert edges_from(g, nid("rtb-0c0mprv0000000001"), "routes_to") == {
        nid("nat-0c0m000000000001"),
        nid("eigw-0c0m000000000001"),
        nid("tgw-attach-0c0m0000001"),  # the attachment of the route's transit gateway
        nid("pcx-0c0m000000000001"),
    }
    assert edges_from(g, nid("rtb-0c0miso0000000001"), "routes_to") == {nid("vpce-0c0ms3000000001")}
    assert edges_from(g, nid("rtb-0c0mpub0000000001"), "routes_to") == {nid("igw-0c0m000000000001")}
    e = edge(g, nid("rtb-0c0mprv0000000001"), nid("nat-0c0m000000000001"), "routes_to")
    assert e.provenance == "config"
    assert e.evidence.startswith(
        "ec2:DescribeRouteTables#RouteTables[rtb-0c0mprv0000000001].Routes[1].NatGatewayId"
    )


def test_blackhole_route_gives_no_edge() -> None:
    _, g = built("messy")
    assert edges_from(g, nid("rtb-0c0mbh00000000001"), "routes_to") == set()


def test_nat_routes_to_igw_when_in_public_subnet() -> None:
    _, g = built("three_tier")
    for nat in ("nat-0a3t00000000000a", "nat-0a3t00000000000b"):
        e = edge(g, nid(nat), nid("igw-0a3t000000000001"), "routes_to")
        assert e.provenance == "derived"


# Load balancers -----------------------------------------------------------------------------


def test_alb_targets_target_group() -> None:
    acct, g = built("three_tier")
    alb, tg = node(acct, "alb", "shop-alb"), node(acct, "target_group", "shop-web-tg")
    e = edge(g, alb, tg, "targets")
    assert e.provenance == "config"
    assert e.evidence.startswith("elbv2:DescribeTargetGroups#TargetGroups[")
    assert ".LoadBalancerArns[0]@" in e.evidence


def test_listener_and_rule_target_target_groups() -> None:
    acct, g = built("messy")
    admin = node(acct, "target_group", "admin-tg")
    hooks = node(acct, "target_group", "hooks-tg")
    [listener] = [n for n in acct.by_kind("listener") if "admin-alb" in n.native_id]
    assert edges_from(g, listener.node_id, "targets") == {admin}
    rules = {
        r.node_id: edges_from(g, r.node_id, "targets")
        for r in acct.by_kind("listener_rule")
        if "admin-alb" in r.native_id
    }
    assert sorted(rules.values(), key=sorted) == sorted([{admin}, {hooks}], key=sorted)


def test_target_group_targets_instances_and_lambda() -> None:
    acct, g = built("messy")
    web = node(acct, "target_group", "web-tg")
    assert edges_from(g, web, "targets") == {nid("i-0c0mweb0000000001"), nid("i-0c0mweb0000000002")}
    e = edge(g, web, nid("i-0c0mweb0000000001"), "targets")
    assert e.evidence.startswith("elbv2:DescribeTargetHealth#TargetHealthDescriptions[0]")
    hooks = node(acct, "target_group", "hooks-tg")
    assert edges_from(g, hooks, "targets") == {node(acct, "lambda", "admin-hook")}


def test_ip_target_matched_to_eni_in_same_vpc_only() -> None:
    acct, g = built("messy")
    admin = node(acct, "target_group", "admin-tg")
    task_eni = nid("eni-0c0madmin0000001")
    e = edge(g, admin, task_eni, "targets")
    assert e.provenance == "derived"
    # The legacy VPC holds an interface with the same private IP: never matched.
    assert nid("eni-0c0mlegacy000001") not in edges_from(g, admin, "targets")


def test_target_group_targets_ecs_service() -> None:
    acct, g = built("messy")
    admin = node(acct, "target_group", "admin-tg")
    service = node(acct, "ecs_service", "admin-api")
    e = edge(g, admin, service, "targets")
    assert e.provenance == "config"
    assert e.evidence.startswith("ecs:DescribeServices#services[")


# Attachments and membership -----------------------------------------------------------------


def test_volume_attached_to_instance() -> None:
    _, g = built("three_tier")
    e = edge(g, nid("vol-0a3tweb0000000001"), nid("i-0a3tweb00000000001"), "attached")
    assert e.provenance == "config"


def test_eni_attached_to_instance() -> None:
    _, g = built("three_tier")
    edge(g, nid("eni-0a3tweb0000000001"), nid("i-0a3tweb00000000001"), "attached")
    # A NAT gateway's interface has no instance attachment.
    assert edges_from(g, nid("eni-0a3tnata0000001"), "attached") == set()


def test_elastic_ip_attached_to_instance_and_eni() -> None:
    _, g = built("messy")
    dev = nid("eipalloc-0c0mdev00000001")
    assert edges_from(g, dev, "attached") == {
        nid("i-0c0mdev0000000001"),
        nid("eni-0c0mdev00000001"),
    }
    assert edges_from(g, nid("eipalloc-0c0mnat00000001"), "attached") == {
        nid("eni-0c0mnat000000001")
    }


def test_rds_instance_member_of_cluster() -> None:
    acct, g = built("messy")
    e = edge(
        g,
        node(acct, "rds_instance", "reports-1"),
        node(acct, "rds_cluster", "reports-cluster"),
        "member_of",
    )
    assert e.provenance == "config"
    assert edges_from(g, node(acct, "rds_instance", "shop-db"), "member_of") == set()


def test_nodegroup_member_of_eks_cluster() -> None:
    acct, g = built("messy")
    edge(
        g, node(acct, "eks_nodegroup", "ng-1"), node(acct, "eks_cluster", "analytics"), "member_of"
    )


def test_instances_member_of_synthetic_asg() -> None:
    _, g = built("three_tier")
    [asg] = g.synthetic
    assert (asg.kind, asg.native_id, asg.name) == ("asg", "shop-web-asg", "shop-web-asg")
    assert (asg.account_id, asg.region, asg.vpc_id) == (ACCOUNT, REGION, "vpc-0a3t00000000000001")
    # Tags every instance shares (the group's propagated tags), and their common stack.
    assert asg.tags["app"] == "shop" and asg.tags["aws:cloudformation:stack-name"] == "shop-prod"
    assert "Name" not in asg.tags  # the instances' names differ
    for instance in ("i-0a3tweb00000000001", "i-0a3tweb00000000002"):
        e = edge(g, nid(instance), asg.node_id, "member_of")
        assert e.provenance == "derived"
        assert "aws:autoscaling:groupName" in e.evidence


# Serverless ---------------------------------------------------------------------------------


def test_event_sources_invoke_lambda() -> None:
    acct, g = built("serverless")
    queue, dlq = node(acct, "sqs_queue", "orders-jobs"), node(acct, "sqs_queue", "orders-jobs-dlq")
    table = node(acct, "dynamodb_table", "orders")
    assert edges_from(g, queue, "invokes") == {node(acct, "lambda", "orders-worker")}
    assert edges_from(g, dlq, "invokes") == {node(acct, "lambda", "orders-replay")}
    # The stream ARN is matched to its table through LatestStreamArn.
    assert edges_from(g, table, "invokes") == {node(acct, "lambda", "orders-indexer")}
    e = edge(g, queue, node(acct, "lambda", "orders-worker"), "invokes")
    assert e.provenance == "config"
    assert e.evidence.startswith("lambda:ListEventSourceMappings#EventSourceMappings[")


def test_queue_dead_letter_queue() -> None:
    acct, g = built("serverless")
    e = edge(
        g, node(acct, "sqs_queue", "orders-jobs"), node(acct, "sqs_queue", "orders-jobs-dlq"), "dlq"
    )
    assert e.provenance == "config"
    assert "RedrivePolicy.deadLetterTargetArn" in e.evidence


# Subnet types -------------------------------------------------------------------------------


def test_subnet_types_three_tier() -> None:
    _, g = built("three_tier")
    types = {s.rsplit(":", 1)[1]: t for s, t in g.subnet_types.items()}
    assert types == {
        "subnet-0a3tpub000000000a": "public",
        "subnet-0a3tpub000000000b": "public",
        "subnet-0a3tprv000000000a": "private",
        "subnet-0a3tprv000000000b": "private",
    }
    assert g.unknown == frozenset()


def test_messy_subnet_types() -> None:
    _, g = built("messy")
    assert g.subnet_types[nid("subnet-0c0mprv00000000c")] == "private"  # NAT, TGW, peering
    assert g.subnet_types[nid("subnet-0c0mlegacy0000001")] == "isolated"  # local only


def test_blackhole_igw_route_is_not_public() -> None:
    _, g = built("messy")
    # Its only active route is local: no route leaves the VPC.
    assert g.subnet_types[nid("subnet-0c0mbh000000000b")] == "isolated"


def test_endpoint_only_subnet_is_isolated() -> None:
    _, g = built("messy")
    # An S3 gateway endpoint prefix-list route reaches an AWS service only (ambiguity A3).
    assert g.subnet_types[nid("subnet-0c0miso00000000c")] == "isolated"


def test_only_a_gateway_endpoint_route_keeps_a_subnet_isolated() -> None:
    """Review finding 6: a vpce- route target that is an interface or Gateway Load Balancer
    endpoint (or one the map did not see) is a way out of the VPC: the subnet is private."""
    from dataclasses import replace

    acct = account("messy")
    iso = nid("subnet-0c0miso00000000c")
    endpoint = next(n for n in acct.nodes if n.native_id == "vpce-0c0ms3000000001")
    assert endpoint.kind == "vpce_gateway"
    as_interface = [replace(n, kind="vpce_interface") if n is endpoint else n for n in acct.nodes]
    assert derive(as_interface, SNAP, acct.coverage).subnet_types[iso] == "private"
    unseen = [n for n in acct.nodes if n is not endpoint]
    assert derive(unseen, SNAP, acct.coverage).subnet_types[iso] == "private"


def test_subnet_type_unknown_when_route_tables_denied() -> None:
    acct, g = built("messy", deny=["ec2:DescribeRouteTables"])
    assert acct.coverage["calls"]["ec2:DescribeRouteTables"] == {REGION: "denied"}
    assert acct.by_kind("subnet")
    assert set(g.subnet_types.values()) == {None}
    assert set(g.subnet_types) == {s.node_id for s in acct.by_kind("subnet")}
    assert not [e for e in g.edges if e.kind == "routes_to"]
    assert "route_tables" in g.unknown
    # Everything else is still derived.
    assert [e for e in g.edges if e.kind == "targets"]


def test_subnet_type_unknown_without_coverage() -> None:
    acct = account("three_tier")
    g = derive(acct.nodes, SNAP, {})
    assert set(g.subnet_types.values()) == {None}
    assert "route_tables" in g.unknown


# Rules that apply everywhere ----------------------------------------------------------------


def test_dangling_targets_are_dropped_not_invented() -> None:
    acct = account("three_tier")
    gone = nid("i-0a3tweb00000000001")
    nodes = [n for n in acct.nodes if n.node_id != gone]
    g = derive(nodes, SNAP, acct.coverage)
    ids = {n.node_id for n in nodes} | {n.node_id for n in g.synthetic}
    assert all(e.src in ids and e.dst in ids for e in g.edges)
    assert gone not in {e.dst for e in g.edges} | {e.src for e in g.edges}
    assert g.dangling >= 1  # the target, the volume and the interface pointing at it
    assert "dangling" in g.unknown


def test_strongest_provenance_wins() -> None:
    weak = Edge("a", "b", "uses", "inferred", "inferred:rule", "medium")
    middle = Edge("a", "b", "uses", "derived", "derived:rule")
    strong = Edge("a", "b", "uses", "config", "ec2:Describe#x")
    for order in ([weak, middle, strong], [strong, weak, middle], [middle, strong, weak]):
        assert graph.strongest(order) == (strong,)
    assert graph.strongest([weak, Edge("a", "c", "uses", "inferred", "x", "low")]) == (
        weak,
        Edge("a", "c", "uses", "inferred", "x", "low"),
    )


def test_evidence_names_api_path_and_snapshot() -> None:
    for name in ("three_tier", "serverless", "messy"):
        _, g = built(name)
        assert g.edges
        for e in g.edges:
            assert e.evidence.endswith(f"@{SNAP}"), e
            assert len(e.evidence) <= 512
            if e.provenance == "inferred":  # names the rule that produced it (S22)
                assert e.evidence.startswith(
                    ("inferred:sg-reference(", "inferred:sg-self-reference(")
                ), e
                continue
            api, _, path = e.evidence.partition("#")
            assert path, e
            assert api.split(":")[0] in {
                "ec2",
                "elbv2",
                "ecs",
                "eks",
                "rds",
                "lambda",
                "sqs",
                "derived",
                "inferred",
            }, e
            assert (e.confidence is None) == (e.provenance != "inferred"), e


def test_edges_are_sorted_and_unique() -> None:
    _, g = built("messy")
    assert list(g.edges) == sorted(g.edges)
    keys = [(e.src, e.dst, e.kind) for e in g.edges]
    assert len(keys) == len(set(keys))


@pytest.mark.parametrize("name", ["three_tier", "serverless", "messy"])
def test_derive_is_deterministic_under_shuffle(name: str) -> None:
    acct, expected = built(name)

    @settings(max_examples=50, deadline=None, derandomize=True)
    @given(st.permutations(acct.nodes))
    def check(nodes: list[MapNodeRecord]) -> None:
        assert derive(nodes, SNAP, acct.coverage) == expected

    check()


def test_graph_modules_make_no_aws_calls(monkeypatch: pytest.MonkeyPatch) -> None:
    import boto3
    import boto3.session

    def refuse(*_: Any, **__: Any) -> None:
        raise AssertionError("a graph module built a boto3 client")

    monkeypatch.setattr(boto3, "client", refuse)
    monkeypatch.setattr(boto3.session.Session, "client", refuse)
    for name in ("three_tier", "serverless", "messy"):
        acct = account(name)
        graph.derive(acct.nodes, SNAP, acct.coverage)


def test_synthetic_nodes_never_collide_with_collected_ones() -> None:
    acct = account("three_tier")
    # An EKS cluster has its name as native id; an ASG of the same name must not collide.
    cluster = MapNodeRecord(
        node_id=nid("shop-web-asg"),
        kind="eks_cluster",
        native_id="shop-web-asg",
        account_id=ACCOUNT,
        region=REGION,
        name="shop-web-asg",
    )
    g = derive([*acct.nodes, cluster], SNAP, acct.coverage)
    [asg] = g.synthetic
    assert asg.node_id != cluster.node_id
    assert len({n.node_id for n in [*acct.nodes, cluster, *g.synthetic]}) == len(acct.nodes) + 2
