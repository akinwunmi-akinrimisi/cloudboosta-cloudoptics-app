"""The architecture moves M1-M12 (ADR-023 §6, §10.3; 5b-MOVES PR A): detection, the answer
gates, the saving formulas, the conflict order and byte-for-byte determinism.

Prices are **real** Price List rows for eu-west-2 (``fixtures/pricing``, README): NAT gateway
0.05 an hour and 0.05 a GB; RDS PostgreSQL db.r5.large 0.294 Single-AZ / 0.588 Multi-AZ,
db.r6g.large 0.264 / 0.529, db.r7g.large 0.2805 / 0.561; gp2 storage 0.133 / 0.266 a GB-month;
ElastiCache Redis cache.r5.large 0.253, cache.r6g.large 0.240, cache.r7g.large 0.256 (dearer
than x86 there); inter-AZ transfer (DataTransfer-Regional-Bytes) 0.01 a GB each way; Lambda x86
0.0000166667 and arm64 0.0000133334 a GB-second in the first tier. Every expected figure below is
worked by hand from those rows, never by calling the code under test.

M2, M3, M6, M8 and M10 have analysis rules (R3, R6, R10, R7, R2; controller decision of
25 Dec 2026): their detection is an open recommendation and their saving is its saving.
"""

from __future__ import annotations

import json
import random
from collections.abc import Mapping
from dataclasses import replace
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from cloudoptics.costmap.arch import detect, lcus, plan, prices
from cloudoptics.costmap.arch.model import ArchInput, LambdaUse, LcuRead, Money, Rec
from cloudoptics.costmap.arch.plan import make_plan, plan_bytes
from cloudoptics.costmap.deploy.plan import CONFLICT_ORDER
from cloudoptics.costmap.model import MapNodeRecord
from cloudoptics.costmap.moves.catalogue import load_moves
from cloudoptics.costmap.options.rates import RateCard, rows_from_price_list

FIXTURES = Path(__file__).parent / "fixtures" / "pricing"
ACCT = "111122223333"
REGION = "eu-west-2"
FETCHED = datetime(2026, 12, 22, tzinfo=UTC)
TODAY = date(2026, 12, 25)
LIVE = {"live": "live", "downtime": "minutes", "sensitivity": "internal"}
QUIET = {"live": "internal", "downtime": "day", "sensitivity": "internal"}


def _card(*names: str) -> RateCard:
    rows = []
    for name in names:
        docs: list[dict[str, Any]] = json.loads((FIXTURES / name).read_text(encoding="utf-8"))
        by_service: dict[str, list[str]] = {}
        for doc in docs:
            by_service.setdefault(doc["serviceCode"], []).append(json.dumps(doc))
        for service, strings in by_service.items():
            rows += rows_from_price_list(service, REGION, strings, FETCHED)
    return RateCard(rows, [], TODAY)


CARD = _card(
    "price_list_eu_west_2_other.json",
    "price_list_eu_west_2_compute.json",
    "price_list_eu_west_2_arch.json",
)
EMPTY = RateCard([], [], TODAY)


def n(node_id: str, kind: str, native: str, **kw: Any) -> MapNodeRecord:
    return MapNodeRecord(
        node_id=node_id, kind=kind, native_id=native, account_id=ACCT, region=REGION, **kw
    )


def subnet(sid: str, az: str) -> MapNodeRecord:
    return n(f"sn-{sid}", "subnet", sid, az=az, vpc_id="vpc-1", subnet_id=sid)


def table(rid: str, subnets: list[str], routes: list[dict[str, Any]]) -> MapNodeRecord:
    return n(
        f"rt-{rid}",
        "route_table",
        rid,
        vpc_id="vpc-1",
        attrs={
            "Routes": [
                {"DestinationCidrBlock": "10.0.0.0/16", "GatewayId": "local", "State": "active"},
                *routes,
            ],
            "Associations": [{"SubnetId": s, "Main": False} for s in subnets],
        },
    )


def to_nat(nat: str) -> dict[str, Any]:
    return {"DestinationCidrBlock": "0.0.0.0/0", "NatGatewayId": nat, "State": "active"}


def to_endpoint(vpce: str) -> dict[str, Any]:
    return {"DestinationPrefixListId": "pl-1", "GatewayId": vpce, "State": "active"}


def nat(nid: str, sid: str = "subnet-pub-a") -> MapNodeRecord:
    return n(
        f"nat-node-{nid}",
        "nat_gateway",
        nid,
        vpc_id="vpc-1",
        subnet_id=sid,
        attrs={"State": "available"},
    )


def private_nat(nid: str, sid: str) -> MapNodeRecord:
    """A NAT gateway with ``ConnectivityType`` private (collectors/network.py keeps it)."""
    x = nat(nid, sid)
    return replace(x, attrs={**x.attrs, "ConnectivityType": "private"})


def ec2(iid: str, sid: str) -> MapNodeRecord:
    return n(
        f"ec2-{iid}",
        "ec2_instance",
        iid,
        vpc_id="vpc-1",
        subnet_id=sid,
        arn=f"arn:aws:ec2:{REGION}:{ACCT}:instance/{iid}",
    )


def rds(
    name: str, klass: str = "db.r5.large", multi_az: bool = False, **attrs: Any
) -> MapNodeRecord:
    arn = f"arn:aws:rds:{REGION}:{ACCT}:db:{name}"
    return n(
        f"rds-{name}",
        "rds_instance",
        arn,
        arn=arn,
        name=name,
        vpc_id="vpc-1",
        attrs={
            "DBInstanceClass": klass,
            "Engine": "postgres",
            "MultiAZ": multi_az,
            "StorageType": "gp2",
            **attrs,
        },
    )


def cache(
    name: str, node_type: str = "cache.r5.large", engine: str = "redis", group: str | None = None
) -> MapNodeRecord:
    arn = f"arn:aws:elasticache:{REGION}:{ACCT}:cluster:{name}"
    attrs: dict[str, Any] = {
        "CacheNodeType": node_type,
        "Engine": engine,
        "PreferredAvailabilityZone": "eu-west-2a",
    }
    if group:
        attrs["ReplicationGroupId"] = group
    return n(f"ec-{name}", "elasticache", arn, arn=arn, name=name, attrs=attrs)


def rec(rid: str, rule: str, resource: str, saving: str, **kw: Any) -> Rec:
    now, after = kw.pop("now", None), kw.pop("after", None)
    return Rec(
        id=rid,
        rule_id=rule,
        account_id=ACCT,
        region=REGION,
        resource_id=resource,
        arn=kw.pop("arn", None),
        saving_usd=Decimal(saving),
        cost_now_usd=None if now is None else Decimal(now),
        cost_after_usd=None if after is None else Decimal(after),
        confidence=kw.pop("confidence", "high"),
    )


def two_zones_one_nat() -> list[MapNodeRecord]:
    """Private subnets in two zones, both routed to one NAT gateway; one instance in each."""
    return [
        subnet("subnet-a", "eu-west-2a"),
        subnet("subnet-b", "eu-west-2b"),
        subnet("subnet-pub-a", "eu-west-2a"),
        table("rtb-a", ["subnet-a"], [to_nat("nat-1")]),
        table("rtb-b", ["subnet-b"], [to_nat("nat-1")]),
        nat("nat-1"),
        ec2("i-a", "subnet-a"),
        ec2("i-b", "subnet-b"),
    ]


def inp(
    nodes: list[MapNodeRecord],
    answers: Mapping[str, str | None] = LIVE,
    *,
    members: list[str] | None = None,
    **kw: Any,
) -> ArchInput:
    ids = (
        members
        if members is not None
        else [x.node_id for x in nodes if x.kind not in ("subnet", "route_table")]
    )
    shares = kw.pop("shares", None) or {i: Decimal(1) for i in ids}
    return ArchInput(
        nodes=tuple(nodes),
        shares=shares,
        answers=dict(answers),
        period_days=kw.pop("period_days", 30),
        **kw,
    )


def cards(p: plan.ArchPlan, move_id: str) -> list[plan.Card]:
    return [c for c in p.cards if c.move_id == move_id]


def one(p: plan.ArchPlan, move_id: str) -> plan.Card:
    [card] = cards(p, move_id)
    return card


def usd(value: str) -> Decimal:
    return Decimal(value)


def cash(card: plan.Card) -> Money:
    assert card.money is not None, card.reason
    return card.money


# --- price references against real rows -------------------------------------------------------


@pytest.mark.parametrize(
    "ref,sku",
    [
        (prices.nat_hours(), "D8BXG95NJW6MV3B3"),
        (prices.nat_bytes(), "ZECE57EY4F96YNAQ"),
        (prices.inter_az(), "AZWZGVDMDUNKBDTF"),
        (prices.rds_instance("postgres", "db.r5.large", multi_az=False), "NG5U8NFEWSCB3ZSC"),
        (prices.rds_instance("postgres", "db.r5.large", multi_az=True), "747F46G54XFQ6WSR"),
        (prices.rds_instance("postgres", "db.r6g.large", multi_az=False), "ZE24YKEEYDU6R6TG"),
        (prices.rds_storage("postgres", "gp2", multi_az=False), "TZ3NMVQHVWKUR3Y4"),
        (prices.rds_storage("postgres", "gp2", multi_az=True), "VUG2HGVQQDQW5MT6"),
        (prices.rds_storage("mysql", "gp3", multi_az=True), "UQH6HKXMH75J2EYA"),
        (prices.cache_node("redis", "cache.r6g.large"), "ACBQ3M4QSS563W5A"),
        (prices.cache_node("valkey", "cache.r6g.large"), "W9E4HZEGAVBC5R4A"),
        (prices.alb_hours(), "6AP766DZF74JPTE2"),
    ],
)
def test_each_ref_names_one_real_sku(ref: Any, sku: str) -> None:
    """Decoys kept in the fixture: capacity-reservation ("UnusedBox") and Multi-AZ DB cluster
    instance rows, "Any" engine storage rows, extended-support and Outposts cache rows, the
    free xAZ-In/xAZ-Out transfer rows."""
    got = CARD.resolve(ref, REGION, None)
    assert getattr(got, "sku", got) == sku


def test_lambda_refs_come_from_the_option_catalogue() -> None:
    x86, arm = prices.lambda_duration("x86_64"), prices.lambda_duration("arm64")
    assert CARD.tiered(x86, REGION, Decimal(1_000_000), Decimal(0)) == usd("16.6667")
    assert CARD.tiered(arm, REGION, Decimal(1_000_000), Decimal(0)) == usd("13.3334")


@pytest.mark.parametrize(
    "klass,twins",
    [
        ("db.r5.large", ("db.r7g.large", "db.r6g.large")),
        ("db.m6i.xlarge", ("db.m7g.xlarge", "db.m6g.xlarge")),
        ("db.t3.micro", ("db.t4g.micro",)),
        ("cache.r5.large", ("cache.r7g.large", "cache.r6g.large")),
        ("db.r6g.large", None),  # already Graviton
        ("db.r6gd.large", None),
        ("db.x2iedn.large", ()),  # no Graviton family named for x
        ("weird", ()),
    ],
)
def test_graviton_twins(klass: str, twins: tuple[str, ...] | None) -> None:
    assert prices.graviton_twins(klass) == twins


# --- the linked moves: an open recommendation, its saving, never a second formula --------------


def test_linked_moves_take_the_recommendation_saving_as_is() -> None:
    nodes = [
        *two_zones_one_nat(),
        n("vol-node", "ebs_volume", "vol-1"),
        n(
            "alb-node",
            "alb",
            "arn:aws:elasticloadbalancing:eu-west-2:111122223333:loadbalancer/app/web/abc",
            arn="arn:aws:elasticloadbalancing:eu-west-2:111122223333:loadbalancer/app/web/abc",
            name="web",
        ),
    ]
    recs = (
        rec("r-gp3", "R3_gp2_gp3", "vol-1", "4.20"),
        rec("r-grav", "R6_graviton", "i-a", "11.11", confidence="medium"),
        rec("r-nat", "R10_idle_nat", "nat-1", "33.85"),
        rec(
            "r-lb",
            "R2_idle_lb",
            "web",
            "18.40",
            arn="arn:aws:elasticloadbalancing:eu-west-2:111122223333:loadbalancer/app/web/abc",
        ),
        rec("r-sched", "R7_schedule_ec2", "i-b", "40.00", now="60", after="20"),
    )
    p = make_plan(inp(nodes, QUIET, recs=recs), CARD)
    got = {
        c.move_id: (c.recommendation_id, c.rule_id, c.money.low, c.money.high, c.money.basis)
        for c in p.cards
        if c.money is not None and c.recommendation_id
    }
    assert got == {
        "M2": ("r-gp3", "R3_gp2_gp3", usd("4.20"), usd("4.20"), "recommendation"),
        "M3": ("r-grav", "R6_graviton", usd("11.11"), usd("11.11"), "recommendation"),
        "M6": ("r-nat", "R10_idle_nat", usd("33.85"), usd("33.85"), "recommendation"),
        "M8": ("r-sched", "R7_schedule_ec2", usd("40.00"), usd("40.00"), "recommendation"),
        "M10": ("r-lb", "R2_idle_lb", usd("18.40"), usd("18.40"), "recommendation"),
    }
    assert one(p, "M3").confidence == "medium"  # the recommendation's own confidence


def test_no_open_recommendation_no_linked_move() -> None:
    p = make_plan(inp([*two_zones_one_nat(), n("vol-node", "ebs_volume", "vol-1")], QUIET), CARD)
    assert not {c.move_id for c in p.cards} & {"M2", "M3", "M6", "M8", "M10"}


def test_a_recommendation_for_another_account_region_or_kind_is_not_matched() -> None:
    nodes = [*two_zones_one_nat(), n("vol-node", "ebs_volume", "vol-1")]
    recs = (
        replace(rec("a", "R3_gp2_gp3", "vol-1", "4"), account_id="999999999999"),
        replace(rec("b", "R3_gp2_gp3", "vol-1", "4"), region="us-east-1"),
        rec("c", "R10_idle_nat", "vol-1", "4"),  # a NAT rule on a volume id
        rec("d", "R6_graviton", "vol-1", "4"),
    )
    assert not make_plan(inp(nodes, QUIET, recs=recs), CARD).cards


def test_linked_moves_have_no_formula_of_their_own() -> None:
    """Structural guard: the detectors of M2, M3, M6, M8 and M10 are the one linked detector;
    no formula is registered for them."""
    linked = {i for i, m in load_moves().moves.items() if m.linked_rules}
    assert linked == {"M2", "M3", "M6", "M8", "M10"}
    assert not linked & set(detect.FORMULAS)
    assert set(detect.FORMULAS) | linked == set(plan.ORDER)


def test_a_move_never_adds_a_recommendation_twice() -> None:
    """Money twice (controller, 25 Dec 2026): a recommendation adds to the application total
    once, even when it matches two of the application's nodes. Since #233 review I1 a name no
    longer matches, so two nodes carrying the same id stand in for any such case; the move
    itself must not take the recommendation twice (mutant 17, round 1)."""
    nodes = [
        *two_zones_one_nat(),
        n("vol-node", "ebs_volume", "vol-1"),
        n("vol-node-2", "ebs_volume", "vol-1"),
    ]
    recs = (rec("r-gp3", "R3_gp2_gp3", "vol-1", "4.20"),)
    p = make_plan(inp(nodes, QUIET, recs=recs), CARD)
    assert [c.recommendation_id for c in cards(p, "M2")] == ["r-gp3"]
    assert p.saves_high == usd("4.20") and p.saves_low == usd("4.20")
    counted = [c.recommendation_id for c in p.cards if c.counted and c.recommendation_id]
    assert len(counted) == len(set(counted))


def test_total_is_each_counted_card_once() -> None:
    nodes = [*two_zones_one_nat(), n("vol-node", "ebs_volume", "vol-1")]
    recs = (
        rec("r-gp3", "R3_gp2_gp3", "vol-1", "4.20"),
        rec("r-nat", "R10_idle_nat", "nat-1", "33.85"),
    )
    p = make_plan(inp(nodes, QUIET, recs=recs), CARD)
    counted = [c for c in p.cards if c.counted and c.money and c.money.direction == "saves"]
    assert p.saves_high == sum((c.money.high for c in counted if c.money), Decimal(0))
    assert p.saves_high == usd("38.05")


def _two_cards_one_rec(ctx: detect.Ctx, move: Any) -> list[detect.Candidate]:
    """Detection bypassed: two of M2's cards carry one recommendation (the planner's own
    guard, behind ``rec_for``'s)."""
    if move.id != "M2":
        return []
    shared = rec("r-gp3", "R3_gp2_gp3", "vol-1", "4.20")
    money = Money("saves", usd("4.20"), usd("4.20"), "recommendation")
    return [
        detect.Candidate((k,), frozenset({k}), {"arch.rule_open": True}, money=money, rec=shared)
        for k in ("vol-node", "vol-node-2")
    ]


def test_one_recommendation_on_two_cards_adds_to_the_total_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Money twice (controller, 25 Dec 2026), the planner's own guard: whatever detection
    returns, a recommendation counts once and only counted cards make the totals."""
    monkeypatch.setattr(detect, "linked", _two_cards_one_rec)
    p = make_plan(inp(two_zones_one_nat(), QUIET), CARD)
    m2 = cards(p, "M2")
    assert [(c.recommendation_id, c.counted) for c in m2] == [("r-gp3", True), ("r-gp3", False)]
    assert (p.saves_low, p.saves_high) == (usd("4.20"), usd("4.20"))


def test_a_recommendation_is_shown_by_one_move_only(monkeypatch: pytest.MonkeyPatch) -> None:
    """If two moves ever linked one rule, the earlier move in the order keeps the
    recommendation and the later one never shows it again. M8 schedules i-b (it stays in the
    graph, unlike a removed NAT gateway), and M2, given R7 too, comes after it."""
    cat = load_moves()
    m2 = cat.moves["M2"].model_copy(update={"linked_rules": ["R3_gp2_gp3", "R7_schedule_ec2"]})
    monkeypatch.setattr(plan, "load_moves", lambda: replace(cat, moves={**cat.moves, "M2": m2}))
    recs = (rec("r-sched", "R7_schedule_ec2", "i-b", "40.00", now="60", after="20"),)
    p = make_plan(inp(two_zones_one_nat(), QUIET, recs=recs), CARD)
    assert [c.move_id for c in p.cards if c.recommendation_id == "r-sched"] == ["M8"]
    assert p.saves_high == usd("40.00")


def test_an_unknown_detection_never_shows_a_figure(monkeypatch: pytest.MonkeyPatch) -> None:
    """Kleene: a detection that is UNKNOWN says "couldn't check" even if a formula returned
    money; it never guesses, and it names the fact it couldn't read (#233 review minor 3)."""

    def unsure(ctx: detect.Ctx) -> list[detect.Candidate]:
        money = Money("saves", usd("5.00"), usd("5.00"), "price_list")
        facts: dict[str, object] = {"arch.x86_gb_seconds": None}
        return [detect.Candidate(("fn",), frozenset({"fn"}), facts, money=money)]

    monkeypatch.setitem(detect.FORMULAS, "M5", unsure)
    card = one(make_plan(inp([], QUIET), CARD), "M5")
    assert (card.status, card.money, card.counted) == ("couldnt_check", None, False)
    assert card.reason is not None and "arch.x86_gb_seconds" in card.reason


# --- #233 review: possible uses, linking by id, shared NAT gateways ------------------------------


def test_a_possible_use_is_not_the_applications_own() -> None:
    """#233 review B1: a use the allocation keeps at share 0 (a "possible" use, rule
    excluded_low_confidence) is not the application's: no move on it and no money."""
    cost = {"rds-db1": {"storage": Decimal("12.00"), "compute": Decimal("211")}}
    possible = {"rds-db1": Decimal(0)}
    p = make_plan(inp([rds("db1")], LIVE, shares=possible, cost=cost), CARD)
    assert not p.cards and (p.saves_high, p.costs_more) == (0, 0)
    recs = (rec("r1", "R7_schedule_rds", "db1", "50", now="100", after="50"),)
    p = make_plan(inp([rds("db1")], QUIET, shares=possible, recs=recs), CARD)
    assert not p.cards and p.saves_high == 0
    # A possible use of an instance does not put its subnet among the application's zones.
    shares = {"ec2-i-a": Decimal(1), "ec2-i-b": Decimal(0), "nat-node-nat-1": Decimal(1)}
    assert not cards(make_plan(inp(two_zones_one_nat(), LIVE, shares=shares), CARD), "M11")


ALB_ARN = f"arn:aws:elasticloadbalancing:{REGION}:{ACCT}:loadbalancer/app/web/50dc6c495c0c9188"


def test_a_classic_load_balancer_is_never_matched_to_an_alb_of_the_same_name() -> None:
    """#233 review I1: the inventory keeps a Classic Load Balancer by its name with no ARN; an
    ALB of the same name is another load balancer. R2 matches on the ARN only."""
    alb = n("alb-node", "alb", ALB_ARN, arn=ALB_ARN, name="web")
    classic = rec("r-clb", "R2_idle_lb", "web", "18.25")
    assert not make_plan(inp([alb], QUIET, recs=(classic,)), CARD).cards
    # ARN only, even when the id is the ALB's ARN (the scanner's fallback for a load balancer
    # without a name) but the recommendation's resource row, and so its ARN, is gone.
    orphan = rec("r-gone", "R2_idle_lb", ALB_ARN, "18.25")
    assert not make_plan(inp([alb], QUIET, recs=(orphan,)), CARD).cards
    own = rec("r-alb", "R2_idle_lb", "web", "18.25", arn=ALB_ARN)
    p = make_plan(inp([alb], QUIET, recs=(own,)), CARD)
    assert [c.recommendation_id for c in p.cards] == ["r-alb"]


@pytest.mark.parametrize(
    "rule,node,resource,arn",
    [
        # Each linked rule with the id its inventory resource carries (inventory/scanner.py).
        ("R3_gp2_gp3", n("vol-node", "ebs_volume", "vol-1"), "vol-1", None),
        ("R6_graviton", ec2("i-a", "subnet-a"), "i-a", None),
        ("R7_schedule_ec2", ec2("i-a", "subnet-a"), "i-a", None),
        ("R10_idle_nat", nat("nat-1"), "nat-1", None),  # billing short_id of the line's ARN
        ("R7_schedule_rds", rds("db1"), "db1", None),  # DBInstanceIdentifier, the RDS name
        ("R7_schedule_rds", rds("db1"), "db1", f"arn:aws:rds:{REGION}:{ACCT}:db:db1"),
        ("R2_idle_lb", n("alb-node", "alb", ALB_ARN, arn=ALB_ARN, name="web"), "web", ALB_ARN),
    ],
)
def test_each_linked_rule_matches_its_resource_by_id_or_arn(
    rule: str, node: MapNodeRecord, resource: str, arn: str | None
) -> None:
    linked = rec("r", rule, resource, "5", arn=arn, now="10", after="5")
    ctx = detect.Ctx(inp([node], QUIET, recs=(linked,)), prices.Pricer(CARD, frozenset()))
    assert ctx.rec_for(node, [rule], set()) == linked


def test_a_name_tag_is_not_an_id() -> None:
    """#233 review I1: an instance whose Name tag is another instance's id is not that
    instance (only an RDS instance's id is its name)."""
    named = replace(ec2("i-b", "subnet-a"), name="i-a")
    recs = (rec("g", "R6_graviton", "i-a", "11"), rec("v", "R3_gp2_gp3", "vol-1", "4"))
    vol = n("vol-node-2", "ebs_volume", "vol-2", name="vol-1")
    assert not make_plan(inp([named, vol], QUIET, recs=recs), CARD).cards


def test_m7_waits_for_the_other_applications_answers() -> None:
    """#233 review I2: another application on the NAT gateways that hasn't answered makes M7
    "couldn't check", with its own reason (not the bill lines one)."""
    blank = {"live": None, "downtime": None}
    users: dict[str, tuple[Mapping[str, str | None], ...]] = {
        f"nat-node-nat-{i}": (QUIET,) for i in (1, 2, 3)
    }
    users["nat-node-nat-2"] = (QUIET, blank)
    card = one(make_plan(inp(three_nats(), QUIET, cost=m7_cost(), users=users), CARD), "M7")
    assert (card.status, card.money) == ("couldnt_check", None)
    assert card.reason == detect.OTHERS_UNANSWERED
    assert "these NAT gateways" in card.reason  # the card covers several (#233 verify nit)


# --- M1: gateway endpoint ---------------------------------------------------------------------


def m1_world(*, endpoint: bool = False, bucket_region: str = REGION) -> list[MapNodeRecord]:
    nodes = two_zones_one_nat()
    if endpoint:
        nodes[3] = table("rtb-a", ["subnet-a"], [to_nat("nat-1"), to_endpoint("vpce-s3")])
        nodes[4] = table("rtb-b", ["subnet-b"], [to_nat("nat-1"), to_endpoint("vpce-s3")])
        nodes.append(
            n(
                "vpce-node",
                "vpce_gateway",
                "vpce-s3",
                vpc_id="vpc-1",
                attrs={"ServiceName": f"com.amazonaws.{REGION}.s3"},
            )
        )
    bucket = MapNodeRecord(
        node_id="s3-node",
        kind="s3_bucket",
        native_id="arn:aws:s3:::b",
        account_id=ACCT,
        region=bucket_region,
    )
    return [*nodes, bucket]


def m1_input(nodes: list[MapNodeRecord], share: str = "0.5") -> ArchInput:
    ids = [x.node_id for x in nodes if x.kind not in ("subnet", "route_table", "vpce_gateway")]
    shares = {i: Decimal(1) for i in ids} | {"nat-node-nat-1": Decimal(share)}
    cost = {"nat-node-nat-1": {"data_processing": Decimal("72.00"), "compute": Decimal("36")}}
    return inp(nodes, QUIET, members=ids, shares=shares, cost=cost)


def test_m1_range_from_zero_to_the_nat_processing_this_application_carries() -> None:
    card = one(make_plan(m1_input(m1_world()), CARD), "M1")
    # 72.00 over 30 days is 73.00 over a 730-hour month; the application carries half.
    assert (cash(card).low, cash(card).high) == (usd("0.00"), usd("36.50"))
    assert cash(card).basis == "bill" and card.confidence == "low" and card.status == "recommended"


def test_m1_not_when_the_endpoint_is_there_or_no_store_in_the_region() -> None:
    assert not cards(make_plan(m1_input(m1_world(endpoint=True)), CARD), "M1")
    assert not cards(make_plan(m1_input(m1_world(bucket_region="us-east-1")), CARD), "M1")


def test_m1_dynamodb_still_missing_when_only_s3_has_an_endpoint() -> None:
    nodes = [
        *m1_world(endpoint=True),
        MapNodeRecord(
            node_id="ddb-node", kind="dynamodb_table", native_id="t", account_id=ACCT, region=REGION
        ),
    ]
    assert one(make_plan(m1_input(nodes), CARD), "M1").status == "recommended"


def test_m1_couldnt_check_when_the_nat_share_is_unknown() -> None:
    nodes = m1_world()
    ids = [x.node_id for x in nodes if x.kind not in ("subnet", "route_table", "nat_gateway")]
    card = one(make_plan(inp(nodes, QUIET, members=ids, cost={}), CARD), "M1")
    assert card.status == "couldnt_check" and card.money is None


# --- M4: Graviton for RDS and ElastiCache -----------------------------------------------------


def test_m4_rds_picks_the_cheapest_graviton_of_the_same_size() -> None:
    card = one(make_plan(inp([rds("db1")], QUIET), CARD), "M4")
    # db.r6g.large 0.264 beats db.r7g.large 0.2805: (0.294 - 0.264) x 730 = 21.90
    assert cash(card).high == usd("21.90") and cash(card).low == usd("21.90")
    assert cash(card).basis == "price_list" and card.status == "recommended"
    assert [p.sku for p in card.prices] == ["NG5U8NFEWSCB3ZSC", "ZE24YKEEYDU6R6TG"]


def test_m4_elasticache_counts_nodes_and_skips_a_dearer_graviton() -> None:
    nodes = [cache("c1", group="rg"), cache("c2", group="rg")]
    card = one(make_plan(inp(nodes, QUIET), CARD), "M4")
    # cache.r7g.large 0.256 is dearer than x86 0.253; r6g 0.240: 2 x (0.253 - 0.240) x 730
    assert cash(card).high == usd("18.98")
    assert card.subject == ("ec-c1", "ec-c2")


def test_m4_not_for_graviton_aurora_or_unpriced_engines() -> None:
    nodes = [
        rds("g", "db.r6g.large"),
        rds("a", DBClusterIdentifier="aurora-1"),
        replace(rds("o"), attrs={"DBInstanceClass": "db.r5.large", "Engine": "oracle-ee"}),
    ]
    assert not cards(make_plan(inp(nodes, QUIET), CARD), "M4")


def test_m4_couldnt_check_without_cached_prices_and_asks_for_them() -> None:
    p = make_plan(inp([rds("db1")], QUIET), EMPTY)
    card = one(p, "M4")
    assert card.status == "couldnt_check" and card.money is None
    asked = {(r.service, r.filters.get("instanceType")) for r, _ in p.missing}
    assert {("AmazonRDS", "db.r5.large"), ("AmazonRDS", "db.r6g.large")} <= asked


def _card_without(*instance_types: str) -> RateCard:
    """The real rows less the given instance types: as if AWS listed none in the Region."""
    rows = []
    for name in ("price_list_eu_west_2_other.json", "price_list_eu_west_2_arch.json"):
        docs: list[dict[str, Any]] = json.loads((FIXTURES / name).read_text(encoding="utf-8"))
        by_service: dict[str, list[str]] = {}
        for doc in docs:
            if doc["product"]["attributes"].get("instanceType") not in instance_types:
                by_service.setdefault(doc["serviceCode"], []).append(json.dumps(doc))
        for service, strings in by_service.items():
            rows += rows_from_price_list(service, REGION, strings, FETCHED)
    return RateCard(rows, [], TODAY)


def test_m4_a_price_aws_does_not_list_is_no_twin_not_a_question() -> None:
    graviton = ("db.r7g.large", "db.r6g.large")
    card = _card_without(*graviton)
    asked = make_plan(inp([rds("db1")], QUIET), card)
    # not cached: the move can't be checked yet and asks the price job for both
    assert one(asked, "M4").status == "couldnt_check"
    assert {r.filters["instanceType"] for r, _ in asked.missing} == set(graviton)
    misses = {
        prices.key(prices.rds_instance("postgres", c, multi_az=False), REGION) for c in graviton
    }
    p = make_plan(inp([rds("db1")], QUIET), card, misses=frozenset(misses))
    assert not cards(p, "M4") and not p.missing


def test_m4_says_so_when_aws_lists_no_price_for_the_current_class() -> None:
    """#233 verify nit: with no price for the x86 class in the Region there is nothing to
    compare, so the card says so (M12's reason), rather than going quiet."""
    card = _card_without("db.r5.large")
    miss = prices.key(prices.rds_instance("postgres", "db.r5.large", multi_az=False), REGION)
    p = make_plan(inp([rds("db1")], QUIET), card, misses=frozenset({miss}))
    m4 = one(p, "M4")
    assert (m4.status, m4.money, m4.reason) == ("couldnt_check", None, detect.NOT_LISTED)
    assert not p.missing


# --- M5: Lambda on arm64 ----------------------------------------------------------------------


def test_m5_saving_is_the_x86_bill_times_one_minus_the_price_ratio() -> None:
    fn = n("fn-node", "lambda", f"arn:aws:lambda:{REGION}:{ACCT}:function:f")
    use = {
        "fn-node": LambdaUse(x86_gb_seconds=Decimal(720_000), x86_cost_usd=Decimal("12.0000240"))
    }
    card = one(make_plan(inp([fn], QUIET, lambda_use=use), CARD), "M5")
    # Month: 730,000 GB-s costing 12.166691; arm64 9.733382 for the same: 2.433309
    assert cash(card).high == usd("2.43") and card.confidence == "medium"
    assert cash(card).basis == "bill_and_price_list"


def test_m5_not_without_x86_usage_or_with_a_free_bill() -> None:
    fn = n("fn-node", "lambda", "f")
    none = {"fn-node": LambdaUse(Decimal(0), Decimal(0))}
    free = {"fn-node": LambdaUse(Decimal(1000), Decimal(0))}
    assert not cards(make_plan(inp([fn], QUIET, lambda_use=none), CARD), "M5")
    assert not cards(make_plan(inp([fn], QUIET, lambda_use=free), CARD), "M5")


# --- M7 and M11: NAT gateways per zone -----------------------------------------------------------


def three_nats() -> list[MapNodeRecord]:
    return [
        subnet("subnet-a", "eu-west-2a"),
        subnet("subnet-b", "eu-west-2b"),
        subnet("subnet-c", "eu-west-2c"),
        table("rtb-a", ["subnet-a"], [to_nat("nat-1")]),
        table("rtb-b", ["subnet-b"], [to_nat("nat-2")]),
        table("rtb-c", ["subnet-c"], [to_nat("nat-3")]),
        nat("nat-1"),
        nat("nat-2", "subnet-pub-b"),
        nat("nat-3", "subnet-pub-c"),
        ec2("i-a", "subnet-a"),
        ec2("i-b", "subnet-b"),
        ec2("i-c", "subnet-c"),
    ]


def m7_cost() -> dict[str, dict[str, Decimal]]:
    return {
        "nat-node-nat-1": {"data_processing": Decimal("72.00")},
        "nat-node-nat-2": {"data_processing": Decimal("36.00")},
        "nat-node-nat-3": {"data_processing": Decimal("36.00")},
    }


def test_m7_saving_is_hours_of_removed_nats_minus_the_inter_az_transfer() -> None:
    users = {f"nat-node-nat-{i}": (QUIET,) for i in (1, 2, 3)}
    p = make_plan(inp(three_nats(), QUIET, cost=m7_cost(), users=users), CARD)
    card = one(p, "M7")
    # 2 x 0.05 x 730 = 73.00; nat-2 and nat-3 processed 36.50 each a month = 730 GB each;
    # 1460 GB x 0.01 x 2 (in and out) = 29.20; 73.00 - 29.20 = 43.80
    assert cash(card).high == usd("43.80") and card.status == "recommended"
    assert card.confidence == "medium"
    assert card.subject == ("nat-node-nat-2", "nat-node-nat-3")  # the busiest one stays


def test_m7_leaves_private_nat_gateways_out() -> None:
    """#233 verify: a private NAT gateway reaches other VPCs and on-premises networks, not the
    internet; it is not one of the public gateways M7 folds into one, so the card is the same
    as without it."""
    users = {f"nat-node-nat-{i}": (QUIET,) for i in (1, 2, 3, 4)}
    nodes = [*three_nats(), private_nat("nat-4", "subnet-pub-c")]
    cost = {**m7_cost(), "nat-node-nat-4": {"data_processing": Decimal("1.00")}}
    card = one(make_plan(inp(nodes, QUIET, cost=cost, users=users), CARD), "M7")
    assert card.subject == ("nat-node-nat-2", "nat-node-nat-3")
    assert cash(card).high == usd("43.80") and card.status == "recommended"


def test_m7_never_for_a_live_application_with_low_tolerance() -> None:
    users = {f"nat-node-nat-{i}": (LIVE,) for i in (1, 2, 3)}
    for downtime in ("minutes", "hours"):
        answers = {**LIVE, "downtime": downtime}
        p = make_plan(inp(three_nats(), answers, cost=m7_cost(), users=users), CARD)
        assert not cards(p, "M7")


def test_m7_not_when_another_application_on_the_nat_is_live() -> None:
    users: dict[str, tuple[Mapping[str, str | None], ...]] = {
        f"nat-node-nat-{i}": (QUIET,) for i in (1, 2, 3)
    }
    users["nat-node-nat-2"] = (QUIET, LIVE)
    assert not cards(make_plan(inp(three_nats(), QUIET, cost=m7_cost(), users=users), CARD), "M7")


def test_m7_needs_answers_when_unanswered() -> None:
    blank = {"live": None, "downtime": None, "sensitivity": None}
    users = {f"nat-node-nat-{i}": (blank,) for i in (1, 2, 3)}
    card = one(make_plan(inp(three_nats(), blank, cost=m7_cost(), users=users), CARD), "M7")
    assert card.status == "needs_answers" and card.money is None


def test_m11_adds_a_nat_per_zone_for_a_live_application() -> None:
    nodes = [
        *two_zones_one_nat(),
        subnet("subnet-c", "eu-west-2c"),
        table("rtb-c", ["subnet-c"], [to_nat("nat-1")]),
        ec2("i-c", "subnet-c"),
    ]
    card = one(make_plan(inp(nodes, LIVE), CARD), "M11")
    # (3 zones - 1) x 0.05 x 730 = 73.00 added
    assert cash(card).direction == "costs_more" and cash(card).high == usd("73.00")
    assert card.status == "recommended"


def test_m11_counts_the_zones_without_a_nat_gateway_of_their_own() -> None:
    """#233 review minor 1. Zones b and c route to nat-1, which sits in zone a: both need one
    (2 x 0.05 x 730 = 73.00), not zones minus one."""
    nodes = [
        subnet("subnet-b", "eu-west-2b"),
        subnet("subnet-c", "eu-west-2c"),
        subnet("subnet-pub-a", "eu-west-2a"),
        table("rtb-b", ["subnet-b"], [to_nat("nat-1")]),
        table("rtb-c", ["subnet-c"], [to_nat("nat-1")]),
        nat("nat-1"),
        ec2("i-b", "subnet-b"),
        ec2("i-c", "subnet-c"),
    ]
    card = one(make_plan(inp(nodes, LIVE), CARD), "M11")
    assert cash(card).high == usd("73.00") and card.counted


def test_m11_is_a_route_change_where_the_zone_has_a_nat_gateway() -> None:
    """#233 review minor 1. Zone b already has nat-2: its route moves there and no gateway is
    added, so the card says so and adds no money."""
    nodes = [
        *two_zones_one_nat(),
        subnet("subnet-pub-b", "eu-west-2b"),
        nat("nat-2", "subnet-pub-b"),
    ]
    p = make_plan(inp(nodes, LIVE), CARD)
    card = one(p, "M11")
    assert (card.status, card.money, card.counted) == ("recommended", None, False)
    assert any("no NAT gateway is added" in a for a in card.assumptions), card.assumptions
    assert p.costs_more == 0


def test_m11_a_private_nat_gateway_is_not_the_zones_own() -> None:
    """#233 verify P10: a private NAT gateway in zone b can't take zone b's internet traffic
    (AWS: the internet gateway drops it), so zone b still needs a public one: 0.05 x 730."""
    nodes = [
        *two_zones_one_nat(),
        subnet("subnet-pub-b", "eu-west-2b"),
        private_nat("nat-2", "subnet-pub-b"),
    ]
    p = make_plan(inp(nodes, LIVE), CARD)
    card = one(p, "M11")
    assert cash(card).high == usd("36.50") and card.counted
    assert not any("no NAT gateway is added" in a for a in card.assumptions)
    assert p.costs_more == usd("36.50")


def test_m11_couldnt_check_when_the_nat_gateways_zone_is_unknown() -> None:
    nodes = [x for x in two_zones_one_nat() if x.node_id != "sn-subnet-pub-a"]
    card = one(make_plan(inp(nodes, LIVE), CARD), "M11")
    assert (card.status, card.reason) == ("couldnt_check", detect.NAT_ZONE_UNREAD)


@pytest.mark.parametrize(
    "answers",
    [
        QUIET,
        {"live": "pre_launch", "downtime": "minutes"},
        {"live": "live", "downtime": "day"},
    ],
)
def test_m11_and_m12_only_for_live_low_tolerance(answers: Mapping[str, str | None]) -> None:
    p = make_plan(inp([*two_zones_one_nat(), rds("db1")], answers), CARD)
    assert not cards(p, "M11") and not cards(p, "M12")


def test_m11_and_m12_ask_when_live_is_not_answered() -> None:
    """#233 review minor 4 (a design choice for the founder): an unanswered "live" is not a
    no. M11 and M12 ask for the answers, with no money and not in the totals."""
    blank = {"live": None, "downtime": None, "sensitivity": None}
    cost = {"rds-db1": {"storage": Decimal("12.00"), "compute": Decimal("211")}}
    p = make_plan(inp([*two_zones_one_nat(), rds("db1")], blank, cost=cost), CARD)
    for move_id in ("M11", "M12"):
        card = one(p, move_id)
        assert (card.status, card.money, card.counted) == ("needs_answers", None, False)
    assert p.costs_more == 0


def test_blocked_is_a_conflict_on_shared_resources() -> None:
    moves = load_moves().moves
    vpc = frozenset({"vpc", "nat-1"})
    assert plan.blocked(moves["M7"], frozenset({"vpc", "nat-1", "nat-2"}), [("M11", vpc)])
    assert not plan.blocked(moves["M7"], frozenset({"other-vpc"}), [("M11", vpc)])
    assert not plan.blocked(moves["M7"], vpc, [("M6", vpc)])  # M6 is no conflict of M7
    assert plan.blocked(moves["M3"], frozenset({"i"}), [("M8", frozenset({"i"}))])
    # the catalogue's conflicts are symmetric, so the order alone decides which one shows
    for move in moves.values():
        for other in move.conflicts_with:
            assert move.id in moves[other].conflicts_with, (move.id, other)


def test_m11_and_m7_never_both() -> None:
    """Live, down time not answered yet: both M11 (two zones on nat-1) and M7 (two NAT
    gateways) would ask for answers on one VPC. M11 comes first in the conflict order, so M7
    is not shown; with no M11 candidate, M7 is."""
    half = {"live": "live", "downtime": None, "sensitivity": None}
    nodes = [
        subnet("subnet-a", "eu-west-2a"),
        subnet("subnet-b", "eu-west-2b"),
        subnet("subnet-c", "eu-west-2c"),
        table("rtb-a", ["subnet-a"], [to_nat("nat-1")]),
        table("rtb-b", ["subnet-b"], [to_nat("nat-1")]),
        table("rtb-c", ["subnet-c"], [to_nat("nat-2")]),
        nat("nat-1"),
        nat("nat-2", "subnet-pub-c"),
        ec2("i-a", "subnet-a"),
        ec2("i-b", "subnet-b"),
        ec2("i-c", "subnet-c"),
    ]
    p = make_plan(inp(nodes, half, cost=m7_cost()), CARD)
    assert [c.status for c in cards(p, "M11")] == ["needs_answers"] and not cards(p, "M7")
    p = make_plan(inp(three_nats(), half, cost=m7_cost()), CARD)
    assert not cards(p, "M11") and one(p, "M7").status == "needs_answers"


# --- M12: Multi-AZ --------------------------------------------------------------------------------


def test_m12_added_cost_is_instance_and_storage_difference() -> None:
    cost = {"rds-db1": {"storage": Decimal("12.00"), "compute": Decimal("211")}}
    card = one(make_plan(inp([rds("db1")], LIVE, cost=cost), CARD), "M12")
    # (0.588 - 0.294) x 730 = 214.62; storage 12.00 -> 12.1666... a month x (0.266/0.133 - 1)
    assert cash(card).direction == "costs_more" and cash(card).high == usd("226.79")
    assert card.status == "recommended"


def test_m12_not_for_multi_az_aurora_or_other_storage() -> None:
    nodes = [rds("m", multi_az=True), rds("a", DBClusterIdentifier="c")]
    assert not cards(make_plan(inp(nodes, LIVE), CARD), "M12")
    io = rds("io", StorageType="io1")
    assert one(make_plan(inp([io], LIVE), CARD), "M12").status == "couldnt_check"


def test_m4_after_m12_compares_multi_az_prices() -> None:
    card = one(make_plan(inp([rds("db1")], LIVE), CARD), "M4")
    # after M12 the database is Multi-AZ: (0.588 - 0.529) x 730 = 43.07
    assert cash(card).high == usd("43.07")


def test_m4_after_m8_uses_the_scheduled_hours() -> None:
    recs = (rec("s", "R7_schedule_rds", "db1", "50", now="100", after="50"),)
    p = make_plan(inp([rds("db1")], QUIET, recs=recs), CARD)
    assert cash(one(p, "M8")).high == usd("50")
    assert cash(one(p, "M4")).high == usd("10.95")  # 21.90 x 50/100


# --- the gates and the order ---------------------------------------------------------------------


def test_security_note_for_network_moves_with_sensitive_data() -> None:
    nats = [f"nat-node-nat-{i}" for i in (1, 2, 3)]
    for sensitivity, noted in (
        ("personal", True),
        ("payment_or_health", True),
        ("internal", False),
        (None, False),
    ):
        answers = {**QUIET, "sensitivity": sensitivity}
        users = {k: (answers,) for k in nats}
        p = make_plan(inp(three_nats(), answers, cost=m7_cost(), users=users), CARD)
        assert any("Security" in x for x in one(p, "M7").notes) is noted, sensitivity
    p = make_plan(inp([rds("db1")], {**QUIET, "sensitivity": "personal"}), CARD)
    assert not any("Security" in x for x in one(p, "M4").notes)  # M4 changes no network path


@pytest.mark.parametrize("move_id", ["M3", "M4", "M5"])
def test_rebuild_moves_need_answers(move_id: str) -> None:
    blank = {"live": None, "downtime": None}
    fn = n("fn-node", "lambda", "f")
    nodes = [*two_zones_one_nat(), rds("db1"), fn]
    recs = (rec("g", "R6_graviton", "i-a", "11"),)
    use = {"fn-node": LambdaUse(Decimal(720_000), Decimal("12.0000240"))}
    card = one(make_plan(inp(nodes, blank, recs=recs, lambda_use=use), CARD), move_id)
    assert card.status == "needs_answers" and card.money is None and not card.counted


def test_gate_function() -> None:
    moves = load_moves().moves
    assert plan.gate(moves["M7"], LIVE) == "drop"
    assert plan.gate(moves["M7"], {"live": "live", "downtime": "hours"}) == "drop"
    assert plan.gate(moves["M7"], {"live": "live", "downtime": "day"}) == "keep"
    assert plan.gate(moves["M7"], {}) == "needs_answers"
    assert plan.gate(moves["M11"], QUIET) == "drop"
    assert plan.gate(moves["M12"], {"live": "internal"}) == "drop"
    assert plan.gate(moves["M12"], {}) == "needs_answers"  # unknown is not a no (minor 4)
    assert plan.gate(moves["M12"], LIVE) == "keep"
    assert plan.gate(moves["M3"], {"live": "live"}) == "needs_answers"
    assert plan.gate(moves["M2"], {}) == "keep"


def test_order_follows_adr_023_conflict_order() -> None:
    """5b-MOVES A2: M9 is built, so the order is ADR-023 §10.3's whole list."""
    assert CONFLICT_ORDER == plan.ORDER and plan.DEFERRED == ()
    nodes = [*two_zones_one_nat(), rds("db1"), n("vol-node", "ebs_volume", "vol-1")]
    recs = (rec("v", "R3_gp2_gp3", "vol-1", "1"),)
    p = make_plan(inp(nodes, LIVE, recs=recs), CARD)
    shown = [c.move_id for c in p.cards]
    assert shown == sorted(shown, key=plan.ORDER.index)
    assert shown[:2] == ["M11", "M12"]


def test_removed_nat_is_not_reconsidered() -> None:
    """M6 removes nat-3 first; M7 then counts two NAT gateways, not three."""
    users = {f"nat-node-nat-{i}": (QUIET,) for i in (1, 2, 3)}
    recs = (rec("idle", "R10_idle_nat", "nat-3", "36.50"),)
    p = make_plan(inp(three_nats(), QUIET, cost=m7_cost(), users=users, recs=recs), CARD)
    m7 = one(p, "M7")
    assert m7.facts["arch.nat_count"] == 2
    # one NAT removed: 0.05 x 730 = 36.50 minus nat-2's 730 GB x 0.02 = 14.60 -> 21.90
    assert cash(m7).high == usd("21.90")


def test_a_move_whose_detection_is_unknown_changes_nothing_after_it() -> None:
    """M12 can't tell whether the database is Multi-AZ, so it says "couldn't check" and sets
    nothing: M4 then compares Single-AZ prices, (0.294 - 0.264) x 730 = 21.90, not the
    Multi-AZ 43.07 it would after a kept M12."""
    p = make_plan(inp([rds("db1", MultiAZ=None)], LIVE), CARD)
    assert one(p, "M12").status == "couldnt_check"
    assert cash(one(p, "M4")).high == usd("21.90")


def test_an_unknown_detection_says_which_fact_was_not_read() -> None:
    """#233 review minor 3: with every price and the bill there, an unread MultiAZ is what
    M12 couldn't check, not the bill lines."""
    cost = {"rds-db1": {"storage": Decimal("12.00"), "compute": Decimal("211")}}
    card = one(make_plan(inp([rds("db1", MultiAZ=None)], LIVE, cost=cost), CARD), "M12")
    assert (card.status, card.reason) == ("couldnt_check", detect.MULTI_AZ_UNREAD)


def test_m7_states_the_transfer_charged_twice_as_an_assumption() -> None:
    """#233 review minor 2: the x2 (out of one zone and into the other) is on the card."""
    users = {f"nat-node-nat-{i}": (QUIET,) for i in (1, 2, 3)}
    card = one(make_plan(inp(three_nats(), QUIET, cost=m7_cost(), users=users), CARD), "M7")
    assert any("twice" in a and "real bill" in a for a in card.assumptions), card.assumptions


def test_linked_savings_are_rounded_to_cents() -> None:
    """#233 review nit: a stored saving with more places shows, and adds, as cents."""
    recs = (rec("v", "R3_gp2_gp3", "vol-1", "4.205"), rec("w", "R3_gp2_gp3", "vol-2", "1.0049"))
    nodes = [n("vol-node", "ebs_volume", "vol-1"), n("vol-node-2", "ebs_volume", "vol-2")]
    p = make_plan(inp(nodes, QUIET, recs=recs), CARD)
    assert [cash(c).high for c in cards(p, "M2")] == [usd("4.20"), usd("1.00")]
    assert p.saves_high == usd("5.20")


def test_m4_says_a_graviton_price_is_still_being_fetched() -> None:
    """#233 review nit: db.r7g.large is not cached yet; db.r6g.large is cheaper than x86, so
    the card shows that saving and says the other price may lower it further."""
    p = make_plan(inp([rds("db1")], QUIET), _card_without("db.r7g.large"))
    card = one(p, "M4")
    assert cash(card).high == usd("21.90")
    assert any("db.r7g.large" in a and "being fetched" in a for a in card.assumptions)


def test_iac_follows_the_subject() -> None:
    """#233 review minor 5: an ElastiCache M4 card carries the ElastiCache template, an RDS one
    the RDS template; M1 carries the endpoint of each service missing one."""
    p = make_plan(inp([rds("db1"), cache("c1", group="rg")], QUIET), CARD)
    assert [c.iac for c in cards(p, "M4")] == [("rds_instance",), ("elasticache",)]
    ddb = MapNodeRecord(
        node_id="ddb-node", kind="dynamodb_table", native_id="t", account_id=ACCT, region=REGION
    )
    card = one(make_plan(m1_input([*m1_world(endpoint=True), ddb]), CARD), "M1")
    assert card.iac == ("dynamodb_table",)
    moves = load_moves().moves
    assert {k for s in moves["M4"].iac for k in s.kinds} == {"rds_instance", "elasticache"}
    assert {k for s in moves["M1"].iac for k in s.kinds} == {"s3_bucket", "dynamodb_table"}


def eks_world(subnets: list[str] | None) -> list[MapNodeRecord]:
    """An EKS managed node group (no VPC id of its own) in private subnets a and b, both routed
    to nat-1; the instances are not the application's."""
    attrs: dict[str, Any] = {"clusterName": "shop", "scalingConfig": {"desiredSize": 2}}
    if subnets is not None:
        attrs["subnets"] = subnets
    group = n("ng-node", "eks_nodegroup", "shop/workers", name="workers", attrs=attrs)
    return [*(x for x in two_zones_one_nat() if x.kind != "ec2_instance"), group]


def test_eks_node_group_subnets_are_the_applications() -> None:
    """#233 review minor 6: a node group's subnets carry the application's traffic."""
    p = make_plan(inp(eks_world(["subnet-a", "subnet-b"]), LIVE), CARD)
    assert cash(one(p, "M11")).high == usd("36.50")


@pytest.mark.parametrize("subnets", [None, ["subnet-a", "subnet-gone"]])
@pytest.mark.parametrize(
    "answers,moves",
    [
        (LIVE, {"M11"}),  # M7 is never shown to a live application with low tolerance
        (QUIET, {"M7", "M1"}),  # M11 is for live applications only
    ],
)
def test_eks_node_group_subnets_not_read_are_couldnt_check(
    subnets: list[str] | None, answers: Mapping[str, str | None], moves: set[str]
) -> None:
    """Subnets not collected, or not in the snapshot: the network moves can't be checked
    rather than say nothing. M1 only when the application has a store for an endpoint."""
    bucket = MapNodeRecord(
        node_id="s3-node", kind="s3_bucket", native_id="b", account_id=ACCT, region=REGION
    )
    store = [bucket] if "M1" in moves else []
    p = make_plan(inp([*eks_world(subnets), *store], answers), CARD)
    unseen = [c for c in p.cards if c.reason == detect.EKS_SUBNETS_UNREAD]
    assert {c.move_id for c in unseen} == moves
    assert all(c.status == "couldnt_check" and c.money is None for c in unseen)
    assert all(c.subject == ("ng-node",) for c in unseen)


# --- private and regional NAT gateways (5b-MOVES A2) ----------------------------------------------


def regional_nat(nid: str, zones: str | None = "enabled") -> MapNodeRecord:
    """A regional NAT gateway as the collector keeps it: ``AvailabilityMode`` regional and no
    subnet (EC2 API Reference, NatGateway, read 1 Jan 2027: "You do not need to specify any
    subnets when you choose regional availability"); ``AutoProvisionZones`` enabled is the
    automatic mode that "associates EIPs in all AZs where your VPC has subnets"."""
    attrs: dict[str, Any] = {
        "State": "available",
        "ConnectivityType": "public",
        "AvailabilityMode": "regional",
    }
    if zones is not None:
        attrs["AutoProvisionZones"] = zones
    return n(f"nat-node-{nid}", "nat_gateway", nid, vpc_id="vpc-1", attrs=attrs)


def two_zones_one_private_nat() -> list[MapNodeRecord]:
    """Zones a and b both route 0.0.0.0/0 to a private NAT gateway: no way to the internet
    ("the internet gateway drops the traffic"), so nothing a NAT move could change."""
    return [
        x if x.node_id != "nat-node-nat-1" else private_nat("nat-1", "subnet-pub-a")
        for x in two_zones_one_nat()
    ]


def test_m11_not_for_subnets_routed_to_a_private_nat_gateway() -> None:
    """#233 nit (c): ``_routed`` read a private NAT gateway as the zones' way out; M11 then
    proposed public gateways for traffic that never reaches the internet."""
    p = make_plan(inp(two_zones_one_private_nat(), LIVE), CARD)
    assert not cards(p, "M11") and p.costs_more == 0


def test_m1_not_for_subnets_routed_to_a_private_nat_gateway() -> None:
    """A private NAT gateway carries no S3 or DynamoDB traffic to save on (it reaches no public
    endpoint), so M1 has no NAT processing to move to a gateway endpoint."""
    bucket = MapNodeRecord(
        node_id="s3-node", kind="s3_bucket", native_id="b", account_id=ACCT, region=REGION
    )
    nodes = [*two_zones_one_private_nat(), bucket]
    cost = {"nat-node-nat-1": {"data_processing": Decimal("72.00")}}
    assert not cards(make_plan(inp(nodes, QUIET, cost=cost), CARD), "M1")


def test_m11_not_for_a_regional_nat_gateway() -> None:
    """A regional NAT gateway in automatic mode already serves each zone that has subnets: M11
    proposes no zonal gateway per zone for it (read as zonal, it would ask for its zone)."""
    nodes = [
        *(x for x in two_zones_one_nat() if x.kind != "nat_gateway"),
        regional_nat("nat-1"),
    ]
    p = make_plan(inp(nodes, LIVE), CARD)
    assert not cards(p, "M11") and p.costs_more == 0


@pytest.mark.parametrize("zones", ["disabled", None])
def test_m11_couldnt_check_a_regional_nat_gateway_in_manual_mode(zones: str | None) -> None:
    """In manual mode "you must manually manage which AZs the NAT gateway supports": which
    zones it serves isn't read, so M11 says so rather than guess."""
    nodes = [
        *(x for x in two_zones_one_nat() if x.kind != "nat_gateway"),
        regional_nat("nat-1", zones),
    ]
    card = one(make_plan(inp(nodes, LIVE), CARD), "M11")
    assert (card.status, card.reason, card.money) == ("couldnt_check", detect.REGIONAL_ZONES, None)


def test_m11_a_regional_nat_gateway_in_the_vpc_serves_the_other_zones() -> None:
    """Zone b routes to nat-1 in zone a; a regional NAT gateway in the VPC already serves zone
    b, so only the route changes and nothing is added to the bill."""
    p = make_plan(inp([*two_zones_one_nat(), regional_nat("nat-r")], LIVE), CARD)
    card = one(p, "M11")
    assert (card.status, card.money, card.counted) == ("recommended", None, False)
    assert any("regional NAT gateway" in a for a in card.assumptions), card.assumptions
    assert p.costs_more == 0


def test_m7_never_folds_a_regional_nat_gateway() -> None:
    """A regional NAT gateway is no one zone's: M7 folds the two zonal ones only and keeps the
    busier (nat-1). One removed: 0.05 x 730 = 36.50 minus nat-2's 730 GB x 0.02 = 21.90."""
    nodes = [
        *(x for x in three_nats() if x.node_id != "nat-node-nat-3"),
        regional_nat("nat-3"),
    ]
    users = {f"nat-node-nat-{i}": (QUIET,) for i in (1, 2, 3)}
    card = one(make_plan(inp(nodes, QUIET, cost=m7_cost(), users=users), CARD), "M7")
    assert card.facts["arch.nat_count"] == 2 and card.subject == ("nat-node-nat-2",)
    assert cash(card).high == usd("21.90")


def test_m7_couldnt_check_a_nat_gateway_whose_mode_isnt_read() -> None:
    """No ``AvailabilityMode`` and no subnet (a regional one collected before the mode was
    kept): it may be regional, so M7 can't count the zonal gateways."""
    unread = replace(regional_nat("nat-3"), attrs={"State": "available"})
    nodes = [*(x for x in three_nats() if x.node_id != "nat-node-nat-3"), unread]
    users = {f"nat-node-nat-{i}": (QUIET,) for i in (1, 2, 3)}
    card = one(make_plan(inp(nodes, QUIET, cost=m7_cost(), users=users), CARD), "M7")
    assert (card.status, card.reason) == ("couldnt_check", detect.NAT_MODE_UNREAD)
    assert card.facts["arch.nat_count"] is None


# --- M9 consolidate load balancers (5b-MOVES A2) --------------------------------------------------

ELB = f"arn:aws:elasticloadbalancing:{REGION}:{ACCT}"
#: The ELB describe calls as the snapshot's coverage records them (``collectors/compute.py``),
#: all read.
ELB_READ = {
    f"elasticloadbalancing:{call}": {REGION: "ok"}
    for call in ("DescribeListeners", "DescribeRules", "DescribeTargetGroups")
}


def lb_arn(name: str) -> str:
    return f"{ELB}:loadbalancer/app/{name}/{name}0001"


def tg_arn(name: str) -> str:
    return f"{ELB}:targetgroup/{name}/{name}0001"


def alb(name: str, scheme: str = "internet-facing", vpc: str = "vpc-1") -> MapNodeRecord:
    return n(
        f"alb-{name}",
        "alb",
        lb_arn(name),
        arn=lb_arn(name),
        name=name,
        vpc_id=vpc,
        attrs={
            "Scheme": scheme,
            "Type": "application",
            "State": "active",
            "IpAddressType": "ipv4",
        },
    )


def listener(lb: str, port: int, tg: str) -> MapNodeRecord:
    arn = f"{ELB}:listener/app/{lb}/{lb}0001/{port:016x}"
    return n(
        f"lis-{lb}-{port}",
        "listener",
        arn,
        arn=arn,
        vpc_id="vpc-1",
        attrs={
            "LoadBalancerArn": lb_arn(lb),
            "Port": port,
            "Protocol": "HTTPS",
            "Actions": [{"Type": "forward", "TargetGroupArns": [tg_arn(tg)]}],
        },
    )


def rules(lb: str, port: int, count: int, tg: str) -> list[MapNodeRecord]:
    """``count`` path rules and the default rule on one listener (DescribeRules lists both)."""
    lis = f"{ELB}:listener/app/{lb}/{lb}0001/{port:016x}"
    out = []
    for i in range(count + 1):
        arn = f"{lis.replace(':listener/', ':listener-rule/')}/{i:016x}"
        out.append(
            n(
                f"rule-{lb}-{port}-{i}",
                "listener_rule",
                arn,
                arn=arn,
                vpc_id="vpc-1",
                attrs={
                    "Priority": "default" if i == count else str(i + 1),
                    "IsDefault": i == count,
                    "ListenerArn": lis,
                    "Conditions": [] if i == count else [{"Field": "path-pattern"}],
                    "Actions": [{"Type": "forward", "TargetGroupArns": [tg_arn(tg)]}],
                },
            )
        )
    return out


def tgroups(lb: str, *names: str) -> list[MapNodeRecord]:
    return [
        n(
            f"tg-{t}",
            "target_group",
            tg_arn(t),
            arn=tg_arn(t),
            name=t,
            vpc_id="vpc-1",
            attrs={
                "TargetType": "instance",
                "LoadBalancerArns": [lb_arn(lb)],
                "Targets": [{"Id": f"i-{t}", "Port": 80}],
            },
        )
        for t in names
    ]


def lb_world(*names: str, rule_counts: tuple[int, ...] = ()) -> list[MapNodeRecord]:
    """One internet-facing ALB per name in vpc-1, each with an HTTPS 443 listener forwarding to
    its own target group and ``rule_counts[i]`` path rules."""
    out: list[MapNodeRecord] = []
    for i, name in enumerate(names):
        count = rule_counts[i] if i < len(rule_counts) else 0
        out += [
            alb(name),
            listener(name, 443, f"{name}-tg"),
            *rules(name, 443, count, f"{name}-tg"),
            *tgroups(name, f"{name}-tg"),
        ]
    return out


def lcu(peak: str, hours: int = 336) -> LcuRead:
    return LcuRead(Decimal(peak), hours)


#: Each ALB's busiest hour of requests by default: 3,600 (one a second).
BUSIEST_REQUESTS = "3600"
#: A fresh series with no point: none that hour (``arch.lcus`` **Requests**).
NONE = LcuRead(None, 0)


def sent(read: LcuRead, **others: LcuRead) -> dict[str, LcuRead]:
    """An ALB's request metrics: ``read`` of RequestCount, ``others`` by name, none otherwise."""
    return {m: others.get(m, read if m == lcus.REQUESTS else NONE) for m in lcus.REQUEST_METRICS}


def lb_input(
    nodes: list[MapNodeRecord],
    answers: Mapping[str, str | None] = QUIET,
    lcus: Mapping[str, LcuRead] | None = None,
    requests: Mapping[str, LcuRead | Mapping[str, LcuRead]] | None = None,
    **kw: Any,
) -> ArchInput:
    """``requests``: by ALB, its RequestCount (the other request metrics none) or each metric."""
    albs = [x.node_id for x in nodes if x.kind == "alb"]
    reads = dict(lcus) if lcus is not None else {i: lcu("0.40") for i in albs}
    given = requests if requests is not None else {i: lcu(BUSIEST_REQUESTS) for i in albs}
    asked = {i: sent(r) if isinstance(r, LcuRead) else dict(r) for i, r in given.items()}
    kw.setdefault("calls", ELB_READ)
    return inp(nodes, answers, lcus=reads, requests=asked, **kw)


def test_map_ac5_m9_saving_is_the_removed_load_balancers_hours() -> None:
    """MAP-AC5: two quiet ALBs in one VPC, each at most 1 LCU in its busiest hour: keep the
    busier one; (2 - 1) x 0.02646 (eu-west-2 ALB hour, SKU 6AP766DZF74JPTE2) x 730 = 19.3158."""
    nodes = lb_world("web", "api")
    lcus = {"alb-web": lcu("0.80"), "alb-api": lcu("0.30")}
    p = make_plan(lb_input(nodes, lcus=lcus), CARD)
    card = one(p, "M9")
    assert (card.status, card.counted, card.confidence) == ("recommended", True, "medium")
    assert cash(card).high == cash(card).low == usd("19.32")
    assert (cash(card).direction, cash(card).basis) == ("saves", "price_list")
    assert [u.sku for u in card.prices] == ["6AP766DZF74JPTE2"]
    assert card.subject == ("alb-api", "alb-web") and card.iac == ("alb",)
    assert card.facts == {
        "arch.alb_count": 2,
        "arch.alb_merge_saves": True,
        "arch.alb_users_tolerant": True,
        "arch.albs_low_lcu": True,
        "arch.albs_one_ip_type": True,
        "arch.albs_within_quotas": True,
    }
    assert any("busiest hour" in a for a in card.assumptions), card.assumptions
    assert p.saves_high == usd("19.32")


def test_m9_removes_one_less_than_the_load_balancers() -> None:
    """Three: two removed, (3 - 1) x 0.02646 x 730 = 38.6316."""
    card = one(make_plan(lb_input(lb_world("web", "api", "admin")), CARD), "M9")
    assert cash(card).high == usd("38.63")


@pytest.mark.parametrize("downtime", ["minutes", "hours"])
def test_m9_never_for_a_live_application_with_low_tolerance(downtime: str) -> None:
    """ADR-023 §6 gate: M9 lowers Reliability (one load balancer for all), so never for a live
    application that can be down for minutes or hours; a day is fine. The application's own
    answers also make ``arch.alb_users_tolerant`` false, so the gate itself is checked too."""
    nodes = lb_world("web", "api")
    assert not cards(make_plan(lb_input(nodes, {**LIVE, "downtime": downtime}), CARD), "M9")
    assert cards(make_plan(lb_input(nodes, {**LIVE, "downtime": "day"}), CARD), "M9")
    m9 = load_moves().moves["M9"]
    assert plan.gate(m9, {**LIVE, "downtime": downtime}) == "drop"
    assert plan.gate(m9, {**LIVE, "downtime": "day"}) == "keep"


def test_m9_needs_answers_when_unanswered() -> None:
    blank = {"live": None, "downtime": None, "sensitivity": None}
    card = one(make_plan(lb_input(lb_world("web", "api"), blank), CARD), "M9")
    assert (card.status, card.money) == ("needs_answers", None)


def test_m9_not_when_a_load_balancer_is_busy() -> None:
    """Low means at most 1 LCU in the busiest hour: 1 is low, 1.01 is not."""
    nodes = lb_world("web", "api")
    ok = {"alb-web": lcu("1"), "alb-api": lcu("0.1")}
    busy = {"alb-web": lcu("1.01"), "alb-api": lcu("0.1")}
    assert cards(make_plan(lb_input(nodes, lcus=ok), CARD), "M9")
    assert not cards(make_plan(lb_input(nodes, lcus=busy), CARD), "M9")
    # One busy one is enough, whatever the other's read says.
    assert not cards(make_plan(lb_input(nodes, lcus={"alb-web": lcu("3")}), CARD), "M9")


def test_m9_couldnt_check_without_each_load_balancers_lcus() -> None:
    nodes = lb_world("web", "api")
    card = one(make_plan(lb_input(nodes, lcus={"alb-web": lcu("0.2")}), CARD), "M9")
    assert (card.status, card.reason, card.money) == ("couldnt_check", detect.LCU_UNREAD, None)
    why = "This month's CloudWatch read limit is reached."
    got = lb_input(nodes, lcus={"alb-web": lcu("0.2")}, lcu_reasons={"alb-api": why})
    p = make_plan(got, CARD)
    assert one(p, "M9").reason == why and p.reads == (("alb-api", lcus.CAPACITY),)
    short = {"alb-web": lcu("0.2"), "alb-api": lcu("0.2", hours=100)}
    card = one(make_plan(lb_input(nodes, lcus=short), CARD), "M9")
    assert (card.status, card.reason) == ("couldnt_check", detect.LCU_SHORT)


def test_m9_rules_quota_counts_the_removed_default_actions() -> None:
    """ALB quota: 100 rules a load balancer, default rules not counted. Both listen on 443, so
    the removed one's default action becomes a rule on the kept listener: 60 + 39 + 1 = 100
    fits; 60 + 40 + 1 = 101 does not."""
    fits = lb_world("web", "api", rule_counts=(60, 39))
    over = lb_world("web", "api", rule_counts=(60, 40))
    lcus = {"alb-web": lcu("0.9"), "alb-api": lcu("0.1")}
    card = one(make_plan(lb_input(fits, lcus=lcus), CARD), "M9")
    assert card.facts["arch.albs_within_quotas"] is True
    assert not cards(make_plan(lb_input(over, lcus=lcus), CARD), "M9")


def test_m9_target_groups_quota() -> None:
    """100 target groups a load balancer (not adjustable): 60 + 41 is over."""
    nodes = [*lb_world("web", "api"), *tgroups("web", *(f"w{i}" for i in range(59)))]
    assert cards(make_plan(lb_input([*nodes, *tgroups("api", "a1")]), CARD), "M9")
    more = tgroups("api", *(f"a{i}" for i in range(40)))
    assert not cards(make_plan(lb_input([*nodes, *more]), CARD), "M9")


@pytest.mark.parametrize(
    "calls",
    [
        {},
        {**ELB_READ, "elasticloadbalancing:DescribeRules": {REGION: "denied"}},
        {**ELB_READ, "elasticloadbalancing:DescribeTargetGroups": {"us-east-1": "ok"}},
    ],
)
def test_m9_unread_quotas_are_couldnt_check_never_a_pass(calls: Mapping[str, Any]) -> None:
    """Listeners, rules or target groups not read in the Region: the quotas can't be checked,
    so the card says so and carries no figure."""
    card = one(make_plan(lb_input(lb_world("web", "api"), calls=calls), CARD), "M9")
    assert (card.status, card.reason, card.money) == ("couldnt_check", detect.PARTS_UNREAD, None)
    assert card.facts["arch.albs_within_quotas"] is None and not card.counted


def test_m9_groups_by_vpc_and_scheme() -> None:
    """An internal and an internet-facing ALB, or two VPCs, are never one load balancer."""
    inner = [
        replace(x, attrs={**x.attrs, "Scheme": "internal"}) if x.kind == "alb" else x
        for x in lb_world("api")
    ]
    assert not cards(make_plan(lb_input([*lb_world("web"), *inner]), CARD), "M9")
    other = [replace(x, vpc_id="vpc-2") for x in lb_world("api")]
    assert not cards(make_plan(lb_input([*lb_world("web"), *other]), CARD), "M9")


def test_m9_waits_for_the_other_applications_on_the_load_balancers() -> None:
    users: dict[str, tuple[Mapping[str, str | None], ...]] = {"alb-web": (QUIET,)}
    nodes = lb_world("web", "api")
    assert not cards(make_plan(lb_input(nodes, users={"alb-web": (QUIET, LIVE)}), CARD), "M9")
    blank = {"live": None, "downtime": None}
    card = one(make_plan(lb_input(nodes, users={"alb-web": (QUIET, blank)}), CARD), "M9")
    assert (card.status, card.reason) == ("couldnt_check", detect.LB_OTHERS_UNANSWERED)
    assert cards(make_plan(lb_input(nodes, users=users), CARD), "M9")


def test_m9_after_m10_counts_the_load_balancers_left() -> None:
    """R2 (M10) removes the idle api ALB first; M9 then has one ALB and nothing to merge, so
    its hours are never saved twice (M9 has no rule of its own)."""
    nodes = lb_world("web", "api")
    recs = (rec("idle", "R2_idle_lb", "api", "16.43", arn=lb_arn("api")),)
    p = make_plan(lb_input(nodes, recs=recs), CARD)
    assert one(p, "M10").recommendation_id == "idle" and not cards(p, "M9")
    moves = load_moves().moves
    assert not moves["M9"].linked_rules
    assert {i for i, m in moves.items() if "R2_idle_lb" in m.linked_rules} == {"M10"}


def test_m9_asks_for_the_alb_price_when_not_cached() -> None:
    p = make_plan(lb_input(lb_world("web", "api")), EMPTY)
    card = one(p, "M9")
    assert (card.status, card.reason) == ("couldnt_check", detect.NOT_CACHED)
    assert (prices.alb_hours(), REGION) in p.missing


# --- M9 review round 1 (PR #279): rule evaluations, grouping, quotas, reads ---------------------

#: eu-west-2 ALB capacity unit hour (``price_list_eu_west_2_other.json``, SKU D4JRRS3AFPHRV7RF).
LCU_SKU = "D4JRRS3AFPHRV7RF"


def _with_port(nodes: list[MapNodeRecord], lb: str, port: int) -> list[MapNodeRecord]:
    """``lb``'s listener moved to ``port`` (its rules keep their listener ARN)."""
    return [
        replace(x, attrs={**x.attrs, "Port": port}) if x.node_id == f"lis-{lb}-443" else x
        for x in nodes
    ]


def test_map_ac5_m9_low_end_takes_off_what_the_added_rule_evaluations_can_cost() -> None:
    """Review S1. ELB pricing: "Rule evaluations = Request rate * (Number of rules processed - 10
    free rules)", 1,000 a second to a capacity unit. 45 + 45 path rules and the removed default
    action share the 443 listener: 91 rules, 81 past the free 10. Busiest hours 3,600 requests
    each: 7,200 / 3,600 = 2 a second x 81 = 162 evaluations a second = 0.162 LCU an hour;
    0.162 x 730 x 0.0084 (SKU D4JRRS3AFPHRV7RF) = 0.993384 a month. Low 19.3158 - 0.993384 =
    18.322416 -> 18.32; high 19.32 (the reviewer's probe P2: the 91-rule merge no longer shows
    the no-rule merge's certain figure)."""
    lcus = {"alb-web": lcu("0.9"), "alb-api": lcu("0.9")}
    few = one(make_plan(lb_input(lb_world("web", "api"), lcus=lcus), CARD), "M9")
    many = one(
        make_plan(lb_input(lb_world("web", "api", rule_counts=(45, 45)), lcus=lcus), CARD), "M9"
    )
    assert few.status == many.status == "recommended" and many.counted
    assert (cash(few).low, cash(few).high) == (usd("19.32"), usd("19.32"))
    assert (cash(many).low, cash(many).high) == (usd("18.32"), usd("19.32"))
    assert [u.sku for u in many.prices] == ["6AP766DZF74JPTE2", LCU_SKU]
    said = " ".join(many.assumptions)
    assert "Up to 91 rules" in said and "7,200 an hour" in said and "0.99 a month" in said
    assert detect.RULES_FREE in few.assumptions


def test_m9_ten_rules_on_a_shared_listener_add_nothing_eleven_need_the_requests() -> None:
    """The pricing page: "If you have 10 or fewer rules configured, the rule evaluations
    dimension is ignored". 5 + 4 + the moved default action = 10 needs no requests; 5 + 5 + 1
    = 11 does, and without them the saving can't be checked, is not counted, and the ALBs are
    read."""
    why = {"alb-api": "Being read.", "alb-web": "Being read."}
    ten = lb_input(lb_world("web", "api", rule_counts=(5, 4)), requests={}, lcu_reasons=why)
    card = one(make_plan(ten, CARD), "M9")
    assert (card.status, card.counted, cash(card).low) == ("recommended", True, usd("19.32"))
    eleven = lb_input(lb_world("web", "api", rule_counts=(5, 5)), requests={}, lcu_reasons=why)
    p = make_plan(eleven, CARD)
    card = one(p, "M9")
    assert (card.status, card.money, card.counted) == ("couldnt_check", None, False)
    assert card.reason == f"{detect.REQUESTS_UNREAD} Being read."
    assert card.facts["arch.alb_merge_saves"] is None and p.saves_high == 0
    assert p.reads == (("alb-api", lcus.LOAD), ("alb-web", lcus.LOAD))
    # One request metric not stored is no zero (review n-r1-1): the saving can't be checked.
    gap = {i: {m: NONE for m in lcus.REQUEST_METRICS[:-1]} for i in ("alb-api", "alb-web")}
    p = make_plan(replace(eleven, requests=gap), CARD)
    assert one(p, "M9").status == "couldnt_check" and p.reads == (
        ("alb-api", lcus.LOAD),
        ("alb-web", lcus.LOAD),
    )


def test_m9_not_proposed_when_the_rule_evaluations_can_cost_the_hours_saved() -> None:
    """70,000 requests in each busiest hour: 140,000 / 3,600 x 81 / 1,000 = 3.15 LCU an hour,
    x 730 x 0.0084 = 19.3158, the whole hour saved: net 0 is no saving, so no card. One request
    fewer an hour and the move is shown, up to 19.32 (its low end under a cent, review
    n-r1-5: never "0.00 to")."""
    nodes = lb_world("web", "api", rule_counts=(45, 45))
    even = {"alb-web": lcu("70000"), "alb-api": lcu("70000")}
    p = make_plan(lb_input(nodes, requests=even), CARD)
    assert not cards(p, "M9") and p.saves_high == 0
    under = {"alb-web": lcu("70000"), "alb-api": lcu("69999")}
    card = one(make_plan(lb_input(nodes, requests=under), CARD), "M9")
    assert cash(card).low is None and cash(card).high == usd("19.32")
    p = make_plan(lb_input(nodes, requests=under), CARD)
    assert (p.saves_low, p.saves_high) == (0, usd("19.32"))


def test_m9_a_listener_moved_to_a_free_port_adds_no_rule_evaluations() -> None:
    """Only a listener two load balancers share grows: api's 443 moved to 8443 keeps its 45
    rules and its requests, so nothing is added and no request is asked for."""
    nodes = _with_port(lb_world("web", "api", rule_counts=(45, 45)), "api", 8443)
    card = one(make_plan(lb_input(nodes, requests={}), CARD), "M9")
    assert (cash(card).low, cash(card).high) == (usd("19.32"), usd("19.32"))
    assert detect.RULES_FREE in card.assumptions


def test_m9_rules_free_says_only_no_shared_listener_passes_10() -> None:
    """Review n-r1-2 (the reviewer's red probe): web keeps 30 rules on 443 and api listens on
    8443 only, so no listener is shared; the sentence says no shared listener passes 10, never
    that no listener does."""
    nodes = [
        alb("web"),
        listener("web", 443, "web-tg"),
        *rules("web", 443, 30, "web-tg"),
        *tgroups("web", "web-tg"),
        alb("api"),
        listener("api", 8443, "api-tg"),
        *rules("api", 8443, 2, "api-tg"),
        *tgroups("api", "api-tg"),
    ]
    card = one(make_plan(lb_input(nodes, requests={}), CARD), "M9")
    said = " ".join(card.assumptions)
    assert "No listener ends up with more than 10 rules" not in said
    assert detect.RULES_FREE in card.assumptions and "two load balancers share" in said
    assert (cash(card).low, cash(card).high) == (usd("19.32"), usd("19.32"))


def test_map_ac5_m9_requests_the_load_balancer_answers_itself_are_in_the_bound() -> None:
    """Review n-r1-1 (the reviewer's red probe). ALB metrics page (read 1 Jan 2027):
    RequestCount "is only incremented for requests where the load balancer node was able to
    choose a target". api answers with fixed responses: RequestCount has no point, but
    HTTP_Fixed_Response_Count holds 3,600 in its busiest hour, and each of those requests
    evaluates the merged 443 listener's 91 rules. 7,200 / 3,600 x 81 / 1,000 x 730 x 0.0084 =
    0.993384 -> low 18.32, below web's requests alone (19.3158 - 0.496692 = 18.82)."""
    nodes = lb_world("web", "api", rule_counts=(45, 45))
    fixed = [{"Type": "fixed-response", "FixedResponseConfig": {"StatusCode": "200"}}]
    nodes = [
        replace(x, attrs={**x.attrs, "Actions": fixed})
        if x.node_id.startswith(("rule-api", "lis-api"))
        else x
        for x in nodes
    ]
    lcus_ = {"alb-web": lcu("0.5"), "alb-api": lcu("0.9")}
    answered = sent(NONE, HTTP_Fixed_Response_Count=lcu("3600"))
    reqs = {"alb-web": lcu("3600"), "alb-api": answered}
    card = one(make_plan(lb_input(nodes, lcus=lcus_, requests=reqs), CARD), "M9")
    web_only = Decimal("19.3158") - Decimal(3600) / 3600 * 81 / 1000 * 730 * Decimal("0.0084")
    assert card.status == "recommended" and cash(card).low is not None
    assert cash(card).low == usd("18.32") < round(web_only, 2) == usd("18.82")
    assert "7,200 an hour" in " ".join(card.assumptions)
    # Each of the load balancer's own answers counts the same way, one at a time.
    for m in lcus.REQUEST_METRICS[1:]:
        reqs = {"alb-web": lcu("3600"), "alb-api": sent(NONE, **{m: lcu("3600")})}
        card = one(make_plan(lb_input(nodes, lcus=lcus_, requests=reqs), CARD), "M9")
        assert cash(card).low == usd("18.32"), m
    # Only RequestCount stored (the round-1 read): the others aren't zero, so it can't check.
    reqs = {"alb-web": {lcus.REQUESTS: lcu("3600")}, "alb-api": {lcus.REQUESTS: NONE}}
    p = make_plan(lb_input(nodes, lcus=lcus_, requests=reqs), CARD)
    assert one(p, "M9").status == "couldnt_check" and p.saves_high == 0


def test_m9_asks_for_the_capacity_unit_price_when_rules_are_paid() -> None:
    no_lcu = RateCard([r for r in CARD.rows if r.sku != LCU_SKU], [], TODAY)
    nodes = lb_world("web", "api", rule_counts=(45, 45))
    p = make_plan(lb_input(nodes), no_lcu)
    card = one(p, "M9")
    assert (card.status, card.reason, card.counted) == ("couldnt_check", detect.NOT_CACHED, False)
    assert (prices.alb_lcu_hours(), REGION) in p.missing
    # Ten rules or fewer: the capacity unit price is never asked for.
    p = make_plan(lb_input(lb_world("web", "api")), no_lcu)
    assert one(p, "M9").status == "recommended" and not p.missing


def test_m9_keeps_the_busiest_and_names_it() -> None:
    """Kept: the one with the busiest hour; the quieter one is removed (the world after it)."""
    nodes = lb_world("web", "api")
    for busy, quiet in (("web", "api"), ("api", "web")):
        lcus = {f"alb-{busy}": lcu("0.9"), f"alb-{quiet}": lcu("0.1")}
        ctx = detect.Ctx(lb_input(nodes, lcus=lcus), prices.Pricer(CARD))
        [cand] = detect.m9(ctx)
        assert cand.assumptions[0].startswith(f"Kept: {busy}, the load balancer")
        assert cand.apply is not None
        cand.apply(ctx.world)
        assert ctx.world.removed == {f"alb-{quiet}"}


def test_m9_groups_by_ip_address_type() -> None:
    """Review S3: a dualstack ALB merged into an ipv4 one would drop its IPv6 clients (reviewer
    probe P3)."""
    web, api = (x for x in lb_world("web", "api") if x.kind == "alb")
    dual = replace(api, attrs={**api.attrs, "IpAddressType": "dualstack"})
    assert lcus.group_key(web) != lcus.group_key(dual)
    assert lcus.group_key(web) == lcus.group_key(api)
    nodes = [dual if x.node_id == "alb-api" else x for x in lb_world("web", "api")]
    assert not cards(make_plan(lb_input(nodes), CARD), "M9")


def test_m9_albs_of_a_snapshot_without_the_ip_address_type_ask_for_a_rebuild() -> None:
    """Review n-r1-9: a map built before the IP address type was kept says "couldn't check:
    rebuild the map", never nothing, and asks for no CloudWatch read."""
    nodes = [
        replace(x, attrs={k: v for k, v in x.attrs.items() if k != "IpAddressType"})
        if x.kind == "alb"
        else x
        for x in lb_world("web", "api")
    ]
    assert lcus.group_key(nodes[0]) is not None and lcus.group_key(nodes[0])[-1] == ""
    p = make_plan(lb_input(nodes, lcus={}, requests={}), CARD)
    card = one(p, "M9")
    assert (card.status, card.reason, card.counted) == (
        "couldnt_check",
        detect.IP_TYPE_UNREAD,
        False,
    )
    assert card.facts["arch.albs_one_ip_type"] is None and p.reads == () and p.saves_high == 0


def test_m9_a_load_balancer_not_serving_is_not_grouped() -> None:
    """elbv2 ``LoadBalancerState``: only active (or active_impaired) ALBs serve."""
    for state in ("provisioning", "failed"):
        nodes = [
            replace(x, attrs={**x.attrs, "State": state}) if x.node_id == "alb-api" else x
            for x in lb_world("web", "api")
        ]
        assert not cards(make_plan(lb_input(nodes), CARD), "M9"), state
    impaired = [
        replace(x, attrs={**x.attrs, "State": "active_impaired"}) if x.node_id == "alb-api" else x
        for x in lb_world("web", "api")
    ]
    assert cards(make_plan(lb_input(impaired), CARD), "M9")


def test_m9_card_names_what_it_does_not_compare() -> None:
    """Review S3: the web ACL, mutual TLS and the load balancer attributes are named beside
    certificates and security groups (reviewer probe P3); the Security pillar says what
    changes."""
    card = one(make_plan(lb_input(lb_world("web", "api")), CARD), "M9")
    said = " ".join(card.assumptions).lower()
    for part in ("web acl (aws waf", "mutual tls", "idle timeout", "certificates", "security"):
        assert part in said, part
    [security] = [p for p in load_moves().moves["M9"].pillars if p.pillar == "security"]
    assert "No change" not in security.reason and "web ACL" in security.reason


def _with_targets(nodes: list[MapNodeRecord], count: int) -> list[MapNodeRecord]:
    return [
        replace(
            x,
            attrs={
                **x.attrs,
                "Targets": [{"Id": f"i-{x.name}-{i}", "Port": 80} for i in range(count)],
            },
        )
        if x.kind == "target_group"
        else x
        for x in nodes
    ]


def test_m9_targets_quota() -> None:
    """Review N1. ALB quotas: "Targets per Application Load Balancer" 1,000. 500 + 500 fits;
    600 + 600 does not (reviewer probe P3); a target group whose targets weren't read can't be
    checked, and the card says so."""
    assert cards(make_plan(lb_input(_with_targets(lb_world("web", "api"), 500)), CARD), "M9")
    assert not cards(make_plan(lb_input(_with_targets(lb_world("web", "api"), 600)), CARD), "M9")
    unread = [
        replace(x, attrs={k: v for k, v in x.attrs.items() if k != "Targets"})
        if x.node_id == "tg-api-tg"
        else x
        for x in lb_world("web", "api")
    ]
    card = one(make_plan(lb_input(unread), CARD), "M9")
    assert (card.status, card.reason) == ("couldnt_check", detect.TARGETS_UNREAD)
    # A quota over is a no, whatever wasn't read.
    over = [*unread, *tgroups("web", *(f"w{i}" for i in range(100)))]
    assert not cards(make_plan(lb_input(over), CARD), "M9")


def test_m9_listener_quota() -> None:
    """50 listeners a load balancer: 30 ports and 20 others fit; 30 and 21 do not. A port both
    listen on is one listener."""

    def ports(lb: str, first: int, count: int) -> list[MapNodeRecord]:
        return [listener(lb, p, f"{lb}-tg") for p in range(first, first + count)]

    base = lb_world("web", "api")
    fits = [*base, *ports("web", 1000, 29), *ports("api", 2000, 20)]
    over = [*base, *ports("web", 1000, 29), *ports("api", 2000, 21)]
    assert cards(make_plan(lb_input(fits), CARD), "M9")
    assert not cards(make_plan(lb_input(over), CARD), "M9")
    shared = [*base, *ports("web", 1000, 29), *ports("api", 1000, 21)]
    assert cards(make_plan(lb_input(shared), CARD), "M9")


def test_m9_rules_not_read_while_listeners_exist_is_couldnt_check() -> None:
    """``DescribeRules`` runs per listener: no verdict at all is fine only with no listener."""
    calls = {k: v for k, v in ELB_READ.items() if not k.endswith("DescribeRules")}
    card = one(make_plan(lb_input(lb_world("web", "api"), calls=calls), CARD), "M9")
    assert (card.status, card.reason) == ("couldnt_check", detect.PARTS_UNREAD)
    bare = [x for x in lb_world("web", "api") if x.kind in ("alb", "target_group")]
    assert one(make_plan(lb_input(bare, calls=calls), CARD), "M9").status == "recommended"


def test_m9_a_lambda_target_group_counts_through_the_action() -> None:
    """A Lambda target group has no VpcId, so only a listener's action names it; it counts
    toward the 100 target groups (reviewer probe P7): 60 + 41 is over."""
    nodes = [*lb_world("web", "api"), *tgroups("web", *(f"w{i}" for i in range(59)))]
    extra = [f"{ELB}:targetgroup/l{i}/x" for i in range(41)]
    nodes = [
        replace(x, attrs={**x.attrs, "Actions": [{"Type": "forward", "TargetGroupArns": extra}]})
        if x.node_id == "lis-api-443"
        else x
        for x in nodes
    ]
    assert not cards(make_plan(lb_input(nodes), CARD), "M9")


def test_m9_asks_for_no_read_of_a_group_m10_dissolves() -> None:
    """Review N6: api is idle (R2, M10 removes it first), so M9 has one ALB and waits for no
    CloudWatch series; without the recommendation it waits for api's."""
    nodes = lb_world("web", "api")
    lcus_ = {"alb-web": lcu("0.2")}
    recs = (rec("idle", "R2_idle_lb", "api", "16.43", arn=lb_arn("api")),)
    assert make_plan(lb_input(nodes, lcus=lcus_, recs=recs), CARD).reads == ()
    assert make_plan(lb_input(nodes, lcus=lcus_), CARD).reads == (("alb-api", lcus.CAPACITY),)


def test_m11_couldnt_check_beside_a_nat_gateway_whose_mode_isnt_read() -> None:
    """Review N2: a NAT gateway elsewhere in the VPC with no mode and no subnet may be a regional
    one serving zone b already: M11 can't check, as M7, rather than add a zonal gateway
    (reviewer probe P5)."""
    unknown = n(
        "nat-node-nat-u", "nat_gateway", "nat-u", vpc_id="vpc-1", attrs={"State": "available"}
    )
    p = make_plan(inp([*two_zones_one_nat(), unknown], LIVE), CARD)
    card = one(p, "M11")
    assert (card.status, card.reason) == ("couldnt_check", detect.NAT_MODE_UNREAD)
    assert p.costs_more == 0
    # Control: the same gateway with a subnet is a zonal one in another zone, as before.
    assert one(make_plan(inp(two_zones_one_nat(), LIVE), CARD), "M11").status == "recommended"


def test_the_profile_and_the_job_read_the_same_series_sum_hourly() -> None:
    """PR #279 review P1: the profile (``profile.plan._alb``) and ``costmap.arch_lcus``
    (``_queries``) ask the same keys, statistic Sum and 3,600 s period for the two series both
    read, so the busiest hour and the requests compare like with like whichever stored them;
    the job asks the load balancer's own answers the same way."""
    from cloudoptics.costmap import arch_jobs
    from cloudoptics.costmap.profile import plan as pplan

    [alb] = [x for x in lb_world("web") if x.kind == "alb"]
    b = pplan._Builder({alb.node_id: alb}, FETCHED, frozenset({"H", "D"}))
    pplan._alb(b, alb, [])
    hourly = {
        (q.metric_key, q.stat, q.period_s)
        for q in b.out.values()
        if q.metric in lcus.METRICS and q.period_s == lcus.PERIOD
    }
    job = {
        (q.metric_key, q.stat, q.period_s)
        for q in arch_jobs._queries([(alb, m) for m in lcus.METRICS], FETCHED)
    }
    assert job == {(lcus.key(alb, m), "Sum", 3600) for m in lcus.METRICS}
    both = {(lcus.key(alb, m), "Sum", 3600) for m in (lcus.METRIC, lcus.REQUESTS)}
    assert hourly == both and both < job


def test_the_job_reads_only_the_series_a_card_waits_for() -> None:
    """Review n-r1-7: ``ConsumedLCUs`` for a card waiting for capacity units, the six request
    metrics for one waiting for requests, each only when not stored fresh, and nothing of an ALB
    no card names."""
    from datetime import timedelta

    from cloudoptics.costmap import arch_jobs
    from cloudoptics.costmap.profile.series import Series

    web, api, other = (x for x in lb_world("web", "api", "other") if x.kind == "alb")
    start, end = lcus.window(FETCHED)
    fresh = Series(start, lcus.PERIOD, (1.0,) * ((end - start) // timedelta(hours=1)))
    stored = {lcus.key(api, lcus.REQUESTS): fresh, lcus.key(other, lcus.METRIC): fresh}
    reads = [("alb-web", lcus.CAPACITY), ("alb-api", lcus.LOAD), ("alb-api", lcus.CAPACITY)]
    got = arch_jobs.wanted(reads, [web, api, other], stored, FETCHED)
    assert [(x.node_id, m) for x, m in got] == [
        ("alb-api", lcus.METRIC),
        *(("alb-api", m) for m in lcus.REQUEST_METRICS[1:]),
        ("alb-web", lcus.METRIC),
    ]
    assert lcus.REQUEST_METRICS == (
        "RequestCount",
        "HTTP_Fixed_Response_Count",
        "HTTP_Redirect_Count",
        "HTTPCode_ELB_3XX_Count",
        "HTTPCode_ELB_4XX_Count",
        "HTTPCode_ELB_5XX_Count",
    )


def test_a_series_is_read_only_when_fresh_and_only_within_the_window() -> None:
    """PR #279 review R1, R2. A stored series is read only if it reaches within ``lcus.FRESH``
    of the window's end (else the job reads it again), and only its hours inside the 14 days
    count: a busy hour just before them, or at the window's end, is no peak."""
    from datetime import timedelta

    from cloudoptics.costmap.profile.series import Series

    start, end = lcus.window(FETCHED)
    hours = lcus.DAYS * 24
    busy = (9.0,)
    around = Series(start - timedelta(hours=1), lcus.PERIOD, busy + (0.25,) * hours + busy)
    assert lcus.read(around, FETCHED) == LcuRead(Decimal("0.25"), hours)
    cut = (end - lcus.FRESH - start) // timedelta(hours=1)
    fresh = Series(start, lcus.PERIOD, (0.5,) * cut)
    assert lcus.read(fresh, FETCHED) == LcuRead(Decimal("0.5"), cut)
    assert lcus.read(Series(start, lcus.PERIOD, (0.5,) * (cut - 1)), FETCHED) is None


# --- determinism ---------------------------------------------------------------------------------


def _world() -> ArchInput:
    nodes = [
        *three_nats(),
        rds("db1"),
        cache("c1"),
        n("vol-node", "ebs_volume", "vol-1"),
        MapNodeRecord(
            node_id="s3-node", kind="s3_bucket", native_id="b", account_id=ACCT, region=REGION
        ),
    ]
    users = {f"nat-node-nat-{i}": (QUIET,) for i in (1, 2, 3)}
    recs = (rec("v", "R3_gp2_gp3", "vol-1", "1.10"), rec("g", "R6_graviton", "i-a", "9.99"))
    return inp(nodes, QUIET, cost=m7_cost(), users=users, recs=recs)


@settings(max_examples=40, deadline=None)
@given(st.randoms(use_true_random=False))
def test_plan_bytes_ignore_input_order(rnd: random.Random) -> None:
    base = _world()
    nodes = list(base.nodes)
    recs = list(base.recs)
    rnd.shuffle(nodes)
    rnd.shuffle(recs)
    shares = dict(rnd.sample(sorted(base.shares.items()), len(base.shares)))
    shuffled = replace(base, nodes=tuple(nodes), recs=tuple(recs), shares=shares)
    assert plan_bytes(make_plan(shuffled, CARD)) == plan_bytes(make_plan(base, CARD))


def test_plan_bytes_are_canonical_json() -> None:
    raw = plan_bytes(make_plan(_world(), CARD))
    data = json.loads(raw)
    assert raw == json.dumps(data, sort_keys=True, separators=(",", ":")).encode()
    assert data["order"] == list(plan.ORDER)
