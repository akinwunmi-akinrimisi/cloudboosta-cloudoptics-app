"""How a shared resource's cost is split between applications (ADR-023 section 4; founder
decision Q3, 16 Dec 2026: split by default, the customer can override; rules versioned).

For every node with a membership, every membership row gets a ``share`` in [0, 1] and an
``allocation_rule`` ``"<rule>:<ALLOCATION_VERSION>"`` with a fixed-template ``note``. A node's
shares sum to exactly 1 (largest remainder at 5 decimal places), so the parts of the bill always
add up to the bill.

"Users" of a node are its ``shared_use`` rows that are not ``low`` confidence (those get 0:
"possible use; not counted in the split"), plus its ``member`` group when that is an ordinary
application. The Shared group's ``member`` row keeps what no user is charged: the part of a NAT
gateway we can't tie to an application, or everything when nobody uses the resource.

Rules, in order: a customer override whose groups equal the users (``custom``); ALB by
``RequestCount`` per target group (``alb_requests``, else ``even_fallback`` with the reason);
NAT gateway by running network interfaces in the subnets routed to it (``nat_enis``, always
called an estimate), with traffic from AWS split cost data where it exists (``aws_split``);
everything else evenly (``even``).

Pure: no I/O, no AWS, Decimal only.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from decimal import ROUND_DOWN, Decimal
from typing import Literal

from cloudoptics.costmap.costjoin import SplitLine
from cloudoptics.costmap.graph import Edge
from cloudoptics.costmap.model import MapNodeRecord

ALLOCATION_VERSION = "a1"
Rule = Literal[
    "own",
    "alb_requests",
    "nat_enis",
    "even",
    "even_fallback",
    "aws_split",
    "custom",
    "excluded_low_confidence",
    "unallocated",
]
RULES: frozenset[str] = frozenset(Rule.__args__)  # type: ignore[attr-defined]
UNIT = Decimal("0.00001")
ONE = Decimal(1)
ZERO = Decimal("0.00000")
EN_DASH = "\N{EN DASH}"
LOW = "possible use; not counted in the split"
NOTE_MAX = 200
ENI_TARGETS = ("ec2_instance", "lambda", "eni", "ecs_service")

REASONS: dict[str, str] = {
    "no_role": "no resource role",
    "over_budget": "daily metrics budget spent",
    "denied": "access denied",
    "error": "error",
    "missing": "not read yet",
}


@dataclass(frozen=True)
class MembershipRow:
    group_id: str
    node_id: str
    role: Literal["member", "shared_use"]
    confidence: str | None
    shared_group: bool  # the group's signal is 'shared'


@dataclass(frozen=True)
class RequestCounts:
    """From ``map_metric_sum``: Sum(RequestCount) per target group node over the period."""

    by_target_group: Mapping[str, int]
    status: Literal["ok", "denied", "no_role", "over_budget", "error", "missing"]
    # Per target group node id, when known: a load balancer with a target group not read ``ok``
    # falls back to the even split with that target group's reason.
    statuses: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class Override:
    shares: Mapping[str, Decimal]
    version: int


@dataclass(frozen=True, order=True)
class Share:
    group_id: str
    node_id: str
    share: Decimal  # quantised to 0.00001
    rule: str  # f"{Rule}:{ALLOCATION_VERSION}"
    note: str  # fixed template, <= 200 characters


@dataclass
class _Plan:
    """The weights a rule gives a node's users (summing to at most 1), the rest held back."""

    weights: dict[str, Decimal]
    rule: Rule
    notes: dict[str, str]  # group -> note; "" key = every user
    remainder_note: str = "not used by a confirmed or suggested application"


class _Graph:
    def __init__(
        self,
        nodes: Sequence[MapNodeRecord],
        edges: Sequence[Edge],
        memberships: Sequence[MembershipRow],
    ) -> None:
        self.by_id = {n.node_id: n for n in nodes}
        self.native: dict[tuple[str, str | None, str], str] = {}
        for n in sorted(nodes, key=lambda n: n.node_id):
            self.native.setdefault((n.account_id, n.region, n.native_id), n.node_id)
        self.out: dict[tuple[str, str], list[str]] = defaultdict(list)
        self.into: dict[tuple[str, str], list[str]] = defaultdict(list)
        for e in sorted(edges):
            self.out[(e.src, e.kind)].append(e.dst)
            self.into[(e.dst, e.kind)].append(e.src)
        self.member_of: dict[str, str] = {}
        for m in sorted(memberships, key=lambda m: (m.node_id, m.group_id)):
            if m.role == "member":
                self.member_of.setdefault(m.node_id, m.group_id)

    def node_native(self, near: MapNodeRecord, native_id: str) -> str | None:
        return self.native.get((near.account_id, near.region, native_id))


def _note(text: str) -> str:
    return text[:NOTE_MAX]


def _versioned(rule: str) -> str:
    return f"{rule}:{ALLOCATION_VERSION}"


def _even(users: Sequence[str], rule: Rule, note: str) -> _Plan:
    if not users:
        return _Plan({}, rule, {})
    w = ONE / len(users)
    return _Plan({g: w for g in users}, rule, {"": note})


def _alb(
    g: _Graph, node: MapNodeRecord, users: Sequence[str], requests: RequestCounts, period: str
) -> _Plan:
    tgs = sorted(set(g.out.get((node.node_id, "targets"), [])))
    tgs = [t for t in tgs if t in g.by_id and g.by_id[t].kind == "target_group"]
    unread = [requests.statuses[t] for t in tgs if requests.statuses.get(t, "ok") != "ok"]
    if requests.status != "ok" or unread:
        reason = REASONS.get(unread[0] if unread else requests.status, "error")
        return _even(users, "even_fallback", f"couldn't read request counts ({reason})")
    total = sum((Decimal(requests.by_target_group.get(t, 0)) for t in tgs), Decimal(0))
    if total <= 0:
        return _even(users, "even_fallback", "no requests in the period")
    weights: dict[str, Decimal] = defaultdict(Decimal)
    user_set = set(users)
    for t in tgs:
        count = Decimal(requests.by_target_group.get(t, 0))
        if count <= 0:
            continue
        groups = sorted(
            {
                g.member_of[x]
                for x in g.out.get((t, "targets"), [])
                if x in g.by_id
                and g.by_id[x].kind in ENI_TARGETS
                and g.member_of.get(x) in user_set
            }
        )
        if not groups and g.member_of.get(t) in user_set:
            groups = [g.member_of[t]]
        for group in groups:
            weights[group] += count / len(groups) / total
    return _Plan(
        dict(weights),
        "alb_requests",
        {"": f"by requests per target group, {period}"},
        "requests to target groups not in a confirmed or suggested application",
    )


def _routed_subnets(g: _Graph, nat_node_id: str) -> set[str]:
    subnets: set[str] = set()
    for table in g.into.get((nat_node_id, "routes_to"), []):
        if table in g.by_id and g.by_id[table].kind == "route_table":
            for subnet in g.into.get((table, "routes_to"), []):
                if subnet in g.by_id and g.by_id[subnet].kind == "subnet":
                    subnets.add(subnet)
    return subnets


def _running_enis(
    g: _Graph, memberships_users: set[str] | None, nat_node_id: str
) -> tuple[dict[str, int], int, bool]:
    """(group -> running ENIs, unresolved, counted_all). ``memberships_users``: count only those
    groups (others are unresolved); None: every group."""
    nat = g.by_id.get(nat_node_id)
    if nat is None:
        return {}, 0, False
    subnets = _routed_subnets(g, nat_node_id)
    subnet_native = {g.by_id[s].native_id: s for s in subnets}
    all_enis = [n for n in g.by_id.values() if n.kind == "eni"]
    counted_all = not any("Status" in n.attrs for n in all_enis)
    services = [n for n in g.by_id.values() if n.kind == "ecs_service"]
    counts: dict[str, int] = defaultdict(int)
    unresolved = 0
    for eni in sorted(all_enis, key=lambda n: n.node_id):
        if eni.attrs.get("InterfaceType") == "nat_gateway":
            continue
        if (eni.subnet_id or "") not in subnet_native:
            continue
        if not counted_all and eni.attrs.get("Status") != "in-use":
            continue
        group = _eni_group(g, eni, services)
        if group is None or (memberships_users is not None and group not in memberships_users):
            unresolved += 1
        else:
            counts[group] += 1
    return dict(counts), unresolved, counted_all


def _eni_group(g: _Graph, eni: MapNodeRecord, services: Sequence[MapNodeRecord]) -> str | None:
    instance = (eni.attrs.get("Attachment") or {}).get("InstanceId")
    if instance:
        node = g.node_native(eni, str(instance))
        if node and node in g.member_of:
            return g.member_of[node]
    for tg in sorted(g.into.get((eni.node_id, "targets"), [])):
        if tg in g.by_id and g.by_id[tg].kind == "target_group" and tg in g.member_of:
            return g.member_of[tg]
    groups = sorted(str(x) for x in eni.attrs.get("Groups") or [])
    for svc in sorted(services, key=lambda n: n.node_id):
        network = (svc.attrs.get("networkConfiguration") or {}).get("awsvpcConfiguration") or {}
        if (
            eni.subnet_id in (network.get("subnets") or [])
            and sorted(str(x) for x in network.get("securityGroups") or []) == groups
            and svc.node_id in g.member_of
        ):
            return g.member_of[svc.node_id]
    return None


def running_enis_by_group(
    nodes: Sequence[MapNodeRecord],
    edges: Sequence[Edge],
    memberships: Sequence[MembershipRow],
    nat_node_id: str,
) -> tuple[Mapping[str, int], int]:
    """Running network interfaces per application in the subnets routed to a NAT gateway,
    and how many could not be tied to an application."""
    counts, unresolved, _ = _running_enis(_Graph(nodes, edges, memberships), None, nat_node_id)
    return counts, unresolved


def _split_group(g: _Graph, nat: MapNodeRecord, resource_id: str, users: set[str]) -> str | None:
    node = g.node_native(nat, resource_id)
    if node is None:
        return None
    found = g.by_id[node]
    group: str | None
    if found.kind == "eni":
        services = [n for n in g.by_id.values() if n.kind == "ecs_service"]
        group = _eni_group(g, found, services)
    else:
        group = g.member_of.get(node)
    return group if group in users else None


def _nat(
    g: _Graph,
    node: MapNodeRecord,
    users: Sequence[str],
    costs: Mapping[str, Decimal],
    lines: Sequence[SplitLine],
    period: tuple[date, date],
) -> _Plan:
    user_set = set(users)
    counts, unresolved, counted_all = _running_enis(g, user_set, node.node_id)
    resolved = sum(counts.values())
    everyone = resolved + unresolved
    suffix = " (older map; counted all)" if counted_all else ""
    if resolved == 0:
        return _even(users, "even_fallback", "no running network interfaces found" + suffix)
    est = {u: Decimal(counts.get(u, 0)) / everyone for u in users}
    notes = {
        u: _note(
            f"estimate: {counts.get(u, 0)} of {everyone} running network interfaces in subnets "
            f"that use this NAT gateway{suffix}"
        )
        for u in users
    }
    total = sum(costs.values(), Decimal(0))
    if not lines or total <= 0:
        return _Plan(est, "nat_enis", notes, "network interfaces we couldn't tie to an application")
    traffic = costs.get("data_processing", Decimal(0)) + costs.get("data_transfer", Decimal(0))
    hours = total - traffic
    resolved_aws: dict[str, Decimal] = defaultdict(Decimal)
    unresolved_aws = Decimal(0)
    for line in sorted(lines, key=lambda s: (s.resource_id, s.usage_type, s.cost_usd)):
        group = _split_group(g, node, line.resource_id, user_set)
        if group is None:
            unresolved_aws += line.cost_usd
        else:
            resolved_aws[group] += line.cost_usd
    from_aws = unresolved_aws + sum(resolved_aws.values(), Decimal(0))
    before = max(traffic - from_aws, Decimal(0))  # traffic on days without AWS figures
    weights = {
        u: (hours * est[u] + resolved_aws.get(u, Decimal(0)) + (unresolved_aws + before) * est[u])
        / total
        for u in users
    }
    first = min(s.first_day for s in lines)
    if first > period[0]:
        note = (
            f"partly from AWS split cost data (from {first.isoformat()}); "
            "before that and hours by estimate"
        )
    else:
        note = f"traffic from AWS split cost data (from {first.isoformat()}); hours by estimate"
    return _Plan(
        weights, "aws_split", {"": note}, "network traffic we couldn't tie to an application"
    )


def _largest_remainder(weights: Mapping[str, Decimal]) -> dict[str, Decimal]:
    """Quantise to 0.00001 so the values sum to exactly 1; ties by group id."""
    total = sum(weights.values(), Decimal(0))
    if total <= 0:
        raise ValueError("no weight to share")
    exact = {k: v / total for k, v in weights.items()}
    floors = {k: v.quantize(UNIT, rounding=ROUND_DOWN) for k, v in exact.items()}
    left = int((ONE - sum(floors.values(), Decimal(0))) / UNIT)
    order = sorted(exact, key=lambda k: (-(exact[k] - floors[k]), k))
    for k in order[:left]:
        floors[k] += UNIT
    return floors


def users_of(rows: Sequence[MembershipRow]) -> list[str]:
    """The applications a node's cost is split between: its non-low shared uses, and the group
    it is a member of unless that is a Shared group. A custom split must name exactly these."""
    return sorted(
        {m.group_id for m in rows if m.role == "shared_use" and m.confidence != "low"}
        | {m.group_id for m in rows if m.role == "member" and not m.shared_group}
    )


def splittable(rows: Sequence[MembershipRow]) -> bool:
    """Has a non-low shared use, so a rule (or a custom split) applies, not ``own``."""
    return any(m.role == "shared_use" and m.confidence != "low" for m in rows)


def shares(
    nodes: Sequence[MapNodeRecord],
    edges: Sequence[Edge],
    memberships: Sequence[MembershipRow],
    node_costs: Mapping[str, Mapping[str, Decimal]],
    requests: RequestCounts,
    networking: Mapping[str, Sequence[SplitLine]],
    overrides: Mapping[str, Override],
    period: tuple[date, date],
) -> tuple[tuple[Share, ...], tuple[str, ...]]:
    """Shares for every membership row, and the nodes whose override is out of date."""
    g = _Graph(nodes, edges, memberships)
    rows_by_node: dict[str, list[MembershipRow]] = defaultdict(list)
    for m in memberships:
        rows_by_node[m.node_id].append(m)
    out: list[Share] = []
    stale: list[str] = []
    for node_id in sorted(rows_by_node):
        rows = sorted(rows_by_node[node_id], key=lambda m: (m.group_id, m.role))
        members = [m for m in rows if m.role == "member"]
        holder = next((m.group_id for m in members if m.shared_group), None)
        users = users_of(rows)
        plan = _plan(
            g, node_id, users, rows, node_costs, requests, networking, overrides, period, stale
        )
        weights = {u: max(plan.weights.get(u, Decimal(0)), Decimal(0)) for u in users}
        given = sum(weights.values(), Decimal(0))
        if given > ONE:
            weights = {u: w / given for u, w in weights.items()}
            given = ONE
        if holder is not None and holder not in weights:
            weights[holder] = ONE - given
        if sum(weights.values(), Decimal(0)) <= 0:
            # Nothing to go on (no Shared group, no weight): whoever is on the node, evenly.
            weights = {gid: ONE for gid in (users or sorted({m.group_id for m in rows}))}
        quantised = _largest_remainder(weights)
        for m in rows:
            if m.group_id not in quantised:  # a low-confidence use
                out.append(
                    Share(m.group_id, node_id, ZERO, _versioned("excluded_low_confidence"), LOW)
                )
                continue
            value = quantised[m.group_id]
            if m.role == "member" and m.group_id == holder:
                rule, note = "unallocated", plan.remainder_note
            elif plan.rule == "own":
                rule, note = "own", "only this application"
            else:
                rule = plan.rule
                note = plan.notes.get(m.group_id) or plan.notes.get("", "")
            out.append(Share(m.group_id, node_id, value, _versioned(rule), _note(note)))
    return tuple(sorted(out)), tuple(sorted(set(stale)))


def _plan(
    g: _Graph,
    node_id: str,
    users: list[str],
    rows: list[MembershipRow],
    node_costs: Mapping[str, Mapping[str, Decimal]],
    requests: RequestCounts,
    networking: Mapping[str, Sequence[SplitLine]],
    overrides: Mapping[str, Override],
    period: tuple[date, date],
    stale: list[str],
) -> _Plan:
    node = g.by_id.get(node_id)
    shared_uses = [m for m in rows if m.role == "shared_use" and m.confidence != "low"]
    if not shared_uses:
        return _Plan({u: ONE / len(users) for u in users} if users else {}, "own", {})
    override = overrides.get(node_id)
    if override is not None:
        if set(override.shares) == set(users):
            return _Plan(dict(override.shares), "custom", {"": "set by your team"})
        stale.append(node_id)
    kind = node.kind if node is not None else ""
    if kind == "alb" and node is not None:
        return _alb(
            g, node, users, requests, f"{period[0].isoformat()}{EN_DASH}{period[1].isoformat()}"
        )
    if kind == "nlb":
        return _even(
            users, "even", f"network load balancer: split evenly between {len(users)} applications"
        )
    if kind == "nat_gateway" and node is not None:
        return _nat(
            g, node, users, node_costs.get(node_id, {}), networking.get(node_id, ()), period
        )
    return _even(users, "even", f"split evenly between {len(users)} applications")
