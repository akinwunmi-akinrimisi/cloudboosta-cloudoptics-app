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

from cloudoptics.costmap.arch import detect, plan, prices
from cloudoptics.costmap.arch.model import ArchInput, LambdaUse, Money, Rec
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
    once, even when it matches two of the application's nodes (an id that is also a name)."""
    nodes = [
        *two_zones_one_nat(),
        n("vol-node", "ebs_volume", "vol-1"),
        n("vol-node-2", "ebs_volume", "vol-2", name="vol-1"),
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
    money; it never guesses."""

    def unsure(ctx: detect.Ctx) -> list[detect.Candidate]:
        money = Money("saves", usd("5.00"), usd("5.00"), "price_list")
        facts: dict[str, object] = {"arch.x86_gb_seconds": None}
        return [detect.Candidate(("fn",), frozenset({"fn"}), facts, money=money)]

    monkeypatch.setitem(detect.FORMULAS, "M5", unsure)
    card = one(make_plan(inp([], QUIET), CARD), "M5")
    assert (card.status, card.money, card.counted) == ("couldnt_check", None, False)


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


@pytest.mark.parametrize(
    "answers",
    [
        QUIET,
        {"live": "pre_launch", "downtime": "minutes"},
        {"live": "live", "downtime": "day"},
        {"live": None, "downtime": None},
    ],
)
def test_m11_and_m12_only_for_live_low_tolerance(answers: Mapping[str, str | None]) -> None:
    p = make_plan(inp([*two_zones_one_nat(), rds("db1")], answers), CARD)
    assert not cards(p, "M11") and not cards(p, "M12")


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
    assert plan.gate(moves["M12"], {}) == "drop"
    assert plan.gate(moves["M12"], LIVE) == "keep"
    assert plan.gate(moves["M3"], {"live": "live"}) == "needs_answers"
    assert plan.gate(moves["M2"], {}) == "keep"


def test_order_follows_adr_023_conflict_order() -> None:
    assert tuple(m for m in CONFLICT_ORDER if m != "M9") == plan.ORDER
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


# --- a priced card, for the web's type ------------------------------------------------------------

WEB_FIXTURES = Path(__file__).resolve().parents[3] / "apps" / "web" / "src" / "api" / "__fixtures__"


def test_priced_card_capture_written() -> None:
    """The route's own card view (``arch_routes._card``) of M12 on real eu-west-2 rows, with the
    four prices it read, for ``ArchMoveCard`` in ``types.ts``. The route's capture
    (``test_arch_routes``) has no cached us-east-1 prices, so its cards carry none."""
    from cloudoptics.costmap import arch_routes
    from cloudoptics.costmap import deploy_views as dv
    from cloudoptics.fx import shown as fx_shown

    cost = {"rds-db1": {"storage": Decimal("12.00"), "compute": Decimal("211")}}
    inp_ = inp([rds("db1")], LIVE, cost=cost)
    card = one(make_plan(inp_, CARD), "M12")
    view = arch_routes._card(card, {x.node_id: x for x in inp_.nodes})
    dv.show_ranges(view, fx_shown.USD_SHOWER)
    data = view.model_dump(mode="json", by_alias=True)
    assert [p["sku"] for p in data["prices"]] == [
        "NG5U8NFEWSCB3ZSC",
        "747F46G54XFQ6WSR",
        "TZ3NMVQHVWKUR3Y4",
        "VUG2HGVQQDQW5MT6",
    ]
    assert data["money"]["highShown"]["amount"] == "226.79"
    assert data["subject"] == [{"nodeId": "rds-db1", "kind": "rds_instance", "label": "db1"}]
    out = WEB_FIXTURES / "arch.card.priced.json"
    out.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", "utf-8")
