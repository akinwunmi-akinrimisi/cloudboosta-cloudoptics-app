"""An application's AWS architecture diagram, placed but not laid out (ADR-023 section 7; cost
map stage 4).

``draw(nodes, subnet_types, edges, drawn_ids)`` turns one built snapshot's nodes, its edges and
subnet types, and one group's member and shared-use node ids into:

- a containment tree of boxes in the AWS conventions: Internet; AWS Cloud > (an AWS account,
  only when the application spans several) > Region > VPC > Availability Zone > subnet, with
  a "Region services" band inside each Region (outside its VPCs) and a "Global services" band
  inside AWS Cloud (outside every Region), and an Auto Scaling group box when its instances
  share one parent;
- every drawn resource placed in exactly one box (``Placed``);
- edges between drawn resources, collapsed through target groups and route tables, each with
  the weakest provenance along its chain (``graph.RANK``) and the first hop's evidence.

The browser lays the tree out (ELK); nothing here knows a coordinate. Pure: imports only the
model and graph modules, never a database or an AWS client. Same input in any order gives the
same output.

Bump ``DIAGRAM_VERSION`` whenever a placement, box or edge-collapse rule changes.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Literal

from cloudoptics.costmap.graph import EVIDENCE_MAX, RANK, Edge
from cloudoptics.costmap.model import STRUCTURAL_KINDS, MapNodeRecord

DIAGRAM_VERSION = "d2"  # d2: volumes of undrawn instances in their AZ; "Region unknown"

BoxKind = Literal[
    "internet",
    "aws_cloud",
    "account",
    "region",
    "region_services",
    "global_services",
    "vpc",
    "az",
    "subnet",
    "asg",
]
SubnetType = Literal["public", "private", "isolated"]

GLOBAL_KINDS = frozenset({"cloudfront", "route53_zone"})
REGION_SERVICE_KINDS = frozenset(
    {"s3_bucket", "dynamodb_table", "sqs_queue", "sns_topic", "apigw_rest", "apigw_http", "lambda"}
)
# The ASG is a box (or a badge), never a node; target groups are collapsed into edges.
NOT_DRAWN = STRUCTURAL_KINDS | {"target_group", "asg"}
VPC_EDGE_KINDS = frozenset({"igw", "eigw", "vpce_gateway", "tgw_attachment", "vpc_peering"})
# Drawn where the resource they are attached to is drawn (ADR-023 ambiguity A6, stage 4).
FOLLOWERS = frozenset({"ebs_volume", "elastic_ip", "eks_nodegroup"})
# What a subnet's route table can lead to on the drawing.
ROUTE_ENDS = frozenset({"nat_gateway", "vpce_gateway", "tgw_attachment", "vpc_peering", "igw"})
INTERNET_FACING = frozenset({"igw", "cloudfront", "apigw_rest", "apigw_http"})

SUBNET_LABELS: dict[str | None, str] = {
    "public": "Public subnet",
    "private": "Private subnet",
    "isolated": "Isolated subnet",
    None: "Subnet (couldn't check type)",
}


@dataclass(frozen=True, order=True)
class Box:
    box_id: str
    kind: BoxKind
    label: str
    parent: str | None
    subnet_type: SubnetType | None = None


@dataclass(frozen=True, order=True)
class Placed:
    node_id: str
    box_id: str
    spans_azs: int = 0  # > 1 when placed at VPC level because it spans AZs
    asg: str | None = None  # ASG name when the ASG is not drawn as a box
    standby_az: str | None = None  # RDS Multi-AZ SecondaryAvailabilityZone


@dataclass(frozen=True, order=True)
class DrawnEdge:
    src: str  # node_id, "internet" or a subnet box_id
    dst: str
    kind: str
    provenance: str  # the weakest along the collapsed chain (graph.RANK)
    confidence: str | None
    via: tuple[str, ...]  # collapsed kinds: ("target_group",), ("route_table",)
    evidence: str  # the first edge's evidence


@dataclass(frozen=True)
class Drawing:
    boxes: tuple[Box, ...]  # parents before children, then box_id
    placed: tuple[Placed, ...]  # by node_id
    not_drawn: tuple[str, ...]  # given ids not drawn (target groups, the ASG, unknown ids)
    edges: tuple[DrawnEdge, ...]


def _short(native_id: str) -> str:
    """The last part of an id or ARN (as ``group_routes.short_id``): never an ARN."""
    return native_id.rsplit("/", 1)[-1].rsplit(":", 1)[-1]


def _zones(n: MapNodeRecord) -> set[str]:
    zones = n.attrs.get("AvailabilityZones") or []
    out: set[str] = set()
    for z in zones if isinstance(zones, list) else []:
        if isinstance(z, dict) and isinstance(z.get("ZoneName"), str):
            out.add(z["ZoneName"])
        elif isinstance(z, str):
            out.add(z)
    return out


class _Plan:
    def __init__(
        self,
        nodes: Sequence[MapNodeRecord],
        subnet_types: Mapping[str, str | None],
        edges: Iterable[Edge],
        accounts: set[str],
    ) -> None:
        self.by_id: dict[str, MapNodeRecord] = {}
        for n in sorted(nodes, key=lambda x: x.node_id):
            self.by_id.setdefault(n.node_id, n)
        self.types = subnet_types
        self.edges = sorted(set(edges))
        self.out: dict[str, list[Edge]] = {}
        self.into: dict[str, list[Edge]] = {}
        for e in self.edges:
            self.out.setdefault(e.src, []).append(e)
            self.into.setdefault(e.dst, []).append(e)
        self.native: dict[tuple[str, str, str | None, str], MapNodeRecord] = {}
        for n in self.by_id.values():
            if n.kind in ("subnet", "vpc"):
                self.native.setdefault((n.kind, n.account_id, n.region, n.native_id), n)
        self.multi_account = len(accounts) > 1
        self.boxes: dict[str, Box] = {}

    # --- boxes --------------------------------------------------------------------------------

    def _box(self, box: Box) -> str:
        self.boxes.setdefault(box.box_id, box)
        return box.box_id

    def cloud(self) -> str:
        return self._box(Box("cloud", "aws_cloud", "AWS Cloud", None))

    def global_(self) -> str:
        return self._box(Box("global", "global_services", "Global services", self.cloud()))

    def region(self, a: str, r: str) -> str:
        parent = self.cloud()
        if self.multi_account:
            parent = self._box(Box(f"account:{a}", "account", f"AWS account {a}", parent))
        return self._box(Box(f"region:{a}:{r}", "region", r or "Region unknown", parent))

    def services(self, a: str, r: str) -> str:
        parent = self.region(a, r)
        return self._box(Box(f"services:{a}:{r}", "region_services", "Region services", parent))

    def vpc(self, a: str, r: str, vpc: str) -> str:
        node = self.native.get(("vpc", a, r, vpc))
        label = (node.name if node is not None and node.name else None) or vpc
        return self._box(Box(f"vpc:{a}:{r}:{vpc}", "vpc", label, self.region(a, r)))

    def az(self, a: str, r: str, vpc: str, az: str) -> str:
        return self._box(Box(f"az:{a}:{r}:{vpc}:{az}", "az", az, self.vpc(a, r, vpc)))

    def subnet(self, s: MapNodeRecord) -> str:
        a, r = s.account_id, s.region or ""
        if s.vpc_id and s.az:
            parent = self.az(a, r, s.vpc_id, s.az)
        elif s.vpc_id:
            parent = self.vpc(a, r, s.vpc_id)
        else:
            parent = self.region(a, r)
        found = self.types.get(s.node_id)
        kind: SubnetType | None = found if found in ("public", "private", "isolated") else None  # type: ignore[assignment]
        label = f"{SUBNET_LABELS[kind]} · {s.name or _short(s.native_id)}"
        return self._box(Box(f"subnet:{s.node_id}", "subnet", label, parent, kind))

    # --- lookups ------------------------------------------------------------------------------

    def subnet_of(self, n: MapNodeRecord, native: str | None) -> MapNodeRecord | None:
        if not native:
            return None
        return self.native.get(("subnet", n.account_id, n.region, native))

    def kind(self, node_id: str) -> str | None:
        n = self.by_id.get(node_id)
        return n.kind if n is not None else None

    # --- placement ----------------------------------------------------------------------------

    def _spans(self, n: MapNodeRecord) -> Placed | None:
        """Rule 4: resources that span Availability Zones sit at VPC level."""
        a, r = n.account_id, n.region or ""
        if n.kind in ("alb", "nlb") and n.vpc_id and len(_zones(n)) > 1:
            return Placed(n.node_id, self.vpc(a, r, n.vpc_id), spans_azs=len(_zones(n)))
        if n.kind == "ecs_service":
            config = (n.attrs.get("networkConfiguration") or {}).get("awsvpcConfiguration") or {}
            subnets = [self.subnet_of(n, str(s)) for s in config.get("subnets") or []]
            found = sorted({s.node_id: s for s in subnets if s is not None}.values(), key=_id)
            vpcs = {s.vpc_id for s in found}
            azs = {s.az for s in found}
            if found and len(vpcs) == 1 and None not in vpcs:
                vpc = str(found[0].vpc_id)
                if len(azs) > 1:
                    return Placed(n.node_id, self.vpc(a, r, vpc), spans_azs=len(azs))
                if len(found) == 1:
                    return Placed(n.node_id, self.subnet(found[0]))
                if found[0].az:
                    return Placed(n.node_id, self.az(a, r, vpc, found[0].az))
            return None
        if n.kind == "rds_cluster":
            cluster_vpc = n.vpc_id
            if not cluster_vpc:
                members = {
                    self.by_id[e.src].vpc_id
                    for e in self.into.get(n.node_id, [])
                    if e.kind == "member_of" and self.kind(e.src) == "rds_instance"
                }
                members.discard(None)
                cluster_vpc = members.pop() if len(members) == 1 else None
            if cluster_vpc:
                spans = len(_zones(n))
                box = self.vpc(a, r, cluster_vpc)
                return Placed(n.node_id, box, spans_azs=spans if spans > 1 else 0)
            return None
        if n.kind == "elasticache" and not n.az and n.vpc_id:
            return Placed(n.node_id, self.vpc(a, r, n.vpc_id))
        return None

    def place(self, n: MapNodeRecord) -> Placed:
        a, r = n.account_id, n.region
        standby = None
        if n.kind == "rds_instance" and n.attrs.get("MultiAZ"):
            second = n.attrs.get("SecondaryAvailabilityZone")
            standby = str(second) if second else None
        if n.kind in GLOBAL_KINDS:
            return Placed(n.node_id, self.global_())
        if n.kind in REGION_SERVICE_KINDS and r:
            return Placed(n.node_id, self.services(a, r))
        if n.kind in VPC_EDGE_KINDS and n.vpc_id and r:
            return Placed(n.node_id, self.vpc(a, r, n.vpc_id))
        if r:
            spans = self._spans(n)
            if spans is not None:
                return spans
        subnet = self.subnet_of(n, n.subnet_id)
        if subnet is not None:
            return Placed(n.node_id, self.subnet(subnet), standby_az=standby)
        if n.vpc_id and n.az and r:
            return Placed(n.node_id, self.az(a, r, n.vpc_id, n.az), standby_az=standby)
        if n.vpc_id and r:
            return Placed(n.node_id, self.vpc(a, r, n.vpc_id), standby_az=standby)
        if r:
            return Placed(n.node_id, self.services(a, r), standby_az=standby)
        return Placed(n.node_id, self.global_())

    def follow(self, n: MapNodeRecord, placed: Mapping[str, Placed]) -> Placed:
        """EBS volumes and Elastic IPs where their instance (or interface's subnet) is; a node
        group with its cluster. A volume whose instance is not drawn (another application holds
        it) goes in its Availability Zone in that instance's VPC. Else the ordinary rules."""
        wanted = "member_of" if n.kind == "eks_nodegroup" else "attached"
        targets = [e.dst for e in self.out.get(n.node_id, []) if e.kind == wanted]
        for dst in targets:
            if dst in placed:
                return Placed(n.node_id, placed[dst].box_id)
        for dst in targets:
            target = self.by_id.get(dst)
            subnet = self.subnet_of(target, target.subnet_id) if target is not None else None
            if target is not None and target.kind == "eni" and subnet is not None:
                return Placed(n.node_id, self.subnet(subnet))
        for dst in targets:
            target = self.by_id.get(dst)
            az = n.az or (target.az if target is not None else None)
            if n.kind == "ebs_volume" and target is not None and target.vpc_id and az:
                return Placed(n.node_id, self.az(n.account_id, n.region or "", target.vpc_id, az))
        return self.place(n)

    def auto_scaling(self, placed: dict[str, Placed]) -> None:
        """A box per Auto Scaling group whose drawn instances share one parent; else a badge."""
        for asg in sorted((n for n in self.by_id.values() if n.kind == "asg"), key=_id):
            members = sorted(
                {e.src for e in self.into.get(asg.node_id, []) if e.kind == "member_of"}
                & set(placed)
            )
            if not members:
                continue
            parents = {placed[m].box_id for m in members}
            name = asg.name or asg.native_id
            if len(parents) == 1:
                box = Box(
                    f"asg:{asg.node_id}", "asg", f"Auto Scaling group · {name}", parents.pop()
                )
                self._box(box)
                for m in members:
                    placed[m] = replace(placed[m], box_id=box.box_id)
            else:
                for m in members:
                    placed[m] = replace(placed[m], asg=name)

    # --- edges --------------------------------------------------------------------------------

    def _ends(self, hop: Edge, drawn: set[str]) -> list[tuple[str, list[Edge]]]:
        """Where a target group's target is drawn: the target, or an IP target's interface's
        instance."""
        if hop.dst in drawn:
            return [(hop.dst, [])]
        if self.kind(hop.dst) == "eni":
            return [
                (e.dst, [e])
                for e in self.out.get(hop.dst, [])
                if e.kind == "attached" and e.dst in drawn
            ]
        return []

    def edges_between(self, drawn: set[str], snapshot_id: str) -> tuple[DrawnEdge, ...]:
        found: list[DrawnEdge] = []
        for e in self.edges:
            sk, dk = self.kind(e.src), self.kind(e.dst)
            if e.src == e.dst:
                continue
            if e.kind == "targets" and sk in ("alb", "nlb") and dk == "target_group":
                if e.src not in drawn:
                    continue
                for hop in self.out.get(e.dst, []):
                    if hop.kind != "targets":
                        continue
                    for end, more in self._ends(hop, drawn):
                        found.append(_chain(e.src, end, "targets", [e, hop, *more], "target_group"))
            elif e.kind == "routes_to" and sk == "subnet" and dk == "route_table":
                box = f"subnet:{e.src}"
                if box not in self.boxes:
                    continue
                for hop in self.out.get(e.dst, []):
                    ends = hop.kind == "routes_to" and hop.dst in drawn
                    if ends and self.kind(hop.dst) in ROUTE_ENDS:
                        found.append(_chain(box, hop.dst, "routes_to", [e, hop], "route_table"))
            elif e.src in drawn and e.dst in drawn:
                found.append(
                    DrawnEdge(e.src, e.dst, e.kind, e.provenance, e.confidence, (), e.evidence)
                )
        for node_id in sorted(drawn):
            path = _internet_path(self.by_id[node_id])
            if path is not None:
                evidence = f"derived:internet-facing#{path}@{snapshot_id}"[:EVIDENCE_MAX]
                self._box(Box("internet", "internet", "Internet", None))
                found.append(
                    DrawnEdge("internet", node_id, "routes_to", "derived", None, (), evidence)
                )
        best: dict[tuple[str, str, str], DrawnEdge] = {}
        for d in found:
            key = (d.src, d.dst, d.kind)
            held = best.get(key)
            if held is None or (RANK[d.provenance], d) < (RANK[held.provenance], held):
                best[key] = d
        return tuple(sorted(best.values()))


def _id(n: MapNodeRecord) -> str:
    return n.node_id


def _chain(src: str, dst: str, kind: str, hops: list[Edge], via: str) -> DrawnEdge:
    weakest = max(hops, key=lambda h: RANK[h.provenance]).provenance
    confidence = next((h.confidence for h in hops if h.confidence is not None), None)
    return DrawnEdge(src, dst, kind, weakest, confidence, (via,), hops[0].evidence)


def _internet_path(n: MapNodeRecord) -> str | None:
    """The configuration that makes a drawn resource reachable from the internet, if any."""
    short = _short(n.native_id)
    if n.kind == "igw":
        return f"ec2:DescribeInternetGateways#InternetGateways[{n.native_id}]"
    if n.kind in ("alb", "nlb") and n.attrs.get("Scheme") == "internet-facing":
        return f"elbv2:DescribeLoadBalancers#LoadBalancers[{n.name or short}].Scheme"
    if n.kind == "cloudfront":
        return f"cloudfront:ListDistributions#DistributionList.Items[{short}]"
    if n.kind == "apigw_rest":
        return f"apigateway:GetRestApis#items[{short}]"
    if n.kind == "apigw_http":
        return f"apigatewayv2:GetApis#Items[{short}]"
    return None


def _depth(boxes: Mapping[str, Box], box: Box) -> int:
    depth = 0
    parent = box.parent
    while parent is not None:
        depth += 1
        parent = boxes[parent].parent
    return depth


def draw(
    nodes: Sequence[MapNodeRecord],
    subnet_types: Mapping[str, str | None],
    edges: Sequence[Edge],
    drawn_ids: Collection[str],
    *,
    snapshot_id: str = "",
) -> Drawing:
    """``drawn_ids``: the group's member and shared-use node ids. Those of a kind in
    ``NOT_DRAWN``, or not in ``nodes``, come back in ``not_drawn``. ``snapshot_id`` goes into
    the evidence of the derived internet edges."""
    known = {n.node_id: n for n in nodes}
    wanted = sorted(set(drawn_ids))
    drawn = [i for i in wanted if i in known and known[i].kind not in NOT_DRAWN]
    drawn_set = set(drawn)
    plan = _Plan(nodes, subnet_types, edges, {known[i].account_id for i in drawn})
    placed: dict[str, Placed] = {}
    for node_id in drawn:
        n = plan.by_id[node_id]
        if n.kind not in FOLLOWERS:
            placed[node_id] = plan.place(n)
    plan.auto_scaling(placed)
    for node_id in drawn:
        n = plan.by_id[node_id]
        if n.kind in FOLLOWERS:
            placed[node_id] = plan.follow(n, placed)
    out_edges = plan.edges_between(drawn_set, snapshot_id)
    boxes = plan.boxes
    ordered = sorted(boxes.values(), key=lambda b: (_depth(boxes, b), b.box_id))
    return Drawing(
        boxes=tuple(ordered),
        placed=tuple(placed[i] for i in sorted(placed)),
        not_drawn=tuple(i for i in wanted if i not in drawn_set),
        edges=out_edges,
    )
