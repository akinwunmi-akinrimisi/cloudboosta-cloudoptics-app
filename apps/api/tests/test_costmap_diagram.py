"""Placement, AWS group boxes and collapsed edges (cost map stage 4 Task 2; ADR-023 section 7).

Runs over the three synthetic accounts (``costmap_accounts``) and their real ``graph.derive``
output, as the diagram route does over a built snapshot. Pure: no database, no AWS.
"""

from __future__ import annotations

import random
from dataclasses import replace
from typing import Any

import pytest
from costmap_accounts import ACCOUNT, REGION, account

from cloudoptics.costmap import diagram, graph
from cloudoptics.costmap.diagram import Drawing, DrawnEdge
from cloudoptics.costmap.graph import Edge
from cloudoptics.costmap.model import INFRA_KINDS, MEMBER_KINDS, MapNodeRecord

SNAP = "snap-1"
P = f"{ACCOUNT}:{REGION}:"
VPC3 = f"vpc:{ACCOUNT}:{REGION}:vpc-0a3t00000000000001"
ALB3 = (
    P + "arn:aws:elasticloadbalancing:us-east-1:111122223333:loadbalancer/app/shop-alb/"
    "50dc6c495c0c9188"
)
WEB1 = P + "i-0a3tweb00000000001"
WEB2 = P + "i-0a3tweb00000000002"
RDS3 = P + "arn:aws:rds:us-east-1:111122223333:db:shop-db"
NAT_A = P + "nat-0a3t00000000000a"
PRV_A = P + "subnet-0a3tprv000000000a"
PRV_B = P + "subnet-0a3tprv000000000b"
PUB_A = P + "subnet-0a3tpub000000000a"


def inputs(name: str, **deny: Any) -> tuple[list[MapNodeRecord], graph.Graph]:
    acct = account(name, **deny)
    g = graph.derive(acct.nodes, SNAP, acct.coverage)
    return [*acct.nodes, *g.synthetic], g


def everything(nodes: list[MapNodeRecord]) -> list[str]:
    """Every node an application could hold (what a group's memberships name)."""
    return [n.node_id for n in nodes if n.kind in MEMBER_KINDS | INFRA_KINDS]


def drawing(name: str, ids: list[str] | None = None, **deny: Any) -> Drawing:
    nodes, g = inputs(name, **deny)
    return diagram.draw(
        nodes, g.subnet_types, g.edges, everything(nodes) if ids is None else ids, snapshot_id=SNAP
    )


def where(d: Drawing) -> dict[str, diagram.Placed]:
    return {p.node_id: p for p in d.placed}


def boxes(d: Drawing) -> dict[str, diagram.Box]:
    return {b.box_id: b for b in d.boxes}


def ancestors(d: Drawing, box_id: str) -> list[str]:
    by = boxes(d)
    out = []
    current: str | None = box_id
    while current is not None:
        out.append(current)
        current = by[current].parent
    return out


def edge(d: Drawing, src: str, dst: str) -> DrawnEdge:
    [found] = [e for e in d.edges if e.src == src and e.dst == dst]
    return found


def test_three_tier_nesting() -> None:
    d = drawing("three_tier")
    by, at = boxes(d), where(d)
    assert by["cloud"].kind == "aws_cloud" and by["cloud"].parent is None
    region = f"region:{ACCOUNT}:{REGION}"
    assert by[region].parent == "cloud" and by[region].label == REGION
    assert by[VPC3].parent == region and by[VPC3].label == "shop-prod-vpc"
    azs = sorted(b.box_id for b in d.boxes if b.kind == "az")
    assert azs == [f"az:{ACCOUNT}:{REGION}:vpc-0a3t00000000000001:us-east-1{x}" for x in "ab"]
    assert all(by[a].parent == VPC3 for a in azs)
    subnets = {b.box_id: b for b in d.boxes if b.kind == "subnet"}
    assert subnets[f"subnet:{PRV_A}"].label == "Private subnet · shop-private-a"
    assert subnets[f"subnet:{PRV_A}"].subnet_type == "private"
    assert subnets[f"subnet:{PUB_A}"].label == "Public subnet · shop-public-a"
    assert subnets[f"subnet:{PUB_A}"].parent == azs[0]
    # The ALB spans both AZs: drawn at VPC level.
    assert (at[ALB3].box_id, at[ALB3].spans_azs) == (VPC3, 2)
    # Instances in their private subnets (two subnets, so the Auto Scaling group is a badge).
    assert ancestors(d, at[WEB1].box_id) == [f"subnet:{PRV_A}", azs[0], VPC3, region, "cloud"]
    assert at[WEB1].box_id == f"subnet:{PRV_A}" and at[WEB2].box_id == f"subnet:{PRV_B}"
    # RDS Multi-AZ in its primary AZ, with its standby.
    assert at[RDS3].box_id == azs[0] and at[RDS3].standby_az == "us-east-1b"
    # The NAT gateway in its public subnet; the internet gateway at VPC level.
    assert at[NAT_A].box_id == f"subnet:{PUB_A}"
    assert at[P + "igw-0a3t000000000001"].box_id == VPC3
    # EBS volumes and Elastic IPs follow what they are attached to (ADR ambiguity A6).
    assert at[P + "vol-0a3tweb0000000001"].box_id == at[WEB1].box_id
    assert at[P + "eipalloc-0a3tnata0000001"].box_id == f"subnet:{PUB_A}"
    # The flow-logs bucket sits in the Region services band.
    assert at[P + "shop-prod-flowlogs"].box_id == f"services:{ACCOUNT}:{REGION}"


def test_serverless_in_region_services_band() -> None:
    d = drawing("serverless")
    services = f"services:{ACCOUNT}:{REGION}"
    kinds = {n.node_id: n.kind for n in inputs("serverless")[0]}
    for p in d.placed:
        if kinds[p.node_id] != "cloudfront":
            assert p.box_id == services, (p, kinds[p.node_id])
    assert {kinds[p.node_id] for p in d.placed} >= {
        "lambda",
        "dynamodb_table",
        "sqs_queue",
        "s3_bucket",
        "apigw_rest",
    }
    assert not [b for b in d.boxes if b.kind in ("vpc", "az", "subnet")]
    assert boxes(d)[services].label == "Region services"
    assert boxes(d)[services].parent == f"region:{ACCOUNT}:{REGION}"
    dlq = P + "arn:aws:sqs:us-east-1:111122223333:orders-jobs-dlq"
    assert edge(d, P + "arn:aws:sqs:us-east-1:111122223333:orders-jobs", dlq).kind == "dlq"


def test_cloudfront_and_route53_global() -> None:
    d = drawing("serverless")
    cf = P.replace(REGION, "global") + "arn:aws:cloudfront::111122223333:distribution/E2ORDERS00001"
    assert where(d)[cf].box_id == "global"
    assert boxes(d)["global"].parent == "cloud" and boxes(d)["global"].kind == "global_services"
    zone = MapNodeRecord(
        node_id=f"{ACCOUNT}:global:Z123", kind="route53_zone", native_id="Z123", account_id=ACCOUNT
    )
    nodes, g = inputs("serverless")
    d2 = diagram.draw([*nodes, zone], g.subnet_types, g.edges, [zone.node_id], snapshot_id=SNAP)
    assert where(d2)[zone.node_id].box_id == "global"


def test_internet_box_only_when_internet_facing() -> None:
    d = drawing("three_tier")
    assert boxes(d)["internet"].kind == "internet" and boxes(d)["internet"].parent is None
    assert edge(d, "internet", ALB3).provenance == "derived"
    assert edge(d, "internet", ALB3).evidence.startswith("derived:internet-facing#")
    assert edge(d, "internet", ALB3).evidence.endswith(f"@{SNAP}")
    # Only the internal admin ALB and its targets: no internet box.
    nodes, _ = inputs("messy")
    admin = next(n for n in nodes if n.kind == "alb" and n.name == "admin-alb")
    assert "internet" not in boxes(drawing("messy", [admin.node_id]))
    # Serverless: CloudFront and API Gateway face the internet.
    assert "internet" in boxes(drawing("serverless"))


def test_account_boxes_only_for_multi_account() -> None:
    assert not [b for b in drawing("three_tier").boxes if b.kind == "account"]
    nodes, g = inputs("serverless")
    other = "444455556666"
    moved = [
        replace(n, account_id=other, node_id=n.node_id.replace(ACCOUNT, other, 1))
        if n.kind == "sqs_queue"
        else n
        for n in nodes
    ]
    d = diagram.draw(moved, g.subnet_types, (), everything(moved), snapshot_id=SNAP)
    by = boxes(d)
    assert {b.box_id for b in d.boxes if b.kind == "account"} == {
        f"account:{ACCOUNT}",
        f"account:{other}",
    }
    assert by[f"account:{other}"].parent == "cloud"
    assert by[f"account:{other}"].label == f"AWS account {other}"
    assert by[f"region:{other}:{REGION}"].parent == f"account:{other}"


def _same_subnet(nodes: list[MapNodeRecord]) -> list[MapNodeRecord]:
    moved = replace(next(n for n in nodes if n.node_id == WEB2), subnet_id=PRV_A.split(":")[-1])
    return [moved if n.node_id == WEB2 else n for n in nodes]


def test_asg_box_when_instances_share_a_parent() -> None:
    nodes, g = inputs("three_tier")
    nodes = _same_subnet(nodes)
    d = diagram.draw(nodes, g.subnet_types, g.edges, everything(nodes), snapshot_id=SNAP)
    asg = f"asg:{P}asg:shop-web-asg"
    by, at = boxes(d), where(d)
    assert by[asg].kind == "asg" and by[asg].parent == f"subnet:{PRV_A}"
    assert by[asg].label == "Auto Scaling group · shop-web-asg"
    assert at[WEB1].box_id == asg and at[WEB2].box_id == asg
    assert at[WEB1].asg is None
    # The volumes follow their instances into the box.
    assert at[P + "vol-0a3tweb0000000002"].box_id == asg


def test_asg_badge_when_instances_span_subnets() -> None:
    d = drawing("three_tier")
    assert not [b for b in d.boxes if b.kind == "asg"]
    at = where(d)
    assert at[WEB1].asg == "shop-web-asg" and at[WEB2].asg == "shop-web-asg"
    # The synthetic ASG node is never drawn; it is listed as not drawn.
    assert f"{P}asg:shop-web-asg" not in at
    assert f"{P}asg:shop-web-asg" in d.not_drawn


def test_subnet_unknown_type_label() -> None:
    d = drawing("three_tier", deny=["ec2:DescribeRouteTables"])
    subnet = boxes(d)[f"subnet:{PRV_A}"]
    assert subnet.subnet_type is None
    assert subnet.label == "Subnet (couldn't check type) · shop-private-a"


def test_isolated_subnet_label() -> None:
    nodes, _ = inputs("messy")
    batch = next(n for n in nodes if n.name == "batch-worker")
    subnet = boxes(drawing("messy", [batch.node_id]))[f"subnet:{P}subnet-0c0miso00000000c"]
    assert (subnet.subnet_type, subnet.label) == ("isolated", "Isolated subnet · isolated-c")


def test_alb_to_instances_through_target_group() -> None:
    d = drawing("three_tier")
    e = edge(d, ALB3, WEB1)
    assert (e.kind, e.via, e.provenance) == ("targets", ("target_group",), "config")
    assert "TargetGroups" in e.evidence or "LoadBalancerArns" in e.evidence
    # Weakest link wins: a derived hop makes the collapsed edge derived.
    nodes, g = inputs("three_tier")
    weak = [
        replace(x, provenance="derived") if x.dst == WEB2 and x.kind == "targets" else x
        for x in g.edges
    ]
    d2 = diagram.draw(nodes, g.subnet_types, weak, everything(nodes), snapshot_id=SNAP)
    assert edge(d2, ALB3, WEB2).provenance == "derived"
    assert edge(d2, ALB3, WEB1).provenance == "config"
    # Listener edges never reach the drawing.
    assert not [x for x in d.edges if "listener" in x.src]


def test_ip_target_collapses_to_service_or_eni_owner() -> None:
    nodes, g = inputs("messy")
    d = diagram.draw(nodes, g.subnet_types, g.edges, everything(nodes), snapshot_id=SNAP)
    admin = next(n for n in nodes if n.kind == "alb" and n.name == "admin-alb").node_id
    ecs = next(n for n in nodes if n.kind == "ecs_service").node_id
    # The service's own target-group edge (config) beats the derived ENI path.
    e = edge(d, admin, ecs)
    assert (e.via, e.provenance) == (("target_group",), "config")
    # An IP target whose interface is attached to an instance collapses to that instance.
    tg = next(n for n in nodes if n.kind == "target_group" and n.name == "admin-tg").node_id
    eni = P + "eni-0c0mweb00000001"
    web1 = P + "i-0c0mweb0000000001"
    extra = Edge(tg, eni, "targets", "derived", "derived:ip-target-to-interface#x@" + SNAP)
    edges = [x for x in g.edges if not (x.src == tg and x.dst == ecs)] + [extra]
    d2 = diagram.draw(nodes, g.subnet_types, edges, everything(nodes), snapshot_id=SNAP)
    e2 = edge(d2, admin, web1)
    assert (e2.via, e2.provenance) == (("target_group",), "derived")


def test_private_subnet_routes_to_nat_edge() -> None:
    d = drawing("three_tier")
    e = edge(d, f"subnet:{PRV_A}", NAT_A)
    assert (e.kind, e.via, e.provenance) == ("routes_to", ("route_table",), "config")
    # The NAT reaches the internet gateway (derived), kept as it is.
    assert edge(d, NAT_A, P + "igw-0a3t000000000001").provenance == "derived"
    # A subnet with no box (nothing drawn in it) draws no route edge.
    nodes, g = inputs("three_tier")
    d2 = diagram.draw(nodes, g.subnet_types, g.edges, [NAT_A], snapshot_id=SNAP)
    assert not [x for x in d2.edges if x.src.startswith("subnet:")]


def test_inferred_uses_stays_inferred_with_confidence() -> None:
    e = edge(drawing("three_tier"), WEB1, RDS3)
    assert (e.kind, e.provenance, e.confidence, e.via) == ("uses", "inferred", "medium", ())


def test_dangling_and_undrawn_ends_dropped() -> None:
    nodes, g = inputs("three_tier")
    ghost = Edge(WEB1, P + "i-ghost", "uses", "inferred", "x", "medium")
    d = diagram.draw(nodes, g.subnet_types, [*g.edges, ghost], [WEB1, RDS3], snapshot_id=SNAP)
    assert {(e.src, e.dst) for e in d.edges} == {(WEB1, RDS3)}
    messy = drawing("messy")
    drawn = {p.node_id for p in messy.placed} | {b.box_id for b in messy.boxes}
    assert all(e.src in drawn and e.dst in drawn for e in messy.edges)


def test_volume_of_another_applications_instance_in_its_az() -> None:
    """The instance is not drawn (another application holds it): the volume goes in its
    Availability Zone in the instance's VPC, not in "Region services"."""
    vol = P + "vol-0a3tweb0000000001"
    d = drawing("three_tier", [vol])
    assert where(d)[vol].box_id == f"az:{ACCOUNT}:{REGION}:vpc-0a3t00000000000001:us-east-1a"
    assert not [b for b in d.boxes if b.kind == "region_services"]


def test_unknown_region_box_is_labelled() -> None:
    nodes, g = inputs("three_tier")
    moved = [replace(n, region=None) if n.node_id in (WEB1, PRV_A) else n for n in nodes]
    d = diagram.draw(moved, g.subnet_types, g.edges, [WEB1], snapshot_id=SNAP)
    regions = [b for b in d.boxes if b.kind == "region"]
    assert regions and all(b.label == "Region unknown" for b in regions)
    assert all(b.label for b in d.boxes)


def test_target_groups_listed_as_not_drawn() -> None:
    d = drawing("messy")
    nodes, _ = inputs("messy")
    tgs = {n.node_id for n in nodes if n.kind == "target_group"}
    assert tgs and tgs <= set(d.not_drawn)
    assert not tgs & {p.node_id for p in d.placed}
    assert list(d.not_drawn) == sorted(d.not_drawn)


@pytest.mark.parametrize("name", ["three_tier", "serverless", "messy"])
def test_every_drawn_node_placed_exactly_once(name: str) -> None:
    nodes, _ = inputs(name)
    d = drawing(name)
    placed = [p.node_id for p in d.placed]
    assert len(placed) == len(set(placed))
    drawable = {i for i in everything(nodes)} - set(d.not_drawn)
    assert set(placed) == drawable
    kinds = {n.node_id: n.kind for n in nodes}
    assert not {kinds[i] for i in placed} & diagram.NOT_DRAWN
    ids = {b.box_id for b in d.boxes}
    assert all(p.box_id in ids for p in d.placed)


@pytest.mark.parametrize("name", ["three_tier", "serverless", "messy"])
def test_boxes_form_a_tree_parents_first(name: str) -> None:
    d = drawing(name)
    seen: set[str] = set()
    for b in d.boxes:
        assert b.parent is None or b.parent in seen, b
        seen.add(b.box_id)
    assert len(seen) == len(d.boxes)
    roots = [b.box_id for b in d.boxes if b.parent is None]
    assert set(roots) <= {"cloud", "internet"}
    # Every box holds something drawn (directly or below it).
    used = {p.box_id for p in d.placed}
    for b in d.boxes:
        if b.kind != "internet":  # an edge end, never a container
            assert b.box_id in used or any(c.parent == b.box_id for c in d.boxes), b


@pytest.mark.parametrize("name", ["three_tier", "serverless", "messy"])
def test_draw_is_deterministic_under_shuffle(name: str) -> None:
    nodes, g = inputs(name)
    ids = everything(nodes)
    first = diagram.draw(nodes, g.subnet_types, g.edges, ids, snapshot_id=SNAP)
    rng = random.Random(name)  # noqa: S311 (a seeded shuffle, not a secret)
    for _ in range(50):
        n2, e2, i2 = list(nodes), list(g.edges), list(ids)
        rng.shuffle(n2)
        rng.shuffle(e2)
        rng.shuffle(i2)
        types = dict(rng.sample(sorted(g.subnet_types.items()), len(g.subnet_types)))
        assert repr(diagram.draw(n2, types, e2, i2, snapshot_id=SNAP)) == repr(first)


def test_messy_placements() -> None:
    d = drawing("messy")
    at = where(d)
    nodes, _ = inputs("messy")
    vpc = f"vpc:{ACCOUNT}:{REGION}:vpc-0c0m000000000001"
    ecs = next(n for n in nodes if n.kind == "ecs_service").node_id
    assert (at[ecs].box_id, at[ecs].spans_azs) == (vpc, 2)
    cluster = next(n for n in nodes if n.kind == "rds_cluster").node_id
    # The cluster has no VPC of its own: its instances' VPC, spanning its three AZs.
    assert (at[cluster].box_id, at[cluster].spans_azs) == (vpc, 3)
    ng = next(n for n in nodes if n.kind == "eks_nodegroup").node_id
    eks = next(n for n in nodes if n.kind == "eks_cluster").node_id
    assert at[eks].box_id == vpc and at[ng].box_id == vpc  # a node group follows its cluster
    assert boxes(d)[vpc].label == "vpc-0c0m000000000001"  # no Name tag: the VPC id
    for kind in ("tgw_attachment", "vpce_gateway", "eigw"):
        node = next(n for n in nodes if n.kind == kind).node_id
        assert at[node].box_id == vpc, kind


def test_diagram_module_makes_no_aws_calls(monkeypatch: pytest.MonkeyPatch) -> None:
    import boto3
    import boto3.session

    def refuse(*_: Any, **__: Any) -> None:
        raise AssertionError("the diagram module built a boto3 client")

    monkeypatch.setattr(boto3, "client", refuse)
    monkeypatch.setattr(boto3.session.Session, "client", refuse)
    for name in ("three_tier", "serverless", "messy"):
        drawing(name)
    assert diagram.DIAGRAM_VERSION == "d2"
