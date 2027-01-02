"""One detector per architecture move (ADR-023 §6), over the graph the moves kept before
produced (§10.3: "Later moves are re-evaluated on the graph the earlier ones produced").

A detector returns candidates: the node ids the move changes, the ``arch.*`` facts the move's
``detect`` predicate reads (``moves/m*.yaml``; a fact left None is UNKNOWN), and the money or why
there is none. The planner (``plan.py``) evaluates the predicate and the answer gates.

**Linked moves.** M2, M3, M6, M8 and M10 have analysis rules (R3_gp2_gp3, R6_graviton,
R10_idle_nat, R7_schedule_ec2/rds, R2_idle_lb; controller decision of 25 Dec 2026): the one
``linked`` detector finds the rule's open, primary recommendation on the application's node and
takes its saving as stored. No formula exists here for them (``FORMULAS``).

**Money.** A month is 730 hours (``rates.HOURS_PER_MONTH``). A bill figure over the cost period
is scaled to that month (``x 730 / (24 x days)``). Price List rates come from the cached card only.

Pure: no I/O, no AWS, Decimal only.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from decimal import Decimal

from cloudoptics.costmap.arch import lcus, prices
from cloudoptics.costmap.arch.model import ArchInput, Confidence, LcuRead, Money, PriceUsed, Rec
from cloudoptics.costmap.graph_routes import RouteTables
from cloudoptics.costmap.model import MapNodeRecord
from cloudoptics.costmap.moves.schema import Move
from cloudoptics.costmap.options.rates import HOURS_PER_MONTH, CouldntPrice, Rate, RateRow
from cloudoptics.costmap.options.schema import PriceRef

HOURS = HOURS_PER_MONTH
CENT = Decimal("0.01")
#: The answers under which an application tolerates a NAT gateway's zone going down (M7).
TOLERANT_LIVE = ("pre_launch", "internal", "not_used")
TOLERANT_DOWNTIME = ("day", "longer")
LOW_TOLERANCE = ("minutes", "hours")
#: The map node kinds of each linked rule's resource type (``analysis`` RuleSpec
#: ``resource_types``: ebs_volume, ec2_instance, nat_gateway, rds_instance, elb).
RULE_KINDS: Mapping[str, frozenset[str]] = {
    "R3_gp2_gp3": frozenset({"ebs_volume"}),
    "R6_graviton": frozenset({"ec2_instance"}),
    "R10_idle_nat": frozenset({"nat_gateway"}),
    "R7_schedule_ec2": frozenset({"ec2_instance"}),
    "R7_schedule_rds": frozenset({"rds_instance"}),
    "R2_idle_lb": frozenset({"alb", "nlb"}),
}
NOT_CACHED = "The price isn't in our copy of the AWS Price List yet; we're fetching it."
NOT_LISTED = "AWS lists no price for this in the Region."
NO_SPLIT = "This application's part of the NAT gateway's bill isn't known yet."
NO_BILL = "The bill lines this figure needs weren't read for this resource."
FETCHING = "{}'s price is still being fetched; it may be cheaper still."
#: Why a detection is UNKNOWN, naming what wasn't read (#233 review minor 3).
OTHERS_UNANSWERED = (
    "Other applications on these NAT gateways haven't answered whether they're live and how "
    "long they can be down."
)
MULTI_AZ_UNREAD = "Whether this database is Multi-AZ wasn't read."
NAT_ZONE_UNREAD = "The Availability Zone of this NAT gateway wasn't read."
EKS_SUBNETS_UNREAD = (
    "The subnets of this application's EKS node groups weren't read, so the NAT gateways its "
    "traffic leaves through couldn't be checked."
)
NAT_MODE_UNREAD = (
    "Whether a NAT gateway in this VPC is zonal or regional wasn't read, so its gateways per "
    "zone couldn't be counted."
)
REGIONAL_ZONES = (
    "This regional NAT gateway's zones are managed by hand; which zones it serves isn't read."
)
#: M9's reasons.
LB_OTHERS_UNANSWERED = (
    "Other applications on these load balancers haven't answered whether they're live and how "
    "long they can be down."
)
LCU_UNREAD = "These load balancers' CloudWatch metrics weren't read."
#: Why they weren't, by load balancer (the route's ``arch_jobs.lcu_state``, from the
#: connection's CloudWatch state, the workspace's daily budget and why the read's job waits).
LCU_READING = (
    "These load balancers' CloudWatch metrics are being read now; this page shows the move "
    "once they are."
)
LCU_WAIT_DAY = (
    "Today's CloudWatch read budget for this workspace is used up, so these load balancers' "
    "metrics are read after {when}."
)
LCU_RETRY = (
    "The last read of these load balancers' CloudWatch metrics failed; it is tried again at "
    "about {when}."
)
LCU_FAILED = (
    "Reading these load balancers' CloudWatch metrics failed on every try so far ({tries} "
    "tries); it is tried once more at about {when}."
)
LCU_GAVE_UP = (
    "Reading these load balancers' CloudWatch metrics failed on every try ({tries} tries, the "
    "last on {day}). It is tried again automatically at about {when}, or on the next visit "
    "after this connection's CloudWatch limit is raised or its stack is updated."
)
LCU_TOO_MANY = (
    "CloudWatch metrics are read for an application's first {limit} load balancers; one of "
    "these is past them, so it wasn't read."
)
LCU_NOT_ACCEPTED = (
    "These load balancers' metrics are read from CloudWatch only after an admin accepts the "
    "CloudWatch charge for this connection."
)
LCU_MONTH_LIMIT = (
    "This month's CloudWatch read limit for this connection is reached, so these load "
    "balancers' metrics weren't read."
)
LCU_NO_ROLE = (
    "These load balancers' metrics are read with the resource role, which isn't set up in "
    "their account."
)
LCU_SHORT = (
    "CloudWatch holds fewer than 7 days of capacity units (ConsumedLCUs) for one of these load "
    "balancers."
)
REQUESTS_UNREAD = (
    "More than 10 rules would share one listener, so the rule evaluations the merge adds are "
    "bounded from each load balancer's requests (RequestCount, fixed responses, redirects and "
    "the load balancer's own 3XX, 4XX and 5XX answers), which weren't all read."
)
IP_TYPE_UNREAD = (
    "The map was built before it kept each load balancer's IP address type (ipv4 or "
    "dualstack), and only load balancers of one type can merge: rebuild the map to check this."
)
PARTS_UNREAD = (
    "The listeners, rules or target groups of these load balancers weren't all read, so the "
    "load balancer quotas (100 rules and 100 target groups) couldn't be checked."
)
TARGETS_UNREAD = (
    "The targets registered with one of these load balancers' target groups weren't read, so "
    "the quota of 1,000 targets a load balancer couldn't be checked."
)
RULES_FREE = (
    "No listener that two load balancers share ends up with more than 10 rules, so rule "
    "evaluations add nothing: a listener moved to a port the kept one lacks keeps its own "
    "rules and requests, and the first 10 rules a request processes are free."
)
RULES_PAID = (
    "Up to {rules} rules share one listener. A listener evaluates rules in priority order, the "
    "default one last; rule evaluations are requests a second times the rules processed past "
    "the first 10, 1,000 a second to a capacity unit. With every rule processed for the "
    "requests of the load balancers' busiest hours together ({requests} an hour), that is at "
    "most {units} capacity units an hour more, {usd} a month at the Price List's capacity unit "
    "price, taken off the low end. The requests are each load balancer's busiest hour of "
    "requests sent to a target, fixed responses, redirects and the 3XX, 4XX and 5XX answers "
    "of the load balancer itself, added up; a request in two of them counts twice, so this is "
    "the most the merge can add."
)
NOT_COMPARED = (
    "Not compared: the web ACL (AWS WAF; a load balancer has one, so the moved hosts come "
    "under the kept one's, or none), mutual TLS (2 listeners a load balancer in verify mode), "
    "the load balancer attributes (idle timeout, client keep-alive, desync mitigation, invalid "
    "header handling, access logs, deletion protection), certificates (25 a load balancer) and "
    "security groups: compare them before you merge. The removed load balancers' public IPv4 "
    "addresses stop being charged too; that isn't counted."
)
#: The describe calls M9's quota check reads, as the snapshot's coverage names them.
ALB_CALLS = (
    "elasticloadbalancing:DescribeListeners",
    "elasticloadbalancing:DescribeRules",
    "elasticloadbalancing:DescribeTargetGroups",
)
#: ALB quotas ("Quotas for your Application Load Balancers", read 1 Jan 2027): "Rules per
#: Application Load Balancer (excluding default rules)" 100, "Target Groups per Application
#: Load Balancer" 100 (not adjustable), "Listeners per Application Load Balancer" 50 and
#: "Targets per Application Load Balancer" 1,000.
MAX_RULES = 100
MAX_TARGET_GROUPS = 100
MAX_LISTENERS = 50
MAX_TARGETS = 1000
#: ELB pricing (read 1 Jan 2027): "The first 10 processed rules are free (Rule evaluations =
#: Request rate * (Number of rules processed - 10 free rules)"; "1,000 rule evaluations per
#: second" make a capacity unit; "If you have 10 or fewer rules configured, the rule
#: evaluations dimension is ignored in LCU computation". The ALB metrics page: RuleEvaluations
#: "The default rule is not counted."
FREE_RULES = 10
EVALUATIONS_PER_LCU = Decimal(1000)
SECONDS_AN_HOUR = Decimal(3600)


def q(amount: Decimal) -> Decimal:
    return amount.quantize(CENT)


@dataclass
class World:
    """What the moves kept so far changed (ADR-023 §10.3)."""

    #: Nodes a kept move deletes (M6, M10, M7's other NAT gateways).
    removed: set[str] = field(default_factory=set)
    #: A NAT gateway M7 removed -> the one its zones now route to.
    reroute: dict[str, str] = field(default_factory=dict)
    #: Databases M12 made Multi-AZ.
    multi_az: set[str] = field(default_factory=set)
    #: A node M8 schedules -> its running hours as a share of a month.
    hours_share: dict[str, Decimal] = field(default_factory=dict)
    #: Recommendations a card already carries.
    used_recs: set[str] = field(default_factory=set)


@dataclass
class Candidate:
    subject: tuple[str, ...]
    #: Conflict keys: two conflicting moves never both keep one (``plan.blocked``).
    keys: frozenset[str]
    facts: dict[str, object]
    money: Money | None = None
    #: Why there is no figure although the move may apply.
    reason: str | None = None
    confidence: Confidence = "high"
    notes: tuple[str, ...] = ()
    assumptions: tuple[str, ...] = ()
    prices: tuple[PriceUsed, ...] = ()
    rec: Rec | None = None
    #: Applied to the world when the move is kept as a recommendation.
    apply: Callable[[World], None] | None = None
    #: The move changes nothing on the bill (M11 where each zone has a NAT gateway already):
    #: shown without money, not "couldn't check".
    free: bool = False
    #: The node kinds whose IaC templates the card shows; none: its subject's kinds.
    iac: tuple[str, ...] = ()
    #: (ALB, ``lcus.SERIES`` kind) for each CloudWatch series the card waits for (M9): the
    #: route queues their read and the job reads them.
    reads: tuple[tuple[str, str], ...] = ()


class Ctx:
    def __init__(self, inp: ArchInput, pricer: prices.Pricer) -> None:
        self.inp = inp
        self.pricer = pricer
        self.world = World()
        self.nodes = sorted(inp.nodes, key=lambda x: x.node_id)
        self.by_id = {x.node_id: x for x in self.nodes}
        self.native: dict[tuple[str, str | None, str], MapNodeRecord] = {}
        for x in self.nodes:
            self.native.setdefault((x.account_id, x.region, x.native_id), x)
        self.tables = RouteTables(self.nodes)
        self.month = HOURS / (24 * max(inp.period_days, 1))
        #: The application's own nodes. A share of 0 is a "possible" use the allocation did not
        #: count (rule excluded_low_confidence): not the application's (#233 review B1).
        self.members = frozenset(i for i, share in inp.shares.items() if share > 0)

    def mine(self, kinds: Iterable[str]) -> list[MapNodeRecord]:
        """The application's nodes of these kinds that no kept move removed."""
        wanted = set(kinds)
        return [
            x
            for x in self.nodes
            if x.kind in wanted
            and x.node_id in self.members
            and x.node_id not in self.world.removed
            and x.region is not None
        ]

    def bill(self, node_id: str, group: str) -> Decimal | None:
        """The node's bill for one usage group over a month; None when the node has no bill
        rows at all (zero rows are not stored, so a missing group of a billed node is 0)."""
        groups = self.inp.cost.get(node_id)
        if groups is None:
            return None
        return groups.get(group, Decimal(0)) * self.month

    def routed_nat(self, subnet: MapNodeRecord) -> MapNodeRecord | None:
        """The NAT gateway the subnet's default route names (the graph as collected)."""
        table, _ = self.tables.for_subnet(subnet)
        for route in (table.attrs.get("Routes") or []) if table else []:
            target = str(route.get("NatGatewayId") or "")
            if route.get("State") == "active" and route.get("DestinationCidrBlock") == "0.0.0.0/0":
                found = self.native.get((subnet.account_id, subnet.region, target))
                return found if found is not None and found.kind == "nat_gateway" else None
        return None

    def nat_now(self, nat: MapNodeRecord | None) -> MapNodeRecord | None:
        """The NAT gateway after the kept moves: M7's kept one, or None when removed."""
        if nat is None:
            return None
        if nat.node_id in self.world.reroute:
            return self.by_id[self.world.reroute[nat.node_id]]
        return None if nat.node_id in self.world.removed else nat

    def endpoints(self, table: MapNodeRecord) -> set[str]:
        """The services (``s3``, ``dynamodb``) a table reaches through a gateway endpoint."""
        out: set[str] = set()
        for route in table.attrs.get("Routes") or []:
            gateway = str(route.get("GatewayId") or "")
            if route.get("State") != "active" or not route.get("DestinationPrefixListId"):
                continue
            vpce = self.native.get((table.account_id, table.region, gateway))
            if vpce is not None and vpce.kind == "vpce_gateway":
                out.add(str(vpce.attrs.get("ServiceName") or "").rsplit(".", 1)[-1])
        return out

    def app_subnets(self) -> list[MapNodeRecord]:
        """The subnets the application's workloads run in (an ECS service's and an EKS node
        group's subnets included; a NAT gateway's own public subnet is not one)."""
        natives = {
            (x.account_id, str(x.region), sid)
            for x in self.nodes
            if x.node_id in self.members and x.kind not in ("subnet", "nat_gateway")
            for sid in subnet_ids(x)
        }
        found = [self.native.get(k) for k in sorted(natives)]
        return [s for s in found if s is not None and s.kind == "subnet"]

    def unseen(self) -> tuple[str, ...]:
        """The application's EKS node groups whose subnets weren't read or aren't in the
        snapshot (#233 review minor 6): the network moves can't be checked for them."""
        out = []
        for x in self.mine({"eks_nodegroup"}):
            ids = x.attrs.get("subnets")
            if not isinstance(ids, list) or not ids:
                out.append(x.node_id)
                continue
            found = [self.native.get((x.account_id, str(x.region), str(i))) for i in ids]
            if any(s is None or s.kind != "subnet" for s in found):
                out.append(x.node_id)
        return tuple(out)

    def rec_for(self, node: MapNodeRecord, rules: Iterable[str], taken: set[str]) -> Rec | None:
        wanted = set(rules)
        hits = [
            r
            for r in self.inp.recs
            if r.rule_id in wanted
            and node.kind in RULE_KINDS.get(r.rule_id, frozenset())
            and r.account_id == node.account_id
            and r.region in (None, node.region)
            and same_resource(r, node)
            and r.id not in self.world.used_recs
            and r.id not in taken
        ]
        return min(hits, key=lambda r: r.id) if hits else None


def subnet_ids(x: MapNodeRecord) -> list[str]:
    """The subnets a node runs in: its own, an ECS service's awsvpc subnets and an EKS node
    group's (``eks:DescribeNodegroup`` ``subnets``)."""
    network = x.attrs.get("networkConfiguration")
    config = (network.get("awsvpcConfiguration") if isinstance(network, dict) else None) or {}
    group = x.attrs.get("subnets") if x.kind == "eks_nodegroup" else None
    extra = [*(config.get("subnets") or []), *(group if isinstance(group, list) else [])]
    return [str(i) for i in [x.subnet_id, *extra] if i]


def same_resource(r: Rec, node: MapNodeRecord) -> bool:
    """A recommendation is about this node by ARN when both have one, else by the id the
    inventory keeps (#233 review I1): EC2, EBS and NAT gateway ids are the node's own id; an RDS
    instance's is its identifier, the node's name. A name tag is never an id, and a load
    balancer matches by ARN only: a Classic one has none, and its name may be an ALB's too."""
    if r.arn and node.arn:
        return r.arn == node.arn
    if r.rule_id == "R2_idle_lb":
        return False
    last = (node.arn or node.native_id).rsplit("/", 1)[-1].rsplit(":", 1)[-1]
    ids = {node.native_id, last}
    if node.kind == "rds_instance" and node.name:
        ids.add(node.name)
    return r.resource_id in ids


def _vpc(x: MapNodeRecord) -> str:
    return f"vpc|{x.account_id}|{x.region}|{x.vpc_id}"


def _region_of(vpc: str) -> str:
    return vpc.split("|")[2]


def _confidence(value: str) -> Confidence:
    if value == "high":
        return "high"
    return "medium" if value == "medium" else "low"


def _row_used(name: str, rows: list[RateRow] | CouldntPrice) -> tuple[PriceUsed, ...]:
    """The first tier of a tiered SKU, for the card's dated prices."""
    if isinstance(rows, CouldntPrice) or not rows:
        return ()
    r = rows[0]
    return (PriceUsed(name, r.sku, r.usd, r.unit, r.version, r.publication_date.isoformat()),)


# --- linked moves: the analysis rule's recommendation, as stored ----------------------------------


def _remove(node_id: str) -> Callable[[World], None]:
    return lambda w: w.removed.add(node_id)


def _schedule(node_id: str, share: Decimal) -> Callable[[World], None]:
    def apply(w: World) -> None:
        w.hours_share[node_id] = share

    return apply


def linked(ctx: Ctx, move: Move) -> list[Candidate]:
    kinds = frozenset().union(*(RULE_KINDS[r] for r in move.linked_rules))
    taken: set[str] = set()
    out: list[Candidate] = []
    for node in ctx.mine(kinds):
        rec = ctx.rec_for(node, move.linked_rules, taken)
        if rec is None:
            continue
        taken.add(rec.id)
        cand = Candidate(
            subject=(node.node_id,),
            keys=frozenset({node.node_id}),
            facts={"arch.rule_open": True},
            money=Money("saves", q(rec.saving_usd), q(rec.saving_usd), "recommendation"),
            confidence=_confidence(rec.confidence),
            rec=rec,
        )
        if ctx.inp.shares.get(node.node_id, Decimal(1)) < 1:
            cand.notes = (
                "Other applications use this resource too; the saving is the whole resource's, "
                "as the recommendation states it.",
            )
        if move.id in ("M6", "M10"):
            cand.apply = _remove(node.node_id)
        elif move.id == "M8":
            now, after = rec.cost_now_usd, rec.cost_after_usd
            if now is not None and after is not None and now > 0 and 0 <= after <= now:
                cand.apply = _schedule(node.node_id, after / now)
        out.append(cand)
    return out


def _unseen(ctx: Ctx, facts: tuple[str, ...]) -> list[Candidate]:
    """One "couldn't check" candidate for the node groups whose subnets weren't read: the
    move's facts are left unread, so its detection is UNKNOWN (never "nothing to do")."""
    groups = ctx.unseen()
    if not groups:
        return []
    cand = Candidate(groups, frozenset(groups), dict.fromkeys(facts))
    cand.reason = EKS_SUBNETS_UNREAD
    return [cand]


# --- M1 gateway endpoint --------------------------------------------------------------------------

#: The node kind whose gateway endpoint template a missing service needs (``m1.yaml`` iac).
STORE_KINDS = {"s3": "s3_bucket", "dynamodb": "dynamodb_table"}


def m1(ctx: Ctx) -> list[Candidate]:
    stores = {(str(x.region), "s3") for x in ctx.mine({"s3_bucket"})}
    stores |= {(str(x.region), "dynamodb") for x in ctx.mine({"dynamodb_table"})}
    by_vpc: dict[str, dict[str, tuple[MapNodeRecord, MapNodeRecord]]] = {}
    for sn in ctx.app_subnets():
        table, _ = ctx.tables.for_subnet(sn)
        first = ctx.routed_nat(sn)
        if (
            table is not None
            and first is not None
            and internet_nat(first)
            and ctx.nat_now(first) is not None
        ):
            by_vpc.setdefault(_vpc(sn), {})[table.node_id] = (table, first)
    out: list[Candidate] = []
    for vpc, tables in sorted(by_vpc.items()):
        services = sorted(s for r, s in stores if r == _region_of(vpc))
        missing = [
            s for s in services if any(s not in ctx.endpoints(t) for t, _ in tables.values())
        ]
        # The processing of each NAT gateway the application's traffic passed through on the
        # bill: one M7 removed sends the same traffic, charged the same, through the kept one.
        nats = sorted({nat.node_id for _, nat in tables.values()})
        shares = [ctx.inp.shares.get(i) for i in nats]
        bills = [ctx.bill(i, "data_processing") for i in nats]
        high: Decimal | None = None
        reason = NO_SPLIT if None in shares else NO_BILL if None in bills else None
        if reason is None:
            high = sum((b * s for b, s in zip(bills, shares, strict=True) if b and s), Decimal(0))
        out.append(
            Candidate(
                subject=(*sorted(tables), *nats),
                keys=frozenset({vpc}),
                facts={"arch.nat_default_route": True, "arch.endpoint_missing": bool(missing)},
                money=None if high is None else Money("saves", q(Decimal(0)), q(high), "bill"),
                reason=reason,
                iac=tuple(STORE_KINDS[m] for m in missing),
                assumptions=(
                    f"Services without a gateway endpoint: {', '.join(missing) or 'none'}.",
                    "Without flow logs, the part of the NAT gateway's data processing that goes "
                    "to S3 or DynamoDB is unknown: from none of it to all of it.",
                ),
            )
        )
    if stores:
        out += _unseen(ctx, ("arch.nat_default_route", "arch.endpoint_missing"))
    return out


# --- M4 Graviton for RDS and ElastiCache ----------------------------------------------------------


def _graviton(
    ctx: Ctx,
    subject: tuple[str, ...],
    region: str,
    klass: str,
    ref_of: Callable[[str], PriceRef],
    factor: Decimal,
) -> Candidate:
    twins = prices.graviton_twins(klass) or ()
    facts: dict[str, object] = {"arch.graviton_class": bool(twins)}
    cand = Candidate(subject=subject, keys=frozenset(subject), facts=facts)
    if not twins:
        return cand
    p = ctx.pricer
    x86 = p.rate(ref_of(klass), region)
    if p.known_absent(x86):  # nothing to compare a twin with: say so, as M12 does
        cand.reason = NOT_LISTED
        return cand
    rates = [(t, p.rate(ref_of(t), region)) for t in twins]
    unknown = any(
        isinstance(r, CouldntPrice) and not p.known_absent(r) for r in (x86, *(r for _, r in rates))
    )
    priced = [(t, r) for t, r in rates if isinstance(r, Rate)]
    if isinstance(x86, Rate) and priced:
        name, best = min(priced, key=lambda tr: (tr[1].usd, twins.index(tr[0])))
        if x86.usd > best.usd:
            facts["arch.graviton_cheaper"] = True
            amount = q((x86.usd - best.usd) * HOURS * factor)
            cand.money = Money("saves", amount, amount, "price_list")
            cand.prices = (prices.used(klass, x86), prices.used(name, best))
            fetching = [
                t for t, r in rates if isinstance(r, CouldntPrice) and not p.known_absent(r)
            ]
            cand.assumptions = (
                f"{klass} to {name}, the cheapest Graviton class of the same size here"
                + (" so far." if fetching else "."),
                *(FETCHING.format(t) for t in fetching),
            )
            return cand
    if unknown:  # a price we haven't cached may yet be the cheaper one: UNKNOWN
        cand.reason = NOT_CACHED
    else:
        facts["arch.graviton_cheaper"] = False
    return cand


def m4(ctx: Ctx) -> list[Candidate]:
    out: list[Candidate] = []
    for db in ctx.mine({"rds_instance"}):
        engine, klass = db.attrs.get("Engine"), db.attrs.get("DBInstanceClass")
        if db.attrs.get("DBClusterIdentifier") or engine not in prices.RDS_ENGINES or not klass:
            continue
        multi = db.node_id in ctx.world.multi_az or db.attrs.get("MultiAZ") is True

        def ref(c: str, e: str = str(engine), m: bool = multi) -> PriceRef:
            return prices.rds_instance(e, c, multi_az=m)

        share = ctx.world.hours_share.get(db.node_id, Decimal(1))
        cand = _graviton(ctx, (db.node_id,), str(db.region), str(klass), ref, share)
        if share < 1:
            cand.assumptions += ("Priced for the hours the schedule (M8) keeps it running.",)
        out.append(cand)
    groups: dict[str, list[MapNodeRecord]] = {}
    for c in ctx.mine({"elasticache"}):
        if "MemberClusters" not in c.attrs:  # a replication group's own node is not a node
            groups.setdefault(str(c.attrs.get("ReplicationGroupId") or c.node_id), []).append(c)
    for _, members in sorted(groups.items()):
        first = members[0]
        engine, node_type = first.attrs.get("Engine"), first.attrs.get("CacheNodeType")
        if engine not in prices.CACHE_ENGINES or not node_type:
            continue
        subject = tuple(m.node_id for m in members)
        if engine == "memcached":  # a Memcached cluster's node count is not collected
            cand = Candidate(subject, frozenset(subject), {"arch.graviton_class": True})
            cand.reason = "The number of nodes in a Memcached cluster isn't read yet."
            out.append(cand)
            continue

        def cref(t: str, e: str = str(engine)) -> PriceRef:
            return prices.cache_node(e, t)

        region = str(first.region)
        out.append(_graviton(ctx, subject, region, str(node_type), cref, Decimal(len(members))))
    return out


# --- M5 Lambda on arm64 ---------------------------------------------------------------------------


def m5(ctx: Ctx) -> list[Candidate]:
    out: list[Candidate] = []
    card, p = ctx.pricer.card, ctx.pricer
    for fn in ctx.mine({"lambda"}):
        use = ctx.inp.lambda_use.get(fn.node_id)
        if use is None:
            continue
        cand = Candidate(
            (fn.node_id,), frozenset({fn.node_id}), {"arch.x86_gb_seconds": use.x86_gb_seconds}
        )
        out.append(cand)
        if use.x86_gb_seconds <= 0:
            continue
        qty, cost = use.x86_gb_seconds * ctx.month, use.x86_cost_usd * ctx.month
        region = str(fn.region)
        x86, arm = prices.lambda_duration("x86_64"), prices.lambda_duration("arm64")
        x = card.tiered(x86, region, qty, Decimal(0))
        a = card.tiered(arm, region, qty, Decimal(0))
        if isinstance(x, CouldntPrice) or isinstance(a, CouldntPrice) or x <= 0:
            got = [p.rate(r, region) for r in (x86, arm)]  # records them for the price job
            cand.reason = NOT_LISTED if any(p.known_absent(g) for g in got) else NOT_CACHED
            continue
        amount = q(cost * (1 - a / x))
        cand.money = Money("saves", amount, amount, "bill_and_price_list")
        cand.prices = _row_used("x86_64 GB-second", card.sku_rows(x86, region)) + _row_used(
            "arm64 GB-second", card.sku_rows(arm, region)
        )
        cand.assumptions = (
            "The function's x86 bill times one minus the arm64 to x86 price ratio for its "
            "GB-seconds in the first tier; the account's other functions can place it in a "
            "lower tier.",
        )
    return out


# --- M7 and M11 NAT gateways per zone -------------------------------------------------------------


def _tolerant(answers: Mapping[str, str | None]) -> bool | None:
    live, down = answers.get("live"), answers.get("downtime")
    if live in TOLERANT_LIVE or down in TOLERANT_DOWNTIME:
        return True
    if live == "live" and down in LOW_TOLERANCE:
        return False
    return None


def _all(values: Iterable[bool | None]) -> bool | None:
    seen = list(values)
    if False in seen:
        return False
    return None if None in seen else True


def internet_nat(nat: MapNodeRecord) -> bool:
    """A public NAT gateway (AWS's ``ConnectivityType``, public by default). A private one's
    traffic routed to the internet gateway is dropped ("the internet gateway drops the
    traffic", vpc-nat-gateway.html): it is no way to the internet (#233 nit c)."""
    return str(nat.attrs.get("ConnectivityType") or "public") == "public"


def nat_mode(nat: MapNodeRecord) -> str | None:
    """``zonal`` or ``regional`` (EC2 ``availabilityMode``, read 1 Jan 2027: "Indicates whether
    this is a zonal (single-AZ) or regional (multi-AZ) NAT gateway"). A snapshot collected
    before the mode was kept: one in a subnet is zonal (a regional one has none: "You do not
    need to specify any subnets when you choose regional availability"); None when neither was
    read."""
    mode = nat.attrs.get("AvailabilityMode")
    if mode in ("zonal", "regional"):
        return str(mode)
    return "zonal" if nat.subnet_id else None


def _auto_zones(nat: MapNodeRecord) -> bool:
    """A regional NAT gateway in automatic mode: "the NAT gateway associates EIPs in all AZs
    where your VPC has subnets" (``autoProvisionZones`` enabled)."""
    return nat.attrs.get("AutoProvisionZones") == "enabled"


def _routed(ctx: Ctx) -> dict[str, list[MapNodeRecord]]:
    """Public NAT gateway node id (after the kept moves) -> the application's subnets routed to
    it. A subnet routed to a private one has no way to the internet to change."""
    out: dict[str, list[MapNodeRecord]] = {}
    for sn in ctx.app_subnets():
        nat = ctx.nat_now(ctx.routed_nat(sn))
        if nat is not None and internet_nat(nat):
            out.setdefault(nat.node_id, []).append(sn)
    return out


def _public_nats(ctx: Ctx, vpc: str) -> list[MapNodeRecord]:
    """The VPC's available public NAT gateways the kept moves leave. A private one (AWS's
    ``ConnectivityType``, public by default) reaches other VPCs and on-premises networks, not the
    internet: "the internet gateway drops the traffic" (#233 verify P10)."""
    return [
        x
        for x in ctx.nodes
        if x.kind == "nat_gateway"
        and _vpc(x) == vpc
        and x.node_id not in ctx.world.removed
        and x.attrs.get("State") in (None, "available")
        and x.attrs.get("ConnectivityType", "public") == "public"
    ]


def m7(ctx: Ctx) -> list[Candidate]:
    """The VPC's zonal public NAT gateways into one. A regional one is no one zone's gateway
    (it "automatically expands across Availability Zones"), so it is never folded or counted."""
    out: list[Candidate] = []
    p = ctx.pricer
    for vpc in sorted({_vpc(ctx.by_id[i]) for i in _routed(ctx)}):
        found = _public_nats(ctx, vpc)
        modes = [nat_mode(x) for x in found]
        nats = [x for x, mode in zip(found, modes, strict=True) if mode == "zonal"]
        users = [ctx.inp.answers, *(a for x in nats for a in ctx.inp.users.get(x.node_id, ()))]
        facts: dict[str, object] = {
            "arch.nat_count": None if None in modes else len(nats),
            "arch.all_users_tolerant": _all(_tolerant(a) for a in users),
        }

        def busiest(x: MapNodeRecord) -> tuple[Decimal, str]:
            return (-(ctx.bill(x.node_id, "data_processing") or Decimal(0)), x.node_id)

        ordered = sorted(nats, key=busiest)
        gone = tuple(x.node_id for x in ordered[1:])
        cand = Candidate(gone, frozenset({vpc, *(x.node_id for x in nats)}), facts)
        out.append(cand)
        if None in modes:
            cand.reason = NAT_MODE_UNREAD
            continue
        if len(nats) < 2:
            continue
        if facts["arch.all_users_tolerant"] is None:  # this one's own answers gate the move
            cand.reason = OTHERS_UNANSWERED
            continue
        region = _region_of(vpc)
        hourly, per_gb, xfer = (
            p.rate(r, region) for r in (prices.nat_hours(), prices.nat_bytes(), prices.inter_az())
        )
        if not (isinstance(hourly, Rate) and isinstance(per_gb, Rate) and isinstance(xfer, Rate)):
            cand.reason = NOT_CACHED
            continue
        bills = [ctx.bill(g, "data_processing") for g in gone]
        if per_gb.usd <= 0 or any(b is None for b in bills):
            cand.reason = NO_BILL
            continue
        gb = sum((b for b in bills if b is not None), Decimal(0)) / per_gb.usd
        amount = q(len(gone) * hourly.usd * HOURS - gb * xfer.usd * 2)
        cand.money = Money("saves", amount, amount, "bill_and_price_list")
        cand.prices = (
            prices.used("NAT gateway hour", hourly),
            prices.used("NAT gateway GB processed", per_gb),
            prices.used("Data transfer between zones, GB", xfer),
        )
        cand.assumptions = (
            "The removed gateways' traffic crosses zones to the one kept and is charged twice, "
            "going out of one zone and coming into the other (AWS's billing guide charges "
            "transfer between zones in both directions); to be checked on a real bill. Its "
            "volume is their data processing on the bill.",
        )
        cand.apply = _consolidate(gone, ordered[0].node_id)
    return out + _unseen(ctx, ("arch.nat_count", "arch.all_users_tolerant"))


def _consolidate(gone: tuple[str, ...], kept: str) -> Callable[[World], None]:
    def apply(w: World) -> None:
        w.removed.update(gone)
        w.reroute.update(dict.fromkeys(gone, kept))

    return apply


def _nat_az(ctx: Ctx, nat: MapNodeRecord) -> str | None:
    if nat.az:
        return nat.az
    sn = ctx.native.get((nat.account_id, nat.region, str(nat.subnet_id)))
    return sn.az if sn is not None and sn.kind == "subnet" else None


def m11(ctx: Ctx) -> list[Candidate]:
    """A NAT gateway for each of the application's zones that routes to a gateway in another
    zone and has none of its own (#233 review minor 1); where the zone has one, only the route
    changes and nothing is added to the bill."""
    out: list[Candidate] = []
    for nat_id, subnets in sorted(_routed(ctx).items()):
        nat = ctx.by_id[nat_id]
        azs = sorted({str(s.az) for s in subnets if s.az})
        mode = nat_mode(nat)
        if mode == "regional" and _auto_zones(nat):
            continue  # it serves each zone that has subnets already: nothing to add (A2)
        count = len(azs) if mode == "zonal" or len(azs) < 2 else None
        cand = Candidate((nat_id,), frozenset({_vpc(nat), nat_id}), {"arch.azs_on_one_nat": count})
        out.append(cand)
        if count is None:
            cand.reason = REGIONAL_ZONES if mode == "regional" else NAT_MODE_UNREAD
            continue
        if len(azs) < 2:
            continue
        here = _nat_az(ctx, nat)
        if here is None:
            cand.reason = NAT_ZONE_UNREAD
            continue
        nats = _public_nats(ctx, _vpc(nat))
        regional = [x for x in nats if nat_mode(x) == "regional" and _auto_zones(x)]
        others = {_nat_az(ctx, x) for x in nats if nat_mode(x) == "zonal"}
        lacking = [] if regional else [z for z in azs if z != here and z not in others]
        if lacking and any(nat_mode(x) is None for x in nats):
            # A gateway whose mode wasn't read may be a regional one serving these zones
            # already (PR #279 review N2): as M7, couldn't check, never a new gateway.
            cand.reason = NAT_MODE_UNREAD
            continue
        if not lacking:
            cand.free = True
            where = ", ".join(z for z in azs if z != here)
            cand.assumptions = (
                (
                    f"A regional NAT gateway in this VPC already serves {where}: point those "
                    "zones' default routes at it; no NAT gateway is added, so the bill does "
                    "not grow."
                )
                if regional
                else (
                    f"A NAT gateway already runs in {where}: point each zone's default route "
                    "at the one in the same zone; no NAT gateway is added, so the bill does "
                    "not grow."
                ),
            )
            continue
        hourly = ctx.pricer.rate(prices.nat_hours(), str(nat.region))
        if not isinstance(hourly, Rate):
            cand.reason = NOT_CACHED
            continue
        amount = q(len(lacking) * hourly.usd * HOURS)
        cand.money = Money("costs_more", amount, amount, "price_list")
        cand.prices = (prices.used("NAT gateway hour", hourly),)
        cand.assumptions = (
            f"One more NAT gateway in each zone without one: {', '.join(lacking)}; data "
            "processing is charged per GB whichever gateway carries it.",
        )
    return out + _unseen(ctx, ("arch.azs_on_one_nat",))


# --- M9 consolidate ALBs --------------------------------------------------------------------------


@dataclass
class _Lb:
    """One ALB's parts as the inventory keeps them (``collectors/compute.py``): the rules other
    than the default one on each listener, by its port (an ALB has one listener a port; the
    listener's ARN when no port was read), and the target groups it forwards to."""

    listeners: dict[object, int] = field(default_factory=dict)
    groups: set[str] = field(default_factory=set)


def _arn(x: MapNodeRecord) -> str:
    return x.arn or x.native_id


def _lb_parts(ctx: Ctx, albs: list[MapNodeRecord]) -> dict[str, _Lb]:
    """Node id -> parts. A target group belongs to one load balancer ("Load balancers per
    target group: 1"), named by its ``LoadBalancerArns`` or by a listener's or rule's action."""
    by_arn = {_arn(x): x.node_id for x in albs}
    out = {x.node_id: _Lb() for x in albs}
    owner: dict[str, tuple[str, object]] = {}
    for x in ctx.nodes:
        if x.kind == "listener" and x.attrs.get("LoadBalancerArn") in by_arn:
            lb = by_arn[str(x.attrs["LoadBalancerArn"])]
            port = x.attrs.get("Port") or _arn(x)
            owner[_arn(x)] = (lb, port)
            out[lb].listeners.setdefault(port, 0)
    for x in ctx.nodes:
        lb_id = None
        if x.kind == "listener":
            lb_id = owner[_arn(x)][0] if _arn(x) in owner else None
        elif x.kind == "listener_rule":
            found = owner.get(str(x.attrs.get("ListenerArn") or ""))
            if found is not None:
                lb_id, port = found
                if x.attrs.get("IsDefault") is not True:
                    out[lb_id].listeners[port] += 1
        elif x.kind == "target_group":
            for arn in x.attrs.get("LoadBalancerArns") or []:
                if arn in by_arn:
                    out[by_arn[arn]].groups.add(_arn(x))
        if lb_id is not None:
            for action in x.attrs.get("Actions") or []:
                out[lb_id].groups.update(str(a) for a in action.get("TargetGroupArns") or [])
    return out


def _merged(parts: list[_Lb]) -> dict[object, tuple[int, int]]:
    """Port -> (load balancers listening on it, rules other than the default one after the
    merge). A listener on a port another already listens on joins that listener, so its default
    action becomes one more rule (default rules are not counted, the rules that replace them
    are); on another port it moves as it is."""
    out: dict[object, tuple[int, int]] = {}
    for lb in parts:
        for port, rules in lb.listeners.items():
            n, r = out.get(port, (0, 0))
            out[port] = (n + 1, r + rules + (1 if n else 0))
    return out


def _targets(ctx: Ctx, groups: set[str]) -> int | None:
    """The targets registered with these target groups (``DescribeTargetHealth``, kept as the
    target group's ``Targets``), counted per target group; None when one wasn't read."""
    by_arn = {_arn(x): x for x in ctx.nodes if x.kind == "target_group"}
    total = 0
    for arn in groups:
        tg = by_arn.get(arn)
        found = tg.attrs.get("Targets") if tg is not None else None
        if not isinstance(found, list):
            return None
        total += len(found)
    return total


def _within_quotas(ctx: Ctx, parts: list[_Lb]) -> tuple[bool | None, str | None]:
    """The kept ALB with every other one's listeners, rules, target groups and targets, against
    the ALB quotas; a quota over is a no whatever wasn't read, else a target group whose targets
    weren't read is UNKNOWN (and why)."""
    merged = _merged(parts)
    rules = sum(r for _, r in merged.values())
    groups = set().union(*(lb.groups for lb in parts))
    targets = _targets(ctx, groups)
    if (
        rules > MAX_RULES
        or len(groups) > MAX_TARGET_GROUPS
        or len(merged) > MAX_LISTENERS
        or (targets is not None and targets > MAX_TARGETS)
    ):
        return False, None
    return (True, None) if targets is not None else (None, TARGETS_UNREAD)


def _parts_read(ctx: Ctx, region: str, parts: list[_Lb]) -> bool:
    """Whether the Region's listeners, rules and target groups were all read (the snapshot's
    coverage): a list that wasn't is never read as empty. ``DescribeRules`` runs once per
    listener, so with no listener it has no verdict."""
    calls = ctx.inp.calls
    verdict = {c: (calls.get(c) or {}).get(region) for c in ALB_CALLS}
    listeners, rules, groups = (verdict[c] for c in ALB_CALLS)
    no_listener = not any(lb.listeners for lb in parts)
    return (
        listeners == "ok" and groups == "ok" and (rules == "ok" or (rules is None and no_listener))
    )


def _low(reads: list[LcuRead | None]) -> bool | None:
    """Every ALB's busiest hour at most ``lcus.LOW`` over enough hours. One busy ALB is a no,
    whatever the others' reads; an unread or short one is UNKNOWN."""
    if any(r is not None and r.peak is not None and r.peak > lcus.LOW for r in reads):
        return False
    if all(r is not None and r.hours >= lcus.MIN_HOURS for r in reads):
        return True
    return None


def _why_unread(ctx: Ctx, ids: Iterable[str]) -> str:
    """Why these ALBs' CloudWatch series aren't there (the route's reasons), once each."""
    said = [ctx.inp.lcu_reasons.get(i) for i in ids]
    return " ".join(dict.fromkeys(x for x in said if x)) or LCU_UNREAD


def _remove_all(gone: tuple[str, ...]) -> Callable[[World], None]:
    return lambda w: w.removed.update(gone)


def _name(x: MapNodeRecord) -> str:
    """The ALB's name, never its ARN (the ``LoadBalancer`` dimension is ``app/<name>/<id>``)."""
    parts = lcus.dimension(x).split("/")
    return x.name or (parts[1] if len(parts) == 3 else "the busiest one")


def m9(ctx: Ctx) -> list[Candidate]:
    """Two or more ALBs of the application in one VPC, with one scheme and one IP address type,
    each with low capacity units and together within the ALB quotas: keep the busiest and move
    the others' listeners, rules and target groups to it. Saves (n - 1) ALB hours, less the most
    the rule evaluations it adds can cost (PR #279 review S1): where more than 10 rules share one
    listener, requests a second times the rules past the first 10, 1,000 a second to a capacity
    unit, at the busiest hours of the load balancers' requests. M9 has no analysis rule: M10
    (R2, idle) runs first and removes an idle ALB, so its hours are never saved twice."""
    out: list[Candidate] = []
    for (_, region, _, scheme, ip), albs in lcus.groups(ctx.mine({"alb"})).items():
        ids = tuple(x.node_id for x in albs)
        parts = _lb_parts(ctx, albs)
        reads = [ctx.inp.lcus.get(i) for i in ids]
        users = [ctx.inp.answers, *(a for i in ids for a in ctx.inp.users.get(i, ()))]

        def busiest(i: str) -> tuple[Decimal, str]:
            got = ctx.inp.lcus.get(i)
            return (-(got.peak if got is not None and got.peak is not None else Decimal(0)), i)

        kept, *rest = sorted(ids, key=busiest)
        order = [parts[kept], *(parts[i] for i in rest)]
        within, quota_why = (
            _within_quotas(ctx, order)
            if _parts_read(ctx, region, list(parts.values()))
            else (None, PARTS_UNREAD)
        )
        facts: dict[str, object] = {
            "arch.alb_count": len(albs),
            "arch.albs_one_ip_type": True if ip else None,
            "arch.albs_low_lcu": _low(reads),
            "arch.albs_within_quotas": within,
            "arch.alb_users_tolerant": _all(_tolerant(a) for a in users),
            "arch.alb_merge_saves": None,
        }
        cand = Candidate(
            ids,
            frozenset({"albs|" + "|".join((_vpc(albs[0]), scheme, ip)), *ids}),
            facts,
            iac=("alb",),
        )
        out.append(cand)
        if not ip:
            cand.reason = IP_TYPE_UNREAD  # nothing is read for them until the map is rebuilt
            continue
        why = []
        if facts["arch.alb_users_tolerant"] is None:
            why.append(LB_OTHERS_UNANSWERED)
        if facts["arch.albs_low_lcu"] is None:
            unread = [i for i, r in zip(ids, reads, strict=True) if r is None]
            why.append(_why_unread(ctx, unread) if unread else LCU_SHORT)
            cand.reads = tuple((i, lcus.CAPACITY) for i in unread)
        if within is None and quota_why:
            why.append(quota_why)
        if why:
            cand.reason = " ".join(why)
            continue
        p = ctx.pricer
        hourly = p.rate(prices.alb_hours(), region)
        if not isinstance(hourly, Rate):
            cand.reason = NOT_LISTED if p.known_absent(hourly) else NOT_CACHED
            continue
        gross = len(rest) * hourly.usd * HOURS
        shared = max((r for n, r in _merged(order).values() if n > 1), default=0)
        extra = max(shared - FREE_RULES, 0)
        used = [prices.used("Application Load Balancer hour", hourly)]
        added = Decimal(0)
        rule_note = RULES_FREE
        if extra:
            reqs = {i: ctx.inp.requests.get(i, {}) for i in ids}
            unread = [i for i in ids if any(m not in reqs[i] for m in lcus.REQUEST_METRICS)]
            if unread:
                cand.reason = f"{REQUESTS_UNREAD} {_why_unread(ctx, unread)}"
                cand.reads = tuple((i, lcus.LOAD) for i in unread)
                continue
            lcu = p.rate(prices.alb_lcu_hours(), region)
            if not isinstance(lcu, Rate):
                cand.reason = NOT_LISTED if p.known_absent(lcu) else NOT_CACHED
                continue
            # Each metric's busiest hour, added up: at least any hour's requests (a fresh series
            # with no point had none, ``arch.lcus``).
            per_hour = sum(
                (reqs[i][m].peak or Decimal(0) for i in ids for m in lcus.REQUEST_METRICS),
                Decimal(0),
            )
            units = per_hour * extra / (SECONDS_AN_HOUR * EVALUATIONS_PER_LCU)
            added = units * HOURS * lcu.usd
            used.append(prices.used("Application Load Balancer capacity unit hour", lcu))
            rule_note = RULES_PAID.format(
                rules=shared,
                requests=f"{per_hour:,.0f}",
                units=f"{units:.2f}",
                usd=q(added),
            )
        net = gross - added
        facts["arch.alb_merge_saves"] = net > 0
        if net <= 0:
            continue  # the rule evaluations may cost more than the hours saved: not proposed
        # Under a cent: "up to" the hours saved, never "0.00 to" (review n-r1-5).
        cand.money = Money("saves", q(net) if q(net) > 0 else None, q(gross), "price_list")
        cand.prices = tuple(used)
        cand.assumptions = (
            f"Kept: {_name(ctx.by_id[kept])}, the load balancer with the busiest hour. The "
            "others' listeners and rules move to it (a listener on a port it already has "
            "becomes host- or path-based rules) and their target groups follow. Within the "
            "quotas of 100 rules, 100 target groups, 50 listeners and 1,000 targets a load "
            "balancer (targets counted per target group).",
            "Each one's busiest hour over the last 14 days used at most 1 capacity unit (LCU: 25 "
            "new connections a second, 3,000 active connections a minute, 1 GB an hour or 1,000 "
            "rule evaluations a second). Each hour is charged on its busiest dimension, so for "
            "connections and bytes the merged load balancer's capacity units are at most the "
            "sum of theirs.",
            rule_note,
            "CloudWatch's hourly ConsumedLCUs is read as that hour's capacity units; to be "
            "checked on a real bill.",
            NOT_COMPARED,
        )
        cand.apply = _remove_all(tuple(rest))
    return out


# --- M12 Multi-AZ ---------------------------------------------------------------------------------


def _multi_az(i: str) -> Callable[[World], None]:
    return lambda w: w.multi_az.add(i)


def m12(ctx: Ctx) -> list[Candidate]:
    out: list[Candidate] = []
    p = ctx.pricer
    for db in ctx.mine({"rds_instance"}):
        a = db.attrs
        if a.get("DBClusterIdentifier") or str(a.get("Engine") or "").startswith("aurora"):
            continue
        multi = a.get("MultiAZ")
        is_multi: bool | None = multi if isinstance(multi, bool) else None
        if db.node_id in ctx.world.multi_az:
            is_multi = True
        cand = Candidate((db.node_id,), frozenset({db.node_id}), {"arch.multi_az": is_multi})
        cand.apply = _multi_az(db.node_id)
        out.append(cand)
        if is_multi is None:
            cand.reason = MULTI_AZ_UNREAD
            continue
        engine, klass, storage = a.get("Engine"), a.get("DBInstanceClass"), a.get("StorageType")
        if engine not in prices.RDS_ENGINES or not klass:
            cand.reason = "This database engine's prices aren't read."
            continue
        if storage not in prices.RDS_STORAGE:
            cand.reason = "Only gp2 and gp3 storage is priced for this move."
            continue
        region, e, s, k = str(db.region), str(engine), str(storage), str(klass)
        rates = (
            p.rate(prices.rds_instance(e, k, multi_az=False), region),
            p.rate(prices.rds_instance(e, k, multi_az=True), region),
            p.rate(prices.rds_storage(e, s, multi_az=False), region),
            p.rate(prices.rds_storage(e, s, multi_az=True), region),
        )
        single, double, s_single, s_double = rates
        if not (
            isinstance(single, Rate)
            and isinstance(double, Rate)
            and isinstance(s_single, Rate)
            and isinstance(s_double, Rate)
        ):
            known = any(p.known_absent(r) for r in rates)
            cand.reason = NOT_LISTED if known else NOT_CACHED
            continue
        stored = ctx.bill(db.node_id, "storage")
        if stored is None or s_single.usd <= 0:
            cand.reason = NO_BILL
            continue
        added = (double.usd - single.usd) * HOURS + stored * (s_double.usd / s_single.usd - 1)
        cand.money = Money("costs_more", q(added), q(added), "bill_and_price_list")
        cand.prices = (
            prices.used("Single-AZ hour", single),
            prices.used("Multi-AZ hour", double),
            prices.used("Single-AZ storage GB-month", s_single),
            prices.used("Multi-AZ storage GB-month", s_double),
        )
        cand.assumptions = (
            "The standby doubles the instance hours; storage is the bill's storage times the "
            "Multi-AZ to Single-AZ storage price ratio.",
        )
    return out


#: The moves with a formula of their own; the linked moves (M2, M3, M6, M8, M10) have none.
FORMULAS: Mapping[str, Callable[[Ctx], list[Candidate]]] = {
    "M1": m1,
    "M4": m4,
    "M5": m5,
    "M7": m7,
    "M9": m9,
    "M11": m11,
    "M12": m12,
}
