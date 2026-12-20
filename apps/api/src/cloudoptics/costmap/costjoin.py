"""Join bill lines to a snapshot's nodes (ADR-023 section 5; cost map stage 3, plan A5).

Each bill line (``cost_resource_daily`` summed over the cost period) lands on at most one node:

1. exact ARN (a Lambda ARN without its ``:alias``/``:version`` qualifier);
2. exact native id in the same account, and the same Region or a global node (a node whose
   native id is an ARN also answers to the ARN's resource part: ``shop-db``, ``orders``,
   ``app/shop-alb/50dc6c495c0c9188``; owner test T4 records which form each service bills);
3. an S3 prefix ARN ``arn:<p>:s3:::<bucket>/<prefix>`` on the bucket of the same account;
4. an ECS task ARN ``arn:<p>:ecs:<r>:<a>:task/<cluster>/<id>`` on the service named by the
   ECS-managed tag ``aws:ecs:serviceName`` in that cluster, else the cluster's only service,
   else unmatched with "Fargate tasks in cluster {cluster} (service unknown)";
5. ties: member kinds before infrastructure before structural, then ``node_id``, counted in
   ``stats.ambiguous``;
6. no match: costed but not discovered.

AWS container split lines (ECS tasks and EKS pods on an EC2 instance) move cost from the
instance to the service (or the EKS cluster, per namespace). The instance keeps the rest, the
moved total never exceeds what the instance billed (``stats.clamped``), and the sum is exact.
The instance's list cost and Savings Plan and RI covered cost (ADR-024 A1, X9) move in the
same proportion as its cost, scaled once (``_scale``) so the instance's totals stay exact too.
Networking split lines are grouped per NAT gateway for ``allocation``.

Tag keys are compared without case or punctuation, so the CUR 2.0 ``resource_tags`` key
(``aws_ecs_service_name``) and the tag itself (``aws:ecs:serviceName``) both work (T12).

Pure: no I/O, no AWS, Decimal only. Output is sorted, so the same input in any order gives the
same result.
"""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from decimal import ROUND_FLOOR, Decimal
from typing import Any, Literal

from cloudoptics.costmap.model import (
    INFRA_KINDS,
    MEMBER_KINDS,
    STRUCTURAL_KINDS,
    MapNodeRecord,
    function_arn,
)
from cloudoptics.costmap.usage_groups import usage_group

MICRO = Decimal("0.000001")
ZERO = Decimal(0)
DETAIL_MAX = 64

_ECS_TASK = re.compile(r"^arn:(?P<p>[^:]+):ecs:(?P<r>[^:]*):(?P<a>[0-9]{12}):task/(?P<c>[^/]+)/")
_S3_PREFIX = re.compile(r"^arn:[^:]+:s3:::(?P<b>[^/]+)/")


@dataclass(frozen=True)
class BillLine:
    """One ``cost_resource_daily`` aggregate over the period."""

    account_id: str
    region: str | None
    service_code: str
    usage_type: str
    resource_id: str
    cost_usd: Decimal
    tags: Mapping[str, str]
    # Set when the line already sums one usage group of the resource (``costs`` aggregates in
    # SQL by group: the join needs no finer grain); else derived from ``usage_type``.
    usage_group: str | None = None
    # ADR-024 A1 and X9: None unless every bill row summed has it (a day loaded before
    # migration 0062, a line without list cost): "couldn't check", never zero.
    list_usd: Decimal | None = None
    sp_usd: Decimal | None = None  # effective cost a Savings Plan covered
    ri_usd: Decimal | None = None  # effective cost an RI covered

    @property
    def group(self) -> str:
        return self.usage_group or usage_group(self.usage_type)


@dataclass(frozen=True)
class SplitLine:
    """One ``cost_split_daily`` aggregate over the period."""

    kind: Literal["container", "networking"]
    account_id: str
    region: str | None
    parent_resource_id: str
    resource_id: str
    usage_type: str
    cost_usd: Decimal  # split + unused (container); split (networking)
    first_day: date
    tags: Mapping[str, str]


@dataclass(frozen=True, order=True)
class NodeCost:
    node_id: str
    usage_group: str
    source: Literal["bill", "aws_split"]
    origin_resource_id: str
    cost_usd: Decimal
    detail: str | None = None
    first_split_day: date | None = None
    list_usd: Decimal | None = None
    sp_usd: Decimal | None = None
    ri_usd: Decimal | None = None


@dataclass(frozen=True, order=True)
class Unmatched:
    account_id: str
    region: str | None
    service_code: str
    resource_id: str
    cost_usd: Decimal
    label: str | None
    list_usd: Decimal | None = None
    sp_usd: Decimal | None = None
    ri_usd: Decimal | None = None


@dataclass(frozen=True)
class JoinStats:
    """Counts only (stored in ``map_snapshot.cost_stats``; owner tests T4 and T9 read them)."""

    by_rule: Mapping[str, int]
    by_service_unmatched: Mapping[str, int]
    data_transfer_with_id: int
    ambiguous: int
    clamped: int


@dataclass(frozen=True)
class JoinResult:
    node_costs: tuple[NodeCost, ...]
    unmatched: tuple[Unmatched, ...]
    stats: JoinStats
    networking: Mapping[str, tuple[SplitLine, ...]]  # NAT node_id -> its networking lines


RULES = ("arn", "native_id", "s3_prefix", "ecs_task", "none")


def tag_key(key: str) -> str:
    return re.sub(r"[^a-z0-9]", "", key.lower())


def tag(tags: Mapping[str, str], key: str) -> str | None:
    """A tag by key, whatever its case and punctuation (``aws:ecs:serviceName``)."""
    want = tag_key(key)
    for k in sorted(tags):
        if tag_key(k) == want and tags[k]:
            return tags[k]
    return None


def arn_resource_alias(arn: str) -> str | None:
    """The resource part of an ARN without its type: ``db:shop-db`` -> ``shop-db``."""
    parts = arn.split(":", 5)
    if len(parts) < 6 or parts[0] != "arn":
        return None
    resource = parts[5]
    for sep in ("/", ":"):
        if sep in resource:
            return resource.split(sep, 1)[1] or None
    return resource or None


def _rank(node: MapNodeRecord) -> tuple[int, str]:
    if node.kind in MEMBER_KINDS:
        order = 0
    elif node.kind in INFRA_KINDS:
        order = 1
    elif node.kind in STRUCTURAL_KINDS:
        order = 2
    else:
        order = 3
    return order, node.node_id


def _cluster_of(service: MapNodeRecord) -> str | None:
    arn = service.attrs.get("clusterArn")
    if isinstance(arn, str) and "/" in arn:
        return arn.rsplit("/", 1)[1]
    return None


class _Index:
    def __init__(self, nodes: Sequence[MapNodeRecord]) -> None:
        self.by_arn: dict[str, list[MapNodeRecord]] = defaultdict(list)
        self.by_native: dict[tuple[str, str], list[MapNodeRecord]] = defaultdict(list)
        self.buckets: dict[tuple[str, str], list[MapNodeRecord]] = defaultdict(list)
        self.services: dict[tuple[str, str | None, str], list[MapNodeRecord]] = defaultdict(list)
        self.eks: dict[tuple[str, str | None, str], list[MapNodeRecord]] = defaultdict(list)
        for n in nodes:
            if n.arn:
                self.by_arn[n.arn].append(n)
            ids = {n.native_id}
            alias = arn_resource_alias(n.native_id) if n.native_id.startswith("arn:") else None
            if alias:
                ids.add(alias)
            for native in ids:
                self.by_native[(n.account_id, native)].append(n)
            if n.kind == "s3_bucket":
                self.buckets[(n.account_id, n.native_id)].append(n)
            if n.kind == "ecs_service":
                cluster = _cluster_of(n)
                if cluster:
                    self.services[(n.account_id, n.region, cluster)].append(n)
            if n.kind == "eks_cluster" and n.name:
                self.eks[(n.account_id, n.region, n.name)].append(n)
        for table in (self.by_arn, self.by_native, self.buckets, self.services, self.eks):
            for values in table.values():
                values.sort(key=_rank)

    def native(self, account: str, region: str | None, native: str) -> list[MapNodeRecord]:
        return [
            n
            for n in self.by_native.get((account, native), ())
            if n.region is None or n.region == region
        ]

    def ecs_task(
        self, resource_id: str, tags: Mapping[str, str]
    ) -> tuple[MapNodeRecord | None, str | None, str | None]:
        """(service node, cluster ARN, cluster name) for a task ARN; (None, None, None) when
        the id is not a task ARN."""
        m = _ECS_TASK.match(resource_id)
        if not m:
            return None, None, None
        account, region, cluster = m["a"], m["r"], m["c"]
        cluster_arn = f"arn:{m['p']}:ecs:{region}:{account}:cluster/{cluster}"
        services = self.services.get((account, region, cluster), [])
        name = tag(tags, "aws:ecs:serviceName")
        if name:
            named = [s for s in services if s.name == name]
            if named:
                return named[0], cluster_arn, cluster
        if len(services) == 1:
            return services[0], cluster_arn, cluster
        return None, cluster_arn, cluster


def _pick(candidates: list[MapNodeRecord], counts: dict[str, int]) -> MapNodeRecord:
    if len({c.node_id for c in candidates}) > 1:
        counts["ambiguous"] += 1
    return candidates[0]


def _match(
    index: _Index, line: BillLine, counts: dict[str, int]
) -> tuple[MapNodeRecord | None, str, str | None, str | None]:
    """(node, rule, unmatched label, unmatched resource id override)."""
    rid = line.resource_id
    for arn in dict.fromkeys((rid, function_arn(rid))):
        found = index.by_arn.get(arn)
        if found:
            return _pick(found, counts), "arn", None, None
    found = index.native(line.account_id, line.region, rid)
    if found:
        return _pick(found, counts), "native_id", None, None
    m = _S3_PREFIX.match(rid)
    if m:
        found = index.buckets.get((line.account_id, m["b"]))
        if found:
            return _pick(found, counts), "s3_prefix", None, None
    service, cluster_arn, cluster = index.ecs_task(rid, line.tags)
    if service is not None:
        return service, "ecs_task", None, None
    if cluster_arn is not None:
        return None, "none", f"Fargate tasks in cluster {cluster} (service unknown)", cluster_arn
    return None, "none", None, None


def _scale(amounts: list[Decimal], total: Decimal) -> list[Decimal]:
    """Scale ``amounts`` (all >= 0) to sum to ``total`` (6 decimal places) exactly, by largest
    remainder (Hamilton) apportionment: each part is its exact share rounded down to the
    micro-dollar, and the micro-dollars left go one each to the parts with the largest
    fractional remainders, first by position on a tie (review M2). Every part is then within
    1 µ$ of its exact share.

    When the weights sum to 0 (a net-refund line, or +x and -x parts) the total is spread
    evenly by the same rule rather than lost; with no part at all to hold a non-zero total,
    it raises (#159 re-review)."""
    if not amounts:
        if total != 0:
            raise ValueError("no part to hold a non-zero total")
        return []
    current = sum(amounts, Decimal(0))
    if current == 0:
        if total == 0:
            return [Decimal(0) for _ in amounts]
        amounts = [Decimal(1)] * len(amounts)
        current = Decimal(len(amounts))
    exact = [a * total / current for a in amounts]
    scaled = [e.quantize(MICRO, rounding=ROUND_FLOOR) for e in exact]
    left = int((total - sum(scaled, Decimal(0))) / MICRO)
    order = sorted(range(len(amounts)), key=lambda i: (-(exact[i] - scaled[i]), i))
    for i in order[:left]:
        scaled[i] += MICRO
    return scaled


def _plus(a: Decimal | None, b: Decimal | None) -> Decimal | None:
    """None when either is None: one line without the amount makes the sum "couldn't
    check", never a partial sum that passes for the whole (review I2)."""
    return None if a is None or b is None else a + b


Key = tuple[str, str, str, str, str | None, date | None]
#: A row's (list cost, Savings Plan covered cost, RI covered cost); None is "couldn't check".
Extra = tuple[Decimal | None, Decimal | None, Decimal | None]
NO_EXTRA: Extra = (ZERO, ZERO, ZERO)


def _add(a: Extra | None, b: Extra) -> Extra:
    if a is None:
        return b
    return (_plus(a[0], b[0]), _plus(a[1], b[1]), _plus(a[2], b[2]))


def _extra_of(lines: Sequence[BillLine]) -> Extra:
    """The lines' summed (list, SP, RI) cost: one pass per amount, outside the per-line loop
    (review M8)."""
    out: list[Decimal | None] = []
    for amounts in (
        [x.list_usd for x in lines],
        [x.sp_usd for x in lines],
        [x.ri_usd for x in lines],
    ):
        try:
            out.append(sum(amounts, ZERO))  # type: ignore[type-var]
        except TypeError:  # a None among them (``None in`` compares each Decimal: slow)
            out.append(None)
    return (out[0], out[1], out[2])


def _share_out(
    extra: dict[Key, Extra], own: list[Key], targets: list[Key], weights: list[Decimal]
) -> None:
    """Spread the own rows' extras over ``targets`` in proportion to ``weights`` (their cost
    after the move), each amount scaled once: the totals are kept."""
    total: Extra = NO_EXTRA
    for k in own:
        total = _add(total, extra.get(k, NO_EXTRA))
        extra[k] = NO_EXTRA
    parts = [
        [None] * len(targets) if amount is None else _scale(weights, amount) for amount in total
    ]
    for i, k in enumerate(targets):
        extra[k] = _add(extra.get(k), (parts[0][i], parts[1][i], parts[2][i]))


def join(
    nodes: Sequence[MapNodeRecord], lines: Sequence[BillLine], splits: Sequence[SplitLine]
) -> JoinResult:
    index = _Index(sorted(nodes, key=lambda n: n.node_id))
    counts: dict[str, int] = {"ambiguous": 0, "clamped": 0, "dt": 0}
    by_rule: dict[str, int] = dict.fromkeys(RULES, 0)
    by_service: dict[str, int] = defaultdict(int)
    # (node_id, group, source, origin, detail, first_split_day) -> USD
    landed: dict[Key, Decimal] = defaultdict(Decimal)
    missed: dict[tuple[str, str | None, str, str, str | None], Decimal] = defaultdict(Decimal)
    # The same keys' list, Savings Plan and RI covered cost (ADR-024 A1, X9).
    # The bill lines behind each key, summed once after the loop (review M8: per-line tuple
    # arithmetic doubled the join's time at 200,000 lines).
    landed_lines: dict[Key, list[BillLine]] = defaultdict(list)
    missed_lines: dict[tuple[str, str | None, str, str, str | None], list[BillLine]] = defaultdict(
        list
    )

    # No sort needed for bill lines: Decimal sums at these magnitudes (numeric(18,6)) are exact
    # in any order, a match depends on the line alone, and every output below is sorted.
    # A resource is billed on many lines (usage types, tag sets): match it once. Only an ECS
    # task line's match depends on its tags (the service name).
    matched: dict[tuple[str, str | None, str, str | None], tuple[Any, ...]] = {}
    for line in lines:
        rid = line.resource_id
        key = (
            line.account_id,
            line.region,
            rid,
            tag(line.tags, "aws:ecs:serviceName") if ":task/" in rid else None,
        )
        hit = matched.get(key)
        if hit is None:
            local = {"ambiguous": 0}
            hit = (*_match(index, line, local), local["ambiguous"])
            matched[key] = hit
        node, rule, label, override, ambiguous = hit
        counts["ambiguous"] += ambiguous
        by_rule[rule] += 1
        group = line.group
        if node is None:
            by_service[line.service_code] += 1
            rid = override or line.resource_id
            miss = (line.account_id, line.region, line.service_code, rid, label)
            missed[miss] += line.cost_usd
            missed_lines[miss].append(line)
            continue
        if group == "data_transfer":
            counts["dt"] += 1
        at: Key = (node.node_id, group, "bill", line.resource_id, None, None)
        landed[at] += line.cost_usd
        landed_lines[at].append(line)
    landed_extra: dict[Key, Extra] = {k: _extra_of(v) for k, v in landed_lines.items()}
    missed_extra = {k: _extra_of(v) for k, v in missed_lines.items()}

    networking: dict[str, list[SplitLine]] = defaultdict(list)
    moves: dict[str, list[tuple[tuple[str, str, str, str, str | None, date | None], Decimal]]] = (
        defaultdict(list)
    )
    ordered_splits = sorted(
        splits,
        key=lambda s: (
            s.kind,
            s.account_id,
            s.region or "",
            s.parent_resource_id,
            s.resource_id,
            s.usage_type,
            sorted(s.tags.items()),
            s.first_day,
            s.cost_usd,
        ),
    )
    for split in ordered_splits:
        parent = _parent(index, split)
        if split.kind == "networking":
            if parent is not None and parent.kind == "nat_gateway":
                networking[parent.node_id].append(split)
            continue
        if parent is None or parent.kind != "ec2_instance":
            continue
        target, detail = _container_target(index, split)
        if target is None:
            continue  # no service or cluster on the map: the cost stays on the instance
        move = (target.node_id, "compute", "aws_split", parent.native_id, detail, split.first_day)
        moves[parent.node_id].append((move, split.cost_usd))

    own_compute: dict[str, list[tuple[str, str, str, str, str | None, date | None]]] = defaultdict(
        list
    )
    for k in landed:
        if k[0] in moves and k[1] == "compute" and k[2] == "bill":
            own_compute[k[0]].append(k)
    for parent_id in sorted(moves):
        own = sorted(own_compute.get(parent_id, []))
        billed = sum((landed[k] for k in own), Decimal(0))
        wanted = [amount for _, amount in moves[parent_id]]
        moved_total = sum(wanted, Decimal(0))
        if moved_total > billed:
            counts["clamped"] += 1
            wanted = _scale(wanted, billed)
            moved_total = billed
        for (move_key, _), amount in zip(moves[parent_id], wanted, strict=True):
            landed[move_key] += amount
        if own and moved_total:
            remaining = _scale([landed[k] for k in own], billed - moved_total)
            for k, value in zip(own, remaining, strict=True):
                landed[k] = value
            # List, SP and RI cost follow the cost: in proportion to what each move and each
            # own row now holds (their sum is ``billed``, so nothing is lost or made up).
            targets = [move_key for move_key, _ in moves[parent_id]] + own
            _share_out(landed_extra, own, targets, wanted + remaining)

    node_costs = tuple(
        sorted(
            NodeCost(
                node_id=k[0],
                usage_group=k[1],
                source="aws_split" if k[2] == "aws_split" else "bill",
                origin_resource_id=k[3],
                cost_usd=v,
                detail=k[4],
                first_split_day=k[5],
                list_usd=x[0],
                sp_usd=x[1],
                ri_usd=x[2],
            )
            for k, v in landed.items()
            for x in (landed_extra.get(k, NO_EXTRA),)
            # A row is dropped only when its cost, list, SP and RI cost are all 0: free-tier
            # usage costs 0 but keeps its list cost for the gate (review I1).
            if v != 0 or any(x)
        )
    )
    unmatched = tuple(
        sorted(
            Unmatched(
                account_id=k[0],
                region=k[1],
                service_code=k[2],
                resource_id=k[3],
                cost_usd=v,
                label=k[4],
                list_usd=x[0],
                sp_usd=x[1],
                ri_usd=x[2],
            )
            for k, v in missed.items()
            for x in (missed_extra.get(k, NO_EXTRA),)
        )
    )
    stats = JoinStats(
        by_rule=dict(sorted(by_rule.items())),
        by_service_unmatched=dict(sorted(by_service.items())),
        data_transfer_with_id=counts["dt"],
        ambiguous=counts["ambiguous"],
        clamped=counts["clamped"],
    )
    return JoinResult(
        node_costs=node_costs,
        unmatched=unmatched,
        stats=stats,
        networking={k: tuple(v) for k, v in sorted(networking.items())},
    )


def _parent(index: _Index, split: SplitLine) -> MapNodeRecord | None:
    pid = split.parent_resource_id
    found = index.by_arn.get(pid) or index.native(split.account_id, split.region, pid)
    if not found and pid.startswith("arn:"):
        alias = arn_resource_alias(pid)
        found = index.native(split.account_id, split.region, alias) if alias else []
    return found[0] if found else None


def _container_target(index: _Index, split: SplitLine) -> tuple[MapNodeRecord | None, str | None]:
    cluster = tag(split.tags, "aws:eks:cluster-name")
    if cluster:
        found = index.eks.get((split.account_id, split.region, cluster))
        namespace = tag(split.tags, "aws:eks:namespace")
        detail = namespace[:DETAIL_MAX] if namespace else None
        return (found[0], detail) if found else (None, None)
    service, _, _ = index.ecs_task(split.resource_id, split.tags)
    return service, None


def node_cost_by_group(costs: Iterable[NodeCost]) -> dict[str, dict[str, Decimal]]:
    """node_id -> usage group -> USD (what ``allocation.shares`` reads)."""
    out: dict[str, dict[str, Decimal]] = defaultdict(lambda: defaultdict(Decimal))
    for c in costs:
        out[c.node_id][c.usage_group] += c.cost_usd
    return {k: dict(v) for k, v in out.items()}
