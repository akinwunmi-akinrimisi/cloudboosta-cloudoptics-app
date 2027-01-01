"""The architecture moves route (5b-MOVES PR A; ADR-023 §6 and §9).

The three-tier fixture account (us-east-1; ``costmap_accounts``) is stored, built and costed from
its bill (``costmap_bills.three_tier_resources``) with NAT gateway B's own lines added, as
``test_costmap_cost_routes`` does. Recommendations are rows of the analysis rules' own shape.
The route reads only; its Price List copy for us-east-1 is empty here, so the moves that need a
price say "couldn't check" and the price job is queued with the references (never a resource
name). Roles, the off setting's exact 404, another workspace and the capture the web's type
reads are checked.

The priced test caches real eu-west-2 Price List rows through the price job itself
(``arch_jobs.arch_prices_run`` with a fetch that answers as ``GetProducts`` does over
``fixtures/pricing``), after labelling the snapshot's nodes eu-west-2: the fixture rows are
eu-west-2's, and a us-east-1 label on them would show prices AWS does not charge there.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from decimal import ROUND_HALF_EVEN, Decimal
from pathlib import Path
from typing import Any

import pyarrow as pa
import pyarrow.compute as pc
import pytest
from costmap_bills import bill, res, three_tier_resources
from httpx import AsyncClient
from test_arch_jobs import _matches
from test_costmap_cost_routes import WEB1, W, member_group, workspace
from test_costmap_group_routes import WEB_FIXTURES, stable
from test_costmap_routes import as_role
from test_cur_rates import add_rates
from test_ingestion import connected

from cloudoptics.costmap import arch_jobs, arch_routes
from cloudoptics.costmap import jobs as costmap_jobs
from cloudoptics.costmap.arch import detect, plan
from cloudoptics.costmap.arch.model import LambdaUse
from cloudoptics.costmap.deploy.gate import PricedLine
from cloudoptics.costmap.moves.catalogue import load_moves
from cloudoptics.costmap.options.schema import PriceRef
from cloudoptics.ingestion import focus
from cloudoptics.ingestion.aggregate import DailyAggregator
from cloudoptics.platform.settings import get_settings
from cur_fixture import BillingPeriod, Resource, generate

ACCT = "111122223333"
NAT_B = f"arn:aws:ec2:us-east-1:{ACCT}:natgateway/nat-0a3t00000000000b"
NAT_A_NODE = f"{ACCT}:us-east-1:nat-0a3t00000000000a"
NAT_B_NODE = f"{ACCT}:us-east-1:nat-0a3t00000000000b"
WEB2 = "i-0a3tweb00000000002"
NOT_AVAILABLE = {"detail": "Not available for this workspace."}
QUIET = {"live": "internal", "downtime": "day", "sensitivity": "personal"}


def tier_bill() -> Any:
    """The three-tier bill with NAT gateway B billed too (an hour charge and its bytes)."""
    return bill(
        [
            *three_tier_resources(),
            res("nat-b-h", "AmazonEC2", "USE1-NatGateway-Hours", NAT_B, 1.08),
            res("nat-b-b", "AmazonEC2", "USE1-NatGateway-Bytes", NAT_B, 0.25),
        ]
    )


def path(w: W, gid: str) -> str:
    return f"{w.base}/applications/{gid}/architecture-moves"


def on(monkeypatch: pytest.MonkeyPatch, *tenants: str) -> None:
    monkeypatch.setattr(get_settings(), "costmap_moves", True)
    monkeypatch.setattr(get_settings(), "costmap_moves_workspaces", ",".join(tenants))


def answer(owner_sql, w: W, gid: str, values: dict[str, str | None]) -> None:  # type: ignore[no-untyped-def]
    owner_sql(
        "INSERT INTO map_group_answer (group_id, tenant_id, live, downtime, sensitivity) "
        "VALUES (%s, %s, %s, %s, %s) ON CONFLICT (group_id) DO UPDATE SET live = EXCLUDED.live, "
        "downtime = EXCLUDED.downtime, sensitivity = EXCLUDED.sensitivity",
        gid,
        w.tenant,
        values.get("live"),
        values.get("downtime"),
        values.get("sensitivity"),
    )


def recommend(  # type: ignore[no-untyped-def]
    owner_sql, w: W, rule: str, resource: str, now: str, after: str, status: str = "new"
) -> str:
    """An analysis recommendation row (``recommendation``; the saving is generated)."""
    rec_id = str(uuid.uuid4())
    owner_sql(
        "INSERT INTO recommendation (id, tenant_id, fingerprint, type, rule_id, rule_version, "
        "rule_config, generation_id, provider_account_id, region_id, resource_id, title, "
        "cost_now_usd_month, cost_after_usd_month, savings_basis, effort, reversibility, "
        "risk_score, risk_level, confidence, priority_score, engine_version, status) VALUES "
        "(%s, %s, %s, 'change', %s, 1, '{}', 1, %s, 'us-east-1', %s, 'A move', %s, %s, "
        "'effective_rate', 'S', 'reversible', 10, 'low', 'medium', 1, 'test', %s)",
        rec_id,
        w.tenant,
        f"aws:{rule}:{rec_id}",
        rule,
        ACCT,
        resource,
        now,
        after,
        status,
    )
    return rec_id


async def get(client: AsyncClient, w: W, gid: str, headers: dict[str, str] | None = None) -> Any:
    r = await client.get(path(w, gid), headers=headers or w.headers)
    assert r.status_code == 200, r.text
    return r.json()


def by_move(view: dict[str, Any], move_id: str) -> list[dict[str, Any]]:
    return [c for c in view["cards"] if c["moveId"] == move_id]


PRICING = Path(__file__).parent / "fixtures" / "pricing"
#: The rows a filter can match (``_matches`` reads ``productFamily``, which a few rows lack).
PRICE_DOCS: list[dict[str, Any]] = [
    doc
    for name in ("other", "compute", "arch")
    for doc in json.loads(
        (PRICING / f"price_list_eu_west_2_{name}.json").read_text(encoding="utf-8")
    )
    if "productFamily" in doc["product"]
]


async def price_list(ref: PriceRef, region: str) -> list[str]:
    """``GetProducts`` over the real eu-west-2 rows (``test_arch_jobs``)."""
    return [json.dumps(d) for d in PRICE_DOCS if _matches(d, ref, region)]


def another_app(owner_sql, w: W, node: str, signal: str = "component") -> str:  # type: ignore[no-untyped-def]
    """Another group using ``node``. ``shared`` is the system "Shared" group the build keeps for
    a VPC's shared resources: never an application, so never answered."""
    [(gid,)] = owner_sql(
        "INSERT INTO map_group (id, tenant_id, connection_id, seed_key, name, signal, rules, "
        "status, shared, confirmed_at) VALUES (gen_random_uuid(), %s, %s, %s, %s, %s, '{}', "
        "'confirmed', %s, now()) RETURNING id",
        w.tenant,
        w.connection,
        f"{signal}:{uuid.uuid4()}",
        f"{signal} group",
        signal,
        signal == "shared",
    )
    owner_sql(
        "INSERT INTO map_membership (tenant_id, snapshot_id, group_id, node_id, role, reason, "
        "share) VALUES (%s, %s, %s, %s, %s, 'test', %s)",
        w.tenant,
        str(w.snapshot),
        gid,
        node,
        "member" if signal == "shared" else "shared_use",
        0 if signal == "shared" else 0.5,
    )
    return str(gid)


async def test_off_or_not_listed_answers_the_s5b_404(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch
) -> None:
    w = await workspace(client, login, owner_sql, "three_tier", tier_bill())
    gid = member_group(owner_sql, w, WEB1)
    monkeypatch.setattr(get_settings(), "costmap_moves", False)
    monkeypatch.setattr(get_settings(), "costmap_moves_workspaces", w.tenant)
    r = await client.get(path(w, gid), headers=w.headers)
    assert (r.status_code, r.json()) == (404, NOT_AVAILABLE)
    on(monkeypatch, str(uuid.uuid4()))  # on, but not for this workspace
    r = await client.get(path(w, gid), headers=w.headers)
    assert (r.status_code, r.json()) == (404, NOT_AVAILABLE)
    # S5b's own flag does not turn this on.
    monkeypatch.setattr(get_settings(), "costmap_deploy", True)
    monkeypatch.setattr(get_settings(), "costmap_deploy_workspaces", w.tenant)
    r = await client.get(path(w, gid), headers=w.headers)
    assert (r.status_code, r.json()) == (404, NOT_AVAILABLE)


async def test_a_viewer_reads_the_moves_in_the_conflict_order(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch
) -> None:
    w = await workspace(client, login, owner_sql, "three_tier", tier_bill())
    gid = member_group(owner_sql, w, WEB1)
    on(monkeypatch, w.tenant)
    answer(owner_sql, w, gid, QUIET)
    graviton = recommend(owner_sql, w, "R6_graviton", "i-0a3tweb00000000001", "30.37", "24.29")
    schedule = recommend(owner_sql, w, "R7_schedule_ec2", WEB2, "30.37", "10.12")
    recommend(owner_sql, w, "R6_graviton", WEB2, "30.37", "24.29", status="dismissed")
    recommend(owner_sql, w, "R3_gp2_gp3", "vol-0a3tweb0000000001", "2.00", "1.60", status="done")
    queued: list[str] = []

    async def capture(payload: str) -> None:
        queued.append(payload)

    monkeypatch.setattr(get_settings(), "jobs_mode", "queue")
    monkeypatch.setattr(arch_jobs, "defer_prices", capture)
    viewer = await as_role(client, login, owner_sql, w.tenant, "viewer")
    view = await get(client, w, gid, viewer)
    await costmap_jobs.settle()

    assert view["state"] == "ready" and view["order"] == list(plan.ORDER)
    assert view["deferred"] == [] and view["periodDays"] == 29
    assert view["archVersion"] == load_moves().arch_version and view["notes"] == []
    shown = [c["moveId"] for c in view["cards"]]
    assert shown == sorted(shown, key=plan.ORDER.index)
    # Linked moves: the open recommendation's saving, as stored; dismissed and done ones are
    # not moves.
    [m3] = by_move(view, "M3")
    assert (m3["recommendationId"], m3["ruleId"], m3["status"]) == (
        graviton,
        "R6_graviton",
        "recommended",
    )
    assert Decimal(m3["money"]["highUsd"]) == Decimal("6.08") and m3["money"]["basis"] == (
        "recommendation"
    )
    assert m3["confidence"] == "medium" and m3["counted"] is True
    [m8] = by_move(view, "M8")
    assert m8["recommendationId"] == schedule
    assert Decimal(m8["money"]["lowUsd"]) == Decimal("20.25")
    assert not by_move(view, "M2")
    # M7: two NAT gateways, every user tolerates a day down; no us-east-1 price cached yet.
    [m7] = by_move(view, "M7")
    assert m7["status"] == "couldnt_check" and m7["reason"] == detect.NOT_CACHED
    assert m7["money"] is None and any(n.startswith("Security:") for n in m7["notes"])
    assert [s["label"] for s in m7["subject"]] == ["shop-nat-b"]  # its Name tag
    # M1: the flow-log bucket and no gateway endpoint; from none to all of both NAT gateways'
    # processing: (0.50 + 0.25) x 29 days = 21.75, over 696 hours -> 22.81 in 730.
    [m1] = by_move(view, "M1")
    assert m1["status"] == "recommended" and m1["confidence"] == "low"
    assert (m1["money"]["lowUsd"], m1["money"]["highUsd"]) == ("0.00", "22.81")
    assert m1["money"]["highShown"]["amount"] == "22.81"
    assert any(n.startswith("Security:") for n in m1["notes"])
    # The database is Graviton and Multi-AZ already; the application is not live.
    assert not by_move(view, "M4") and not by_move(view, "M12") and not by_move(view, "M11")
    # Totals: each counted card once (M3 + M8 + M1).
    totals = view["totals"]
    assert Decimal(totals["savesHighUsd"]) == Decimal("6.08") + Decimal("20.25") + Decimal("22.81")
    assert Decimal(totals["savesLowUsd"]) == Decimal("6.08") + Decimal("20.25")
    assert totals["costsMoreUsd"] == "0.00" and totals["savesHighShown"]["currency"] == "USD"
    # The cards' text: pillars with reasons, sources, steps, rollback, IaC.
    assert [p["pillar"] for p in m7["pillars"]][:3] == [
        "Operational excellence",
        "Security",
        "Reliability",
    ]
    assert all(s["url"].startswith("https://") for s in m7["sources"]) and m7["steps"]
    assert m7["iac"] and "<" not in m7["iac"] and m7["rollback"]
    # Labels are names or short ids, never ARNs; nothing in the response names one.
    assert "arn:aws" not in json.dumps(view)
    # The price job is asked for the references only (Price List filters and a Region).
    assert view["pricesPending"] is True
    [payload] = queued
    refs = arch_jobs.decode(payload)
    assert {(r.service, region) for r, region in refs} == {
        ("AmazonEC2", "us-east-1"),
        ("AWSDataTransfer", "us-east-1"),
    }
    assert "shop" not in payload and "nat-0a3t" not in payload and ACCT not in payload


async def test_unanswered_moves_ask_for_answers(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch
) -> None:
    w = await workspace(client, login, owner_sql, "three_tier", tier_bill())
    gid = member_group(owner_sql, w, WEB1)
    on(monkeypatch, w.tenant)
    recommend(owner_sql, w, "R6_graviton", "i-0a3tweb00000000001", "30.37", "24.29")
    view = await get(client, w, gid)
    [m3] = by_move(view, "M3")
    [m7] = by_move(view, "M7")
    for card in (m3, m7):
        assert card["status"] == "needs_answers" and card["money"] is None
        assert card["counted"] is False
    assert Decimal(view["totals"]["savesHighUsd"]) == Decimal(
        by_move(view, "M1")[0]["money"]["highUsd"]
    )


async def test_no_costed_snapshot_no_moves(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch
) -> None:
    w = await workspace(client, login, owner_sql, "three_tier", None)
    gid = member_group(owner_sql, w, WEB1)
    on(monkeypatch, w.tenant)
    view = await get(client, w, gid)
    assert (view["state"], view["cards"], view["snapshotId"]) == ("no_costs", [], None)
    assert view["totals"]["savesHighUsd"] == "0.00"


async def test_another_workspace_gets_404(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch
) -> None:
    w = await workspace(client, login, owner_sql, "three_tier", tier_bill())
    gid = member_group(owner_sql, w, WEB1)
    tenant_b, _, headers_b = await connected(client, login, owner_sql)
    on(monkeypatch, w.tenant, tenant_b)
    b = W(tenant_b, w.connection, headers_b, w.snapshot)
    # B's group path with A's group, and B's user on A's path.
    assert (await client.get(path(b, gid), headers=headers_b)).status_code == 404
    assert (await client.get(path(w, gid), headers=headers_b)).status_code == 404
    assert (await client.get(path(w, str(uuid.uuid4())), headers=w.headers)).status_code == 404


def test_the_router_only_reads() -> None:
    """Advisory only (MAP-AC8): one GET, no apply or write endpoint."""
    from cloudoptics.costmap import arch_routes

    methods = {m for r in arch_routes.router.routes for m in getattr(r, "methods", ())}
    assert methods == {"GET"}


def test_a_card_shows_the_templates_of_its_subject() -> None:
    """#233 review minor 5: an ElastiCache M4 card shows the ElastiCache template, never the
    first one (RDS's); M1 shows the endpoint of each service missing one."""
    moves = load_moves().moves
    cache = arch_routes._iac(moves["M4"], ("elasticache",)) or ""
    assert "AWS::ElastiCache::ReplicationGroup" in cache and "DBInstance" not in cache
    rds = arch_routes._iac(moves["M4"], ("rds_instance",)) or ""
    assert "AWS::RDS::DBInstance" in rds and "ElastiCache" not in rds
    both = arch_routes._iac(moves["M1"], ("s3_bucket", "dynamodb_table")) or ""
    assert ".s3]]" in both and ".dynamodb]]" in both
    assert ".s3]]" not in (arch_routes._iac(moves["M1"], ("dynamodb_table",)) or "")
    assert arch_routes._iac(moves["M7"], ("nat_gateway",))  # one template for every card


async def test_reading_the_moves_builds_no_aws_client(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch
) -> None:
    """MAP-AC8: the read never calls AWS; missing prices go to the job, after the commit."""
    import boto3
    import boto3.session

    def refuse(*_: Any, **__: Any) -> None:
        raise AssertionError("the moves route built a boto3 client")

    w = await workspace(client, login, owner_sql, "three_tier", tier_bill())
    gid = member_group(owner_sql, w, WEB1)
    on(monkeypatch, w.tenant)
    answer(owner_sql, w, gid, QUIET)
    rec = recommend(owner_sql, w, "R6_graviton", "i-0a3tweb00000000001", "30.37", "24.29")
    monkeypatch.setattr(boto3, "client", refuse)
    monkeypatch.setattr(boto3.session.Session, "client", refuse)
    monkeypatch.setattr(boto3, "Session", refuse)
    await get(client, w, gid)
    # The recommendation the card links to is read, never changed.
    assert owner_sql("SELECT status FROM recommendation WHERE id = %s", rec) == [("new",)]


async def test_response_capture_written(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch
) -> None:
    """The real response, for the web's type (``ArchMovesView`` in ``types.ts``)."""
    w = await workspace(client, login, owner_sql, "three_tier", tier_bill())
    gid = member_group(owner_sql, w, WEB1)
    on(monkeypatch, w.tenant)
    answer(owner_sql, w, gid, QUIET)
    recommend(owner_sql, w, "R6_graviton", "i-0a3tweb00000000001", "30.37", "24.29")
    view = await get(client, w, gid)
    assert {c["status"] for c in view["cards"]} == {"recommended", "couldnt_check"}
    out = WEB_FIXTURES / "arch.moves.json"
    out.write_text(json.dumps(stable(view, {}), indent=2, sort_keys=True) + "\n", "utf-8")
    assert json.loads(out.read_text(encoding="utf-8"))["cards"]


async def test_a_possible_use_is_not_the_applications_own(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch
) -> None:
    """#233 review B1: the second web instance is only a possible use (share 0, as the
    allocation stores one, rule ``excluded_low_confidence``): its open schedule is no move."""
    w = await workspace(client, login, owner_sql, "three_tier", tier_bill())
    gid = member_group(owner_sql, w, WEB1)
    on(monkeypatch, w.tenant)
    answer(owner_sql, w, gid, QUIET)
    recommend(owner_sql, w, "R7_schedule_ec2", WEB2, "30.37", "10.12")
    assert by_move(await get(client, w, gid), "M8")
    owner_sql(
        "UPDATE map_membership SET share = 0 WHERE snapshot_id = %s AND group_id = %s "
        "AND node_id LIKE %s",
        str(w.snapshot),
        gid,
        f"%{WEB2}",
    )
    view = await get(client, w, gid)
    assert not by_move(view, "M8") and Decimal(view["totals"]["savesLowUsd"]) == 0


async def test_priced_moves_ignore_the_shared_group_and_wait_for_other_apps(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch
) -> None:
    """The read queues the prices, the job caches them, the next read prices M7 (#233 review
    nit: the priced capture comes through the route). NAT gateway B is also in the system
    "Shared" group, which never answers: that is no application (review I2). Another
    application on NAT gateway A that hasn't answered makes M7 wait for it, saying so."""
    w = await workspace(client, login, owner_sql, "three_tier", tier_bill())
    gid = member_group(owner_sql, w, WEB1)
    on(monkeypatch, w.tenant)
    answer(owner_sql, w, gid, QUIET)
    another_app(owner_sql, w, NAT_B_NODE, "shared")
    owner_sql("UPDATE map_node SET region = 'eu-west-2' WHERE snapshot_id = %s", str(w.snapshot))
    owner_sql("TRUNCATE aws_price_rate, aws_price_miss")
    queued: list[str] = []

    async def capture(payload: str) -> None:
        queued.append(payload)

    monkeypatch.setattr(get_settings(), "jobs_mode", "queue")
    monkeypatch.setattr(arch_jobs, "defer_prices", capture)
    try:
        [m7] = by_move(await get(client, w, gid), "M7")
        await costmap_jobs.settle()
        assert m7["reason"] == detect.NOT_CACHED
        [payload] = queued
        now = datetime.now(UTC)
        assert await arch_jobs.arch_prices_run(payload, fetch=price_list, now=now) == 3
        view = await get(client, w, gid)
        [m7] = by_move(view, "M7")
        assert (m7["status"], m7["counted"], view["pricesPending"]) == ("recommended", True, False)
        # NAT B goes (it processed less): 0.05 x 730 = 36.50 a month, less its bytes crossing
        # zones twice: 0.25 x 29 days -> 7.6042 a 730-hour month / 0.05 a GB = 152.083 GB,
        # x 0.01 x 2 = 3.0417; 36.50 - 3.04 = 33.46.
        assert m7["money"]["highUsd"] == "33.46" and m7["money"]["basis"] == "bill_and_price_list"
        assert [p["sku"] for p in m7["prices"]] == [
            "D8BXG95NJW6MV3B3",
            "ZECE57EY4F96YNAQ",
            "AZWZGVDMDUNKBDTF",
        ]
        out = WEB_FIXTURES / "arch.card.priced.json"
        out.write_text(json.dumps(stable(m7, {}), indent=2, sort_keys=True) + "\n", "utf-8")
        # Another application on NAT gateway A, not answered yet.
        other = another_app(owner_sql, w, NAT_A_NODE)
        [m7] = by_move(await get(client, w, gid), "M7")
        assert (m7["status"], m7["reason"]) == ("couldnt_check", detect.OTHERS_UNANSWERED)
        answer(owner_sql, w, other, {"live": "pre_launch"})
        [m7] = by_move(await get(client, w, gid), "M7")
        assert m7["status"] == "recommended"
    finally:
        owner_sql("TRUNCATE aws_price_rate, aws_price_miss")


async def test_shown_cards_add_up_to_the_shown_total(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch
) -> None:
    """#233 review nit: an NGN reader at 1600.5 sees each card converted once, and the totals
    are the sum of the counted cards as shown (never a second rounding that differs)."""
    w = await workspace(client, login, owner_sql, "three_tier", tier_bill())
    gid = member_group(owner_sql, w, WEB1)
    on(monkeypatch, w.tenant)
    answer(owner_sql, w, gid, QUIET)
    recommend(owner_sql, w, "R6_graviton", "i-0a3tweb00000000001", "30.37", "24.29")
    recommend(owner_sql, w, "R7_schedule_ec2", WEB2, "30.37", "10.12")
    add_rates(owner_sql, [("NGN", datetime.now(UTC).date(), "official", "1600.5", "manual")])
    assert (await client.patch("/v1/me", json={"currency": "NGN"}, headers=w.headers)).is_success
    view = await get(client, w, gid)
    counted = [c["money"] for c in view["cards"] if c["counted"] and c["money"]]
    assert len(counted) == 3  # M3, M8 and M1
    for m in counted:
        for k in ("low", "high"):
            exact = (Decimal(m[f"{k}Usd"]) * Decimal("1600.5")).quantize(
                Decimal("0.01"), ROUND_HALF_EVEN
            )
            assert (m[f"{k}Shown"]["currency"], m[f"{k}Shown"]["amount"]) == ("NGN", str(exact))
    totals = view["totals"]
    for k in ("low", "high"):
        cards_sum = sum(Decimal(m[f"{k}Shown"]["amount"]) for m in counted)
        shown = totals[f"saves{k.capitalize()}Shown"]
        assert (shown["currency"], Decimal(shown["amount"])) == ("NGN", cards_sum)
    assert totals["costsMoreShown"]["amount"] == "0.00"


def test_an_up_to_card_adds_nothing_to_the_low_total_shown() -> None:
    """PR #279 review n-r1-5: a card "up to" its high end (``lowUsd`` null, no ``lowShown``)
    adds nothing to the low total shown, so the other cards still add up to it: two cards of
    0.01 USD shown as 0.02 each make 0.04, never the total's own rounding (0.03)."""
    from cloudoptics.fx.shown import ShownMoney

    def shown(amount: str) -> ShownMoney:
        return ShownMoney.model_construct(amount=amount, currency="XTS")

    def card(low: str | None, high: str) -> arch_routes.ArchCard:
        money = arch_routes.ArchMoney(
            direction="saves",
            low_usd=None if low is None else Decimal(low),
            low_shown=None if low is None else shown("0.02"),
            high_usd=Decimal(high),
            high_shown=shown("0.02") if low is not None else shown("29.00"),
            basis="price_list",
        )
        return arch_routes.ArchCard.model_construct(counted=True, money=money)

    totals = arch_routes.ArchTotals(
        saves_low_usd=Decimal("0.02"),
        saves_low_shown=shown("0.03"),
        saves_high_usd=Decimal("19.34"),
        saves_high_shown=shown("29.03"),
        costs_more_usd=Decimal(0),
    )
    view = arch_routes.ArchMovesView.model_construct(
        cards=[card(None, "19.32"), card("0.01", "0.01"), card("0.01", "0.01")], totals=totals
    )
    arch_routes._add_up(view)
    assert view.totals.saves_low_shown is not None and view.totals.saves_high_shown is not None
    assert view.totals.saves_low_shown.amount == "0.04"
    assert view.totals.saves_high_shown.amount == "29.04"


async def test_a_cut_member_list_says_so(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch
) -> None:
    """#233 review nit: past ``MAX_NODES`` members the moves cover the first ones, and the view
    says it couldn't see them all, never silently."""
    w = await workspace(client, login, owner_sql, "three_tier", tier_bill())
    gid = member_group(owner_sql, w, WEB1)
    on(monkeypatch, w.tenant)
    answer(owner_sql, w, gid, QUIET)
    assert (await get(client, w, gid))["notes"] == []
    monkeypatch.setattr(arch_routes, "MAX_NODES", 3)
    assert (await get(client, w, gid))["notes"] == [
        arch_routes.MEMBERS_CUT.format(n="3"),
        arch_routes.NETWORK_CUT.format(n="3"),
    ]


FN = f"arn:aws:lambda:eu-west-2:{ACCT}:function:fn"


def fn_month(*lines: tuple[str, float, bool]) -> pa.Table:
    """A function's November bill from the CUR fixture. ``lines``: (usage type, GB-seconds a
    day, covered by a Savings Plan). The fixture writes SavingsPlanNegation lines in the shape
    AWS's CUR guide shows (https://docs.aws.amazon.com/cur/latest/userguide/cur-sp.html, read
    26 and 30 Dec 2026): negative usage (-1.5 against covered 1 + 0.5), "grouped at the hourly
    level by SavingsPlanARN, Operation, Usage Type, and Availability Zone", so with no resource
    ID (FIXTURE-SP; ``tools/cur-fixture/tests/test_negation_shape.py`` guards it)."""
    billed = [
        Resource(
            f"fn-{i}",
            (ACCT, "prod"),
            "eu-west-2",
            "",
            "AWSLambda",
            usage,
            "Invoke",
            FN,
            "Lambda-GB-Second",
            0.0000166667,
            amount,
            sp_covered=covered,
        )
        for i, (usage, amount, covered) in enumerate(lines)
    ]
    return generate(BillingPeriod(2026, 11), resources=billed).table


def lambda_bill(month: pa.Table) -> dict[str, LambdaUse]:
    """``arch_routes.lambda_use`` over ``month``, normalised and summed per resource and usage
    type as ``cost_resource_daily`` and ``priced_lines`` sum them."""
    agg = DailyAggregator()
    for batch in month.to_batches():
        agg.update(focus.normalise(batch))
    by_type: dict[str, list[Any]] = {}
    for r in agg.resource_rows():
        if r.resource_id == FN:
            by_type.setdefault(r.usage_type, []).append(r)
    return arch_routes.lambda_use(
        PricedLine(
            node_id="fn-node",
            usage_type=usage,
            usage_quantity=sum((r.usage_quantity for r in rows), Decimal(0)),
            list_cost_usd=None,
            list_complete=False,
            service_code="AWSLambda",
            effective_cost_usd=sum((r.effective_cost for r in rows), Decimal(0)),
        )
        for usage, rows in sorted(by_type.items())
    )


def test_m5_reads_a_functions_x86_gb_seconds_from_its_bill() -> None:
    """The route gives M5 the function's x86 GB-seconds and only those: an arm64 line
    (``-ARM``) is not x86. (``bare_usage_type`` is lower case: matching it against a mixed-case
    name read nothing, so M5 never had a figure through the route.)"""
    use = lambda_bill(
        fn_month(
            ("EUW2-Lambda-GB-Second", 24_000.0, False), ("EUW2-Lambda-GB-Second-ARM", 5.0, False)
        )
    )
    assert use["fn-node"].x86_gb_seconds == Decimal(24_000) * 30  # November
    assert use["fn-node"].x86_cost_usd > 0


def test_m5_a_resource_less_savings_plan_negation_does_not_change_gb_seconds() -> None:
    """#233 verify (controller): a Compute Savings Plan covers Lambda. AWS offsets a
    SavingsPlanCoveredUsage line with a SavingsPlanNegation line of negative usage and no
    resource ID (cur-sp.html, read 26 Dec 2026). M5's GB-seconds are the function's lines
    summed per resource (``cost_resource_daily``, joined to the map by resource ID), which keeps
    only lines with a resource ID: the negation never reaches them, so a covered function's
    GB-seconds are its usage, as an uncovered one's.

    #233 nit (a), a third control: were a negation ever written with the function's resource
    ID, the sum would still be its usage, because the FOCUS normaliser zeroes a
    SavingsPlanNegation line's ``ConsumedQuantity`` (``ingestion/focus.py``, ``is_negation``:
    ``pc.if_else(is_negation, zero, line_item_usage_amount)``, FOCUS mapping cur2-focus-2). The
    raw usage amounts of that bill sum to zero, so the zeroing is what keeps it."""
    month = fn_month(("EUW2-Lambda-GB-Second", 24_000.0, True))
    negations = month.filter(pc.equal(month["line_item_line_item_type"], "SavingsPlanNegation"))
    assert negations.num_rows == 30  # one a day: the bill has them, in AWS's shape
    assert set(negations["line_item_resource_id"].to_pylist()) == {""}
    assert all(u < 0 for u in negations["line_item_usage_amount"].to_pylist())
    use = lambda_bill(month)
    assert use["fn-node"].x86_gb_seconds == Decimal(24_000) * 30  # November, once
    # Control 2: an uncovered function's bill gives the same GB-seconds.
    plain = lambda_bill(fn_month(("EUW2-Lambda-GB-Second", 24_000.0, False)))
    assert plain["fn-node"].x86_gb_seconds == use["fn-node"].x86_gb_seconds
    # Control 3: the negations moved onto the function's resource ID.
    kinds = month["line_item_line_item_type"]
    is_negation = pc.equal(kinds, "SavingsPlanNegation")
    ids = month["line_item_resource_id"]
    moved = month.set_column(
        month.schema.get_field_index("line_item_resource_id"),
        "line_item_resource_id",
        pc.if_else(is_negation, pa.scalar(FN, ids.type), ids),
    )
    mine = moved.filter(pc.equal(moved["line_item_resource_id"], FN))
    assert pc.sum(pc.equal(mine["line_item_line_item_type"], "SavingsPlanNegation")).as_py() == 30
    raw = mine.filter(
        pc.invert(pc.equal(mine["line_item_line_item_type"], "SavingsPlanRecurringFee"))
    )
    assert pc.sum(raw["line_item_usage_amount"]).as_py() == pytest.approx(0)
    assert lambda_bill(moved)["fn-node"].x86_gb_seconds == Decimal(24_000) * 30


async def test_m5_through_the_route_over_a_savings_plan_covered_bill(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch
) -> None:
    """#233 nit (b): M5 through the route. The serverless account's function is billed by the
    CUR fixture as covered by a Compute Savings Plan, with the SavingsPlanNegation lines
    FIXTURE-SP (#241) writes in AWS's shape, and ingested as an export is. Its GB-seconds are its
    usage, once (the negation has no resource ID), and its cost is the Savings Plan's effective
    cost: 24,000 GB-seconds a day at 0.0000166667 is 0.400001 a day, 72% of it 0.288001."""
    arn = f"arn:aws:lambda:us-east-1:{ACCT}:function:orders-create"
    covered = Resource(
        "orders-create",
        (ACCT, "map-fixture"),
        "us-east-1",
        "",
        "AWSLambda",
        "USE1-Lambda-GB-Second",
        "Invoke",
        arn,
        "Lambda-GB-Second",
        0.0000166667,
        24_000.0,
        sp_covered=True,
    )
    w = await workspace(client, login, owner_sql, "serverless", bill([covered]))
    [(node,)] = owner_sql(
        "SELECT node_id FROM map_node WHERE snapshot_id = %s AND kind = 'lambda' AND arn = %s",
        str(w.snapshot),
        arn,
    )
    gid = member_group(owner_sql, w, node)
    on(monkeypatch, w.tenant)
    answer(owner_sql, w, gid, QUIET)
    # The Price List rows are eu-west-2's (see the module docstring).
    owner_sql("UPDATE map_node SET region = 'eu-west-2' WHERE snapshot_id = %s", str(w.snapshot))
    owner_sql("TRUNCATE aws_price_rate, aws_price_miss")
    queued: list[str] = []

    async def capture(payload: str) -> None:
        queued.append(payload)

    monkeypatch.setattr(get_settings(), "jobs_mode", "queue")
    monkeypatch.setattr(arch_jobs, "defer_prices", capture)
    try:
        [m5] = by_move(await get(client, w, gid), "M5")
        await costmap_jobs.settle()
        assert (m5["status"], m5["reason"]) == ("couldnt_check", detect.NOT_CACHED)
        [payload] = queued
        assert await arch_jobs.arch_prices_run(payload, fetch=price_list) == 2
        view = await get(client, w, gid)
        [m5] = by_move(view, "M5")
        month = Decimal("0.288001") * 730 / 24  # a day's effective cost, over 730 hours
        ratio = Decimal("0.0000133334") / Decimal("0.0000166667")  # arm64 / x86, first tier
        want = (month * (1 - ratio)).quantize(Decimal("0.01"), ROUND_HALF_EVEN)
        assert (m5["status"], m5["money"]["highUsd"]) == ("recommended", str(want))
        assert m5["money"]["basis"] == "bill_and_price_list" and m5["counted"] is True
    finally:
        owner_sql("TRUNCATE aws_price_rate, aws_price_miss")
