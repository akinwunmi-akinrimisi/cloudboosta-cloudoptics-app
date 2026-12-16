"""Which resources make up which application (ADR-023 section 4; cost map stage 2).

``assign(nodes, graph, groups, settings)`` decides, for one snapshot, the members of every
existing group and the suggestions the rules propose. The first claim wins; later steps only
take nodes still unclaimed:

1. Confirmed groups, by signal priority (awsApplication, stack, tag, component, manual), then
   ``confirmed_at``, then id: every group's ``include`` first, then every group's ``match``,
   minus its ``exclude``. A node a later confirmed group also matches is listed under
   ``also_matches``, never dropped. Suggested groups the customer edited apply next, the same
   way, so unconfirmed edits hold.
2. myApplications: the ``awsApplication`` tag equals an ``aws_application`` node's ARN or its
   ``applicationTag`` value (ambiguity A1).
3. CloudFormation: the node's stack (``cfn_stack``, else the ``aws:cloudformation:stack-name``
   tag) rolled up to its root through the stacks' ``RootId`` (T3). ``cloudoptics-*``,
   ``CDKToolkit`` and ``StackSet-*`` stacks are left out.
4. Tags: the first application key in the workspace's list gives the app, the first
   environment key the environment.
5. Network components (``_Components``) over structural ``config``/``derived`` edges only:
   ``targets``, ``attached``, ``invokes``, ``dlq``, and ``member_of`` to an
   ``asg``/``rds_cluster``/``eks_cluster`` (A4). Interfaces are crossed but are not members.
   A data store joins the one
   component that reaches it by a medium-confidence inferred ``uses`` edge (never a group
   admitting itself); reached from more, it is left to the shared step. A component that a
   structural edge links to exactly one group found before this step joins that group
   ("connected to <kind> <name>"); otherwise, with two or more members, it is suggested.
6. Unclaimed volumes and Elastic IPs follow the instance they are attached to.
7. Shared resources, over the groups above (never a rejected one): a load balancer whose
   targets sit in two or more groups, and a data store reached by ``uses`` edges from two or
   more, move to the "Shared <vpc>" group (``SHARED_NAME``) and are ``shared_use`` in each
   group. Network
   infrastructure is used by a group with members in a subnet whose route table routes to it
   (NAT, gateway endpoint, egress-only gateway), in a public subnet of its VPC (internet
   gateway), or in its VPC (interface endpoint, transit gateway attachment, peering). Used by
   two or more groups it is shared the same way; by one it joins that group ("only this
   application uses it"); by none it is left over. A NAT gateway's Elastic IPs follow it.
8. Whatever member or infrastructure is left is "not in an application", per account and
   Region (A6).

Signals 1-4 claim member kinds only (``model.MEMBER_KINDS``). A rejected seed never claims:
its nodes fall through to the next signal. A seed that is confirmed or edited is applied in
step 1 through its rules, so the signal never re-suggests it. Reasons are fixed templates
filled from names only.

Pure and deterministic: no I/O, no AWS calls, sorted output.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Literal

from cloudoptics.costmap.graph import Edge, Graph
from cloudoptics.costmap.model import (
    INFRA_KINDS,
    MEMBER_KINDS,
    STRUCTURAL_KINDS,
    MapNodeRecord,
)
from cloudoptics.costmap.model import node_id as make_node_id
from cloudoptics.costmap.rules import GroupRules, Match, StackKey, TagKey, seed_key

PRIORITY = {"awsApplication": 0, "stack": 1, "tag": 2, "component": 3, "manual": 4}
EXCLUDED_STACK_PREFIXES = ("cloudoptics-", "StackSet-")
EXCLUDED_STACKS = frozenset({"CDKToolkit"})
STACK_TAG = "aws:cloudformation:stack-name"
APP_TAG = "awsApplication"
NAME_MAX = 80
REASON_MAX = 200
COMPONENT_EDGES = frozenset({"targets", "attached", "invokes", "dlq"})
CLUSTER_KINDS = frozenset({"asg", "rds_cluster", "eks_cluster"})
LOAD_BALANCERS = ("alb", "nlb")
DEPENDANTS = frozenset({"ebs_volume", "elastic_ip"})
# Seed order inside a component when it has no load balancer.
KIND_RANK: tuple[str, ...] = (
    "alb",
    "nlb",
    "apigw_rest",
    "apigw_http",
    "cloudfront",
    "ecs_service",
    "eks_cluster",
    "asg",
    "ec2_instance",
    "lambda",
    "rds_cluster",
    "rds_instance",
    "elasticache",
    "dynamodb_table",
    "sqs_queue",
    "sns_topic",
    "s3_bucket",
    "target_group",
    "eks_nodegroup",
    "ebs_volume",
    "elastic_ip",
    "other",
)
KIND_LABEL = {
    "alb": "Load balancer",
    "nlb": "Load balancer",
    "apigw_rest": "API",
    "apigw_http": "API",
    "cloudfront": "Distribution",
    "ecs_service": "ECS service",
    "eks_cluster": "EKS cluster",
    "asg": "Scaling group",
    "ec2_instance": "Instance",
    "lambda": "Function",
    "rds_cluster": "Database cluster",
    "rds_instance": "Database",
    "elasticache": "Cache",
    "dynamodb_table": "Table",
    "sqs_queue": "Queue",
    "sns_topic": "Topic",
    "s3_bucket": "Bucket",
    "target_group": "Target group",
    "eks_nodegroup": "Node group",
    "ebs_volume": "Volume",
    "elastic_ip": "Elastic IP",
    "nat_gateway": "NAT gateway",
    "igw": "Internet gateway",
    "eigw": "Egress-only internet gateway",
    "vpce_gateway": "Gateway endpoint",
    "vpce_interface": "Interface endpoint",
    "tgw_attachment": "Transit gateway attachment",
    "vpc_peering": "Peering connection",
}
# Shared detection (ADR-023 section 4): infrastructure used through the route table of a
# member's subnet, and infrastructure used by every member in its VPC.
ROUTED_INFRA = frozenset({"nat_gateway", "vpce_gateway", "eigw"})
VPC_INFRA = frozenset({"vpce_interface", "tgw_attachment", "vpc_peering"})
DATA_STORES = frozenset({"rds_cluster", "rds_instance", "elasticache"})
SELF_REFERENCE = "inferred:sg-self-reference("
SHARED_NAME = "Shared \u2013 {vpc}"  # en dash, as the ADR writes it
ONLY_USER = "only this application uses it"


@dataclass(frozen=True)
class GroupState:
    """What the database says about an existing group."""

    id: str
    seed_key: str
    signal: str
    status: str
    edited: bool
    rules: GroupRules
    confirmed_at: datetime | None
    name: str
    # Nodes it last held (its newest stored memberships, and its baseline): a component group
    # whose seed node is gone is recognised by these (re-review D).
    last_members: frozenset[str] = frozenset()


@dataclass(frozen=True)
class Settings:
    app_tag_keys: tuple[str, ...]
    env_tag_keys: tuple[str, ...]


DEFAULT_SETTINGS = Settings(
    app_tag_keys=("app", "application", "service", "project", "product"),
    env_tag_keys=("env", "environment", "stage"),
)


@dataclass(frozen=True, order=True)
class Member:
    group_key: str  # an existing group's id, or the seed_key of a new suggestion
    node_id: str
    role: Literal["member", "shared_use"]
    reason: str
    # A shared_use found by inference: "medium", or "low" when only a security group admitting
    # itself links them (re-review E). Empty for configuration-based rows (stored as NULL).
    confidence: str = ""


@dataclass(frozen=True)
class Suggestion:
    seed_key: str
    signal: str
    name: str
    rules: GroupRules


@dataclass(frozen=True)
class Assignment:
    members: tuple[Member, ...]
    suggestions: tuple[Suggestion, ...]
    also_matches: Mapping[str, tuple[str, ...]]  # node_id -> other confirmed group ids
    leftovers: Mapping[tuple[str, str | None], tuple[str, ...]]  # (account, region) -> nodes
    # Decided component groups whose stored seed node is gone: group id -> a live seed node in
    # the component they hold now. The build stores it, so the group no longer depends on its
    # last memberships (which retention prunes). Identity (seed key) and version are kept.
    reseeds: Mapping[str, str] = field(default_factory=dict)
    # The same for a component merged into a decided group (an ``any_of`` entry): group id ->
    # {entry index -> a live seed node}.
    any_of_reseeds: Mapping[str, Mapping[int, str]] = field(default_factory=dict)


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _label(node: MapNodeRecord) -> str:
    short = node.name or node.native_id.rsplit("/", 1)[-1].rsplit(":", 1)[-1]
    return f"{KIND_LABEL.get(node.kind, 'Resource')} {short}"


@dataclass
class _Facts:
    """Per-node answers the signals and the rules both need."""

    nodes: list[MapNodeRecord]
    graph: Graph
    settings: Settings
    by_id: dict[str, MapNodeRecord] = field(default_factory=dict)
    apps: dict[tuple[str, str], MapNodeRecord] = field(default_factory=dict)
    stacks: dict[tuple[str, str | None, str], MapNodeRecord] = field(default_factory=dict)
    stack_ids: dict[tuple[str, str | None, str], MapNodeRecord] = field(default_factory=dict)
    _seeds: dict[str, dict[str, tuple[str, Match]]] = field(default_factory=dict)
    _index: dict[str, list[str]] | None = None

    def __post_init__(self) -> None:
        self.by_id = {n.node_id: n for n in self.nodes}
        for n in self.nodes:
            if n.kind == "aws_application":
                for value in (n.arn, (n.attrs.get("applicationTag") or {}).get(APP_TAG)):
                    if isinstance(value, str) and value:
                        self.apps.setdefault((n.account_id, value), n)
            elif n.kind == "cfn_stack" and n.name:
                self.stacks.setdefault((n.account_id, n.region, n.name), n)
                self.stack_ids.setdefault((n.account_id, n.region, n.native_id), n)

    def seeds(self, node_id: str) -> dict[str, tuple[str, Match]]:
        """The node's signal 1-3 seeds (signal -> (seed key, match)), computed once."""
        found = self._seeds.get(node_id)
        if found is None:
            node = self.by_id[node_id]
            found = {}
            for signal in ("awsApplication", "stack", "tag"):
                seed = _signal_seed(self, node, signal)
                if seed is not None:
                    found[signal] = seed
            self._seeds[node_id] = found
        return found

    def index(self, member_ids: Sequence[str]) -> dict[str, list[str]]:
        """seed key -> member nodes carrying it, for looking rules up instead of scanning."""
        if self._index is None:
            self._index = {}
            for i in member_ids:
                for key, _ in self.seeds(i).values():
                    self._index.setdefault(key, []).append(i)
        return self._index

    def app_keys(self, value: str) -> list[str]:
        """Seed keys of the applications whose ARN or applicationTag value is ``value``."""
        keys = {
            f"awsApplication:{app.arn}"
            for (_, v), app in self.apps.items()
            if v == value and app.arn
        }
        return sorted(keys)

    def app(self, node: MapNodeRecord) -> MapNodeRecord | None:
        value = node.tags.get(APP_TAG)
        return self.apps.get((node.account_id, value)) if value else None

    def stack(self, node: MapNodeRecord) -> StackKey | None:
        name = node.cfn_stack or node.tags.get(STACK_TAG)
        if not name:
            return None
        region = node.region
        stack = self.stacks.get((node.account_id, region, name))
        if stack is None and region is None:  # a global resource: its stack's Region, if one
            found = [
                s
                for (account_id, _, stack_name), s in self.stacks.items()
                if (account_id, stack_name) == (node.account_id, name)
            ]
            stack = found[0] if len(found) == 1 else None
        root = name
        if stack is not None:
            region = stack.region
            root_id = stack.attrs.get("RootId")
            parent = self.stack_ids.get((stack.account_id, stack.region, str(root_id or "")))
            root = (parent.name if parent is not None else None) or stack.name or name
        if region is None or _excluded(name) or _excluded(root):
            return None
        return StackKey(account_id=node.account_id, region=region, root_stack_name=root)

    def tag(self, node: MapNodeRecord) -> TagKey | None:
        app_key = next((k for k in self.settings.app_tag_keys if node.tags.get(k)), None)
        if app_key is None:
            return None
        env_key = next((k for k in self.settings.env_tag_keys if node.tags.get(k)), None)
        return TagKey(
            app_key=app_key,
            app=node.tags[app_key][:256],
            env_key=env_key,
            env=node.tags[env_key][:256] if env_key else None,
        )


def _vpcs(node: MapNodeRecord) -> list[str]:
    """Every VPC a node sits in: its own, an internet gateway's attachments, both peer VPCs."""
    found = [node.vpc_id] if node.vpc_id else []
    found += [str(v) for v in node.attrs.get("VpcIds") or []]
    for side in ("RequesterVpc", "AccepterVpc"):
        vpc = (node.attrs.get(side) or {}).get("VpcId")
        if vpc and (node.attrs.get(side) or {}).get("Region") in (None, node.region):
            found.append(str(vpc))
    return sorted(set(found), key=found.index)


def _is_map(value: object) -> bool:
    return isinstance(value, Mapping)


def _excluded(stack: str) -> bool:
    return stack in EXCLUDED_STACKS or stack.startswith(EXCLUDED_STACK_PREFIXES)


def _signal_seed(facts: _Facts, node: MapNodeRecord, signal: str) -> tuple[str, Match] | None:
    match: Match | None = None
    if signal == "awsApplication":
        app = facts.app(node)
        match = Match(aws_application=app.arn) if app is not None and app.arn else None
    elif signal == "stack":
        key = facts.stack(node)
        match = Match(stack=key) if key else None
    elif signal == "tag":
        tag = facts.tag(node)
        match = Match(tag=tag) if tag else None
    return (seed_key(signal, match), match) if match is not None else None


def _tag_reason(tag: TagKey) -> str:
    env = f", {tag.env_key}={tag.env}" if tag.env_key else ""
    return f"tag {tag.app_key}={tag.app}{env}"


def _tag_name(tag: TagKey) -> str:
    return f"{tag.app} ({tag.env})" if tag.env_key else tag.app


class _Components:
    """A partition of ``allowed`` into network components (signal 4).

    Built from structural edges only: ``config``/``derived`` ``targets``, ``attached``,
    ``invokes``, ``dlq``, and ``member_of`` to an ``asg``/``rds_cluster``/``eks_cluster`` (A4).
    Interfaces are crossed but are not members. Load balancers join like anything else: an NLB
    in front of an ALB, or a public and an internal ALB on the same instances, is one
    application (security-group links never join, so they cannot merge two applications).

    A data store (with its cluster) then joins the one component whose resources reach it by an
    inferred ``uses`` edge, counting only medium-confidence edges from a referenced group (never
    a group admitting itself, as the default security group does). Reached from two or more, it
    stays apart for the shared step.
    """

    def __init__(self, facts: _Facts, allowed: set[str]) -> None:
        self.facts = facts
        self.allowed = allowed
        self.parent: dict[str, str] = {}
        enis = {n.node_id for n in facts.nodes if n.kind == "eni"}
        for i in sorted(allowed | enis):
            self.parent[i] = i
        for e in facts.graph.edges:
            if e.src in self.parent and e.dst in self.parent and _structural(facts, e):
                self._union(e.src, e.dst)
        self._attach_stores()
        self.parts: dict[str, set[str]] = {}
        for i in sorted(allowed):
            self.parts.setdefault(self._find(i), set()).add(i)

    def _find(self, i: str) -> str:
        root = i
        while self.parent[root] != root:
            root = self.parent[root]
        while self.parent[i] != root:
            self.parent[i], i = root, self.parent[i]
        return root

    def _union(self, a: str, b: str) -> None:
        ra, rb = self._find(a), self._find(b)
        if ra == rb:
            return
        low, high = sorted((ra, rb))
        self.parent[high] = low

    def _attach_stores(self) -> None:
        f = self.facts
        members: dict[str, list[str]] = {}
        for i in sorted(self.allowed):
            members.setdefault(self._find(i), []).append(i)
        store_parts = {
            root
            for root, ids in members.items()
            if all(f.by_id[i].kind in DATA_STORES for i in ids)
        }
        reached: dict[str, set[str]] = {}
        for e in f.graph.edges:
            if not _joins_store(e) or e.src not in self.allowed or e.dst not in self.allowed:
                continue
            store, user = self._find(e.dst), self._find(e.src)
            if store in store_parts and user not in store_parts:
                reached.setdefault(store, set()).add(user)
        for store, users in sorted(reached.items()):
            if len(users) == 1:
                self._union(store, next(iter(users)))

    def of(self, start: str) -> set[str]:
        """The members of the component holding ``start`` (empty when not allowed)."""
        if start not in self.allowed:
            return set()
        return set(self.parts[self._find(start)])

    def all(self) -> list[set[str]]:
        return [self.parts[root] for root in sorted(self.parts)]


def _structural(facts: _Facts, e: Edge) -> bool:
    if e.provenance not in ("config", "derived"):
        return False
    if e.kind == "member_of":
        target = facts.by_id.get(e.dst)
        return target is not None and target.kind in CLUSTER_KINDS
    return e.kind in COMPONENT_EDGES


def _joins_store(e: Edge) -> bool:
    return (
        e.kind == "uses"
        and e.provenance == "inferred"
        and e.confidence == "medium"
        and not e.evidence.startswith(SELF_REFERENCE)
    )


def _component_seed(facts: _Facts, members: set[str]) -> MapNodeRecord:
    nodes = [facts.by_id[i] for i in sorted(members)]
    lbs = [n for n in nodes if n.kind in LOAD_BALANCERS]
    if lbs:
        return lbs[0]
    rank = {k: i for i, k in enumerate(KIND_RANK)}
    return min(nodes, key=lambda n: (rank.get(n.kind, len(rank)), n.node_id))


def _component_name(facts: _Facts, members: set[str], seed: MapNodeRecord) -> str:
    prefixes: Counter[str] = Counter()
    for i in members:
        name = facts.by_id[i].tags.get("Name")
        if name:
            cut = max(name.rfind("-"), name.rfind("_"))
            prefixes[name[:cut] if cut > 0 else name] += 1
    if prefixes:
        best = max(prefixes.values())
        return min(p for p, c in prefixes.items() if c == best)
    if seed.kind in LOAD_BALANCERS and seed.name:
        return seed.name
    return _label(seed)


def _component_reason(seed: MapNodeRecord) -> str:
    if seed.kind in LOAD_BALANCERS:
        return f"connected via load balancer {seed.name or seed.native_id.rsplit('/', 2)[-2]}"
    return f"connected to {_label(seed)}"


class _Assigner:
    def __init__(
        self,
        nodes: Sequence[MapNodeRecord],
        graph: Graph,
        groups: Sequence[GroupState],
        settings: Settings,
    ) -> None:
        everything = sorted([*nodes, *graph.synthetic], key=lambda n: n.node_id)
        self.facts = _Facts(everything, graph, settings)
        self.groups = sorted(groups, key=lambda g: g.id)
        self.by_seed = {g.seed_key: g for g in self.groups}
        self.excluded = {g.id: frozenset(g.rules.exclude) for g in self.groups if g.rules.exclude}
        self.owner: dict[str, str] = {}
        self.members: list[Member] = []
        self.also: dict[str, list[str]] = {}
        self.suggestions: dict[str, Suggestion] = {}
        self.member_ids = [n.node_id for n in everything if n.kind in MEMBER_KINDS]
        self.domain = self._component_domain()
        self.components = _Components(self.facts, self.domain)
        self._subnet_index: dict[tuple[str, str | None, str], MapNodeRecord] | None = None
        self._eni_owner: dict[str, str] | None = None
        self._before_network: dict[str, str] = {}
        self._structural_adjacent: dict[str, set[str]] | None = None
        self.included: set[str] = set()  # nodes a customer added by hand: never moved
        self._subnet_groups: dict[tuple[str, str, str | None, str], list[str]] | None = None
        self.reseeds: dict[str, str] = {}
        self.any_of_reseeds: dict[str, dict[int, str]] = {}

    # -- helpers -------------------------------------------------------------------------

    def claim(self, key: str, node_id: str, reason: str) -> bool:
        """``node_id`` joins ``key`` unless it is claimed, or the customer excluded it from that
        group: no later step (linking, dependants, infrastructure) puts it back."""
        if node_id in self.owner or node_id in self.excluded.get(key, ()):
            return False
        self.owner[node_id] = key
        self.members.append(Member(key, node_id, "member", _clip(reason, REASON_MAX)))
        return True

    def _rejected(self, key: str) -> bool:
        group = self.by_seed.get(key)
        return group is not None and group.status == "rejected"

    def _seed_free(self, key: str) -> bool:
        """A seed no stored group has decided on (suggested and unedited, or new)."""
        group = self.by_seed.get(key)
        return group is None or (group.status == "suggested" and not group.edited)

    def _component_domain(self) -> set[str]:
        """Member nodes no live signal 1-3 seed would claim: signal 4 works over these."""
        domain = set()
        for i in self.member_ids:
            seeds = self.facts.seeds(i).values()
            if not any(not self._rejected(key) for key, _ in seeds):
                domain.add(i)
        return domain

    def reseed_merged(self) -> None:
        """A decided group's merged-in component (``any_of``) whose seed node is gone takes a
        live seed: the component its last members overlap most (then the smallest seed id), one
        no other criterion of the group already selects. Used for this assignment at once, and
        stored by the build. A rejected group holds nothing, so it is left as it is."""
        changed = False
        groups = []
        for g in self.groups:
            decided = g.status == "confirmed" or (g.status == "suggested" and g.edited)
            entries = list(g.rules.match.any_of)
            lost = [
                i
                for i, m in enumerate(entries)
                if m.component_seed and m.component_seed not in self.facts.by_id
            ]
            if not decided or not lost or not g.last_members:
                groups.append(g)
                continue
            live = {
                m.component_seed
                for m in g.rules.match.criteria()
                if m.component_seed in self.facts.by_id
            }
            parts = [p for p in self.components.parts.values() if not (p & live)]
            for i in lost:
                ranked = [
                    (len(p & g.last_members), _component_seed(self.facts, p).node_id, p)
                    for p in parts
                    if p & g.last_members
                ]
                if not ranked:
                    continue
                _, seed, part = min(ranked, key=lambda r: (-r[0], r[1]))
                parts.remove(part)
                entries[i] = entries[i].model_copy(update={"component_seed": seed})
                self.any_of_reseeds.setdefault(g.id, {})[i] = seed
            if g.id in self.any_of_reseeds:
                match = g.rules.match.model_copy(update={"any_of": entries})
                g = replace(g, rules=g.rules.model_copy(update={"match": match}))
                changed = True
            groups.append(g)
        if changed:
            self.groups = groups
            self.by_seed = {g.seed_key: g for g in self.groups}

    # -- rules -----------------------------------------------------------------------------

    def matched(self, rules: GroupRules) -> list[tuple[str, str]]:
        """(node_id, reason) for every member node the rules' match selects."""
        out: dict[str, str] = {}
        for crit in rules.match.criteria():
            for node_id, reason in self._criterion(crit):
                out.setdefault(node_id, reason)
        return sorted(out.items())

    def _criterion(self, m: Match) -> Iterable[tuple[str, str]]:
        f = self.facts
        if m.component_seed:
            found = self.components.of(m.component_seed)
            if found:
                reason = _component_reason(_component_seed(f, found))
                yield from ((i, reason) for i in sorted(found))
        index = f.index(self.member_ids)
        if m.aws_application:
            for key in f.app_keys(m.aws_application):
                for i in index.get(key, []):
                    app = f.app(f.by_id[i])
                    if app is not None:
                        yield i, f"myApplications {app.name or app.native_id}"
        if m.stack:
            for i in index.get(seed_key("stack", Match(stack=m.stack)), []):
                yield i, f"stack {m.stack.root_stack_name}"
        if m.tag:
            for i in index.get(seed_key("tag", Match(tag=m.tag)), []):
                yield i, _tag_reason(m.tag)

    def apply_groups(self, groups: list[GroupState], confirmed: bool) -> None:
        includes = [n for n in self.facts.by_id.values() if n.kind not in STRUCTURAL_KINDS]
        allowed = {n.node_id for n in includes}
        for g in groups:
            for node_id in sorted(set(g.rules.include) - set(g.rules.exclude)):
                if node_id not in allowed:
                    continue
                if self.claim(g.id, node_id, "included by you"):
                    self.included.add(node_id)
                else:
                    self._also(node_id, g, confirmed)
        for g in groups:
            excluded = set(g.rules.exclude)
            for node_id, reason in self.matched(g.rules):
                if node_id in excluded:
                    continue
                if not self.claim(g.id, node_id, reason):
                    self._also(node_id, g, confirmed)

    def _also(self, node_id: str, group: GroupState, confirmed: bool) -> None:
        if confirmed and self.owner.get(node_id) != group.id:
            listed = self.also.setdefault(node_id, [])
            if group.id not in listed:
                listed.append(group.id)

    # -- signals ---------------------------------------------------------------------------

    def signal(self, signal: str) -> None:
        f = self.facts
        for i in self.member_ids:
            if i in self.owner:
                continue
            found = f.seeds(i).get(signal)
            if found is None:
                continue
            key, match = found
            if not self._seed_free(key):
                continue
            group = self.by_seed.get(key)
            node = f.by_id[i]
            if signal == "awsApplication":
                app = f.app(node)
                name = (app.name if app else None) or "application"
                reason = f"myApplications {name}"
            elif signal == "stack":
                name = match.stack.root_stack_name if match.stack else key
                reason = f"stack {name}"
            elif match.tag is not None:
                name, reason = _tag_name(match.tag), _tag_reason(match.tag)
            else:
                continue
            self.suggest(key, signal, name, match)
            self.claim(group.id if group else key, i, reason)

    def suggest(self, key: str, signal: str, name: str, match: Match) -> None:
        self.suggestions.setdefault(
            key, Suggestion(key, signal, _clip(name, NAME_MAX), GroupRules(match=match))
        )

    def network(self) -> None:
        free = {i for i in self.domain if i not in self.owner}
        # Linking (below) only joins groups found before this step: a component suggested
        # here never absorbs another, so two load balancers stay two applications.
        self._before_network = dict(self.owner)
        for found in _Components(self.facts, free).all():
            stored = self._stored_component(found)
            if stored is not None and (stored.status != "suggested" or stored.edited):
                # The customer's decision holds, whatever the seed now is (finding 2), even
                # when the seed node is gone (final review 1): a rejected component stays out;
                # a confirmed or edited one keeps the rest, its excludes still applied.
                seed = _component_seed(self.facts, found)
                if stored.status != "rejected":
                    reason = _component_reason(seed)
                    for node_id in sorted(found):
                        self.claim(stored.id, node_id, reason)
                if stored.rules.match.component_seed not in self.facts.by_id:
                    # Its seed node is gone: name a live one (the build stores it).
                    self.reseeds[stored.id] = seed.node_id
                continue
            linked = self._linked(found)
            lone = len(found) == 1 and self.facts.by_id[next(iter(found))].kind in DEPENDANTS
            # Part of one application found before (finding 3); a lone volume or address is
            # left to the dependants step.
            if len(linked) == 1 and not lone:
                [(key, via)] = linked.items()
                reason = f"connected to {_label(via)}"
                for node_id in sorted(found):
                    self.claim(key, node_id, reason)
                continue
            if len(found) < 2:
                continue
            seed = _component_seed(self.facts, found)
            match = Match(component_seed=seed.node_id)
            key = seed_key("component", match)
            if stored is not None:
                # An unedited suggestion keeps its identity (seed key, id); its rules follow
                # the current seed, and the build refreshes them (REFRESH_SUGGESTION).
                key = stored.seed_key
            elif not self._seed_free(key):
                continue
            group = self.by_seed.get(key)
            self.suggest(key, "component", _component_name(self.facts, found, seed), match)
            reason = _component_reason(seed)
            for node_id in sorted(found):
                self.claim(group.id if group else key, node_id, reason)

    def _stored_component(self, found: set[str]) -> GroupState | None:
        """The stored component group this component is: one whose seed node is in ``found``,
        or, when its seed node is no longer in the snapshot, one whose last members overlap
        ``found``. A decided one (rejected, confirmed or edited) first, then the largest
        overlap, then the oldest id. None when there is none."""
        stored: list[tuple[GroupState, int]] = []
        for g in self.groups:
            if g.signal != "component":
                continue
            seed = g.rules.match.component_seed
            if seed in found:
                stored.append((g, len(found)))
            elif seed not in self.facts.by_id and g.last_members & found:
                stored.append((g, len(g.last_members & found)))
        if not stored:
            return None

        def rank(item: tuple[GroupState, int]) -> tuple[bool, int, str]:
            g, overlap = item
            return (g.status == "suggested" and not g.edited, -overlap, g.id)

        return min(stored, key=rank)[0]

    def _linked(self, found: set[str]) -> dict[str, MapNodeRecord]:
        """Claimed groups a structural edge links ``found`` to, each with the nearest claimed
        node (the smallest id): interfaces stand for the instance they are attached to."""
        f = self.facts
        if self._structural_adjacent is None:
            self._structural_adjacent = {}
            for e in f.graph.edges:
                if _structural(f, e):
                    a, b = self._through_eni(e.src), self._through_eni(e.dst)
                    self._structural_adjacent.setdefault(a, set()).add(b)
                    self._structural_adjacent.setdefault(b, set()).add(a)
        prior = self._before_network
        out: dict[str, MapNodeRecord] = {}
        for inside in found:
            for outside in self._structural_adjacent.get(inside, ()):
                if outside in prior and outside not in found:
                    key = prior[outside]
                    held = out.get(key)
                    if held is None or outside < held.node_id:
                        out[key] = f.by_id[outside]
        return out

    def _through_eni(self, node_id: str) -> str:
        if self._eni_owner is None:
            self._eni_owner = {}
            for e in self.facts.graph.edges:
                src = self.facts.by_id.get(e.src)
                if e.kind == "attached" and src is not None and src.kind == "eni":
                    self._eni_owner.setdefault(e.src, e.dst)
        return self._eni_owner.get(node_id, node_id)

    def dependants(self) -> None:
        f = self.facts
        for e in f.graph.edges:
            if e.kind != "attached" or e.src in self.owner:
                continue
            src, dst = f.by_id.get(e.src), f.by_id.get(e.dst)
            if src is None or dst is None or src.kind not in DEPENDANTS:
                continue
            if dst.kind == "ec2_instance" and e.dst in self.owner:
                name = dst.tags.get("Name") or dst.name or dst.native_id
                self.claim(self.owner[e.dst], e.src, f"attached to {name}")

    # -- shared resources (ADR-023 section 4) ----------------------------------------------

    def share(self) -> None:
        """Shared load balancers and data stores, then the network infrastructure.

        Runs over the groups that claimed nodes above: never a rejected one, and never the
        shared groups themselves, so the customer sees sharing while still reviewing.
        """
        f = self.facts
        # store -> group -> "medium" (a referenced group) or "low" (only self-references)
        how: dict[str, dict[str, str]] = {}
        for e in f.graph.edges:
            node = f.by_id.get(e.dst)
            if node is None or node.kind not in DATA_STORES or e.kind != "uses":
                continue
            # Any inferred link counts here except a non-default port (low): a group admitting
            # itself is recorded as a low-confidence use (re-review E) that never moves the
            # store on its own (final review 2).
            if e.confidence != "low" and e.src in self.owner:
                group = self.owner[e.src]
                level = "low" if e.evidence.startswith(SELF_REFERENCE) else "medium"
                held = how.setdefault(e.dst, {})
                if held.get(group) != "medium":
                    held[group] = level
        for node_id, held in sorted(how.items()):
            self._share_store(f.by_id[node_id], held)
        users: dict[str, set[str]] = {}  # load balancer -> groups behind it
        out: dict[str, set[str]] = {}
        for e in f.graph.edges:
            if e.kind in ("targets", "attached"):
                out.setdefault(e.src, set()).add(e.dst)
        for lb in f.nodes:
            if lb.kind != "alb" or lb.node_id not in self.owner:
                continue
            for target in self._lb_targets(lb.node_id, out):
                users.setdefault(lb.node_id, set()).add(self.owner[target])
        for node_id, groups in sorted(users.items()):
            if len(groups) >= 2 and node_id not in self.included:
                self._to_shared(f.by_id[node_id], groups)
        self._infrastructure()

    def _share_store(self, node: MapNodeRecord, held: dict[str, str]) -> None:
        """Share a data store only when two applications reach it with medium confidence.

        The group the store sits in counts as a user: at its own level when it reaches the
        store, else at the strongest inferred level into it (final review 3). Otherwise the
        store stays put and each other user gets a ``shared_use`` row at its level.
        """
        if node.node_id in self.included:
            return  # the customer placed it: no sharing rows either
        levels = dict(held)
        owner = self.owner.get(node.node_id)
        if owner is not None and owner not in levels:
            levels[owner] = "medium" if "medium" in held.values() else "low"
        medium = {g for g, level in levels.items() if level == "medium"}
        if len(medium) >= 2:
            self._to_shared(node, set(levels), levels)
            return
        for g, level in sorted(levels.items()):
            if g == owner:
                continue
            reason = f"uses {_label(node)}"
            if level == "low":
                reason += " (self-reference only)"
            self.members.append(
                Member(g, node.node_id, "shared_use", _clip(reason, REASON_MAX), level)
            )

    def _lb_targets(self, lb: str, out: Mapping[str, set[str]]) -> set[str]:
        """Claimed nodes behind the load balancer's target groups (interfaces resolved)."""
        f = self.facts
        found: set[str] = set()
        for tg in out.get(lb, set()):
            if f.by_id.get(tg) is None or f.by_id[tg].kind != "target_group":
                continue
            for target in out.get(tg, set()):
                node = f.by_id.get(target)
                ends = (
                    out.get(target, set()) if node is not None and node.kind == "eni" else {target}
                )
                found |= {t for t in ends if t in self.owner}
        return found

    def _vpc_of(self, node: MapNodeRecord) -> str | None:
        """The node's VPC: its own, an attachment's, else its subnets' (databases, caches)."""
        found = _vpcs(node)
        if found:
            return found[0]
        groups = [
            str(g)
            for key in ("VpcSecurityGroupIds", "SecurityGroupIds", "SecurityGroups")
            for g in node.attrs.get(key) or []
            if isinstance(g, str)
        ]
        for group in groups:
            sg = self.facts.by_id.get(make_node_id(node.account_id, node.region, str(group)))
            if sg is not None and sg.vpc_id:
                return sg.vpc_id
        subnets = self._subnets()
        for subnet_id in self._subnet_ids(node):
            subnet = subnets.get((node.account_id, node.region, subnet_id))
            if subnet is not None and subnet.vpc_id:
                return subnet.vpc_id
        return None

    def _subnets(self) -> dict[tuple[str, str | None, str], MapNodeRecord]:
        if self._subnet_index is None:
            self._subnet_index = {
                (n.account_id, n.region, n.native_id): n
                for n in self.facts.nodes
                if n.kind == "subnet"
            }
        return self._subnet_index

    def _shared_key(self, node: MapNodeRecord) -> str:
        vpc = self._vpc_of(node)
        key = seed_key("shared", vpc=(node.account_id, node.region, vpc))
        group = self.by_seed.get(key)
        self.suggestions.setdefault(
            key,
            Suggestion(
                key,
                "shared",
                _clip(SHARED_NAME.format(vpc=vpc or node.region or "global"), NAME_MAX),
                GroupRules(match=Match()),
            ),
        )
        return group.id if group else key

    def _to_shared(
        self, node: MapNodeRecord, groups: set[str], how: Mapping[str, str] | None = None
    ) -> None:
        """Move ``node`` to its VPC's shared group; ``how`` gives each group's inferred
        confidence (data stores only)."""
        shared = self._shared_key(node)
        self.members = [m for m in self.members if m.node_id != node.node_id]
        self.owner[node.node_id] = shared
        self.members.append(Member(shared, node.node_id, "member", self._used_by(len(groups))))
        for g in sorted(groups):
            level = (how or {}).get(g, "")
            reason = f"uses shared {_label(node)}"
            if level == "low":
                reason += " (self-reference only)"
            self.members.append(
                Member(g, node.node_id, "shared_use", _clip(reason, REASON_MAX), level)
            )

    @staticmethod
    def _used_by(count: int) -> str:
        return f"used by {count} applications"

    def _infrastructure(self) -> None:
        f = self.facts
        shared = {k for k in self.owner.values() if k.startswith("shared:")}
        shared |= {g.id for g in self.groups if g.signal == "shared"}
        tables: dict[str, set[str]] = {}  # subnet or route table -> routes_to targets
        for e in f.graph.edges:
            if e.kind == "routes_to":
                tables.setdefault(e.src, set()).add(e.dst)
        subnets = self._subnets()
        by_vpc: dict[tuple[str, str | None, str], list[MapNodeRecord]] = {}
        igws: dict[tuple[str, str | None, str], list[MapNodeRecord]] = {}
        for n in f.nodes:
            for vpc in _vpcs(n):
                if n.kind in VPC_INFRA:
                    by_vpc.setdefault((n.account_id, n.region, vpc), []).append(n)
                elif n.kind == "igw":
                    igws.setdefault((n.account_id, n.region, vpc), []).append(n)
        users: dict[str, set[str]] = {}
        for node_id, group in sorted(self.owner.items()):
            node = f.by_id[node_id]
            if group in shared:
                continue
            found = [
                subnets[k]
                for k in ((node.account_id, node.region, s) for s in self._subnet_ids(node))
                if k in subnets
            ]
            vpcs = {node.vpc_id} if node.vpc_id else {s.vpc_id for s in found if s.vpc_id}
            for subnet in found:
                for table in tables.get(subnet.node_id, set()):
                    for target in tables.get(table, set()):
                        infra = f.by_id.get(target)
                        if infra is not None and infra.kind in ROUTED_INFRA:
                            users.setdefault(target, set()).add(group)
                if f.graph.subnet_types.get(subnet.node_id) == "public" and subnet.vpc_id:
                    for igw in igws.get((node.account_id, node.region, subnet.vpc_id), []):
                        users.setdefault(igw.node_id, set()).add(group)
            for vpc in sorted(vpcs):
                for infra in by_vpc.get((node.account_id, node.region, vpc), []):
                    users.setdefault(infra.node_id, set()).add(group)
        for node in f.nodes:
            if node.kind not in INFRA_KINDS or node.node_id in self.owner:
                continue
            groups = users.get(node.node_id, set())
            if len(groups) == 1:
                self.claim(next(iter(groups)), node.node_id, ONLY_USER)
            elif len(groups) >= 2:
                self._to_shared(node, groups)
        self._nat_addresses()

    def _subnet_ids(self, node: MapNodeRecord) -> list[str]:
        """Every subnet a member sits in, from the attributes S1 keeps."""
        a = node.attrs
        found = [node.subnet_id] if node.subnet_id else []
        found += [str(z.get("SubnetId")) for z in a.get("AvailabilityZones") or [] if _is_map(z)]
        found += [str(x) for x in a.get("subnets") or []]  # EKS node groups
        found += [str(x) for x in (a.get("resourcesVpcConfig") or {}).get("subnetIds") or []]
        network = (a.get("networkConfiguration") or {}).get("awsvpcConfiguration") or {}
        found += [str(x) for x in network.get("subnets") or []]  # ECS services
        found += [str(x) for x in (a.get("VpcConfig") or {}).get("SubnetIds") or []]  # Lambda
        group = (
            a.get("DBSubnetGroupName") or a.get("DBSubnetGroup") or a.get("CacheSubnetGroupName")
        )
        if group:
            found += self._subnet_group(node, str(group))
        return sorted({s for s in found if s and s != "None"})

    def _subnet_group(self, node: MapNodeRecord, name: str) -> list[str]:
        if self._subnet_groups is None:
            self._subnet_groups = {}
            for g in self.facts.nodes:
                if g.kind in ("db_subnet_group", "cache_subnet_group"):
                    ids = [str(s.get("SubnetIdentifier")) for s in g.attrs.get("Subnets") or []]
                    for label in (g.native_id, g.name):
                        if label:
                            key = (g.kind, g.account_id, g.region, label)
                            self._subnet_groups.setdefault(key, ids)
        kind = "cache_subnet_group" if node.kind == "elasticache" else "db_subnet_group"
        return self._subnet_groups.get((kind, node.account_id, node.region, name), [])

    def _nat_addresses(self) -> None:
        """A NAT gateway's Elastic IPs follow it (they are billed for it)."""
        f = self.facts
        nats = {
            (n.account_id, n.region, str(alloc)): n
            for n in f.nodes
            if n.kind == "nat_gateway" and n.node_id in self.owner
            for alloc in n.attrs.get("AllocationIds") or []
        }
        for ip in f.nodes:
            if ip.kind != "elastic_ip":
                continue
            nat = nats.get((ip.account_id, ip.region, ip.native_id))
            if nat is not None:
                name = nat.name or nat.native_id
                self.claim(self.owner[nat.node_id], ip.node_id, f"attached to {name}")

    def result(self) -> Assignment:
        left: dict[tuple[str, str | None], list[str]] = {}
        infra = [n.node_id for n in self.facts.nodes if n.kind in INFRA_KINDS]
        for i in [*self.member_ids, *infra]:
            if i not in self.owner:
                node = self.facts.by_id[i]
                left.setdefault((node.account_id, node.region), []).append(i)
        return Assignment(
            members=tuple(sorted(self.members)),
            suggestions=tuple(sorted(self.suggestions.values(), key=lambda s: s.seed_key)),
            also_matches={k: tuple(v) for k, v in sorted(self.also.items())},
            leftovers={k: tuple(sorted(v)) for k, v in sorted(left.items(), key=str)},
            reseeds=dict(sorted(self.reseeds.items())),
            any_of_reseeds={
                k: dict(sorted(v.items())) for k, v in sorted(self.any_of_reseeds.items())
            },
        )


def _order(groups: Iterable[GroupState]) -> list[GroupState]:
    def key(g: GroupState) -> tuple[int, str, str]:
        at = g.confirmed_at.isoformat() if g.confirmed_at else ""
        return (PRIORITY.get(g.signal, len(PRIORITY)), at, g.id)

    return sorted(groups, key=key)


def assign(
    nodes: Sequence[MapNodeRecord],
    graph: Graph,
    groups: Sequence[GroupState],
    settings: Settings,
) -> Assignment:
    a = _Assigner(nodes, graph, groups, settings)
    a.reseed_merged()
    live = [g for g in a.groups if g.signal != "shared"]
    a.apply_groups(_order(g for g in live if g.status == "confirmed"), confirmed=True)
    a.apply_groups(_order(g for g in live if g.status == "suggested" and g.edited), False)
    for signal in ("awsApplication", "stack", "tag"):
        a.signal(signal)
    a.network()
    a.dependants()
    a.share()
    return a.result()
