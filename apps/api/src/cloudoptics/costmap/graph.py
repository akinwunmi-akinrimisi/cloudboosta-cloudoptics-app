"""How a snapshot's resources connect (ADR-023 section 3; cost map stage 2).

``derive(nodes, snapshot_id, coverage)`` reads the nodes the S1 collectors stored and returns
edges ``(src, dst, kind, provenance, evidence, confidence)``, a type for every subnet, and the
synthetic Auto Scaling group nodes. Pure: no I/O and no AWS calls.

- Every edge names where it came from. ``config``: read from one field. ``derived``: computed
  deterministically from config (the main route table, an IP target's interface, a NAT in a
  public subnet, an instance's ``aws:autoscaling:groupName`` tag). ``inferred``: a rule-based
  guess with a confidence (security group references; ``security_groups``). Nothing here
  turns an inferred edge into a fact.
- ``evidence`` is ``<api>#<response path>@<snapshot>``. Items are selected by their id
  (``RouteTables[rtb-1].Routes[2].NatGatewayId``) where the stored node no longer knows the
  item's position in the response.
- An edge whose endpoint is not a node is dropped and counted (``dangling``); it is never
  invented. When two rules give the same ``(src, dst, kind)`` the strongest provenance wins.
- Output is sorted, so the same nodes in any order give the same graph.

Bump ``GRAPH_VERSION`` whenever an edge or subnet rule changes: the hourly build sweep rebuilds
every newest snapshot whose ``graph_version`` differs.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from cloudoptics.costmap import graph_routes, security_groups
from cloudoptics.costmap.model import MapNodeRecord, function_arn, node_id

GRAPH_VERSION = "g1"
Provenance = Literal["config", "derived", "inferred", "customer", "bill"]
EdgeKind = Literal[
    "routes_to", "targets", "attached", "member_of", "invokes", "dlq", "allowed", "uses"
]
EVIDENCE_MAX = 512
ASG_TAG = "aws:autoscaling:groupName"
# Strongest first: a fact beats a derivation beats a guess.
RANK: dict[str, int] = {"customer": 0, "config": 1, "derived": 2, "inferred": 3, "bill": 4}


@dataclass(frozen=True, order=True)
class Edge:
    src: str
    dst: str
    kind: str
    provenance: str
    evidence: str
    confidence: str | None = None  # set only on inferred edges


@dataclass(frozen=True)
class Graph:
    edges: tuple[Edge, ...]  # sorted, unique on (src, dst, kind)
    subnet_types: Mapping[str, str | None]  # subnet node_id -> public | private | isolated | None
    synthetic: tuple[MapNodeRecord, ...]  # asg nodes
    unknown: frozenset[str]  # "route_tables" (couldn't read routes), "dangling" (dropped edges)
    dangling: int = 0  # edges dropped because an endpoint is not a node


def strongest(edges: Iterable[Edge]) -> tuple[Edge, ...]:
    """One edge per ``(src, dst, kind)``: the strongest provenance, then the smallest edge."""
    best: dict[tuple[str, str, str], Edge] = {}
    for e in edges:
        key = (e.src, e.dst, e.kind)
        held = best.get(key)
        if held is None or (RANK[e.provenance], e) < (RANK[held.provenance], held):
            best[key] = e
    return tuple(sorted(best.values()))


def _gateway_endpoint(b: _Builder) -> Callable[[MapNodeRecord, str], bool]:
    kinds = {n.node_id: n.kind for n in b.nodes}

    def check(table: MapNodeRecord, endpoint_id: str) -> bool:
        found = b.native(table, endpoint_id)
        return found is not None and kinds.get(found) == "vpce_gateway"

    return check


class _Builder:
    def __init__(self, nodes: Sequence[MapNodeRecord], snapshot_id: str) -> None:
        self.nodes = sorted(nodes, key=lambda n: n.node_id)
        self.at = f"@{snapshot_id}"
        self.ids = {n.node_id for n in self.nodes}
        self.by_native = {(n.account_id, n.region, n.native_id): n.node_id for n in self.nodes}
        self.by_arn: dict[str, str] = {}
        for n in self.nodes:
            if n.arn:
                self.by_arn.setdefault(n.arn, n.node_id)
        self.edges: list[Edge] = []
        self.dangling = 0

    def kind(self, kind: str) -> list[MapNodeRecord]:
        return [n for n in self.nodes if n.kind == kind]

    def native(self, near: MapNodeRecord, native_id: str) -> str | None:
        return self.by_native.get((near.account_id, near.region, native_id))

    def emit(
        self,
        src: str | None,
        dst: str | None,
        kind: str,
        provenance: str,
        evidence: str,
        confidence: str | None = None,
    ) -> None:
        if src is None or dst is None or src not in self.ids or dst not in self.ids:
            self.dangling += 1
            return
        evidence = evidence[:EVIDENCE_MAX]
        self.edges.append(Edge(src, dst, kind, provenance, evidence, confidence))


def _tgw_attachment(b: _Builder) -> Any:
    found: dict[tuple[str, str | None, str | None, str], str] = {}
    for a in b.kind("tgw_attachment"):
        tgw = str(a.attrs.get("TransitGatewayId") or "")
        found.setdefault((a.account_id, a.region, a.vpc_id, tgw), a.node_id)

    def lookup(table: MapNodeRecord, tgw: str) -> str | None:
        return found.get((table.account_id, table.region, table.vpc_id, tgw))

    return lookup


def _load_balancing(b: _Builder) -> None:
    eni_by_ip: dict[tuple[str, str | None, str | None, str], list[str]] = {}
    for e in b.kind("eni"):
        ip = e.attrs.get("PrivateIpAddress")
        if isinstance(ip, str):
            eni_by_ip.setdefault((e.account_id, e.region, e.vpc_id, ip), []).append(e.node_id)
    for tg in b.kind("target_group"):
        tg_path = f"elbv2:DescribeTargetGroups#TargetGroups[{tg.native_id}]"
        for i, lb in enumerate(tg.attrs.get("LoadBalancerArns") or []):
            path = f"{tg_path}.LoadBalancerArns[{i}]{b.at}"
            b.emit(b.by_arn.get(str(lb)), tg.node_id, "targets", "config", path)
        ttype = tg.attrs.get("TargetType")
        for i, target in enumerate(tg.attrs.get("Targets") or []):
            tid = str(target.get("Id") or "")
            path = f"elbv2:DescribeTargetHealth#TargetHealthDescriptions[{i}].Target.Id"
            if ttype == "ip":
                found = eni_by_ip.get((tg.account_id, tg.region, tg.vpc_id, tid), [])
                dst = found[0] if len(found) == 1 else None  # never pick among two
                where = f"derived:ip-target-to-interface({tg.vpc_id})#{path}"
                b.emit(tg.node_id, dst, "targets", "derived", f"{where}{b.at}")
            elif tid.startswith("arn:"):
                b.emit(
                    tg.node_id, b.by_arn.get(function_arn(tid)), "targets", "config", path + b.at
                )
            else:
                b.emit(tg.node_id, b.native(tg, tid), "targets", "config", path + b.at)
    for kind, api in (
        ("listener", "elbv2:DescribeListeners#Listeners"),
        ("listener_rule", "elbv2:DescribeRules#Rules"),
    ):
        for n in b.kind(kind):
            for i, action in enumerate(n.attrs.get("Actions") or []):
                for j, arn in enumerate(action.get("TargetGroupArns") or []):
                    path = f"{api}[{n.native_id}].Actions[{i}].TargetGroupArns[{j}]{b.at}"
                    b.emit(n.node_id, b.by_arn.get(str(arn)), "targets", "config", path)
    for svc in b.kind("ecs_service"):
        for i, lb in enumerate(svc.attrs.get("loadBalancers") or []):
            path = f"ecs:DescribeServices#services[{svc.native_id}].loadBalancers[{i}]"
            tg_id = b.by_arn.get(str(lb.get("targetGroupArn") or ""))
            b.emit(tg_id, svc.node_id, "targets", "config", f"{path}.targetGroupArn{b.at}")


def _attachments(b: _Builder) -> None:
    for vol in b.kind("ebs_volume"):
        for i, instance in enumerate(vol.attrs.get("InstanceIds") or []):
            path = f"ec2:DescribeVolumes#Volumes[{vol.native_id}].Attachments[{i}].InstanceId"
            b.emit(vol.node_id, b.native(vol, str(instance)), "attached", "config", path + b.at)
    for eni in b.kind("eni"):
        instance = (eni.attrs.get("Attachment") or {}).get("InstanceId")
        if instance:
            path = f"ec2:DescribeNetworkInterfaces#NetworkInterfaces[{eni.native_id}]"
            path += f".Attachment.InstanceId{b.at}"
            b.emit(eni.node_id, b.native(eni, str(instance)), "attached", "config", path)
    for ip in b.kind("elastic_ip"):
        for field_ in ("InstanceId", "NetworkInterfaceId"):
            target = ip.attrs.get(field_)
            if target:
                path = f"ec2:DescribeAddresses#Addresses[{ip.native_id}].{field_}{b.at}"
                b.emit(ip.node_id, b.native(ip, str(target)), "attached", "config", path)


def _membership(b: _Builder) -> list[MapNodeRecord]:
    clusters = {(c.account_id, c.region, c.name): c.node_id for c in b.kind("rds_cluster")}
    for db in b.kind("rds_instance"):
        cluster = db.attrs.get("DBClusterIdentifier")
        if cluster:
            path = f"rds:DescribeDBInstances#DBInstances[{db.name}].DBClusterIdentifier{b.at}"
            dst = clusters.get((db.account_id, db.region, str(cluster)))
            b.emit(db.node_id, dst, "member_of", "config", path)
    for ng in b.kind("eks_nodegroup"):
        cluster = ng.attrs.get("clusterName")
        if cluster:
            path = f"eks:DescribeNodegroup#nodegroup[{ng.native_id}].clusterName{b.at}"
            b.emit(ng.node_id, b.native(ng, str(cluster)), "member_of", "config", path)
    return _auto_scaling(b)


def _auto_scaling(b: _Builder) -> list[MapNodeRecord]:
    """Synthetic ``asg`` nodes from the AWS-applied ``aws:autoscaling:groupName`` tag.

    The node keeps the tags every instance of the group shares (the group's propagated
    tags) and their common stack; its ``node_id`` is ``<account>:<region>:asg:<name>`` so it
    never collides with a collected node whose native id is the same name.
    """
    groups: dict[tuple[str, str | None, str], list[MapNodeRecord]] = {}
    for instance in b.kind("ec2_instance"):
        name = instance.tags.get(ASG_TAG)
        if name:
            groups.setdefault((instance.account_id, instance.region, name), []).append(instance)
    out: list[MapNodeRecord] = []
    for (account_id, region, name), members in sorted(groups.items()):
        shared = dict(members[0].tags)
        for m in members[1:]:
            shared = {k: v for k, v in shared.items() if m.tags.get(k) == v}
        vpcs = {m.vpc_id for m in members}
        stacks = {m.cfn_stack for m in members}
        asg = MapNodeRecord(
            node_id=node_id(account_id, region, f"asg:{name}"),
            kind="asg",
            native_id=name,
            account_id=account_id,
            region=region,
            vpc_id=vpcs.pop() if len(vpcs) == 1 else None,
            name=name,
            tags=dict(sorted(shared.items())),
            cfn_stack=stacks.pop() if len(stacks) == 1 else None,
            attrs={"seenVia": ASG_TAG, "InstanceCount": len(members)},
        )
        out.append(asg)
        b.ids.add(asg.node_id)
        for m in members:
            path = f"derived:tag({ASG_TAG})#ec2:DescribeInstances#Instances[{m.native_id}].Tags"
            b.emit(m.node_id, asg.node_id, "member_of", "derived", f"{path}{b.at}")
    return out


def _serverless(b: _Builder) -> None:
    streams = {}
    for table in b.kind("dynamodb_table"):
        stream = table.attrs.get("LatestStreamArn")
        if isinstance(stream, str):
            streams[stream] = table.node_id
    for esm in b.kind("event_source_mapping"):
        source = str(esm.attrs.get("EventSourceArn") or "")
        fn = b.by_arn.get(function_arn(str(esm.attrs.get("FunctionArn") or "")))
        src = streams.get(source) if ":dynamodb:" in source else b.by_arn.get(source)
        path = f"lambda:ListEventSourceMappings#EventSourceMappings[{esm.native_id}]"
        b.emit(src, fn, "invokes", "config", f"{path}.EventSourceArn{b.at}")
    for queue in b.kind("sqs_queue"):
        dlq = (queue.attrs.get("RedrivePolicy") or {}).get("deadLetterTargetArn")
        if dlq:
            path = f"sqs:GetQueueAttributes#Attributes[{queue.name}]"
            path += f".RedrivePolicy.deadLetterTargetArn{b.at}"
            b.emit(queue.node_id, b.by_arn.get(str(dlq)), "dlq", "config", path)


def derive(nodes: Sequence[MapNodeRecord], snapshot_id: str, coverage: Mapping[str, Any]) -> Graph:
    b = _Builder(nodes, snapshot_id)
    unknown: set[str] = set()
    subnets = b.kind("subnet")
    tables = graph_routes.RouteTables(b.nodes)
    readable = [s for s in subnets if graph_routes.routes_read(coverage, s.region)]
    types: dict[str, str | None] = {s.node_id: None for s in subnets}
    if len(readable) < len(subnets):
        unknown.add("route_tables")
    for s in readable:
        table, _ = tables.for_subnet(s)
        types[s.node_id] = graph_routes.subnet_type(table, _gateway_endpoint(b))
    if readable:
        graph_routes.route_edges(tables, readable, b.native, _tgw_attachment(b), b.emit, b.at)
    _nat_to_igw(b, tables, types)
    _load_balancing(b)
    _attachments(b)
    synthetic = _membership(b)
    _serverless(b)
    for e in security_groups.edges(b.nodes, snapshot_id):
        b.emit(e.src, e.dst, e.kind, e.provenance, e.evidence, e.confidence)
    if b.dangling:
        unknown.add("dangling")
    return Graph(
        edges=strongest(b.edges),
        subnet_types=dict(sorted(types.items())),
        synthetic=tuple(synthetic),
        unknown=frozenset(unknown),
        dangling=b.dangling,
    )


def _nat_to_igw(
    b: _Builder, tables: graph_routes.RouteTables, types: dict[str, str | None]
) -> None:
    """A NAT gateway in a public subnet reaches the internet through that subnet's gateway."""
    subnets = {s.node_id: s for s in b.kind("subnet")}
    for nat in b.kind("nat_gateway"):
        subnet = subnets.get(b.native(nat, str(nat.subnet_id or "")) or "")
        if subnet is None or types.get(subnet.node_id) != "public":
            continue
        table, _ = tables.for_subnet(subnet)
        for route in (table.attrs.get("Routes") or []) if table else []:
            gateway = str(route.get("GatewayId") or "")
            if route.get("State") == "active" and gateway.startswith("igw-"):
                path = f"derived:nat-in-public-subnet({subnet.native_id})"
                path += f"#ec2:DescribeNatGateways#NatGateways[{nat.native_id}].SubnetId{b.at}"
                b.emit(nat.node_id, b.native(nat, gateway), "routes_to", "derived", path)
                break
