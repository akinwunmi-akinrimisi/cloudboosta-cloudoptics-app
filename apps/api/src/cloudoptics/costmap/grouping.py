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
5. Network components over ``config``/``derived`` ``targets``, ``attached``, ``invokes``,
   ``dlq``, ``member_of`` to an ``asg``/``rds_cluster``/``eks_cluster`` (A4), and inferred
   ``uses`` edges. Only member kinds join; interfaces are crossed but are not members; a
   component with fewer than two members is not a group.
6. Unclaimed volumes and Elastic IPs follow the instance they are attached to.
7. Whatever member is left is "not in an application", per account and Region (A6).

Signals 1-4 claim member kinds only (``model.MEMBER_KINDS``). A rejected seed never claims:
its nodes fall through to the next signal. A seed that is confirmed or edited is applied in
step 1 through its rules, so the signal never re-suggests it. Reasons are fixed templates
filled from names only. Shared resources are added by ``shared`` (stage 2 Task 6).

Pure and deterministic: no I/O, no AWS calls, sorted output.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal

from cloudoptics.costmap.graph import Graph
from cloudoptics.costmap.model import MEMBER_KINDS, STRUCTURAL_KINDS, MapNodeRecord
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
}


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
    """Connected components over the signal 4 edges, within ``domain``."""

    def __init__(self, facts: _Facts, domain: set[str]) -> None:
        self.facts = facts
        crossable = domain | {n.node_id for n in facts.nodes if n.kind == "eni"}
        self.adjacent: dict[str, set[str]] = {}
        for e in facts.graph.edges:
            if not _component_edge(facts, e.kind, e.provenance, e.dst):
                continue
            if e.src in crossable and e.dst in crossable:
                self.adjacent.setdefault(e.src, set()).add(e.dst)
                self.adjacent.setdefault(e.dst, set()).add(e.src)
        self.domain = domain

    def of(self, start: str, within: set[str] | None = None) -> set[str]:
        """Member nodes connected to ``start`` (interfaces crossed, not returned)."""
        allowed = self.domain if within is None else within
        if start not in allowed:
            return set()
        seen, todo = {start}, [start]
        while todo:
            for nxt in sorted(self.adjacent.get(todo.pop(), ())):
                node = self.facts.by_id.get(nxt)
                if nxt in seen or node is None:
                    continue
                if node.kind != "eni" and nxt not in allowed:
                    continue
                seen.add(nxt)
                todo.append(nxt)
        return {n for n in seen if n in allowed}


def _component_edge(facts: _Facts, kind: str, provenance: str, dst: str) -> bool:
    if provenance == "inferred":
        return kind == "uses"
    if provenance not in ("config", "derived"):
        return False
    if kind == "member_of":
        target = facts.by_id.get(dst)
        return target is not None and target.kind in CLUSTER_KINDS
    return kind in COMPONENT_EDGES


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
        self.owner: dict[str, str] = {}
        self.members: list[Member] = []
        self.also: dict[str, list[str]] = {}
        self.suggestions: dict[str, Suggestion] = {}
        self.member_ids = [n.node_id for n in everything if n.kind in MEMBER_KINDS]
        self.domain = self._component_domain()
        self.components = _Components(self.facts, self.domain)

    # -- helpers -------------------------------------------------------------------------

    def claim(self, key: str, node_id: str, reason: str) -> bool:
        if node_id in self.owner:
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
            node = self.facts.by_id[i]
            seeds = [_signal_seed(self.facts, node, s) for s in ("awsApplication", "stack", "tag")]
            if not any(s is not None and not self._rejected(s[0]) for s in seeds):
                domain.add(i)
        return domain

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
        for i in self.member_ids:
            node = f.by_id[i]
            if m.aws_application:
                app = f.app(node)
                if app is not None and m.aws_application in (
                    app.arn,
                    (app.attrs.get("applicationTag") or {}).get(APP_TAG),
                ):
                    yield i, f"myApplications {app.name or app.native_id}"
            if m.stack and f.stack(node) == m.stack:
                yield i, f"stack {m.stack.root_stack_name}"
            if m.tag and f.tag(node) == m.tag:
                yield i, _tag_reason(m.tag)

    def apply_groups(self, groups: list[GroupState], confirmed: bool) -> None:
        includes = [n for n in self.facts.by_id.values() if n.kind not in STRUCTURAL_KINDS]
        allowed = {n.node_id for n in includes}
        for g in groups:
            for node_id in sorted(set(g.rules.include) - set(g.rules.exclude)):
                if node_id in allowed and not self.claim(g.id, node_id, "included by you"):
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
            found = _signal_seed(f, f.by_id[i], signal)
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
        done: set[str] = set()
        for i in sorted(free):
            if i in done:
                continue
            found = self.components.of(i, free)
            done |= found
            if len(found) < 2:
                continue
            seed = _component_seed(self.facts, found)
            match = Match(component_seed=seed.node_id)
            key = seed_key("component", match)
            if not self._seed_free(key):
                continue
            group = self.by_seed.get(key)
            self.suggest(key, "component", _component_name(self.facts, found, seed), match)
            reason = _component_reason(seed)
            for node_id in sorted(found):
                self.claim(group.id if group else key, node_id, reason)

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

    def result(self) -> Assignment:
        left: dict[tuple[str, str | None], list[str]] = {}
        for i in self.member_ids:
            if i not in self.owner:
                node = self.facts.by_id[i]
                left.setdefault((node.account_id, node.region), []).append(i)
        return Assignment(
            members=tuple(sorted(self.members)),
            suggestions=tuple(sorted(self.suggestions.values(), key=lambda s: s.seed_key)),
            also_matches={k: tuple(v) for k, v in sorted(self.also.items())},
            leftovers={k: tuple(sorted(v)) for k, v in sorted(left.items(), key=str)},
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
    live = [g for g in a.groups if g.signal != "shared"]
    a.apply_groups(_order(g for g in live if g.status == "confirmed"), confirmed=True)
    a.apply_groups(_order(g for g in live if g.status == "suggested" and g.edited), False)
    for signal in ("awsApplication", "stack", "tag"):
        a.signal(signal)
    a.network()
    a.dependants()
    return a.result()
