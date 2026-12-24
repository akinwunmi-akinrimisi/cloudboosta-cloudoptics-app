"""Reviews, build requests and the customer pack after a report (plan Task 25, migration 0071).

Approvals are keyed on ``decision_key`` (S47 as amended, review I4): they survive daily profile
and weekly price refreshes and reopen on an answer or catalogue change, or when the saving moves
beyond the threshold. The customer pack shows a recommended option's numbers only once approved
(review I5). The review policies need the staff reviewer scope."""

from __future__ import annotations

import uuid
from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

import psycopg
import pytest
from httpx import AsyncClient
from test_cross_tenant import _in_scope, as_app
from test_deploy_plan import PASS, N, plan_of, two_workloads
from test_deploy_report_job import profiled, report
from test_profile_job import DAY1, clear, cw

from cloudoptics.costmap import deploy_jobs
from cloudoptics.costmap.deploy.draws import PROFILE_OUTDATED
from cloudoptics.costmap.deploy.gate import GateResult, gate
from cloudoptics.costmap.deploy.plan import Plan, decision_key, make_plan
from cloudoptics.costmap.deploy.replatform import OptionEval
from cloudoptics.costmap.deploy.tune import MoveEval
from cloudoptics.costmap.deploy.types import DeployContext, Range
from cloudoptics.costmap.deploy_reviews import Synced, item_id, sync_report
from cloudoptics.costmap.report.labels import LabelMap
from cloudoptics.costmap.report.pack import Pack
from cloudoptics.platform.db import get_sessionmaker, scope

__all__ = ["as_app", "cw"]  # fixtures, used by name

AT = datetime(2026, 12, 23, 9, 0)


def _recommended(plan: Plan) -> OptionEval:
    return next(e for w in plan.workloads for e in w.options if e.status == "recommended")


def _with_option(plan: Plan, e: OptionEval) -> Plan:
    """``plan`` with the option of the same key replaced by ``e``."""
    workloads = tuple(
        replace(
            wp,
            options=tuple(
                e if (o.option_id, o.variant) == (e.option_id, e.variant) else o for o in wp.options
            ),
        )
        if wp.workload_id == e.workload_id
        else wp
        for wp in plan.workloads
    )
    return replace(plan, workloads=workloads)


def _scaled(e: OptionEval, factor: str) -> OptionEval:
    assert e.saving is not None
    f = Decimal(factor)
    return replace(e, saving=Range(e.saving.p10 * f, e.saving.p50 * f, e.saving.p90 * f))


def _without_option(plan: Plan, e: OptionEval) -> Plan:
    """``plan`` without ``e``'s option: the item is really gone."""
    return replace(
        plan,
        workloads=tuple(
            replace(
                wp,
                options=tuple(
                    o for o in wp.options if (o.option_id, o.variant) != (e.option_id, e.variant)
                ),
            )
            if wp.workload_id == e.workload_id
            else wp
            for wp in plan.workloads
        ),
    )


async def _sync(
    tenant: str,
    group: str,
    report_id: Any,
    plan: Plan,
    contexts: list[DeployContext],
    *,
    review_on: bool = True,
) -> Synced:
    async with get_sessionmaker()() as db, db.begin():
        await scope(db, tenant_id=uuid.UUID(tenant))
        return await sync_report(
            db,
            tenant_id=uuid.UUID(tenant),
            group_id=uuid.UUID(group),
            report_id=report_id,
            facts_hash=bytes(32),
            plan=plan,
            contexts=contexts,
            workloads=[c.workload for c in contexts],
            nodes={},
            review_on=review_on,
            at=AT,
        )


def _reviews(owner_sql: Any, group: str) -> list[tuple[Any, ...]]:
    return owner_sql(
        "SELECT status, approved_saving_p50, decision_key FROM map_review WHERE group_id = %s "
        "ORDER BY created_at, id",
        group,
    )


async def _ready(client: AsyncClient, login: Any, owner_sql: Any, monkeypatch: Any) -> Any:
    w, group = await profiled(client, login, owner_sql, monkeypatch)
    assert await report(w, group) == "ready"
    [(rid,)] = owner_sql("SELECT id FROM map_report WHERE group_id = %s", group)
    return w, group, rid


async def test_report_job_creates_pending_reviews_once(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, cw
) -> None:
    w, group, rid = await _ready(client, login, owner_sql, monkeypatch)
    try:
        contexts = two_workloads()
        plan = plan_of(contexts)
        first = await _sync(w.tenant, group, rid, plan, contexts)
        again = await _sync(w.tenant, group, rid, plan, contexts)
        assert (first.created, again.created, again.kept) == (1, 0, 1)
        rows = _reviews(owner_sql, group)
        e = _recommended(plan)
        assert e.saving is not None
        assert [(s, p50) for s, p50, _ in rows] == [("pending", e.saving.p50)]
        assert bytes(rows[0][2]) == decision_key(e, contexts[0].answers, _v(plan))
        # Pending: the customer pack shows only that the option is being checked.
        [(pack,)] = owner_sql("SELECT pack FROM map_report WHERE id = %s", rid)
        item = next(v for k, v in pack["items"].items() if k.endswith("lambda_event-x86-64"))
        assert item == {"item_id": "lambda_event/x86_64", "status": "being_checked"}
    finally:
        clear(owner_sql, w)


def _v(plan: Plan) -> dict[str, str]:
    return {k: str(plan.method[k]) for k in ("options", "vetoes", "moves")}


async def test_approval_survives_daily_profile_and_weekly_price_refresh(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, cw
) -> None:
    w, group, rid = await _ready(client, login, owner_sql, monkeypatch)
    try:
        contexts = two_workloads()
        plan = plan_of(contexts)
        await _sync(w.tenant, group, rid, plan, contexts)
        owner_sql("UPDATE map_review SET status = 'approved' WHERE group_id = %s", group)
        # A new day's profile and a new Price List version move the saving by 10%.
        moved = _with_option(plan, _scaled(_recommended(plan), "1.1"))
        got = await _sync(w.tenant, group, rid, moved, contexts)
        assert (got.created, got.superseded, got.kept) == (0, 0, 1)
        assert [r[0] for r in _reviews(owner_sql, group)] == ["approved"]
        # Approved: the customer pack now carries the numbers and a why: section.
        pid = next(k for k in got.pack.items if k.endswith("lambda_event-x86-64"))
        assert "saving_month" in got.pack.items[pid]  # type: ignore[operator]
        assert f"why:{pid}" in got.pack.sections
    finally:
        clear(owner_sql, w)


async def test_approval_reopens_on_answer_or_catalogue_change(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, cw
) -> None:
    w, group, rid = await _ready(client, login, owner_sql, monkeypatch)
    try:
        contexts = two_workloads()
        plan = plan_of(contexts)
        await _sync(w.tenant, group, rid, plan, contexts)
        owner_sql("UPDATE map_review SET status = 'approved' WHERE group_id = %s", group)
        answered = [replace(c, answers=replace(c.answers, replaceable="no")) for c in contexts]
        got = await _sync(w.tenant, group, rid, plan, answered)
        assert (got.created, got.superseded) == (1, 1)
        owner_sql("UPDATE map_review SET status = 'approved' WHERE status = 'pending'")
        newer = replace(plan, method={**plan.method, "moves": "moves-next"})
        got = await _sync(w.tenant, group, rid, newer, answered)
        assert (got.created, got.superseded) == (1, 1)
        # Every row has the same created_at here: compare the statuses as a sorted list.
        assert sorted(r[0] for r in _reviews(owner_sql, group)) == [
            "pending",
            "superseded",
            "superseded",
        ]
    finally:
        clear(owner_sql, w)


async def test_approval_reopens_when_saving_moves_beyond_threshold(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, cw
) -> None:
    w, group, rid = await _ready(client, login, owner_sql, monkeypatch)
    try:
        contexts = two_workloads()
        plan = plan_of(contexts)
        await _sync(w.tenant, group, rid, plan, contexts)
        owner_sql("UPDATE map_review SET status = 'approved' WHERE group_id = %s", group)
        e = _recommended(plan)
        # P50 moves by 60% (about $70: beyond both 25% and the $50 floor).
        got = await _sync(w.tenant, group, rid, _with_option(plan, _scaled(e, "1.6")), contexts)
        assert (got.created, got.superseded) == (1, 1)
        owner_sql("UPDATE map_review SET status = 'approved' WHERE status = 'pending'")
        # P10 crosses zero while P50 stays where it was approved.
        assert e.saving is not None
        s = e.saving
        crossed = replace(e, saving=Range(Decimal(-1), s.p50 * Decimal("1.6"), s.p90 * 2))
        got = await _sync(w.tenant, group, rid, _with_option(plan, crossed), contexts)
        assert (got.created, got.superseded) == (1, 1)
    finally:
        clear(owner_sql, w)


async def test_report_job_marks_changed_build_requests(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, cw
) -> None:
    w, group, rid = await _ready(client, login, owner_sql, monkeypatch)
    try:
        contexts = two_workloads()
        plan = plan_of(contexts)
        e = _recommended(plan)
        key = decision_key(e, contexts[0].answers, _v(plan))
        listed = next(o for wp in plan.workloads for o in wp.options if o.status == "listed")
        ids = {}

        def put(name: str, item: str, k: bytes | None) -> None:
            ids[name] = uuid.uuid4()
            owner_sql(
                "INSERT INTO map_build_request (id, tenant_id, group_id, report_id, workload_id, "
                "item_id, kind, decision_key) VALUES (%s, %s, %s, %s, %s, %s, 'option', %s)",
                ids[name],
                w.tenant,
                group,
                rid,
                e.workload_id if name != "blocked_later" else listed.workload_id,
                item,
                k,
            )

        def changed() -> set[uuid.UUID]:
            return {
                r[0]
                for r in owner_sql(
                    "SELECT id FROM map_build_request WHERE group_id = %s "
                    "AND changed_at IS NOT NULL",
                    group,
                )
            }

        for name, item, k in (
            ("same", item_id(e), key),
            ("withdrawn", "apprunner", None),
            ("blocked_later", item_id(listed), None),
        ):
            put(name, item, k)
        blocked = _with_option(plan, replace(listed, status="blocked"))
        got = await _sync(w.tenant, group, rid, blocked, contexts)
        assert got.requests_changed == 2
        assert changed() == {ids["withdrawn"], ids["blocked_later"]}
        # A request on the same item under a key the advice no longer has (one open request
        # per item, 0077: the first is closed).
        owner_sql("UPDATE map_build_request SET status = 'closed' WHERE id = %s", ids["same"])
        put("other_key", item_id(e), bytes(32))
        got = await _sync(w.tenant, group, rid, blocked, contexts)
        assert got.requests_changed == 1
        assert changed() == {ids["other_key"], ids["withdrawn"], ids["blocked_later"]}
        # Marked once: a later report doesn't move changed_at.
        again = await _sync(w.tenant, group, rid, blocked, contexts)
        assert again.requests_changed == 0
    finally:
        clear(owner_sql, w)


async def _no_sync(*args: Any, **kwargs: Any) -> Synced:
    """The report job's own sync, left out where a test syncs its own plans (an empty pack, so
    the wording step has the summary only)."""
    empty = Pack(
        facts={},
        items={},
        sections=("summary",),
        labels=LabelMap(by_id={}, legend=()),
        real_names=False,
    )
    return Synced(0, 0, 0, 0, empty, 0)


async def test_live_review_keeps_its_report_through_retention(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, cw
) -> None:
    w, group, rid = await _ready(client, login, owner_sql, monkeypatch)
    try:
        contexts = two_workloads()
        await _sync(w.tenant, group, rid, plan_of(contexts), contexts)
        # The later reports' own plans don't hold this option (they'd withdraw the review):
        # only the trim is under test here.
        monkeypatch.setattr(deploy_jobs, "sync_report", _no_sync)
        for n in range(deploy_jobs.REPORT_KEEP + 1):
            assert await report(w, group, DAY1 + timedelta(hours=n + 1)) == "ready"
        kept = owner_sql("SELECT 1 FROM map_report WHERE id = %s", rid)
        assert kept == [(1,)]
        assert len(_reviews(owner_sql, group)) == 1
    finally:
        clear(owner_sql, w)


async def test_review_policy_needs_reviewer_scope(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, cw, as_app: psycopg.Connection
) -> None:
    """A customer session of one workspace reads no other workspace's review inputs, with
    ``app.deploy_review`` unset or off; with it on (the staff routes only, Task 27) it does."""
    w, group, rid = await _ready(client, login, owner_sql, monkeypatch)
    try:
        contexts = two_workloads()
        await _sync(w.tenant, group, rid, plan_of(contexts), contexts)
        owner_sql(
            "INSERT INTO map_build_request (id, tenant_id, group_id, workload_id, item_id, kind) "
            "VALUES (%s, %s, %s, 'w-0123456789abcdef', 'M13', 'move')",
            uuid.uuid4(),
            w.tenant,
            group,
        )
        other = str(uuid.uuid4())
        tables = ("map_review", "map_report", "map_option_eval", "map_build_request", "map_profile")

        def seen(setting: str | None) -> dict[str, int]:
            out = {}
            with as_app.transaction(force_rollback=True):
                _in_scope(as_app, other, str(uuid.uuid4()))
                if setting is not None:
                    as_app.execute("SELECT set_config('app.deploy_review', %s, true)", (setting,))
                for t in tables:
                    row = as_app.execute(
                        psycopg.sql.SQL("SELECT count(*) FROM {} WHERE tenant_id = %s").format(
                            psycopg.sql.Identifier(t)
                        ),
                        (w.tenant,),
                    ).fetchone()
                    out[t] = int(row[0]) if row else 0
            return out

        assert seen(None) == dict.fromkeys(tables, 0)
        assert seen("off") == dict.fromkeys(tables, 0)
        staff = seen("on")
        assert all(staff[t] > 0 for t in tables), staff
        # Staff may update a review, never insert or delete one in another workspace.
        with as_app.transaction(force_rollback=True):
            _in_scope(as_app, other, str(uuid.uuid4()))
            as_app.execute("SELECT set_config('app.deploy_review', 'on', true)")
            gone = as_app.execute(
                "DELETE FROM map_review WHERE tenant_id = %s", (w.tenant,)
            ).rowcount
            assert gone == 0
            moved = as_app.execute(
                "UPDATE map_review SET note = 'ok' WHERE tenant_id = %s", (w.tenant,)
            ).rowcount
            assert moved == 1
    finally:
        clear(owner_sql, w)


def _recreated(contexts: list[DeployContext], new_id: str) -> list[DeployContext]:
    """The application after its Auto Scaling group was recreated: the same server workload
    under a new ``w-`` id (a new ARN gives a new id)."""
    web, *rest = contexts
    return [replace(web, workload=replace(web.workload, workload_id=new_id)), *rest]


def _newest_report(owner_sql: Any, group: str) -> Any:
    return owner_sql(
        "SELECT id FROM map_report WHERE group_id = %s ORDER BY created_at DESC, id DESC LIMIT 1",
        group,
    )[0][0]


async def test_recreated_group_withdraws_its_review_and_retention_trims(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, cw
) -> None:
    """#185 review I3: the group is recreated under a new workload id. The old pending review
    is withdrawn (it no longer pins its report), the new one is pending on the new report,
    and the retention trim then deletes the old report (the review stays, report_id NULL)."""
    w, group, rid = await _ready(client, login, owner_sql, monkeypatch)
    try:
        contexts = two_workloads()
        plan = plan_of(contexts)
        old = _recommended(plan)
        await _sync(w.tenant, group, rid, plan, contexts)
        monkeypatch.setattr(deploy_jobs, "sync_report", _no_sync)
        assert await report(w, group, DAY1 + timedelta(hours=1)) == "ready"
        rid2 = _newest_report(owner_sql, group)
        recreated = _recreated(contexts, "w-00000000000000aa")
        plan2 = plan_of(recreated)
        new = _recommended(plan2)
        assert (new.option_id, new.variant) == (old.option_id, old.variant)
        assert new.workload_id != old.workload_id
        got = await _sync(w.tenant, group, rid2, plan2, recreated)
        assert (got.created, got.withdrawn, got.superseded) == (1, 1, 0)
        for n in range(deploy_jobs.REPORT_KEEP + 1):
            assert await report(w, group, DAY1 + timedelta(hours=n + 2)) == "ready"
        assert owner_sql("SELECT 1 FROM map_report WHERE id = %s", rid) == []
        assert owner_sql("SELECT 1 FROM map_report WHERE id = %s", rid2) == [(1,)]
        rows = owner_sql(
            "SELECT workload_id, status, superseded_reason, report_id FROM map_review "
            "WHERE group_id = %s ORDER BY workload_id",
            group,
        )
        assert sorted(rows) == sorted(
            [
                (old.workload_id, "superseded", "withdrawn", None),
                (new.workload_id, "pending", None, rid2),
            ]
        )
    finally:
        clear(owner_sql, w)


async def test_approval_withdrawn_when_its_option_leaves_and_reviewed_again(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, cw
) -> None:
    """#185 review I3: an approved option that leaves the plan (its workload no longer has it)
    is superseded as withdrawn, its decision kept; when it comes back it is reviewed again."""
    w, group, rid = await _ready(client, login, owner_sql, monkeypatch)
    try:
        contexts = two_workloads()
        plan = plan_of(contexts)
        await _sync(w.tenant, group, rid, plan, contexts)
        owner_sql(
            "UPDATE map_review SET status = 'approved', decided_by_email = 'reviewer@example.com', "
            "decided_at = now(), note = 'checked' WHERE group_id = %s",
            group,
        )
        e = _recommended(plan)
        got = await _sync(w.tenant, group, rid, _without_option(plan, e), contexts)
        assert (got.withdrawn, got.created, got.kept) == (1, 0, 0)
        [(status, why, by, note)] = owner_sql(
            "SELECT status, superseded_reason, decided_by_email, note FROM map_review "
            "WHERE group_id = %s",
            group,
        )
        assert (status, why, by, note) == (
            "superseded",
            "withdrawn",
            "reviewer@example.com",
            "checked",
        )
        # Withdrawn, its numbers are no longer shown as approved: listed now.
        back = await _sync(w.tenant, group, rid, plan, contexts)
        assert (back.created, back.withdrawn) == (1, 0)
        assert sorted(r[0] for r in _reviews(owner_sql, group)) == ["pending", "superseded"]
        pid = next(k for k in back.pack.items if k.endswith("lambda_event-x86-64"))
        assert back.pack.items[pid] == {"item_id": item_id(e), "status": "being_checked"}
    finally:
        clear(owner_sql, w)


def _listed_all(plan: Plan) -> Plan:
    """What a failed gate does to a plan: nothing recommended, every option listed."""
    return replace(
        plan,
        gate=replace(plan.gate, status="fail", reason_key="eps"),
        workloads=tuple(
            replace(
                wp,
                options=tuple(
                    replace(o, status="listed", review_needed=False)
                    if o.status == "recommended"
                    else o
                    for o in wp.options
                ),
            )
            for wp in plan.workloads
        ),
    )


def _paused(plan: Plan, workload_id: str, reason: str) -> Plan:
    """The workload has a reason and no options this run (outdated profile, over the limit)."""
    return replace(
        plan,
        workloads=tuple(
            replace(wp, options=(), reason_key=reason) if wp.workload_id == workload_id else wp
            for wp in plan.workloads
        ),
    )


def _one_off_runs(plan: Plan, contexts: list[DeployContext]) -> dict[str, tuple[Plan, bool]]:
    """#185 fix round 2 blocker: one run in a one-off state, and whether review is on."""
    e = _recommended(plan)
    flap = _with_option(plan, replace(e, status="listed", review_needed=False))
    return {
        "gate_fail": (_listed_all(plan), True),
        "over_limit": (
            plan_of(contexts, over_limit=frozenset({e.workload_id})),
            True,
        ),
        "profile_outdated": (_paused(plan, e.workload_id, PROFILE_OUTDATED), True),
        "review_off": (make_plan(contexts, PASS, review_on=False, n=N), False),
        "flap_listed": (flap, True),
        # Fix round 3: a failed gate or review off removes nothing from the plan, so an option
        # missing from it is really gone (``test_gone_from_a_failed_or_review_off_run``).
        "gate_fail_gone": (_listed_all(_without_option(plan, e)), True),
        "review_off_gone": (
            _without_option(make_plan(contexts, PASS, review_on=False, n=N), e),
            False,
        ),
    }


@pytest.mark.parametrize(
    "state", ["gate_fail", "over_limit", "profile_outdated", "review_off", "flap_listed"]
)
async def test_one_off_state_keeps_approval_and_requests(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, cw, state
) -> None:
    """#185 fix round 2 blocker: a run in a one-off state (the gate fails, the workload is over
    the profiling limit or its profile is outdated, review is off, or the option flaps to
    listed) neither withdraws the approval nor marks the build request on it; the next normal
    run finds the approval standing, no new pending row, and the request unmarked."""
    w, group, rid = await _ready(client, login, owner_sql, monkeypatch)
    try:
        contexts = two_workloads()
        plan = plan_of(contexts)
        e = _recommended(plan)
        assert plan.gate.status == "pass"
        await _sync(w.tenant, group, rid, plan, contexts)
        owner_sql("UPDATE map_review SET status = 'approved' WHERE group_id = %s", group)
        req = uuid.uuid4()
        owner_sql(
            "INSERT INTO map_build_request (id, tenant_id, group_id, report_id, workload_id, "
            "item_id, kind, decision_key) VALUES (%s, %s, %s, %s, %s, %s, 'option', %s)",
            req,
            w.tenant,
            group,
            rid,
            e.workload_id,
            item_id(e),
            decision_key(e, contexts[0].answers, _v(plan)),
        )
        odd, review_on = _one_off_runs(plan, contexts)[state]
        got = await _sync(w.tenant, group, rid, odd, contexts, review_on=review_on)
        assert (got.withdrawn, got.superseded, got.created, got.requests_changed) == (0, 0, 0, 0)
        assert [r[0] for r in _reviews(owner_sql, group)] == ["approved"]
        back = await _sync(w.tenant, group, rid, plan, contexts)
        assert (back.created, back.withdrawn, back.kept, back.requests_changed) == (0, 0, 1, 0)
        assert [r[0] for r in _reviews(owner_sql, group)] == ["approved"]
        assert owner_sql("SELECT changed_at FROM map_build_request WHERE id = %s", req) == [(None,)]
    finally:
        clear(owner_sql, w)


async def _approved_with_request(
    owner_sql: Any, w: Any, group: str, rid: Any, plan: Plan, contexts: list[DeployContext]
) -> uuid.UUID:
    """``plan``'s recommended option approved, with an open build request on it."""
    e = _recommended(plan)
    await _sync(w.tenant, group, rid, plan, contexts)
    owner_sql("UPDATE map_review SET status = 'approved' WHERE group_id = %s", group)
    req = uuid.uuid4()
    owner_sql(
        "INSERT INTO map_build_request (id, tenant_id, group_id, report_id, workload_id, "
        "item_id, kind, decision_key) VALUES (%s, %s, %s, %s, %s, %s, 'option', %s)",
        req,
        w.tenant,
        group,
        rid,
        e.workload_id,
        item_id(e),
        decision_key(e, contexts[0].answers, _v(plan)),
    )
    return req


@pytest.mark.parametrize("state", ["gate_fail_gone", "review_off_gone"])
async def test_gone_from_a_failed_or_review_off_run(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, cw, state
) -> None:
    """#185 fix round 3: a run whose gate failed, or with review off, removes nothing from the
    plan (options become listed), so an option missing from it is really gone: its approval is
    withdrawn and the request on it is marked."""
    w, group, rid = await _ready(client, login, owner_sql, monkeypatch)
    try:
        contexts = two_workloads()
        plan = plan_of(contexts)
        req = await _approved_with_request(owner_sql, w, group, rid, plan, contexts)
        odd, review_on = _one_off_runs(plan, contexts)[state]
        got = await _sync(w.tenant, group, rid, odd, contexts, review_on=review_on)
        assert (got.withdrawn, got.created, got.requests_changed) == (1, 0, 1)
        assert [r[0] for r in _reviews(owner_sql, group)] == ["superseded"]
        assert owner_sql(
            "SELECT changed_at IS NOT NULL FROM map_build_request WHERE id = %s", req
        ) == [(True,)]
    finally:
        clear(owner_sql, w)


async def test_not_judged_application_still_checks_bill_move_requests(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, cw
) -> None:
    """#185 fix round 3: a not-judged application still has its recommended bill-based moves
    (M19, M21-M23; tune.py keeps them whatever the gate). The request on one stays unmarked
    while the move is there and is marked when the move goes."""
    w, group, rid = await _ready(client, login, owner_sql, monkeypatch)
    try:
        contexts = two_workloads()
        base = plan_of(contexts)
        not_judged = GateResult("not_judged", None, Decimal(0), "nothing_modelled")
        wid = next(wp.workload_id for wp in base.workloads if not wp.options)
        point = Range(Decimal(40), Decimal(40), Decimal(40))
        move = MoveEval(
            "M22", wid, "recommended", None, point, None, None, None, "high", (), None, ()
        )  # fmt: skip

        def with_tune(moves: tuple[MoveEval, ...]) -> Plan:
            return replace(
                base,
                gate=not_judged,
                workloads=tuple(
                    replace(wp, tune=moves) if wp.workload_id == wid else wp
                    for wp in base.workloads
                ),
            )

        req = uuid.uuid4()
        owner_sql(
            "INSERT INTO map_build_request (id, tenant_id, group_id, report_id, workload_id, "
            "item_id, kind, decision_key) VALUES (%s, %s, %s, %s, %s, %s, 'move', %s)",
            req,
            w.tenant,
            group,
            rid,
            wid,
            item_id(move),
            decision_key(move, contexts[0].answers, _v(base)),
        )
        kept = await _sync(w.tenant, group, rid, with_tune((move,)), contexts)
        assert kept.requests_changed == 0
        gone = await _sync(w.tenant, group, rid, with_tune(()), contexts)
        assert gone.requests_changed == 1
        assert owner_sql(
            "SELECT changed_at IS NOT NULL FROM map_build_request WHERE id = %s", req
        ) == [(True,)]
    finally:
        clear(owner_sql, w)


async def test_answer_change_while_listed_still_marks_request(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, cw
) -> None:
    """A listed option is still advised, but an answer change moves its decision whatever the
    status: the request on it is marked (the listed/recommended pair of keys both differ)."""
    w, group, rid = await _ready(client, login, owner_sql, monkeypatch)
    try:
        contexts = two_workloads()
        plan = plan_of(contexts)
        e = _recommended(plan)
        req = uuid.uuid4()
        owner_sql(
            "INSERT INTO map_build_request (id, tenant_id, group_id, report_id, workload_id, "
            "item_id, kind, decision_key) VALUES (%s, %s, %s, %s, %s, %s, 'option', %s)",
            req,
            w.tenant,
            group,
            rid,
            e.workload_id,
            item_id(e),
            decision_key(e, contexts[0].answers, _v(plan)),
        )
        flap = _with_option(plan, replace(e, status="listed", review_needed=False))
        answered = [replace(c, answers=replace(c.answers, replaceable="no")) for c in contexts]
        got = await _sync(w.tenant, group, rid, flap, answered)
        assert got.requests_changed == 1
    finally:
        clear(owner_sql, w)


async def test_review_outlives_its_report_with_its_decision(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, cw
) -> None:
    """#185 review M6: deleting a report sets its reviews' report_id to NULL (ON DELETE SET
    NULL); the decision (who, when, note) stays."""
    w, group, rid = await _ready(client, login, owner_sql, monkeypatch)
    try:
        contexts = two_workloads()
        await _sync(w.tenant, group, rid, plan_of(contexts), contexts)
        owner_sql(
            "UPDATE map_review SET status = 'rejected', decided_by_email = 'reviewer@example.com', "
            "decided_at = now(), note = 'not for this app' WHERE group_id = %s",
            group,
        )
        owner_sql("DELETE FROM map_report WHERE id = %s", rid)
        [(report_id, status, by, at, note)] = owner_sql(
            "SELECT report_id, status, decided_by_email, decided_at, note FROM map_review "
            "WHERE group_id = %s",
            group,
        )
        assert (report_id, status, by, note) == (
            None,
            "rejected",
            "reviewer@example.com",
            "not for this app",
        )
        assert at is not None
    finally:
        clear(owner_sql, w)


async def test_no_context_still_marks_open_build_requests(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, cw
) -> None:
    """#185 review M7: with no workload context (no answers) every open request's item is
    withdrawn from the plan, so it is still marked changed. Fix round 3: under the gate the
    job computes for an application with no workloads (``gate.gate``: not judged,
    ``nothing_modelled``), not a passing one."""
    w, group, rid = await _ready(client, login, owner_sql, monkeypatch)
    try:
        req = uuid.uuid4()
        owner_sql(
            "INSERT INTO map_build_request (id, tenant_id, group_id, report_id, workload_id, "
            "item_id, kind) VALUES (%s, %s, %s, %s, 'w-0123456789abcdef', 'M13', 'move')",
            req,
            w.tenant,
            group,
            rid,
        )
        nothing = gate(Decimal(100), [])
        assert (nothing.status, nothing.reason_key) == ("not_judged", "nothing_modelled")
        got = await _sync(w.tenant, group, rid, make_plan([], nothing, review_on=True, n=N), [])
        assert got.requests_changed == 1
        assert owner_sql(
            "SELECT changed_at IS NOT NULL FROM map_build_request WHERE id = %s", req
        ) == [(True,)]
    finally:
        clear(owner_sql, w)


async def test_report_job_syncs_reviews_requests_and_pack(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, cw
) -> None:
    """#185 review M9: the report job itself runs ``sync_report`` after saving the plan: an
    open request for an item the plan no longer has is marked changed, and the report's
    customer pack is stored with labels only. Fix round 3: also when the gate is not judged
    (this fixture's): the item is gone from the plan whatever the gate."""
    w, group, rid = await _ready(client, login, owner_sql, monkeypatch)
    try:
        req = uuid.uuid4()
        owner_sql(
            "INSERT INTO map_build_request (id, tenant_id, group_id, report_id, workload_id, "
            "item_id, kind) VALUES (%s, %s, %s, %s, 'w-0123456789abcdef', 'M13', 'move')",
            req,
            w.tenant,
            group,
            rid,
        )
        assert await report(w, group, DAY1 + timedelta(hours=1)) == "ready"
        first = _newest_report(owner_sql, group)
        assert owner_sql("SELECT gate->>'status' FROM map_report WHERE id = %s", first) != [
            ("pass",)
        ]
        marked = "SELECT changed_at IS NOT NULL FROM map_build_request WHERE id = %s"
        assert owner_sql(marked, req) == [(True,)]
        newest = _newest_report(owner_sql, group)
        [(pack,)] = owner_sql("SELECT pack FROM map_report WHERE id = %s", newest)
        assert pack is not None and pack["sections"][0] == "summary"
        assert pack["labels"] and all(label[-1].isdigit() for label in pack["labels"])
    finally:
        clear(owner_sql, w)


async def test_report_failure_logs_the_type_and_ids_only(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, cw
) -> None:
    """#185 review M10: a failed report logs the exception's type and the ids, never its
    message or traceback (they can carry app output; CI logs are public)."""
    from structlog.testing import capture_logs

    w, group, _ = await _ready(client, login, owner_sql, monkeypatch)

    def boom(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("app output: secret-resource-name")

    monkeypatch.setattr(deploy_jobs, "plan_for", boom)
    try:
        with capture_logs() as logs:
            assert await report(w, group, DAY1 + timedelta(hours=1)) == "failed"
        [failed] = [e for e in logs if e["event"] == "costmap.report.failed"]
        assert failed["error"] == "RuntimeError"
        assert failed["group_id"] == group and "report_id" in failed
        assert "exc_info" not in failed
        assert "secret-resource-name" not in repr(logs)
    finally:
        clear(owner_sql, w)
