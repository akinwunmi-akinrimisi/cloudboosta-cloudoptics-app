"""The deployment advice read routes (plan Task 27; ADR-024 §10, S47, X5, AC2).

Moves, options, one option, its break-even and the report, all from the application's latest
ready report, behind the Cloudboosta review gate: a recommended option that needs review shows
no number, plan or narrative until approved under its current decision key. Reports here are
written by the report job's own steps (``save_report``, ``sync_report``, the template wording)
from a planner plan, so the routes read what a real report stores.

The captures ``apps/web/src/api/__fixtures__/deploy.{moves,options,optiondetail,breakeven,
report}.json`` are written here from real responses.
"""

from __future__ import annotations

import json
import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import ROUND_HALF_EVEN, Decimal
from typing import Any

from httpx import AsyncClient
from sqlalchemy import text
from test_costmap_routes import as_role
from test_cur_rates import add_rates
from test_deploy_plan import plan_of, two_workloads
from test_deploy_report_job import profiled, report
from test_deploy_routes_done import _write
from test_deploy_traffic_range import LAST, hourly, measure
from test_identity import create_tenant
from test_profile_job import DAY1, clear, cw

from cloudoptics.costmap import deploy_jobs
from cloudoptics.costmap.deploy.draws import PROFILE_OUTDATED_OVER_LIMIT
from cloudoptics.costmap.deploy.plan import Plan, WorkloadPlan, canonical
from cloudoptics.costmap.deploy.replatform import OptionEval
from cloudoptics.costmap.deploy.traffic import HISTORY
from cloudoptics.costmap.deploy.types import DeployContext
from cloudoptics.costmap.deploy_jobs import ReportRows
from cloudoptics.costmap.deploy_reviews import sync_report
from cloudoptics.costmap.deploy_views import (
    RangeOut,
    ReportView,
    Stored,
    couldnt_rows,
    report_view,
    show_range,
    stored_pack,
    traffic_range12w,
)
from cloudoptics.costmap.report.copy import (
    RANGE12W_WHY,
    RANGE_LEGEND,
    fmt_money,
    fmt_payback,
    fmt_range_parts,
)
from cloudoptics.costmap.report.narrative import write_narrative
from cloudoptics.fx import shown as fx_shown
from cloudoptics.platform.db import get_sessionmaker, scope
from cloudoptics.platform.settings import get_settings

__all__ = ["cw"]  # the CloudWatch fixture, used by name

NOT_AVAILABLE = {"detail": "Not available for this workspace."}
FARGATE = ("ecs_fargate", "x86_64")
LAMBDA = ("lambda_event", "x86_64")


def path(tenant: str, group: str, rest: str = "") -> str:
    return f"/v1/tenants/{tenant}/map/applications/{group}{rest}"


def option_of(plan: Plan, option: tuple[str, str]) -> OptionEval:
    return next(e for w in plan.workloads for e in w.options if (e.option_id, e.variant) == option)


def recommend(plan: Plan, option: tuple[str, str]) -> Plan:
    """``plan`` with ``option`` the one recommended option (needing review) and every other
    recommended option listed, as the ranking would leave it."""

    def one(e: OptionEval) -> OptionEval:
        if (e.option_id, e.variant) == option:
            return replace(e, status="recommended", reason_key=None, review_needed=True)
        if e.status == "recommended":
            return replace(e, status="listed", reason_key="lower_ranked", review_needed=False)
        return e

    return replace(
        plan,
        workloads=tuple(
            replace(wp, options=tuple(one(e) for e in wp.options)) for wp in plan.workloads
        ),
    )


def reviews_off(plan: Plan) -> Plan:
    """The plan as made with review off: nothing needs review (``rank.recommend``)."""
    return replace(
        plan,
        workloads=tuple(
            replace(wp, options=tuple(replace(e, review_needed=False) for e in wp.options))
            for wp in plan.workloads
        ),
    )


SNAPSHOT = text("SELECT snapshot_id FROM map_report WHERE group_id = :g LIMIT 1")


async def write_report(
    tenant: str,
    group: str,
    plan: Plan,
    contexts: list[DeployContext],
    *,
    at: datetime,
    review_on: bool = True,
) -> uuid.UUID:
    """A ready report of ``plan``, written by the report job's own steps (save, reviews and
    pack, template wording) in one scoped transaction."""
    t, g, rid = uuid.UUID(tenant), uuid.UUID(group), uuid.uuid4()
    options, moves = deploy_jobs.plan_rows(plan, ())
    async with get_sessionmaker()() as db, db.begin():
        await scope(db, tenant_id=t)
        snapshot = (await db.execute(SNAPSHOT, {"g": g})).scalar_one()
        await db.execute(
            deploy_jobs.INSERT_REPORT,
            {"id": rid, "t": t, "g": g, "s": snapshot, "at": at, "by": None},
        )
        await deploy_jobs.save_report(
            db,
            ReportRows(
                report_id=rid,
                tenant_id=t,
                group_id=g,
                catalogue_version="test",
                options_version=str(plan.method["options"]),
                vetoes_version=str(plan.method["vetoes"]),
                moves_version=str(plan.method["moves"]),
                price_list={},
                metrics_window=(None, None),
                answers={},
                profile_ids=(),
                facts_hash=bytes(32),
                gate={"status": plan.gate.status},
                plan=canonical(plan),
                options=options,
                moves=moves,
            ),
        )
        synced = await sync_report(
            db,
            tenant_id=t,
            group_id=g,
            report_id=rid,
            facts_hash=bytes(32),
            plan=plan,
            contexts=contexts,
            workloads=[c.workload for c in contexts],
            nodes={},
            review_on=review_on,
            at=at,
        )
        wording = await write_narrative(
            synced.pack, settings=get_settings(), tenant_enabled=False, names={}
        )
        await deploy_jobs._store_narrative(db, rid, wording)
    return rid


async def app_with_report(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, plan: Plan | None = None
) -> tuple[Any, str, list[DeployContext], Plan]:
    """A profiled workspace with deployment advice on, one confirmed application, and a ready
    report recommending ECS on Fargate (M24) for its web service, pending review."""
    w, group = await profiled(client, login, owner_sql, monkeypatch)
    assert await report(w, group) == "ready"
    contexts = two_workloads()
    plan = plan or recommend(plan_of(contexts), FARGATE)
    await write_report(w.tenant, group, plan, contexts, at=DAY1 + timedelta(hours=1))
    return w, group, contexts, plan


def web_workload(plan: Plan) -> str:
    return option_of(plan, FARGATE).workload_id


def approve_all(owner_sql, group: str) -> None:  # type: ignore[no-untyped-def]
    owner_sql("UPDATE map_review SET status = 'approved' WHERE group_id = %s", group)


def row_of(body: dict[str, Any], workload: str, option: tuple[str, str]) -> dict[str, Any]:
    [w] = [w for w in body["workloads"] if w["workloadId"] == workload]
    return next(o for o in w["options"] if (o["optionId"], o["variant"]) == option)


def figures(e: OptionEval) -> set[str]:
    """Every figure of an option as the report could write it, and as stored."""
    out: set[str] = set()
    for r in (e.saving, e.one_off):
        if r is not None:
            out |= set(fmt_range_parts(r))
            out |= {str(r.p10), str(r.p50), str(r.p90)}
    for x in (e.list_month_usd, e.effective_month_usd):
        if x is not None:
            out |= {fmt_money(x), str(x)}
    if e.payback is not None:
        out.add(fmt_payback(e.payback))
    return out


def assert_no_figures(report: dict[str, Any], e: OptionEval) -> None:
    """No figure of ``e`` anywhere in the report's answer (every section, legend and all)."""
    whole = json.dumps(report)
    found = sorted(f for f in figures(e) if f in whole)
    assert not found, found


NUMBERS = (
    "listMonthUsd",
    "effectiveMonthUsd",
    "saving",
    "oneOff",
    "payback",
    "effortDays",
    "confidence",
    "reason",
)


# --- Options and the review gate ---------------------------------------------------------------


async def test_options_lists_known_options_with_reasons(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, cw
) -> None:
    w, group, _, plan = await app_with_report(client, login, owner_sql, monkeypatch)
    try:
        viewer = await as_role(client, login, owner_sql, w.tenant, "viewer")
        r = await client.get(path(w.tenant, group, "/options"), headers=viewer)
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["known"] and all(k["title"] and k["whyNot"] for k in body["known"])
        # Every option of the plan is a row, keyed by its plan item id.
        rows = [o for wl in body["workloads"] for o in wl["options"]]
        assert len(rows) == sum(len(wp.options) for wp in plan.workloads)
        lam = row_of(body, web_workload(plan), LAMBDA)
        assert lam["itemId"] == "lambda_event/x86_64" and lam["status"] == "listed"
        assert lam["reason"] == "Another way of running this app saves more for the effort."
        assert lam["saving"] is not None and lam["review"] is None
        assert body["gate"]["status"] == "passed" and body["gate"]["epsPct"] == "2.0"
    finally:
        clear(owner_sql, w)


async def test_pending_recommendation_hides_numbers_and_narrative(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, cw
) -> None:
    w, group, _, plan = await app_with_report(client, login, owner_sql, monkeypatch)
    try:
        body = (await client.get(path(w.tenant, group, "/options"), headers=w.headers)).json()
        row = row_of(body, web_workload(plan), FARGATE)
        assert (row["status"], row["review"], row["itemId"]) == (
            "recommended",
            "pending",
            "ecs_fargate/x86_64",
        )
        assert all(row[k] is None for k in NUMBERS), row
        assert row["beforeYouMove"] == []
        # The report names it as being checked, with no number and no why: section.
        rep = (await client.get(path(w.tenant, group, "/report"), headers=w.headers)).json()
        assert "being checked by Cloudboosta" in rep["sections"]["otherWays"]
        assert_no_figures(rep, option_of(plan, FARGATE))
    finally:
        clear(owner_sql, w)


async def test_approved_recommendation_shows_reviewed(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, cw
) -> None:
    w, group, contexts, plan = await app_with_report(client, login, owner_sql, monkeypatch)
    try:
        approve_all(owner_sql, group)
        await write_report(w.tenant, group, plan, contexts, at=DAY1 + timedelta(hours=2))
        body = (await client.get(path(w.tenant, group, "/options"), headers=w.headers)).json()
        row = row_of(body, web_workload(plan), FARGATE)
        assert (row["status"], row["review"]) == ("recommended", "approved")
        fargate = option_of(plan, FARGATE)
        assert fargate.saving is not None
        assert row["saving"]["p50"] == f"{fargate.saving.p50}"
        rep = (await client.get(path(w.tenant, group, "/report"), headers=w.headers)).json()
        assert "being checked" not in rep["sections"]["otherWays"]
        assert "We recommend moving" in rep["sections"]["otherWays"]
    finally:
        clear(owner_sql, w)


async def test_review_off_shows_everything(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, cw
) -> None:
    """The gate is the report's (the setting is read when the report is made): a report made
    with review off shows every recommendation; one made with it on stays gated until then."""
    w, group, contexts, gated = await app_with_report(client, login, owner_sql, monkeypatch)
    try:
        monkeypatch.setattr(get_settings(), "costmap_deploy_review", False)
        body = (await client.get(path(w.tenant, group, "/options"), headers=w.headers)).json()
        assert row_of(body, web_workload(gated), FARGATE)["review"] == "pending"
        # The next report is made with review off: nothing needs review.
        plan = reviews_off(gated)
        await write_report(
            w.tenant, group, plan, contexts, at=DAY1 + timedelta(hours=2), review_on=False
        )
        body = (await client.get(path(w.tenant, group, "/options"), headers=w.headers)).json()
        row = row_of(body, web_workload(plan), FARGATE)
        assert (row["status"], row["review"]) == ("recommended", None)
        assert row["saving"] is not None
        # No review is queued by it (the first report's stays as it was).
        assert owner_sql("SELECT count(*) FROM map_review WHERE group_id = %s", group) == [(1,)]
        r = await client.get(
            path(w.tenant, group, f"/options/{web_workload(plan)}/ecs_fargate/break-even"),
            headers=w.headers,
        )
        assert r.status_code == 200
    finally:
        clear(owner_sql, w)


async def test_review_turned_on_hides_a_report_made_with_it_off(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, cw
) -> None:
    """#192 review: the gate fails closed. A report made with review off shows its
    recommendations; once review is on, they hide at once (list, detail, break-even and the
    whole report), before any report is made again."""
    w, group, contexts, gated = await app_with_report(client, login, owner_sql, monkeypatch)
    try:
        monkeypatch.setattr(get_settings(), "costmap_deploy_review", False)
        plan = reviews_off(gated)
        await write_report(
            w.tenant, group, plan, contexts, at=DAY1 + timedelta(hours=2), review_on=False
        )
        wl, e = web_workload(plan), option_of(plan, FARGATE)
        detail = path(w.tenant, group, f"/options/{wl}/ecs_fargate?variant=x86_64")
        breakeven = path(w.tenant, group, f"/options/{wl}/ecs_fargate/break-even")
        body = (await client.get(path(w.tenant, group, "/options"), headers=w.headers)).json()
        assert row_of(body, wl, FARGATE)["saving"] is not None
        # Claude's stored summary quotes the option's figures (valid when it was written).
        said = "Moving the web service saves " + "; ".join(sorted(figures(e))) + "."
        owner_sql(
            "UPDATE map_report SET narrative = %s::jsonb, narrative_source = %s::jsonb "
            "WHERE id = (SELECT id FROM map_report WHERE group_id = %s AND status = 'ready' "
            "ORDER BY created_at DESC LIMIT 1)",
            json.dumps({"summary": said}),
            json.dumps({"summary": "llm"}),
            group,
        )
        rep = (await client.get(path(w.tenant, group, "/report"), headers=w.headers)).json()
        assert rep["sections"]["summary"] == said
        assert any(s.startswith("why:") for s in rep["narrativeSource"])
        # Review on: hidden at once.
        monkeypatch.setattr(get_settings(), "costmap_deploy_review", True)
        body = (await client.get(path(w.tenant, group, "/options"), headers=w.headers)).json()
        row = row_of(body, wl, FARGATE)
        assert row["review"] == "pending"
        assert all(row[k] is None for k in NUMBERS), row
        assert (await client.get(detail, headers=w.headers)).status_code == 404
        assert (await client.get(breakeven, headers=w.headers)).status_code == 404
        rep = (await client.get(path(w.tenant, group, "/report"), headers=w.headers)).json()
        assert_no_figures(rep, e)
        assert "being checked by Cloudboosta" in rep["sections"]["otherWays"]
        # The stored summary quoted it: the summary is template text from the gated pack.
        assert rep["narrativeSource"]["summary"] == "template"
        assert not any(s.startswith("why:") for s in rep["narrativeSource"])
    finally:
        clear(owner_sql, w)


async def test_row_without_a_stored_review_stays_hidden(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, cw
) -> None:
    """A row needing review with no stored ``review`` (a report from before 0074) is never
    shown as approved, whatever the setting is now."""
    w, group, _, plan = await app_with_report(client, login, owner_sql, monkeypatch)
    try:
        owner_sql(
            "UPDATE map_option_eval SET review = NULL WHERE option_id = 'ecs_fargate' "
            "AND variant = 'x86_64' AND report_id = (SELECT id FROM map_report "
            "WHERE group_id = %s AND status = 'ready' ORDER BY created_at DESC LIMIT 1)",
            group,
        )
        wl = web_workload(plan)
        breakeven = path(w.tenant, group, f"/options/{wl}/ecs_fargate/break-even")
        for review_on in (True, False):
            monkeypatch.setattr(get_settings(), "costmap_deploy_review", review_on)
            body = (await client.get(path(w.tenant, group, "/options"), headers=w.headers)).json()
            row = row_of(body, wl, FARGATE)
            assert row["review"] == "pending", review_on
            assert all(row[k] is None for k in NUMBERS), row
            assert (await client.get(breakeven, headers=w.headers)).status_code == 404
    finally:
        clear(owner_sql, w)


async def test_option_detail_has_ac2_fields(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, cw
) -> None:
    w, group, contexts, plan = await app_with_report(client, login, owner_sql, monkeypatch)
    try:
        approve_all(owner_sql, group)
        await write_report(w.tenant, group, plan, contexts, at=DAY1 + timedelta(hours=2))
        wl = web_workload(plan)
        r = await client.get(
            path(w.tenant, group, f"/options/{wl}/ecs_fargate?variant=x86_64"), headers=w.headers
        )
        assert r.status_code == 200, r.text
        d = r.json()
        assert d["moveId"] == "M24" and d["row"]["review"] == "approved"
        assert [p["pillar"] for p in d["pillars"]] == [
            "Operational excellence",
            "Security",
            "Reliability",
            "Performance efficiency",
            "Cost optimisation",
            "Sustainability",
        ]
        assert all(p["reason"] and p["effect"] in ("better", "same", "worse") for p in d["pillars"])
        assert {x["id"] for x in d["waIds"]} == {"PERF02-BP01", "COST05-BP03", "COST06-BP01"}
        assert all(x["url"].startswith("https://docs.aws.amazon.com/") for x in d["waIds"])
        assert d["steps"] and d["rollback"] and d["sources"]
        for s in d["sources"]:
            assert s["readOn"][:4] == "2026" and s["url"].startswith("https://"), s
        assert d["beforeYouMove"] == list(option_of(plan, FARGATE).before_you_move)
        assert d["migration"]["dualRunDays"] == [2.0, 7.0]
        _write("deploy.optiondetail.json", d, {})
    finally:
        clear(owner_sql, w)


async def test_option_detail_404_for_pending(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, cw
) -> None:
    w, group, _, plan = await app_with_report(client, login, owner_sql, monkeypatch)
    try:
        wl = web_workload(plan)
        for rest in (f"/options/{wl}/ecs_fargate", f"/options/{wl}/ecs_fargate?variant=x86_64"):
            r = await client.get(path(w.tenant, group, rest), headers=w.headers)
            assert r.status_code == 404, rest
        # A listed option of the same workload is shown.
        listed = path(w.tenant, group, f"/options/{wl}/lambda_event")
        r = await client.get(listed, headers=w.headers)
        assert r.status_code == 200
    finally:
        clear(owner_sql, w)


async def test_break_even_404_for_pending(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, cw
) -> None:
    w, group, contexts, plan = await app_with_report(client, login, owner_sql, monkeypatch)
    try:
        wl = web_workload(plan)
        be = path(w.tenant, group, f"/options/{wl}/ecs_fargate/break-even")
        assert (await client.get(be, headers=w.headers)).status_code == 404
        approve_all(owner_sql, group)
        # PRD 3d-4: the web workload's last 12 weeks, worked out by the report's own function
        # (two weeks at 1.3 times today's traffic, then one at 0.6, then today's); the other
        # workload has too little history, so null with why.
        busy_until = LAST - timedelta(days=69)  # 22 Sep
        ranged = measure(
            hourly(
                120,
                lambda d: 1.3 if d < busy_until else 0.6 if d < busy_until + timedelta(7) else 1.0,
            )
        )
        assert (ranged.lo, ranged.hi, ranged.reason) == (0.6, 1.3, None)
        short = measure(hourly(20))
        assert (short.lo, short.reason) == (None, HISTORY)
        plan = replace(
            plan,
            workloads=tuple(
                replace(wp, traffic_range=ranged if wp.workload_id == wl else short)
                for wp in plan.workloads
            ),
        )
        await write_report(w.tenant, group, plan, contexts, at=DAY1 + timedelta(hours=2))
        r = await client.get(be, headers=w.headers)
        assert r.status_code == 200, r.text
        body = r.json()
        curve = option_of(plan, FARGATE).break_even
        assert curve is not None
        assert len(body["points"]) == len(curve.curve) and body["today"] == 1
        assert [c["k"] for c in body["crossings"]] == [float(f"{c.k:.9g}") for c in curve.crossings]
        assert (body["range12w"], body["range12wWeeks"], body["range12wWhy"]) == (
            [0.6, 1.3],
            12,
            None,
        )
        _write("deploy.breakeven.json", body, {})
    finally:
        clear(owner_sql, w)


def test_3d_4_break_even_shows_the_asked_workloads_own_range() -> None:
    """PRD 3d-4 (review S3, R1): the break-even view serves the asked workload's stored range,
    never another's, even when another workload comes first in the report; a range the report
    could not work out is null with why, and a report from before the range is null alone.
    Figures go out to 3 significant figures. The weeks the range covers (review S4) are the
    whole weeks from the first whole day read to the window's last day, at most 12; a range
    with no first day read is not shown, since what it covers can't be said."""

    def wp(workload: str, r: dict[str, Any] | None) -> dict[str, Any]:
        return {"workload_id": workload, "options": [], "traffic_range": r}

    def ranged(lo: str, hi: str, since: str | None = "2026-09-07") -> dict[str, Any]:
        r = {"lo": lo, "hi": hi, "reason": None, "first_day": "2026-09-07"}
        return {**r, "last_day": "2026-11-29", **({"from_day": since} if since else {})}

    stored = Stored(
        report_id="r1",
        created_at=DAY1,
        plan={
            "workloads": [
                wp("wA", ranged("0.5", "2")),
                wp("wB", {"lo": None, "hi": None, "reason": HISTORY}),
                wp("wC", None),
                wp("wD", ranged("0.123456", "1.98765", "2026-10-26")),  # 35 days
                wp("wF", ranged("0.000412", "1")),
                wp("wG", ranged("0.5", "2", None)),
            ]
        },
        reviews={},
        labels={},
    )
    assert traffic_range12w(stored, "wA") == ((0.5, 2.0), 12, None)
    assert traffic_range12w(stored, "wB") == (None, None, RANGE12W_WHY[HISTORY])
    assert traffic_range12w(stored, "wC") == (None, None, None)
    # 3 significant figures, over the 5 whole weeks read (review S4).
    assert traffic_range12w(stored, "wD") == ((0.123, 1.99), 5, None)
    assert traffic_range12w(stored, "wE") == (None, None, None)
    # A tiny level stays above zero (review N5): the page says "under 0.01", never "0".
    assert traffic_range12w(stored, "wF") == ((0.000412, 1.0), 12, None)
    assert traffic_range12w(stored, "wG") == (None, None, None)


async def test_workload_not_in_report_404(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, cw
) -> None:
    w, group, _, _ = await app_with_report(client, login, owner_sql, monkeypatch)
    try:
        for rest in (
            "/options/w-0000000000000000/lambda_event",
            "/options/x/lambda_event/break-even",
        ):
            r = await client.get(path(w.tenant, group, rest), headers=w.headers)
            assert (r.status_code, r.json()["title"]) == (404, "Workload not found"), rest
        r = await client.get(path(w.tenant, str(uuid.uuid4()), "/options"), headers=w.headers)
        assert r.status_code == 404
    finally:
        clear(owner_sql, w)


async def test_option_not_in_report_404(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, cw
) -> None:
    w, group, _, plan = await app_with_report(client, login, owner_sql, monkeypatch)
    try:
        wl = web_workload(plan)
        for rest in (
            f"/options/{wl}/app_runner",
            f"/options/{wl}/lambda_event?variant=graviton9",
            f"/options/{wl}/app_runner/break-even",
        ):
            r = await client.get(path(w.tenant, group, rest), headers=w.headers)
            assert (r.status_code, r.json()["title"]) == (404, "Option not found"), rest
    finally:
        clear(owner_sql, w)


# --- Moves -------------------------------------------------------------------------------------


async def test_moves_totals_from_api_total_range(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, cw
) -> None:
    w, group, _, plan = await app_with_report(client, login, owner_sql, monkeypatch)
    try:
        r = await client.get(path(w.tenant, group, "/moves"), headers=w.headers)
        assert r.status_code == 200, r.text
        body = r.json()
        assert plan.tune_saving_total is not None and plan.after_tune_total is not None
        # A USD reader's ranges as shown: each rounded once to cents (review round 2, item 2).
        shown = body["totals"]["tuneSaving"]["shown"]
        assert shown["currency"] == "USD" and not shown["noRate"]
        assert shown["p50"] == f"{round(plan.tune_saving_total.p50, 2):.2f}"
        assert body["totals"]["presentMonthShown"]["amount"] == f"{plan.present_month_usd:.2f}"
        usd_only = {
            k: {kk: vv for kk, vv in v.items() if kk != "shown"} if isinstance(v, dict) else v
            for k, v in body["totals"].items()
            if not k.endswith("Shown")
        }
        assert usd_only == {
            "tuneSaving": {
                "p10": f"{plan.tune_saving_total.p10}",
                "p50": f"{plan.tune_saving_total.p50}",
                "p90": f"{plan.tune_saving_total.p90}",
            },
            "presentMonthUsd": f"{plan.present_month_usd}",
            "afterTune": {
                "p10": f"{plan.after_tune_total.p10}",
                "p50": f"{plan.after_tune_total.p50}",
                "p90": f"{plan.after_tune_total.p90}",
            },
        }
        cards = [m for wl in body["workloads"] for m in wl["moves"]]
        assert [c["moveId"] for c in cards] == [m.move_id for wp in plan.workloads for m in wp.tune]
        assert all(c["itemId"] == c["moveId"] for c in cards)
        m14 = next(c for c in cards if c["moveId"] == "M14")
        assert m14["status"] == "couldnt_check" and m14["reason"] and m14["waIds"]
        assert m14["iac"] is not None and "<couldn't check>" in m14["iac"]
        assert (m14["done"], m14["requested"]) == (False, False)
        _write("deploy.moves.json", body, {})
    finally:
        clear(owner_sql, w)


def test_cur_ac7_r2_a_shown_range_keeps_low_likely_high_in_order() -> None:
    """Round 2, item 2: each figure of a range is converted and rounded once on its own, and
    the range shown is held so low <= likely <= high, even for a stored range whose low is a
    hair above its likely amount (the page must never print a low above the likely figure)."""
    r = RangeOut(p10=Decimal("10.006"), p50=Decimal("10.004"), p90=Decimal("10.001"))
    shown = show_range(r, fx_shown.USD_SHOWER)
    assert (shown.p10, shown.p50, shown.p90) == ("10.00", "10.00", "10.00")
    ok = show_range(
        RangeOut(p10=Decimal("-30"), p50=Decimal("-12.345"), p90=Decimal("4.005")),
        fx_shown.USD_SHOWER,
    )
    assert (ok.p10, ok.p50, ok.p90, ok.currency) == ("-30.00", "-12.34", "4.00", "USD")


async def test_cur_ac7_r2_moves_ranges_at_todays_rate_in_the_readers_currency(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, cw
) -> None:
    """Review round 2, item 2: the API shows each range at today's rate in the reader's
    currency and basis, rounded once, held P10 <= P50 <= P90; the web only lays it out. The
    web had multiplied by the cost map's period rate, which credits could turn negative
    (+$100 at 1500 and -$95 at 1600 made -400: a $50 saving read -NGN 20,000.00)."""
    w, group, _, _ = await app_with_report(client, login, owner_sql, monkeypatch)
    today = datetime.now(UTC).date()
    try:
        add_rates(owner_sql, [("NGN", today, "official", "1600", "manual")])
        r = await client.patch("/v1/me", json={"currency": "NGN"}, headers=w.headers)
        assert r.is_success
        body = (await client.get(path(w.tenant, group, "/moves"), headers=w.headers)).json()
        ranges = [
            c[k] for wl in body["workloads"] for c in wl["moves"] for k in ("saving", "oneOff")
        ]
        ranges = [r for r in ranges if r] + [
            body["totals"]["tuneSaving"],
            body["totals"]["afterTune"],
        ]
        options = (await client.get(path(w.tenant, group, "/options"), headers=w.headers)).json()
        rows = [o for wl in options["workloads"] for o in wl["options"]]
        ranges += [o[k] for o in rows for k in ("saving", "oneOff") if o[k]]
        assert len(ranges) > 3 and any(Decimal(r["p50"]) != 0 for r in ranges)
        for r in ranges:
            s = r["shown"]
            facts = (s["currency"], s["rate"], s["basis"], s["estimated"], s["noRate"])
            assert facts == ("NGN", "1600.000000", "official", False, False)
            for k in ("p10", "p50", "p90"):
                exact = (Decimal(r[k]) * 1600).quantize(Decimal("0.01"), ROUND_HALF_EVEN)
                if k == "p50":
                    assert s[k] == f"{exact}"  # rounded once, never through a float
                assert (Decimal(s[k]) < 0) == (exact < 0) or exact == 0  # no sign flip
            assert Decimal(s["p10"]) <= Decimal(s["p50"]) <= Decimal(s["p90"])
        # No GBP rate today: the ranges stay in USD and say so (fail closed), never GBP 0.
        await client.patch("/v1/me", json={"currency": "GBP"}, headers=w.headers)
        body = (await client.get(path(w.tenant, group, "/moves"), headers=w.headers)).json()
        s = body["totals"]["tuneSaving"]["shown"]
        assert (s["currency"], s["noRate"], s["rate"]) == ("USD", True, None)
        options = (await client.get(path(w.tenant, group, "/options"), headers=w.headers)).json()
        shown_options = [
            o["saving"]["shown"]
            for wl in options["workloads"]
            for o in wl["options"]
            if o["saving"]
        ]
        assert shown_options and all(x["currency"] == "USD" for x in shown_options)
    finally:
        clear(owner_sql, w)


# --- The report --------------------------------------------------------------------------------


async def test_report_rerender_makes_no_model_call(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, cw
) -> None:
    import anthropic
    from pydantic import SecretStr

    w, group, contexts, plan = await app_with_report(client, login, owner_sql, monkeypatch)
    try:
        approve_all(owner_sql, group)
        await write_report(w.tenant, group, plan, contexts, at=DAY1 + timedelta(hours=2))
        # Claude's wording as the report job stored it (validated then): distinct text.
        said = "Wording Claude wrote for this report, stored and never asked for again."
        owner_sql(
            "UPDATE map_report SET narrative = %s::jsonb, narrative_source = %s::jsonb, "
            "model_id = 'claude-opus-5-5' WHERE id = (SELECT id FROM map_report "
            "WHERE group_id = %s AND status = 'ready' ORDER BY created_at DESC LIMIT 1)",
            json.dumps({"summary": said}),
            json.dumps({"summary": "llm"}),
            group,
        )
        made: list[Any] = []

        def no_model(*args: Any, **kwargs: Any) -> Any:
            made.append(kwargs)
            raise AssertionError("re-rendering a report must not call the model")

        # Everything a model call would need is on: the key, the global flag and the opt-in.
        monkeypatch.setattr(anthropic, "AsyncAnthropic", no_model)
        monkeypatch.setattr(get_settings(), "narrative_enabled", True)
        monkeypatch.setattr(get_settings(), "anthropic_api_key", SecretStr("sk-test-not-real"))
        owner_sql("UPDATE tenant SET narrative_enabled = true WHERE id = %s", w.tenant)
        r = await client.get(path(w.tenant, group, "/report"), headers=w.headers)
        assert r.status_code == 200, r.text
        body = r.json()
        assert made == []
        assert body["sections"]["summary"] == said
        assert (body["narrativeSource"]["summary"], body["modelId"]) == (
            "llm",
            "claude-opus-5-5",
        )
    finally:
        clear(owner_sql, w)


NAME_WITH_STOP = "checkout. v2 (blue)"
COULDNT = ("scaling_settings", "workloads_over_limit", "lambda_config", "request_limits")


async def test_report_rows_keep_their_keys_and_legend_is_rows(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, cw
) -> None:
    """PR 10b review: each couldn't-see row carries its stable key (the web matches the live
    row by key, not by wording); the over-limit row is kept, counted from the plan; the legend
    is rows of label and name, so a name with ". " in it stays one name."""
    w, group, contexts, plan = await app_with_report(client, login, owner_sql, monkeypatch)
    try:
        approve_all(owner_sql, group)
        wl = web_workload(plan)
        # The planner's workloads are made up: give the web one's label a node with that name
        # in the application's snapshot (the route reads names from there).
        owner_sql(
            "INSERT INTO map_node (tenant_id, snapshot_id, node_id, kind, native_id, account_id, "
            "name) SELECT w.tenant_id, w.snapshot_id, %s, 'asg', 'asg-checkout', '123456789012', "
            "%s FROM map_workload w WHERE w.group_id = %s LIMIT 1",
            wl,
            NAME_WITH_STOP,
            group,
        )
        over = tuple(
            WorkloadPlan(f"w-over-{i}", (), (), None, PROFILE_OUTDATED_OVER_LIMIT) for i in (1, 2)
        )
        shown = replace(plan, couldnt_see=COULDNT, workloads=plan.workloads + over)
        rid = await write_report(w.tenant, group, shown, contexts, at=DAY1 + timedelta(hours=3))
        body = (await client.get(path(w.tenant, group, "/report"), headers=w.headers)).json()
        assert set(body["sections"]) == {
            "summary",
            "howItRuns",
            "tune",
            "otherWays",
            "couldntSee",
            "appendix",
        }
        assert body["narrativeSource"]["summary"] == "template" and body["modelId"] is None
        rows = body["couldntSee"]
        assert [r["key"] for r in rows] == list(COULDNT)
        assert all(set(r) == {"key", "item"} for r in rows)
        assert rows[1]["item"] == "2 more parts of this application"
        assert body["sections"]["couldntSee"] == "\n".join(r["item"] for r in rows)
        assert body["rangeLegend"] == RANGE_LEGEND
        [(stored,)] = owner_sql("SELECT legend FROM map_report WHERE id = %s", str(rid))
        [label] = [lb for lb, ref in stored if ref == wl]
        assert {"label": label, "name": NAME_WITH_STOP} in body["legend"]
        assert all(set(r) == {"label", "name"} for r in body["legend"])
        assert NAME_WITH_STOP not in json.dumps(body["sections"])
        _write("deploy.report.json", body, {})
        # Real names on: the text says the names, so there is nothing to look up.
        owner_sql("UPDATE tenant SET narrative_real_names = true WHERE id = %s", w.tenant)
        await write_report(w.tenant, group, shown, contexts, at=DAY1 + timedelta(hours=4))
        body = (await client.get(path(w.tenant, group, "/report"), headers=w.headers)).json()
        assert body["legend"] == []
    finally:
        clear(owner_sql, w)


def test_over_limit_row_is_counted_from_the_plan() -> None:
    def plan(*reasons: str | None) -> dict[str, Any]:
        return {
            "couldnt_see": ["workloads_over_limit", "lambda_config"],
            "workloads": [{"workload_id": f"w{i}", "reason_key": r} for i, r in enumerate(reasons)],
        }

    [one, _] = couldnt_rows(plan(PROFILE_OUTDATED_OVER_LIMIT, None))
    assert (one.key, one.item) == ("workloads_over_limit", "1 more part of this application")
    # No over-limit workload in the plan: no number to say, so no row (never "{n}").
    assert [r.key for r in couldnt_rows(plan(None))] == ["lambda_config"]


# Two parts, each with Fargate recommended; the stored why: of the first quotes the second's
# range (as a why: may: the validator checks only that each figure is the pack's).
PA = "P-worker-1-ecs_fargate-x86-64"
PB = "P-worker-2-ecs_fargate-x86-64"
RANGE_B = "$40 to $95 a month, likely $70"


def _pack_item(text: str) -> dict[str, Any]:
    return {
        "kind": "option",
        "item_id": "ecs_fargate/x86_64",
        "option": "ecs_fargate",
        "variant": "x86_64",
        "status": "recommended",
        "title": "Amazon ECS on AWS Fargate",
        "saving_month": {"p10": "$40", "p50": "$70", "p90": "$95", "text": text},
    }


def _two_parts(review_b: str | None, source: str = "llm") -> ReportView:
    """The report of two recommended Fargate options, the first approved, as Claude wrote it
    when both were shown; the second's row review is ``review_b`` now."""
    raw = {
        "facts": {},
        "items": {PA: _pack_item("$10 to $30 a month, likely $20"), PB: _pack_item(RANGE_B)},
        "sections": ["summary", f"why:{PA}", f"why:{PB}"],
        "labels": ["worker 1", "worker 2"],
    }
    pack = stored_pack(raw, [["worker 1", "wA"], ["worker 2", "wB"]], real_names=False)

    def opt(w: str) -> dict[str, Any]:
        return {
            "workload_id": w,
            "option_id": "ecs_fargate",
            "variant": "x86_64",
            "status": "recommended",
            "review_needed": True,
        }

    stored = Stored(
        report_id="r1",
        created_at=DAY1,
        plan={"workloads": [{"workload_id": w, "options": [opt(w)]} for w in ("wA", "wB")]},
        reviews={
            ("wA", "ecs_fargate", "x86_64"): "approved",
            ("wB", "ecs_fargate", "x86_64"): review_b,
        },
        labels={"wA": "worker 1", "wB": "worker 2"},
    )
    why_a = f"[[worker 1]] can run on Fargate [{PA}]. The other part would save {RANGE_B} [{PB}]."
    sections = ("summary", f"why:{PA}", f"why:{PB}")
    return report_view(
        stored=stored,
        pack=pack,
        narrative={"summary": "Two parts can move.", f"why:{PA}": why_a, f"why:{PB}": "B moves."},
        narrative_source=dict.fromkeys(sections, source),
        model_id="claude-opus-5-5",
        wording_note=None,
        names={"wA": "web", "wB": "api"},
    )


def test_stored_wording_drops_whole_when_the_gate_changes_the_pack() -> None:
    """#192 follow-up: when the read-time gate hides anything the stored pack showed, every
    stored section is template text from the gated pack, since any of them may quote what is
    hidden now (a why: may name another part's figures), and the report has no model id."""
    for review_b in ("pending", "rejected", None):
        rep = _two_parts(review_b)
        assert RANGE_B not in rep.model_dump_json(by_alias=True), review_b
        assert set(rep.narrative_source) == {"summary", f"why:{PA}"}, review_b
        assert set(rep.narrative_source.values()) == {"template"}, review_b
        assert rep.model_id is None, review_b
    # Nothing hidden now: the stored wording stands, with its model.
    rep = _two_parts("approved")
    assert RANGE_B in rep.sections.other_ways
    assert set(rep.narrative_source.values()) == {"llm"} and rep.model_id == "claude-opus-5-5"
    # Stored wording that is all template text has no model id either.
    rep = _two_parts("approved", source="template")
    assert set(rep.narrative_source.values()) == {"template"} and rep.model_id is None


async def test_report_without_stored_wording_gets_template_text(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, cw
) -> None:
    w, group, _, _ = await app_with_report(client, login, owner_sql, monkeypatch)
    try:
        owner_sql(
            "UPDATE map_report SET narrative = NULL, narrative_source = NULL WHERE group_id = %s",
            group,
        )
        body = (await client.get(path(w.tenant, group, "/report"), headers=w.headers)).json()
        assert "being checked by Cloudboosta" in body["sections"]["summary"]
        assert "[[" not in body["sections"]["summary"]
    finally:
        clear(owner_sql, w)


async def test_report_run_member_only(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, cw
) -> None:
    queued: list[tuple[uuid.UUID, uuid.UUID]] = []

    async def record(tenant_id: uuid.UUID, group_id: uuid.UUID) -> None:
        queued.append((tenant_id, group_id))

    w, group, _, _ = await app_with_report(client, login, owner_sql, monkeypatch)
    try:
        monkeypatch.setattr(deploy_jobs, "defer_report", record)
        monkeypatch.setattr(get_settings(), "jobs_mode", "queue")
        run = path(w.tenant, group, "/report/run")
        viewer = await as_role(client, login, owner_sql, w.tenant, "viewer")
        assert (await client.post(run, headers=viewer)).status_code == 403
        assert queued == []
        member = await as_role(client, login, owner_sql, w.tenant, "member")
        r = await client.post(run, headers=member)
        assert (r.status_code, r.content) == (202, b"")
        assert queued == [(uuid.UUID(w.tenant), uuid.UUID(group))]
        r = await client.post(path(w.tenant, str(uuid.uuid4()), "/report/run"), headers=member)
        assert r.status_code == 404
    finally:
        clear(owner_sql, w)


async def test_read_routes_404_when_deploy_off_or_other_tenant(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, cw
) -> None:
    w, group, _, plan = await app_with_report(client, login, owner_sql, monkeypatch)
    try:
        wl = web_workload(plan)
        rests = (
            "/moves",
            "/options",
            f"/options/{wl}/lambda_event",
            f"/options/{wl}/lambda_event/break-even",
            "/report",
        )
        # Another workspace's member: the group isn't theirs.
        other = await login()
        mine = await create_tenant(client, other)
        monkeypatch.setattr(get_settings(), "costmap_deploy_workspaces", f"{w.tenant},{mine['id']}")
        for rest in rests:
            r = await client.get(path(mine["id"], group, rest), headers=other)
            assert r.status_code == 404, rest
            r = await client.get(path(w.tenant, group, rest), headers=other)
            assert r.status_code == 404, rest
        monkeypatch.setattr(get_settings(), "costmap_deploy", False)
        for rest in rests:
            r = await client.get(path(w.tenant, group, rest), headers=w.headers)
            assert (r.status_code, r.json()) == (404, NOT_AVAILABLE), rest
    finally:
        clear(owner_sql, w)


async def test_options_capture(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, cw
) -> None:
    """The options capture shows a pending row and listed, blocked and couldn't-price rows."""
    w, group, _, _ = await app_with_report(client, login, owner_sql, monkeypatch)
    try:
        body = (await client.get(path(w.tenant, group, "/options"), headers=w.headers)).json()
        _write("deploy.options.json", body, {})
    finally:
        clear(owner_sql, w)


async def test_options_capture_with_payback(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, cw
) -> None:
    """With a day rate the one-off cost has its effort part, so options pay back in a range of
    months (the planner's P10, P50 and P90, null where too many draws never pay back, and the
    share that never does). The capture ``deploy.options.payback.json`` holds the approved
    Fargate row with its payback, for the screens' capture-parse tests (#192 follow-up)."""
    contexts = [replace(c, day_rate_usd=Decimal(800)) for c in two_workloads()]
    plan = recommend(plan_of(contexts), FARGATE)
    w, group, _, _ = await app_with_report(client, login, owner_sql, monkeypatch, plan)
    try:
        approve_all(owner_sql, group)
        await write_report(w.tenant, group, plan, contexts, at=DAY1 + timedelta(hours=2))
        body = (await client.get(path(w.tenant, group, "/options"), headers=w.headers)).json()
        row = row_of(body, web_workload(plan), FARGATE)
        assert row["review"] == "approved", row
        back = option_of(plan, FARGATE).payback
        assert back is not None and back.p50 is not None
        assert row["payback"] == {
            "p10": None if back.p10 is None else str(back.p10),
            "p50": str(back.p50),
            "p90": None if back.p90 is None else str(back.p90),
            "shareNever": str(back.share_never),
        }
        _write("deploy.options.payback.json", body, {})
    finally:
        clear(owner_sql, w)
