"""The architecture moves route (5b-MOVES PR A; ADR-023 §6 and §9).

The three-tier fixture account (us-east-1; ``costmap_accounts``) is stored, built and costed from
its bill (``costmap_bills.three_tier_resources``) with NAT gateway B's own lines added, as
``test_costmap_cost_routes`` does. Recommendations are rows of the analysis rules' own shape.
The route reads only; its Price List copy for us-east-1 is empty here, so the moves that need a
price say "couldn't check" and the price job is queued with the references (never a resource
name). Roles, the off setting's exact 404, another workspace and the capture the web's type
reads are checked.
"""

from __future__ import annotations

import json
import uuid
from decimal import Decimal
from typing import Any

import pytest
from costmap_bills import bill, res, three_tier_resources
from httpx import AsyncClient
from test_costmap_cost_routes import WEB1, W, member_group, workspace
from test_costmap_group_routes import WEB_FIXTURES, stable
from test_costmap_routes import as_role
from test_ingestion import connected

from cloudoptics.costmap import arch_jobs
from cloudoptics.costmap import jobs as costmap_jobs
from cloudoptics.costmap.arch import detect, plan
from cloudoptics.costmap.moves.catalogue import load_moves
from cloudoptics.platform.settings import get_settings

ACCT = "111122223333"
NAT_B = f"arn:aws:ec2:us-east-1:{ACCT}:natgateway/nat-0a3t00000000000b"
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
    assert view["deferred"] == ["M9"] and view["periodDays"] == 29
    assert view["movesVersion"] == load_moves().moves_version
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
    assert Decimal(totals["savesHighUsd"]) == Decimal("6.08") + Decimal("20.25") + Decimal(
        "22.81"
    )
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
