"""Deployment advice routes: the profile and the CloudWatch opt-in (plan Task 8, ADR-024 §10).

Roles (viewer reads, admin accepts and raises), another workspace (404), the 404 while
deployment advice is off (exact body), the exact charge from the connection's own plan (Q14)
and the captures the web's types parse (``apps/web/src/api/__fixtures__/deploy.*.json``).
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest
from httpx import AsyncClient
from test_costmap_cost_routes import W
from test_costmap_group_routes import WEB_FIXTURES, stable
from test_costmap_routes import as_role
from test_ingestion import connected
from test_profile_job import (
    DAY1,
    RATE,
    accept,
    clear,
    cw,
    profiled_workspace,
    rate_row,
)

from cloudoptics.costmap import profile_jobs
from cloudoptics.costmap.profile import plan
from cloudoptics.platform.db import get_sessionmaker, scope
from cloudoptics.platform.settings import get_settings

__all__ = ["cw"]  # the fixture, imported for the captures

NOT_AVAILABLE = {"detail": "Not available for this workspace."}


def paths(w: W, group: str) -> dict[str, str]:
    t, c = w.tenant, w.connection
    return {
        "profile": f"/v1/tenants/{t}/map/applications/{group}/profile",
        "cloudwatch": f"/v1/tenants/{t}/connections/{c}/map/cloudwatch",
        "accept": f"/v1/tenants/{t}/connections/{c}/map/cloudwatch/accept",
        "limit": f"/v1/tenants/{t}/connections/{c}/map/cloudwatch-limit",
    }


def group_of(owner_sql, w: W) -> str:  # type: ignore[no-untyped-def]
    [(g,)] = owner_sql(
        "SELECT id FROM map_group WHERE connection_id = %s AND status = 'confirmed'", w.connection
    )
    return str(g)


async def planned(w: W) -> dict[str, int]:
    async with get_sessionmaker()() as db, db.begin():
        await scope(db, tenant_id=uuid.UUID(w.tenant))
        _, workloads, nodes = await profile_jobs.load_workloads(db, uuid.UUID(w.connection))
    profiled, _ = profile_jobs.apply_ceiling(workloads)
    qs = profile_jobs.plan_queries(
        profiled, nodes, now=datetime.now(UTC), tiers=frozenset({"H", "F"})
    )
    return plan.counts(qs)


async def test_routes_404_when_deploy_off(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch
) -> None:
    w = await profiled_workspace(client, login, owner_sql, monkeypatch)
    p = paths(w, group_of(owner_sql, w))
    monkeypatch.setattr(get_settings(), "costmap_deploy", False)
    for method, path, body in (
        ("GET", p["profile"], None),
        ("GET", p["cloudwatch"], None),
        ("POST", p["accept"], None),
        ("PUT", p["limit"], {"capMetrics": 5000}),
    ):
        r = await client.request(method, path, headers=w.headers, json=body)
        assert (r.status_code, r.json()) == (404, NOT_AVAILABLE), (method, path)
    # On, but not for this workspace: the same.
    monkeypatch.setattr(get_settings(), "costmap_deploy", True)
    monkeypatch.setattr(get_settings(), "costmap_deploy_workspaces", str(uuid.uuid4()))
    r = await client.get(p["cloudwatch"], headers=w.headers)
    assert (r.status_code, r.json()) == (404, NOT_AVAILABLE)
    assert owner_sql("SELECT cw_accepted_at FROM cloud_connection WHERE id = %s", w.connection) == [
        (None,)
    ]


async def test_estimate_matches_plan_counts(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch
) -> None:
    w = await profiled_workspace(client, login, owner_sql, monkeypatch)
    rate_row(owner_sql)
    try:
        r = await client.get(paths(w, group_of(owner_sql, w))["cloudwatch"], headers=w.headers)
        assert r.status_code == 200, r.text
        got = r.json()
        count = await planned(w)
        first = count["H"] + count["F"]
        monthly = plan.monthly_metrics(count["H"], count["F"])
        assert got["firstBuildMetrics"] == first > 0
        assert got["monthlyMetrics"] == monthly
        assert got["capMetrics"] == max(plan.cap_for(monthly), profile_jobs.MIN_CAP)
        assert Decimal(got["ratePer1000Usd"]) == RATE * 1000
        assert Decimal(got["firstBuildUsd"]) == (RATE * first).quantize(Decimal("0.000001"))
        month = (RATE * monthly).quantize(Decimal("0.000001"))
        assert Decimal(got["monthUsd"]) == month
        assert got["priceDate"] == "2026-12-17"
        assert (got["accepted"], got["acceptedAt"], got["couldntPrice"]) == (False, None, None)
    finally:
        clear(owner_sql, w)


async def test_estimate_couldnt_price_without_rate(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch
) -> None:
    w = await profiled_workspace(client, login, owner_sql, monkeypatch)
    owner_sql("DELETE FROM aws_price_rate WHERE service = 'AmazonCloudWatch'")
    got = (
        await client.get(paths(w, group_of(owner_sql, w))["cloudwatch"], headers=w.headers)
    ).json()
    assert got["firstBuildMetrics"] > 0
    assert (got["ratePer1000Usd"], got["firstBuildUsd"], got["monthUsd"], got["priceDate"]) == (
        None,
        None,
        None,
        None,
    )
    assert got["couldntPrice"] == "no AmazonCloudWatch prices for us-east-1"


async def test_accept_admin_only(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch
) -> None:
    w = await profiled_workspace(client, login, owner_sql, monkeypatch)
    p = paths(w, group_of(owner_sql, w))
    rate_row(owner_sql)
    try:
        for role in ("viewer", "member"):
            headers = await as_role(client, login, owner_sql, w.tenant, role)
            assert (await client.get(p["cloudwatch"], headers=headers)).status_code == 200
            assert (await client.post(p["accept"], headers=headers)).status_code == 403
        r = await client.post(p["accept"], headers=w.headers)
        assert r.status_code == 200, r.text
        got = r.json()
        assert got["accepted"] is True and got["acceptedAt"]
        [(accepted_at, by)] = owner_sql(
            "SELECT cw_accepted_at, cw_accepted_by FROM cloud_connection WHERE id = %s",
            w.connection,
        )
        assert accepted_at is not None and by is not None
        [(cap,)] = owner_sql(
            "SELECT cap_metrics FROM map_cw_budget WHERE connection_id = %s", w.connection
        )
        assert cap == got["capMetrics"]
        audits = owner_sql(
            "SELECT action, target_id, after FROM audit_log WHERE tenant_id = %s "
            "AND action = 'costmap.cloudwatch_accepted'",
            w.tenant,
        )
        assert len(audits) == 1 and audits[0][1] == w.connection
        assert audits[0][2]["monthUsd"] == got["monthUsd"]
        # Twice: nothing changes, nothing is audited again.
        assert (await client.post(p["accept"], headers=w.headers)).json() == got
        assert (
            len(
                owner_sql(
                    "SELECT 1 FROM audit_log WHERE tenant_id = %s "
                    "AND action = 'costmap.cloudwatch_accepted'",
                    w.tenant,
                )
            )
            == 1
        )
    finally:
        clear(owner_sql, w)


async def test_limit_only_raises(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch
) -> None:
    w = await profiled_workspace(client, login, owner_sql, monkeypatch)
    p = paths(w, group_of(owner_sql, w))
    r = await client.put(p["limit"], headers=w.headers, json={"capMetrics": 5000})
    assert r.status_code == 409  # not accepted yet
    rate_row(owner_sql)
    try:
        assert (await client.post(p["accept"], headers=w.headers)).status_code == 200
    finally:
        clear(owner_sql, w)
    cap = (await client.get(p["cloudwatch"], headers=w.headers)).json()
    current, monthly = cap["capMetrics"], cap["monthlyMetrics"]
    headers = await as_role(client, login, owner_sql, w.tenant, "member")
    r = await client.put(p["limit"], headers=headers, json={"capMetrics": current + 1000})
    assert r.status_code == 403
    for bad in (current, current - 1):
        r = await client.put(p["limit"], headers=w.headers, json={"capMetrics": bad})
        assert r.status_code == 422 and r.json()["title"] == "The limit can only be raised."
    top = 10 * max(monthly, profile_jobs.MIN_CAP)
    r = await client.put(p["limit"], headers=w.headers, json={"capMetrics": top + 1})
    assert r.status_code == 422
    r = await client.put(p["limit"], headers=w.headers, json={"capMetrics": current, "x": 1})
    assert r.status_code == 422  # unknown fields are refused
    owner_sql("UPDATE map_cw_budget SET paused_at = now() WHERE connection_id = %s", w.connection)
    r = await client.put(p["limit"], headers=w.headers, json={"capMetrics": top})
    assert r.status_code == 200, r.text
    assert r.json()["capMetrics"] == top
    [(stored, paused)] = owner_sql(
        "SELECT cap_metrics, paused_at FROM map_cw_budget WHERE connection_id = %s", w.connection
    )
    assert stored == top and paused is None  # raising the limit resumes the month
    [(before, after)] = owner_sql(
        "SELECT before, after FROM audit_log WHERE tenant_id = %s "
        "AND action = 'costmap.cloudwatch_limit_raised'",
        w.tenant,
    )
    assert before == {"capMetrics": current} and after["capMetrics"] == top


async def test_accept_refused_without_a_price(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch
) -> None:
    """Review I5: the opt-in is consent to a shown charge (Q14), so with no charge to show it
    cannot be accepted: 409, nothing recorded."""
    w = await profiled_workspace(client, login, owner_sql, monkeypatch)
    p = paths(w, group_of(owner_sql, w))
    owner_sql("DELETE FROM aws_price_rate WHERE service = 'AmazonCloudWatch'")

    def nothing_recorded() -> None:
        [(accepted_at,)] = owner_sql(
            "SELECT cw_accepted_at FROM cloud_connection WHERE id = %s", w.connection
        )
        assert accepted_at is None
        assert owner_sql("SELECT 1 FROM map_cw_budget WHERE connection_id = %s", w.connection) == []
        assert (
            owner_sql(
                "SELECT 1 FROM audit_log WHERE tenant_id = %s "
                "AND action = 'costmap.cloudwatch_accepted'",
                w.tenant,
            )
            == []
        )

    r = await client.post(p["accept"], headers=w.headers)  # the rate card has no price
    assert r.status_code == 409
    assert r.json()["title"] == (
        "The CloudWatch price could not be read, so this can't be turned on yet: "
        "no AmazonCloudWatch prices for us-east-1"
    )
    nothing_recorded()
    # A reason-less estimate with no monthly charge is refused the same way.
    real = profile_jobs.estimate

    async def unpriced(*args: Any, **kwargs: Any) -> profile_jobs.Estimate:
        e = await real(*args, **kwargs)
        return profile_jobs.Estimate(
            first_build_metrics=e.first_build_metrics,
            monthly_metrics=e.monthly_metrics,
            cap_metrics=e.cap_metrics,
            rate_per_1000_usd=Decimal("0.01"),
            first_build_usd=Decimal("0.01"),
            month_usd=None,
            price_date=None,
            couldnt_price=None,
        )

    monkeypatch.setattr(profile_jobs, "estimate", unpriced)
    r = await client.post(p["accept"], headers=w.headers)
    assert r.status_code == 409
    assert (
        r.json()["title"]
        == "The CloudWatch price could not be read, so this can't be turned on yet."
    )
    nothing_recorded()


async def test_two_admins_accepting_at_once_audit_once(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch
) -> None:
    """Review M3: the second of two accepts that both saw "not accepted" changes nothing and
    audits nothing; only the accept whose UPDATE took the row is recorded."""
    from cloudoptics.costmap import deploy_routes

    w = await profiled_workspace(client, login, owner_sql, monkeypatch)
    p = paths(w, group_of(owner_sql, w))
    rate_row(owner_sql)
    real = deploy_routes._opt_in
    seen = {"n": 0}

    async def raced(*args: Any, **kwargs: Any) -> Any:
        shown = await real(*args, **kwargs)
        seen["n"] += 1
        if seen["n"] == 1:  # another admin's accept commits between our read and our write
            owner_sql(
                "UPDATE cloud_connection SET cw_accepted_at = now() WHERE id = %s", w.connection
            )
        return shown

    monkeypatch.setattr(deploy_routes, "_opt_in", raced)
    try:
        r = await client.post(p["accept"], headers=w.headers)
        assert r.status_code == 200, r.text
        assert r.json()["accepted"] is True
        audits = owner_sql(
            "SELECT 1 FROM audit_log WHERE tenant_id = %s "
            "AND action = 'costmap.cloudwatch_accepted'",
            w.tenant,
        )
        assert audits == []
        [(by,)] = owner_sql(
            "SELECT cw_accepted_by FROM cloud_connection WHERE id = %s", w.connection
        )
        assert by is None  # the other accept's row, untouched
    finally:
        clear(owner_sql, w)


async def test_cross_tenant_routes_404(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch
) -> None:
    w = await profiled_workspace(client, login, owner_sql, monkeypatch)
    group = group_of(owner_sql, w)
    tenant_b, _, headers_b = await connected(client, login, owner_sql)
    monkeypatch.setattr(get_settings(), "costmap_deploy_workspaces", f"{w.tenant},{tenant_b}")
    b = W(tenant_b, w.connection, headers_b, w.snapshot)
    for method, path in (
        ("GET", paths(b, group)["profile"]),
        ("GET", paths(b, group)["cloudwatch"]),
        ("POST", paths(b, group)["accept"]),
        ("GET", paths(w, group)["profile"]),  # B's user on A's workspace
    ):
        r = await client.request(method, path, headers=headers_b)
        assert r.status_code == 404, (method, path)
    r = await client.put(paths(b, group)["limit"], headers=headers_b, json={"capMetrics": 9000})
    assert r.status_code == 404
    assert owner_sql("SELECT cw_accepted_at FROM cloud_connection WHERE id = %s", w.connection) == [
        (None,)
    ]


async def test_profile_before_any_run(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch
) -> None:
    w = await profiled_workspace(client, login, owner_sql, monkeypatch)
    r = await client.get(paths(w, group_of(owner_sql, w))["profile"], headers=w.headers)
    assert r.status_code == 200, r.text
    assert r.json() == {
        "workloads": [],
        "cloudwatch": {"monthUsd": None, "metricsThisMonth": 0, "capMetrics": 0, "paused": False},
    }


def _write(name: str, value: Any, ids: dict[str, str]) -> None:
    path = WEB_FIXTURES / name
    path.write_text(json.dumps(stable(value, ids), indent=2, sort_keys=True) + "\n", "utf-8")
    assert json.loads(path.read_text(encoding="utf-8"))


@pytest.mark.usefixtures("cw")
async def test_response_captures_written(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch
) -> None:
    """The real Task 8 responses, for the web's types (deploy.ts) and screens."""
    w = await profiled_workspace(client, login, owner_sql, monkeypatch)
    group = group_of(owner_sql, w)
    p = paths(w, group)
    rate_row(owner_sql)
    # The same capture on every run: the month and the run are fixed at DAY1.
    monkeypatch.setattr(profile_jobs, "today", lambda: DAY1.date())
    try:
        opt_in = (await client.get(p["cloudwatch"], headers=w.headers)).json()
        accept(owner_sql, w, cap=opt_in["capMetrics"])
        status = await profile_jobs.profile_connection(
            uuid.UUID(w.tenant), uuid.UUID(w.connection), now=DAY1
        )
        assert status == "built"
        r = await client.get(p["profile"], headers=w.headers)
        assert r.status_code == 200, r.text
        view = r.json()
        assert view["workloads"] and view["cloudwatch"]["metricsThisMonth"] > 0
        web = next(x for x in view["workloads"] if x["kind"] == "asg")
        assert web["features"]["weekly"] is not None and len(web["features"]["weekly"]) == 168
        assert set(web["tierDates"]) == {"H", "D", "F"}
        assert web["historyDays"] >= 28 and not web["overLimit"]
        ids: dict[str, str] = {}
        _write("deploy.profile.json", view, ids)
        accepted = (await client.get(p["cloudwatch"], headers=w.headers)).json()
        assert accepted["accepted"] is True
        _write("deploy.cloudwatch.json", opt_in, ids)
    finally:
        clear(owner_sql, w)
