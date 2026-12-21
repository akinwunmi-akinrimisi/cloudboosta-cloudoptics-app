"""Workloads from a confirmed application's graph, and the profiling ceiling (ADR-024 §2.1, S5b.2).

A **workload** is one compute component of an application together with its front door and its
data stores. ``derive`` reads the ADR-023 graph of one snapshot (nodes, edges), the application's
memberships and allocated shares, and the node costs read back from ``map_cost``:

| Kind | From |
|---|---|
| ``asg`` | a synthetic ``asg`` node and the instances ``member_of`` it |
| ``ec2_set`` | instances in no Auto Scaling group, one set per set of target groups; an instance
  behind no target group is its own set (``single_instance``) |
| ``ecs_service`` | each ``ecs_service`` node |
| ``eks_cluster`` | an ``eks_cluster`` node and the node groups ``member_of`` it (metrics
  only, D3) |
| ``lambda_fn`` | each ``lambda`` node (found from the bill, tags, event source mappings or a
  target group) |
| ``static_site`` | an S3 bucket with data transfer on the bill, with the application's CloudFront
  distributions as its front door; or a bill-only Amplify app (``BillResource``) |
| ``apprunner_svc`` | bill only (``BillResource``): App Runner has no map node |
| ``db`` | an RDS cluster with its instances, an RDS instance in no cluster, a DynamoDB table |

Front doors are the target groups that target a workload's nodes and the load balancers in front
of them; for a function, also the queues that invoke it (its demand, §2.4). Data stores are the
data nodes its nodes ``use`` (inferred edges) or that invoke it through a stream.

**Shared resources keep their ADR-023 allocated share** (§2.1): ``month_cost_usd`` sums, over the
workload's own nodes, each node's cost over the cost period (the last 30 complete days) times the
application's share of it. A membership without a stored share counts 0, never 1 (the same fail
safe as the cost routes). ``month_list_usd`` is the same sum of list cost, or ``None`` when any
summed line has none (never a partial sum, X9).

``workload_id`` is ``"w-" + sha256(f"{kind}|{primary_node}")[:16]``: path-safe and stable, so the
same graph in any order gives the same ids and the same sorted output (S49).

Pure (S40): no AWS, database or model calls.
"""

from __future__ import annotations

import hashlib
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from decimal import ROUND_HALF_EVEN, Decimal
from typing import TYPE_CHECKING, Literal
from uuid import UUID

if TYPE_CHECKING:
    from cloudoptics.costmap.allocation import MembershipRow, Share
    from cloudoptics.costmap.costjoin import NodeCost
    from cloudoptics.costmap.graph import Edge
    from cloudoptics.costmap.model import MapNodeRecord

WorkloadKind = Literal[
    "asg",
    "ec2_set",
    "ecs_service",
    "eks_cluster",
    "lambda_fn",
    "apprunner_svc",
    "static_site",
    "db",
]
KINDS: tuple[str, ...] = (
    "asg",
    "ec2_set",
    "ecs_service",
    "eks_cluster",
    "lambda_fn",
    "apprunner_svc",
    "static_site",
    "db",
)
#: FQ6 (founder, 20 Dec 2026): at most 50 workloads profiled per connection.
WORKLOAD_CEILING = 50
MICRO = Decimal("0.000001")
LB_KINDS = frozenset({"alb", "nlb"})
DATA_KINDS = frozenset({"rds_instance", "rds_cluster", "dynamodb_table", "elasticache"})
QUEUE_KINDS = frozenset({"sqs_queue"})


@dataclass(frozen=True, order=True)
class Workload:
    workload_id: str
    group_id: UUID
    kind: WorkloadKind
    primary_node: str
    node_ids: tuple[str, ...]
    front_door_ids: tuple[str, ...]
    data_store_ids: tuple[str, ...]
    region: str
    month_cost_usd: Decimal
    month_list_usd: Decimal | None

    @property
    def single_instance(self) -> bool:
        """An instance set of one instance (no other instance shares its load)."""
        return self.kind == "ec2_set" and len(self.compute_ids) == 1

    @property
    def compute_ids(self) -> tuple[str, ...]:
        """The workload's nodes other than attached volumes."""
        return tuple(n for n in self.node_ids if ":vol-" not in n)


@dataclass(frozen=True, order=True)
class BillResource:
    """A workload the map has no node for, seen on the bill only (App Runner, Amplify).

    The caller decides its application; nothing here guesses one."""

    group_id: UUID
    kind: Literal["apprunner_svc", "static_site"]
    resource_id: str
    region: str
    cost_usd: Decimal
    list_usd: Decimal | None = None


def workload_id(kind: str, primary_node: str) -> str:
    digest = hashlib.sha256(f"{kind}|{primary_node}".encode()).hexdigest()
    return "w-" + digest[:16]


def _money(value: Decimal) -> Decimal:
    return value.quantize(MICRO, rounding=ROUND_HALF_EVEN)


class _Index:
    def __init__(self, nodes: Sequence[MapNodeRecord], edges: Sequence[Edge]) -> None:
        self.by_id = {n.node_id: n for n in nodes}
        self.out: dict[tuple[str, str], set[str]] = defaultdict(set)
        self.into: dict[tuple[str, str], set[str]] = defaultdict(set)
        for e in edges:
            self.out[(e.src, e.kind)].add(e.dst)
            self.into[(e.dst, e.kind)].add(e.src)

    def kind(self, node_id: str) -> str | None:
        node = self.by_id.get(node_id)
        return node.kind if node else None

    def sources(self, node_id: str, edge: str, kinds: Iterable[str]) -> set[str]:
        wanted = set(kinds)
        return {s for s in self.into[(node_id, edge)] if self.kind(s) in wanted}

    def targets(self, node_id: str, edge: str, kinds: Iterable[str]) -> set[str]:
        wanted = set(kinds)
        return {d for d in self.out[(node_id, edge)] if self.kind(d) in wanted}

    def volumes(self, instance: str) -> set[str]:
        return self.sources(instance, "attached", ("ebs_volume",))

    def target_groups(self, node_ids: Iterable[str]) -> set[str]:
        return {tg for n in node_ids for tg in self.sources(n, "targets", ("target_group",))}

    def front_doors(self, node_ids: Iterable[str]) -> set[str]:
        groups = self.target_groups(node_ids)
        lbs = {lb for tg in groups for lb in self.sources(tg, "targets", LB_KINDS)}
        return groups | lbs

    def data_stores(self, node_ids: Iterable[str]) -> set[str]:
        ids = list(node_ids)
        used = {d for n in ids for d in self.targets(n, "uses", DATA_KINDS)}
        streams = {s for n in ids for s in self.sources(n, "invokes", DATA_KINDS)}
        return used | streams


class _Costs:
    def __init__(self, costs: Sequence[NodeCost], shares: Mapping[str, Decimal]) -> None:
        self.cost: dict[str, Decimal] = defaultdict(Decimal)
        self.list: dict[str, Decimal | None] = {}
        self.data_transfer: dict[str, Decimal] = defaultdict(Decimal)
        for c in costs:
            self.cost[c.node_id] += c.cost_usd
            held = self.list.get(c.node_id, Decimal(0))
            self.list[c.node_id] = None if held is None or c.list_usd is None else held + c.list_usd
            if c.usage_group == "data_transfer":
                self.data_transfer[c.node_id] += c.cost_usd
        self.shares = shares

    def month(self, node_ids: Iterable[str]) -> tuple[Decimal, Decimal | None]:
        total = Decimal(0)
        listed: Decimal | None = Decimal(0)
        for n in node_ids:
            share = self.shares.get(n, Decimal(0))
            total += self.cost.get(n, Decimal(0)) * share
            if n in self.cost:
                line = self.list.get(n)
                listed = None if listed is None or line is None else listed + line * share
        return _money(total), None if listed is None else _money(listed)


def _region(index: _Index, primary: str) -> str:
    node = index.by_id.get(primary)
    return (node.region if node and node.region else None) or "global"


def derive(
    nodes: Sequence[MapNodeRecord],
    edges: Sequence[Edge],
    members: Sequence[MembershipRow],
    shares: Sequence[Share],
    costs: Sequence[NodeCost],
    group_id: UUID,
    *,
    bill: Sequence[BillResource] = (),
) -> list[Workload]:
    """The application's workloads (ADR-024 §2.1), sorted by ``workload_id``.

    ``nodes`` must include the build's synthetic ``asg`` nodes; ``costs`` are the snapshot's node
    costs over the cost period; ``bill`` holds the bill-only resources already placed in this
    application by the caller."""
    g = str(group_id)
    index = _Index(nodes, edges)
    mine = {m.node_id for m in members if m.group_id == g and m.node_id in index.by_id}
    share = {s.node_id: s.share for s in shares if s.group_id == g}
    money = _Costs(costs, share)
    out: list[Workload] = []

    def add(
        kind: WorkloadKind,
        primary: str,
        node_ids: Iterable[str],
        front: Iterable[str] = (),
        data: Iterable[str] = (),
    ) -> None:
        own = tuple(sorted(set(node_ids)))
        cost, listed = money.month(own)
        out.append(
            Workload(
                workload_id=workload_id(kind, primary),
                group_id=group_id,
                kind=kind,
                primary_node=primary,
                node_ids=own,
                front_door_ids=tuple(sorted(set(front) - set(own))),
                data_store_ids=tuple(sorted(set(data) - set(own))),
                region=_region(index, primary),
                month_cost_usd=cost,
                month_list_usd=listed,
            )
        )

    def of_kind(kind: str) -> list[str]:
        return sorted(n for n in mine if index.kind(n) == kind)

    # Auto Scaling groups: the group node, its instances and their volumes.
    instances = of_kind("ec2_instance")
    asgs = set(of_kind("asg"))
    for inst in instances:
        asgs |= index.targets(inst, "member_of", ("asg",))
    in_asg: set[str] = set()
    for asg in sorted(asgs):
        members_of = index.sources(asg, "member_of", ("ec2_instance",))
        in_asg |= members_of
        vols = {v for i in members_of for v in index.volumes(i)}
        add(
            "asg",
            asg,
            {asg, *members_of, *vols},
            index.front_doors(members_of),
            index.data_stores(members_of),
        )

    # Instances in no Auto Scaling group: one set per set of target groups.
    sets: dict[frozenset[str], list[str]] = defaultdict(list)
    for inst in instances:
        if inst in in_asg:
            continue
        groups = frozenset(index.target_groups([inst]))
        sets[groups if groups else frozenset({inst})].append(inst)
    for group_insts in sets.values():
        vols = {v for i in group_insts for v in index.volumes(i)}
        add(
            "ec2_set",
            min(group_insts),
            {*group_insts, *vols},
            index.front_doors(group_insts),
            index.data_stores(group_insts),
        )

    for svc in of_kind("ecs_service"):
        add("ecs_service", svc, {svc}, index.front_doors([svc]), index.data_stores([svc]))

    for cluster in of_kind("eks_cluster"):
        nodegroups = index.sources(cluster, "member_of", ("eks_nodegroup",))
        add("eks_cluster", cluster, {cluster, *nodegroups}, (), index.data_stores([cluster]))

    for fn in of_kind("lambda"):
        queues = index.sources(fn, "invokes", QUEUE_KINDS)
        add("lambda_fn", fn, {fn}, index.front_doors([fn]) | queues, index.data_stores([fn]))

    distributions = of_kind("cloudfront")
    for bucket in of_kind("s3_bucket"):
        if money.data_transfer.get(bucket, Decimal(0)) > 0:
            add("static_site", bucket, {bucket}, distributions)

    clustered: set[str] = set()
    for cluster in of_kind("rds_cluster"):
        db_instances = index.sources(cluster, "member_of", ("rds_instance",))
        clustered |= db_instances
        add("db", cluster, {cluster, *db_instances})
    for db in of_kind("rds_instance"):
        if db not in clustered:
            add("db", db, {db})
    for table in of_kind("dynamodb_table"):
        add("db", table, {table})

    for item in sorted(r for r in bill if r.group_id == group_id):
        out.append(
            Workload(
                workload_id=workload_id(item.kind, item.resource_id),
                group_id=group_id,
                kind=item.kind,
                primary_node=item.resource_id,
                node_ids=(),
                front_door_ids=(),
                data_store_ids=(),
                region=item.region,
                month_cost_usd=_money(item.cost_usd),
                month_list_usd=None if item.list_usd is None else _money(item.list_usd),
            )
        )
    return sorted(out)


def apply_ceiling(
    ws: Sequence[Workload], limit: int = WORKLOAD_CEILING
) -> tuple[list[Workload], list[Workload]]:
    """(profiled, over the limit): the ``limit`` costliest workloads of a connection, across its
    applications, by ``month_cost_usd`` descending then ``workload_id`` (FQ6)."""
    ranked = sorted(ws, key=lambda w: (-w.month_cost_usd, w.workload_id))
    return ranked[:limit], ranked[limit:]
