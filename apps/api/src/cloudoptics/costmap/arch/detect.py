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

from cloudoptics.costmap.arch import prices
from cloudoptics.costmap.arch.model import ArchInput, Confidence, Money, PriceUsed, Rec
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
        if table is not None and first is not None and ctx.nat_now(first) is not None:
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


def _routed(ctx: Ctx) -> dict[str, list[MapNodeRecord]]:
    """NAT gateway node id (after the kept moves) -> the application's subnets routed to it."""
    out: dict[str, list[MapNodeRecord]] = {}
    for sn in ctx.app_subnets():
        nat = ctx.nat_now(ctx.routed_nat(sn))
        if nat is not None:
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
    out: list[Candidate] = []
    p = ctx.pricer
    for vpc in sorted({_vpc(ctx.by_id[i]) for i in _routed(ctx)}):
        nats = _public_nats(ctx, vpc)
        users = [ctx.inp.answers, *(a for x in nats for a in ctx.inp.users.get(x.node_id, ()))]
        facts: dict[str, object] = {
            "arch.nat_count": len(nats),
            "arch.all_users_tolerant": _all(_tolerant(a) for a in users),
        }

        def busiest(x: MapNodeRecord) -> tuple[Decimal, str]:
            return (-(ctx.bill(x.node_id, "data_processing") or Decimal(0)), x.node_id)

        ordered = sorted(nats, key=busiest)
        gone = tuple(x.node_id for x in ordered[1:])
        cand = Candidate(gone, frozenset({vpc, *(x.node_id for x in nats)}), facts)
        out.append(cand)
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
        cand = Candidate(
            (nat_id,), frozenset({_vpc(nat), nat_id}), {"arch.azs_on_one_nat": len(azs)}
        )
        out.append(cand)
        if len(azs) < 2:
            continue
        here = _nat_az(ctx, nat)
        if here is None:
            cand.reason = NAT_ZONE_UNREAD
            continue
        others = {_nat_az(ctx, x) for x in _public_nats(ctx, _vpc(nat))}
        lacking = [z for z in azs if z != here and z not in others]
        if not lacking:
            cand.free = True
            cand.assumptions = (
                f"A NAT gateway already runs in {', '.join(z for z in azs if z != here)}: point "
                "each zone's default route at the one in the same zone; no NAT gateway is "
                "added, so the bill does not grow.",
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
    "M11": m11,
    "M12": m12,
}
