"""The daily drift check (plan Task 37, S5b.9; ADR-024 §7 as amended by PR 11's fix round 1,
§9, §10, X8).

The state machine (``drift.step``) with its exact thresholds and runs, the margin's rounding,
the readings against the report's own basis (S49: the report's own numbers); then the job on
the three-tier workspace (``drift_jobs.drift_run``) with the readings fed in (and once with a
real reading): the X8 schedule, a crossing queuing one report, a day without new data, two runs
on one day, a gap, a gate that didn't pass, the rows that stay and the ones really gone, the
withdrawal through the report boundary and the review and build-request rules, the route
(roles, another workspace, the 404 while off, the pack's hidden number) with its capture, and
the weekly digest line. The report boundary itself is ``test_deploy_drift_boundary``'s.
"""

from __future__ import annotations

import itertools
import json
import random
import uuid
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta, timezone
from decimal import ROUND_DOWN, Decimal, InvalidOperation, localcontext
from typing import Any

import psycopg
import pytest
from httpx import AsyncClient
from structlog.testing import capture_logs
from test_costmap_cost_routes import W
from test_costmap_discovery import registered
from test_costmap_routes import as_role
from test_deploy_plan import ENDS, PASS, two_workloads
from test_deploy_rank import FAIL, NOT_JUDGED, ev
from test_deploy_report_job import _no_aws, profiled
from test_deploy_reviews import (
    _approved_with_request,
    _ready,
    _recommended,
    _reviews,
    _sync,
    _v,
)
from test_deploy_routes_profile import NOT_AVAILABLE, _write
from test_deploy_tune import build
from test_ingestion import connected
from test_profile_job import DAY1, clear, cw
from test_provider_naming import _digest

from cloudoptics.costmap import deploy_jobs, drift_digest, drift_jobs
from cloudoptics.costmap import deploy_views as digest_views
from cloudoptics.costmap import jobs as costmap_jobs
from cloudoptics.costmap.deploy import drift
from cloudoptics.costmap.deploy.drift import (
    CLEAR_DAYS,
    ENTER,
    EXIT,
    MAX_GAP_DAYS,
    WATCH_DAYS,
    WINDOW_GAP_DAYS,
    WITHDRAW_DAYS,
    DriftState,
    Reading,
    followed,
    margin,
    readings,
    step,
)
from cloudoptics.costmap.deploy.plan import canonical, decision_key, make_plan
from cloudoptics.costmap.deploy.rank import (
    LONG_BAND,
    LONG_WINDOW,
    NO_BOUNDARY,
    SAVING_NOT_STEADY,
    SWAP_GAP,
    SWAP_WINDOW,
    TRAFFIC_CHANGED,
    Boundary,
    recommend,
)
from cloudoptics.costmap.deploy.replatform import present_cost
from cloudoptics.costmap.deploy.tune import evaluate_tune, tuned_present
from cloudoptics.costmap.deploy.types import DeployContext, Held
from cloudoptics.costmap.profile import plan as profile_plan
from cloudoptics.costmap.report.copy import DRIFT_CHECKING, DRIFT_SAVING, REASON_TEXT
from cloudoptics.fx import book
from cloudoptics.fx import view as fx_view
from cloudoptics.platform import jobs as platform_jobs
from cloudoptics.platform.db import get_sessionmaker, scope
from cloudoptics.platform.settings import get_settings
from cloudoptics.reporting import digest

__all__ = ["_no_aws", "cw"]  # fixtures, used by name

D0 = date(2026, 12, 1)
N = 120
P = Decimal("0.12")  # a passing margin (with P10 > 0)
LOW = Decimal("0.02")  # below EXIT
TEN, THREE = Decimal("0.10"), Decimal("0.03")
FARGATE = "ecs_fargate/x86_64"
LAMBDA = "lambda_event/x86_64"
EXPRESS = "ecs_express_mode/x86_64"


def walk(
    days: list[tuple[str | Decimal, bool]],
    *,
    start: DriftState | None = None,
    shown: bool = False,
) -> list[DriftState]:
    """The state after each day's (margin, P10 > 0), from ``start``."""
    out: list[DriftState] = []
    s = start
    for i, (m, p10) in enumerate(days):
        s = step(s, Decimal(m), p10, D0 + timedelta(days=i), shown=shown)
        out.append(s)
    return out


def crossed_on(day: date, *, shown: bool = False) -> DriftState:
    return DriftState("crossed", 0, P, day, shown, 0, day)


# --- the state machine -----------------------------------------------------------------------


def test_constants_are_the_plans() -> None:
    assert (Decimal("0.10"), Decimal("0.03")) == (ENTER, EXIT)
    assert (WATCH_DAYS, CLEAR_DAYS, WITHDRAW_DAYS) == (7, 14, 14)
    assert drift.TOP_ALTERNATIVES == 3
    # A week of readings; a crossing (WATCH_DAYS readings in a row) fills the window.
    assert SWAP_WINDOW == 7 <= WATCH_DAYS
    # The long window (round 6): four whole weeks, so a 7-, 14- or 28-reading cycle averages
    # out exactly; its band is half the gap.
    assert (28, Decimal("0.05")) == (LONG_WINDOW, LONG_BAND)
    assert LONG_WINDOW % SWAP_WINDOW == 0 and 2 * LONG_BAND == SWAP_GAP


def test_enter_watching_then_crossed_after_seven_days() -> None:
    # The plan's numbers as literals: a changed constant fails here, not only in the test above.
    got = walk([("0.10", True)] * 7)  # exactly +10% enters (m >= ENTER)
    assert got[0] == DriftState("watching", 1, TEN, D0, False, 0, D0, (TEN,))
    assert [s.state for s in got[:6]] == ["watching"] * 6
    assert got[5].days_in_state == 6 and got[5].since == D0
    six = D0 + timedelta(days=6)
    assert got[6] == DriftState("crossed", 0, TEN, six, False, 0, six, (TEN,) * 7)
    # Just below +10%, or a P10 saving not above zero: never enters.
    assert {s.state for s in walk([("0.09999", True)] * 20)} == {"clear"}
    assert {s.state for s in walk([("0.50", False)] * 20)} == {"clear"}
    first = walk([("0.05", True)])[0]
    assert first == DriftState("clear", 1, Decimal("0.05"), D0, False, 0, D0, (Decimal("0.05"),))
    third = walk([("0.05", True)] * 3)[-1]
    assert third == DriftState(
        "clear", 3, Decimal("0.05"), D0, False, 0, D0 + timedelta(days=2), (Decimal("0.05"),) * 3
    )


def test_flapping_suppressed_by_hysteresis() -> None:
    # Around the entry threshold, day after day: never crosses.
    around = walk([(P, True), ("0.08", True)] * 20)
    assert "crossed" not in {s.state for s in around}
    # Six passing days and one failing one, again and again: the run restarts each time.
    broken = walk(([(P, True)] * 6 + [("0.11", False)]) * 5)
    assert "crossed" not in {s.state for s in broken}
    six = D0 + timedelta(days=6)
    assert broken[6] == DriftState(
        "clear", 1, Decimal("0.11"), six, False, 0, six, (P,) * 6 + (Decimal("0.11"),)
    )
    # Once crossed, a margin wandering between EXIT and ENTER, or dipping below EXIT for less
    # than 14 days at a time, keeps it crossed: one transition in 60 days.
    start = crossed_on(D0 - timedelta(days=1))
    band = walk([("0.04", True), ("0.09", False)] * 30, start=start)
    assert {s.state for s in band} == {"crossed"}
    dips = walk(([(LOW, False)] * 13 + [("0.031", False)]) * 4, start=start)
    assert {s.state for s in dips} == {"crossed"}
    assert all(s.since == start.since for s in dips)
    states = [s.state for s in walk([(P, True)] * 7 + [("0.05", True)] * 30)]
    changes = sum(1 for a, b in itertools.pairwise(states) if a != b)
    assert changes == 1  # watching -> crossed, and nothing after


def test_exit_after_fourteen_days_below_three_percent() -> None:
    start = crossed_on(D0 - timedelta(days=1))
    got = walk([("0.03", False)] * 14, start=start)  # exactly +3% counts (m <= EXIT)
    assert [s.state for s in got[:13]] == ["crossed"] * 13
    assert got[12].days_in_state == 13 and got[12].since == start.since
    day13 = D0 + timedelta(days=13)
    assert got[13] == DriftState("clear", 1, THREE, day13, False, 0, day13, (THREE,) * 14)
    # A day just above +3% restarts the count: 14 more days are needed.
    reset = walk([("0.03", False)] * 13 + [("0.03001", False)] + [(LOW, False)] * 14, start=start)
    last = (THREE,) * 13 + (Decimal("0.03001"),)
    assert reset[13] == DriftState(
        "crossed", 0, Decimal("0.03001"), start.since, False, 0, day13, last
    )
    assert [s.state for s in reset[14:27]] == ["crossed"] * 13
    assert reset[27].state == "clear"
    # The cleared state starts counting its own days, and can enter again.
    again = walk([(LOW, False)] * 14 + [(LOW, False), (P, True)], start=start)
    assert (again[14].state, again[14].days_in_state) == ("clear", 2)
    assert (again[15].state, again[15].days_in_state) == ("watching", 1)


def test_withdrawal_after_fourteen_days_at_or_below_zero() -> None:
    zero = walk([("0", False)] * 14, shown=True)  # exactly 0 counts (m <= 0)
    assert [s.withdraw_days for s in zero] == list(range(1, 15))
    assert [s.withdrawn for s in zero] == [False] * 13 + [True]
    # A day just above zero restarts the count.
    restart = walk([("-0.2", False)] * 13 + [("0.00001", False)] + [("0", False)] * 13, shown=True)
    assert restart[13].withdraw_days == 0
    assert not any(s.withdrawn for s in restart)
    # Never recommended (listed): never withdrawn.
    assert {s.withdraw_days for s in walk([("-0.5", False)] * 30, shown=False)} == {0}
    # Withdrawn stays withdrawn (and no longer shown) while the report lists it, whatever the
    # margin short of crossing; crossing again reinstates it.
    assert zero[-1].shown is False and all(s.shown for s in zero[:-1])
    later = replace(zero[-1], updated=D0 - timedelta(days=1))
    after = walk([("0.05", True)] * 10 + [(P, True)] * 7, start=later, shown=False)
    assert all(s.withdrawn for s in after[:16])
    assert after[16].state == "crossed" and after[16].withdraw_days == 0
    # Sticky: a day the report doesn't recommend it keeps it shown (``shown`` is the report's).
    assert step(zero[0], Decimal(0), False, D0 + timedelta(days=1)).shown is True


def test_the_margin_window_keeps_the_last_28_readings() -> None:
    """3d-37b: each step keeps the item's last LONG_WINDOW (28, round 6) margins, oldest
    first, whatever its state; a day without a reading adds nothing. A run restart (more than
    two days since the last step) keeps the window (round 6 verify); only more than
    WINDOW_GAP_DAYS (28) days without a step empty it before today's margin goes in."""
    margins = [Decimal("0.11") + Decimal("0.01") * k for k in range(31)]  # all passing
    got = walk([(m, True) for m in margins])
    assert [s.margins for s in got] == [tuple(margins[max(0, k - 27) : k + 1]) for k in range(31)]
    assert len(got[6].margins) == SWAP_WINDOW and got[6].state == "crossed"  # a full week
    assert len(got[27].margins) == LONG_WINDOW == len(got[-1].margins)  # four, and no more
    assert got[-1].margins == tuple(margins[3:]) and got[-1].last_margin == margins[-1]
    # Two days since the last step: the run and the window go on. Three: the run restarts
    # (days_in_state 0), the window still goes on; so up to WINDOW_GAP_DAYS (28) days. More:
    # it restarts with today's margin.
    last = got[-1]
    two = step(last, P, True, D0 + timedelta(days=32))
    assert two.margins == (*margins[4:], P)
    for gap in (MAX_GAP_DAYS + 1, WINDOW_GAP_DAYS):
        kept = step(last, P, True, D0 + timedelta(days=30 + gap))
        assert kept.margins == (*margins[4:], P) and kept.state == "crossed", gap
        assert kept.days_in_state == 0 and kept.since == last.since
    long = step(last, P, True, D0 + timedelta(days=30 + WINDOW_GAP_DAYS + 1))
    assert long.margins == (P,) and long.state == "crossed"
    assert WINDOW_GAP_DAYS == LONG_WINDOW
    # Whatever the state: clear and watching items keep theirs too.
    assert walk([("0.01", False)] * 30)[-1].margins == (Decimal("0.01"),) * LONG_WINDOW
    assert step(None, LOW, False, D0).margins == (LOW,)


def test_margin_rounds_once_half_even_whatever_the_thread_context() -> None:
    assert margin(Decimal(3), Decimal(2)) == Decimal("0.33333")
    # Ties go to the even last digit (ROUND_HALF_EVEN), at numeric(8, 5)'s 5 places.
    assert margin(Decimal(8), Decimal("7.99996")) == Decimal("0.00000")  # 0.000005
    assert margin(Decimal(8), Decimal("7.99988")) == Decimal("0.00002")  # 0.000015
    assert margin(Decimal(100), Decimal(110)) == Decimal("-0.10000")
    with localcontext(prec=3, rounding=ROUND_DOWN):  # the thread's context changes nothing
        assert margin(Decimal(3), Decimal(2)) == Decimal("0.33333")
        assert margin(Decimal(8), Decimal("7.99988")) == Decimal("0.00002")
    assert margin(Decimal(1), Decimal(5000)) == Decimal("-999.99999")  # the column's range
    for bad in (Decimal(0), Decimal(-1), Decimal("NaN"), Decimal("Infinity")):
        with pytest.raises(ValueError, match="positive present cost"):
            margin(bad, Decimal(1))
    with pytest.raises(ValueError, match="positive present cost"):
        margin(Decimal(1), Decimal("NaN"))


# --- the readings (pure) ---------------------------------------------------------------------


def m13_app() -> DeployContext:
    """The planner tests' web workload with test_deploy_tune's M13 present (fixed 4 units on
    a step policy): M13 is kept (recommended), and Fargate, Express Mode and Lambda are priced
    against the tuned present."""
    web = two_workloads()[0]
    m13 = build("m13")
    return replace(
        web,
        present=m13.present,
        extra_facts={**web.extra_facts, **m13.extra_facts},
        features=replace(web.features, history_days=95, peak_to_mean_h=2.0),
    )


def _priced(plan: Any) -> dict[tuple[str, str], Any]:
    return {
        (e.workload_id, drift.item_of(e.option_id, e.variant)): e
        for wp in plan.workloads
        for e in wp.options
        if e.status in ("recommended", "listed")
    }


def test_unchanged_data_identical_margins() -> None:
    """S49 and §7: the same facts give the same readings in any order (held commitments
    shuffled 50 times, ``random.Random(7)``), and they are the report's own numbers, with no
    setup: the margin is measured against the report's basis, the T-present with every tune
    move the planner keeps today (no tolerance, ADR-024 §7)."""
    held = (
        Held("sp-b", "compute_sp", Decimal("0.01"), ENDS, None, None),
        Held("sp-a", "compute_sp", Decimal("0.02"), ENDS, None, None),
    )
    app = [
        replace(
            c,
            held=held,
            bill={**c.bill, "effective_cost_usd": Decimal(80), "list_cost_usd": Decimal(100)},
        )
        for c in (m13_app(), two_workloads()[1])
    ]
    plan = make_plan(app, PASS, review_on=True, n=N)
    f = followed(canonical(plan))
    assert {w: len(p) for w, p in f.pairs.items()} == {app[0].workload.workload_id: 3}
    kept = [m.move_id for wp in plan.workloads for m in wp.tune if m.status == "recommended"]
    assert kept == ["M13"]  # the report's T-present has M13 applied

    def read(contexts: list[DeployContext]) -> dict[str, list[Reading]]:
        got, late = drift.app_readings(contexts, PASS, f.pairs, n=N)
        assert late is False
        return got

    first = read(app)
    rng = random.Random(7)  # noqa: S311 (test shuffles, not secrets)
    for _ in range(50):
        shuffled = [replace(c, held=tuple(rng.sample(c.held, len(c.held)))) for c in app]
        rng.shuffle(shuffled)
        assert read(shuffled) == first
    report = _priced(plan)
    checked = 0
    for wid, found in first.items():
        assert [r.item_id for r in found] == sorted(drift.item_of(*p) for p in f.pairs[wid])
        for r in found:
            e = report[(wid, r.item_id)]
            assert r.c_alt == e.effective_month_usd
            assert r.p10_saving_positive == (e.saving.p10 > 0)
            assert r.margin == margin(r.c_present, r.c_alt)
            checked += 1
    assert checked == 3


def test_drift_measures_against_the_reports_basis(monkeypatch: Any) -> None:
    """S1: the present is the report's T-present (every tune move the planner keeps today, M13
    here, applied whether or not it was marked done), never the present as scanned."""
    ctx = m13_app()
    pairs = [("ecs_fargate", "x86_64"), ("lambda_event", "x86_64"), ("ecs_express_mode", "x86_64")]
    seen: list[Any] = []
    real = drift.evaluate_tune

    def spy(c: DeployContext, shared: Any, *, gate: Any, only: Any = None) -> Any:
        seen.append(only)
        return real(c, shared, gate=gate, only=only)

    monkeypatch.setattr(drift, "evaluate_tune", spy)
    got = {r.item_id: r for r in readings(ctx, PASS, pairs, n=N)}
    assert seen == [None] and set(got) == {FARGATE, LAMBDA, EXPRESS}
    shared = drift.shared_for(drift.normalised(ctx), PASS, n=N)
    tune = real(ctx, shared, gate=PASS)
    assert [(m.move_id, m.status) for m in tune if m.status == "recommended"] == [
        ("M13", "recommended")
    ]
    days = drift.commitment_days(ctx)
    t_present = present_cost(
        ctx, tuned_present(ctx, tune, n=N), PASS, shared, today=ctx.rates.today, days=days
    )
    untuned = present_cost(
        ctx, tuned_present(ctx, [], n=N), PASS, shared, today=ctx.rates.today, days=days
    )
    assert t_present is not None and untuned is not None and t_present < untuned
    assert {r.c_present for r in got.values()} == {t_present}
    assert evaluate_tune(ctx, shared, gate=PASS, only={"M99"}) == []


def test_no_reading_without_a_pass_a_priced_target_or_present() -> None:
    ctx = m13_app()
    fargate = [("ecs_fargate", "x86_64")]
    assert readings(ctx, PASS, [], n=N) == []
    assert readings(ctx, PASS, [("ecs_fargate", "arm64")], n=N) == []  # couldn't price
    gone = replace(ctx, history=None, demand_h=())
    assert readings(gone, PASS, fargate, n=N) == []  # no draws
    assert len(readings(ctx, PASS, fargate, n=N)) == 1
    for gate in (FAIL, NOT_JUDGED):  # S43: no number is advice
        assert readings(ctx, gate, fargate, n=N) == []


def test_a_workload_that_cant_be_worked_out_has_no_reading(monkeypatch: Any) -> None:
    """S7: a ``ValueError`` or an ``ArithmeticError`` (a non-finite amount) in one workload is
    no reading for it; the other workloads are read."""
    web, api = (
        m13_app(),
        replace(m13_app(), workload=replace(m13_app().workload, workload_id="w-b")),
    )
    targets = {c.workload.workload_id: [("ecs_fargate", "x86_64")] for c in (web, api)}
    real = drift.present_cost

    for bad in (ValueError("x"), InvalidOperation()):

        def broken(c: DeployContext, *a: Any, err: Exception = bad, **kw: Any) -> Any:
            if c.workload.workload_id == "w-b":
                raise err
            return real(c, *a, **kw)

        monkeypatch.setattr(drift, "present_cost", broken)
        got, late = drift.app_readings([web, api], PASS, targets, n=N)
        assert late is False and got["w-b"] == [] and len(got[web.workload.workload_id]) == 1


def test_followed_takes_the_first_three_advised() -> None:
    plan = {
        "workloads": [
            {
                "workload_id": "w-1",
                "options": [
                    {
                        "option_id": "a",
                        "variant": "x",
                        "status": "recommended",
                        "saving": {"p50": "9"},
                    },
                    {"option_id": "b", "variant": "", "status": "blocked"},
                    {"option_id": "a", "variant": "x", "status": "listed"},  # second move
                    {"option_id": "c", "variant": "", "status": "listed", "saving": None},
                    {"option_id": "d", "variant": "y", "status": "listed", "saving": {"p50": "-1"}},
                    {"option_id": "e", "variant": "", "status": "listed"},
                ],
            }
        ]
    }
    got = followed(plan)
    assert got.pairs == {"w-1": [("a", "x"), ("c", ""), ("d", "y")]}
    assert got.recommended == {"w-1": {"a/x"}}
    assert got.advised["w-1"] == {("a", "x"), ("c", ""), ("d", "y"), ("e", "")}
    assert got.saving_p50 == {("w-1", "a/x"): Decimal(9), ("w-1", "d/y"): Decimal(-1)}
    assert followed({}).pairs == {}


# --- the schedule (X8) -----------------------------------------------------------------------


def test_drift_runs_twenty_minutes_after_profile_slot() -> None:
    c = uuid.uuid4()
    slot = profile_plan.slot_minute(c)
    at = costmap_jobs.drift_at(c, date(2026, 12, 21))
    assert at == datetime(2026, 12, 21, 4, 0, tzinfo=UTC) + timedelta(minutes=slot + 20)
    assert platform_jobs.TASK_TIMEOUTS["costmap:costmap.drift"] == 10 * 60
    assert platform_jobs.TASK_TIMEOUTS["costmap:costmap.drift"] > drift_jobs.DRIFT_TIMEOUT_S
    assert any(n.endswith("costmap.drift") for n in deploy_jobs.blueprint.tasks)


async def test_profile_tick_queues_drift_after_the_slot(  # type: ignore[no-untyped-def]
    app, client: AsyncClient, login, owner_sql, monkeypatch
) -> None:
    """The tick queues the profile and the drift check at slot + 20 minutes, under the
    profile's run lock in ``mutex`` mode, once (a second tick in the window queues nothing)."""
    from test_profile_job import accept, profiled_workspace

    from cloudoptics.platform.jobs import get_job_app

    w = await profiled_workspace(client, login, owner_sql, monkeypatch)
    accept(owner_sql, w)
    monkeypatch.setattr(costmap_jobs, "PROFILE_TASK", registered(costmap_jobs.PROFILE_TASK).name)
    monkeypatch.setattr(costmap_jobs, "DRIFT_TASK", registered(costmap_jobs.DRIFT_TASK).name)
    slot = profile_plan.slot_minute(uuid.UUID(w.connection))
    due = DAY1.replace(hour=4, minute=0) + timedelta(minutes=slot)
    try:
        assert await costmap_jobs.profile_tick(int(due.timestamp())) == 1
        assert await costmap_jobs.profile_tick(int(due.timestamp())) == 1  # queued: no-op
        rows = owner_sql(
            "SELECT task_name, queueing_lock, lock, lock_mode::text, scheduled_at "
            "FROM procrastinate_jobs WHERE args->>'connection_id' = %s ORDER BY id",
            w.connection,
        )
        c = w.connection
        assert [r[1:4] for r in rows] == [
            (f"costmap-profile:{c}", f"costmap-profile:{c}", "ordered"),
            (f"costmap-drift:{c}", f"costmap-profile:{c}", "mutex"),
        ]
        assert rows[0][4] is None
        assert rows[1][4] == DAY1.replace(hour=4, minute=0) + timedelta(minutes=slot + 20)
        assert rows[1][0].endswith("costmap.drift")
    finally:
        owner_sql("DELETE FROM procrastinate_jobs WHERE args->>'connection_id' = %s", w.connection)
        get_job_app.cache_clear()


# --- the job ---------------------------------------------------------------------------------


class Feed:
    """``drift.app_readings`` with the day's readings handed in (the simulator is tested
    above): records what the job asked for. ``gate`` is the application's gate the job sees
    (``_drift_app`` sets it on the assembled application)."""

    def __init__(self) -> None:
        self.today: dict[str, list[tuple[str, Decimal, bool]]] = {}
        self.calls: list[dict[str, list[tuple[str, str]]]] = []
        self.gate = PASS

    def __call__(
        self, contexts: Any, gate: Any, pairs: Any, **kw: Any
    ) -> tuple[dict[str, list[Reading]], bool]:
        self.calls.append({k: list(v) for k, v in pairs.items()})
        out: dict[str, list[Reading]] = {}
        for wid, wanted in pairs.items():
            items = {drift.item_of(*p) for p in wanted}
            out[wid] = [
                Reading(wid, item, m, p10, Decimal(100), Decimal(100) * (1 - m))
                for item, m, p10 in self.today.get(wid, [])
                if item in items
            ]
        return out, False


def _plan(wid: str, *, recommended: str = "ecs_fargate") -> dict[str, Any]:
    def opt(option: str, status: str, p50: str) -> dict[str, Any]:
        return {
            "workload_id": wid,
            "option_id": option,
            "variant": "x86_64",
            "status": status,
            "saving": {"p10": "1", "p50": p50, "p90": "99"},
        }

    options = [
        opt("ecs_fargate", "recommended" if recommended == "ecs_fargate" else "listed", "42.5"),
        opt("lambda_event", "recommended" if recommended == "lambda_event" else "listed", "30"),
        opt("ecs_express_mode", "listed", "-3"),
        opt("lambda_managed_instances", "listed", "-9"),  # the fourth: not followed
    ]
    return {"gate": {"status": "pass"}, "workloads": [{"workload_id": wid, "options": options}]}


async def _drift_app(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, **plan_kw: Any
) -> tuple[W, str, str, Feed, list[str]]:
    """The profiled three-tier workspace, its application's latest ready report holding a
    plan for one of its workloads, the readings fed in and the report queue recorded."""
    w, group = await profiled(client, login, owner_sql, monkeypatch)
    [(wid, snapshot)] = owner_sql(
        "SELECT workload_id, snapshot_id FROM map_workload WHERE group_id = %s "
        "ORDER BY workload_id LIMIT 1",
        group,
    )
    owner_sql(
        "INSERT INTO map_report (id, tenant_id, group_id, snapshot_id, status, created_at, plan) "
        "VALUES (%s, %s, %s, %s, 'ready', %s, %s)",
        uuid.uuid4(),
        w.tenant,
        group,
        snapshot,
        DAY1,
        json.dumps(_plan(wid, **plan_kw)),
    )
    feed = Feed()
    monkeypatch.setattr(drift_jobs, "app_readings", feed)
    real = drift_jobs._assemble

    async def gated(*a: Any, **kw: Any) -> Any:
        read, assembled = await real(*a, **kw)
        return read, replace(assembled, gate=feed.gate)

    monkeypatch.setattr(drift_jobs, "_assemble", gated)
    queued: list[str] = []

    async def record(tenant_id: uuid.UUID, group_id: uuid.UUID) -> None:
        queued.append(str(group_id))

    monkeypatch.setattr(drift_jobs, "_defer_report", record)
    monkeypatch.setattr(get_settings(), "costmap_deploy_review", False)
    return w, group, wid, feed, queued


def at_day(k: int) -> datetime:
    return DAY1 + timedelta(days=k, minutes=30)


async def run_day(  # type: ignore[no-untyped-def]
    owner_sql, w: W, k: int, *, fresh: bool = True, end: datetime | None = None
) -> drift_jobs.DriftRun:
    """Day ``k``'s check; ``fresh``: today's profile brought new tier-D data (else its window
    ends where yesterday's did); ``end``: the window's end, when given."""
    written = at_day(k) - timedelta(minutes=20) - (timedelta(0) if fresh else timedelta(days=1))
    owner_sql(
        "UPDATE map_profile SET computed_at = %s, window_h = tstzrange(lower(window_h), %s) "
        "WHERE connection_id = %s",
        written,
        end or written,
        w.connection,
    )
    return await drift_jobs.drift_run(uuid.UUID(w.tenant), uuid.UUID(w.connection), now=at_day(k))


def window(owner_sql, w: W, item: str) -> list[Decimal]:  # type: ignore[no-untyped-def]
    """The item's stored margin window (0082), oldest first."""
    [(margins,)] = owner_sql(
        "SELECT margins FROM map_drift_state WHERE connection_id = %s AND option_id = %s",
        w.connection,
        item,
    )
    return list(margins)


def states(owner_sql, w: W) -> dict[str, tuple[Any, ...]]:  # type: ignore[no-untyped-def]
    """Each item's stored state, its margin window last (so comparing two pins the window)."""
    rows = owner_sql(
        "SELECT option_id, state, days_in_state, last_margin, since, shown, withdraw_days, "
        "updated_at, margins FROM map_drift_state WHERE connection_id = %s ORDER BY option_id",
        w.connection,
    )
    return {r[0]: tuple(r[1:]) for r in rows}


async def test_crossed_queues_report(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, cw
) -> None:
    w, group, wid, feed, queued = await _drift_app(client, login, owner_sql, monkeypatch)
    try:
        feed.today = {wid: [(FARGATE, P, True), (LAMBDA, Decimal("0.05"), True)]}
        for k in range(WATCH_DAYS - 1):
            got = await run_day(owner_sql, w, k)
            assert (got.status, got.crossed, queued) == ("done", [], [])
        s = states(owner_sql, w)
        assert s[FARGATE][:5] == ("watching", 6, P, at_day(0).date(), True)
        assert s[LAMBDA][:3] == ("clear", 6, Decimal("0.05000"))
        got = await run_day(owner_sql, w, WATCH_DAYS - 1)
        assert got.crossed == [(wid, FARGATE)] and queued == [group]
        assert states(owner_sql, w)[FARGATE][:4] == ("crossed", 0, P, at_day(6).date())
        await run_day(owner_sql, w, WATCH_DAYS)  # still crossed: nothing more queued
        assert queued == [group]
        # The fourth option is not followed; the job asked for the report's first three.
        pairs = feed.calls[-1]
        assert pairs == {
            wid: [
                ("ecs_fargate", "x86_64"),
                ("lambda_event", "x86_64"),
                ("ecs_express_mode", "x86_64"),
            ]
        }
    finally:
        clear(owner_sql, w)


async def test_no_data_day_leaves_state_unchanged(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, cw
) -> None:
    """Fail closed: a day with no new tier-D data (the profile's window ends where it did at
    the last step: S5, whenever the profile was written), or with no reading for an item, is
    no step at all; it neither counts towards a run nor breaks one."""
    w, _, wid, feed, queued = await _drift_app(client, login, owner_sql, monkeypatch)
    try:
        feed.today = {wid: [(FARGATE, P, True)]}
        for k in range(3):
            await run_day(owner_sql, w, k)
        before = states(owner_sql, w)
        assert before[FARGATE][:2] == ("watching", 3)
        calls = len(feed.calls)
        got = await run_day(owner_sql, w, 3, fresh=False)
        assert (got.readings, got.stepped) == (0, 0)
        assert states(owner_sql, w) == before
        # Fargate has nothing new to read (the items never read yet still are).
        assert [("ecs_fargate", "x86_64") in c.get(wid, []) for c in feed.calls[calls:]] == [False]
        feed.today = {wid: []}  # new data later that day, but the item couldn't be read
        await run_day(owner_sql, w, 3)
        assert states(owner_sql, w) == before
        feed.today = {wid: [(FARGATE, P, True)]}
        await run_day(owner_sql, w, 4)  # 2 days after the last step: the run goes on
        assert states(owner_sql, w)[FARGATE][:2] == ("watching", 4)
        assert queued == []
    finally:
        clear(owner_sql, w)


async def test_job_twice_on_one_day_is_idempotent(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, cw
) -> None:
    w, group, wid, feed, queued = await _drift_app(client, login, owner_sql, monkeypatch)
    try:
        feed.today = {wid: [(FARGATE, P, True)]}
        await run_day(owner_sql, w, 0)
        first = states(owner_sql, w)
        again = await run_day(owner_sql, w, 0)
        assert again.stepped == 0 and states(owner_sql, w) == first
        assert first[FARGATE][:2] == ("watching", 1)
        for k in range(1, WATCH_DAYS):
            await run_day(owner_sql, w, k)
            await run_day(owner_sql, w, k)
        assert states(owner_sql, w)[FARGATE][:2] == ("crossed", 0)
        assert queued == [group]  # once
    finally:
        clear(owner_sql, w)


async def test_a_run_on_stale_targets_changes_nothing(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, cw
) -> None:
    """A run that read its targets before another run stepped the same data (the read is
    outside the connection's lock) steps nothing: the write re-reads the rows under the lock,
    and the upsert itself refuses a row stepped today or data no newer than its own."""
    w, _group, wid, feed, _ = await _drift_app(client, login, owner_sql, monkeypatch)
    try:
        feed.today = {wid: [(FARGATE, P, True)]}
        await run_day(owner_sql, w, 0)
        before = states(owner_sql, w)
        real = drift_jobs._targets

        async def stale(*a: Any) -> Any:
            got = await real(*a)
            return replace(got, data_end={}) if got is not None else None

        monkeypatch.setattr(drift_jobs, "_targets", stale)
        got = await run_day(owner_sql, w, 1, fresh=False)  # the data day 0 stepped on
        assert (got.readings, got.stepped, states(owner_sql, w)) == (1, 0, before)
        monkeypatch.setattr(drift_jobs, "_targets", real)
        [(end,)] = owner_sql(
            "SELECT data_end FROM map_drift_state WHERE connection_id = %s AND option_id = %s",
            w.connection,
            FARGATE,
        )

        def day(k: int) -> datetime:
            return datetime.combine(at_day(k).date(), datetime.min.time(), UTC)

        # The same data two days on; newer data on the day it last stepped.
        for data_end, day_start in ((end, day(2)), (end + timedelta(days=1), day(0))):
            async with get_sessionmaker()() as db, db.begin():
                await scope(db, tenant_id=uuid.UUID(w.tenant))
                done = await db.execute(
                    drift_jobs.UPSERT_DRIFT,
                    {
                        "t": uuid.UUID(w.tenant),
                        "c": uuid.UUID(w.connection),
                        "w": wid,
                        "item": FARGATE,
                        "state": "crossed",
                        "days": 0,
                        "margin": P,
                        "since": at_day(1).date(),
                        "shown": True,
                        "withdraw": 0,
                        "at": at_day(1),
                        "data_end": data_end,
                        "margins": [P],
                        "day_start": day_start,
                    },
                )
                assert done.rowcount == 0  # type: ignore[attr-defined]
        assert states(owner_sql, w) == before
    finally:
        clear(owner_sql, w)


async def test_the_job_keeps_each_items_margin_window(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, cw
) -> None:
    """3d-37b (0082): each step stores the item's last LONG_WINDOW (28) margins, oldest first;
    the next step reads them back and the report's boundary carries a crossed item's window
    while its last step is at most MAX_GAP_DAYS old (``BOUNDARY_ROWS`` reads ``updated_at``;
    an older window is frozen, round 6). More than two days without a step restart the run but
    keep the window (round 6 verify); more than WINDOW_GAP_DAYS (28) restart the window with the
    day's margin. The column refuses more than 28 margins or a NULL one."""
    w, group, wid, feed, _ = await _drift_app(client, login, owner_sql, monkeypatch)

    async def boundary_on(k: int) -> Boundary:
        async with get_sessionmaker()() as db:
            read, _ = await deploy_jobs._assemble(
                db, uuid.UUID(w.tenant), uuid.UUID(group), now=at_day(k)
            )
        return read.boundary

    try:
        days = [Decimal("0.11") + Decimal("0.01") * k for k in range(31)]  # crossed on day 6
        for k, m in enumerate(days):
            feed.today = {wid: [(FARGATE, m, True)]}
            await run_day(owner_sql, w, k)
            assert window(owner_sql, w, FARGATE) == days[max(0, k - 27) : k + 1]
        assert states(owner_sql, w)[FARGATE][:3] == ("crossed", 0, days[-1])
        fargate = (wid, "ecs_fargate", "x86_64")
        last = len(days) - 1  # the day of the last step
        for k in (last, last + 1, last + MAX_GAP_DAYS):
            assert (await boundary_on(k)).crossed_margins == {fargate: tuple(days[3:])}
        frozen = await boundary_on(last + MAX_GAP_DAYS + 1)
        assert fargate in frozen.crossed and frozen.crossed_margins == {}
        # Days 31-33 without a step, then day 34: the run restarts, the window goes on (and
        # the report uses it again, its last step being today's).
        feed.today = {wid: [(FARGATE, P, True)]}
        back = last + MAX_GAP_DAYS + 2
        await run_day(owner_sql, w, back)
        assert window(owner_sql, w, FARGATE) == [*days[4:], P]
        assert (await boundary_on(back)).crossed_margins == {fargate: (*days[4:], P)}
        # More than WINDOW_GAP_DAYS without a step: the window starts again with the day's.
        await run_day(owner_sql, w, back + WINDOW_GAP_DAYS + 1)
        assert window(owner_sql, w, FARGATE) == [P]
        for bad in ("{" + ",".join(["0.1"] * (LONG_WINDOW + 1)) + "}", "{0.1,NULL}"):
            with pytest.raises(psycopg.errors.CheckViolation, match="margins_window"):
                owner_sql(
                    "UPDATE map_drift_state SET margins = %s::numeric[] WHERE connection_id = %s",
                    bad,
                    w.connection,
                )
        assert window(owner_sql, w, FARGATE) == [P]
        full = "{" + ",".join(["0.1"] * LONG_WINDOW) + "}"
        owner_sql(
            "UPDATE map_drift_state SET margins = %s::numeric[] WHERE connection_id = %s",
            full,
            w.connection,
        )
        assert window(owner_sql, w, FARGATE) == [Decimal("0.1")] * LONG_WINDOW
    finally:
        clear(owner_sql, w)


async def test_the_job_keeps_a_window_only_across_a_gap_the_workload_shared(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, cw
) -> None:
    """Round 6 verify 2 (review of a7c39aa): the job hands ``drift.step`` the last step days of
    the workload's other rows, as read before the day's steps. Lambda can't be priced for three
    days while Fargate is read (a gap only Lambda had): its run restarts and its window starts
    again with the day's margin. Then the workload has no data for three days while another
    workload is read throughout (an outage of this workload): both its rows keep their windows,
    and the other workload's rows don't count."""
    w, group, wid, feed, _ = await _drift_app(client, login, owner_sql, monkeypatch)
    [(other,)] = owner_sql(
        "SELECT workload_id FROM map_workload WHERE group_id = %s AND workload_id <> %s "
        "ORDER BY workload_id LIMIT 1",
        group,
        wid,
    )
    plan = _plan(wid)
    plan["workloads"] += _plan(other)["workloads"]
    owner_sql("UPDATE map_report SET plan = %s WHERE group_id = %s", json.dumps(plan), group)

    def window_of(workload: str, item: str) -> list[Decimal]:
        [(margins,)] = owner_sql(
            "SELECT margins FROM map_drift_state WHERE connection_id = %s AND workload_id = %s "
            "AND option_id = %s",
            w.connection,
            workload,
            item,
        )
        return list(margins)

    try:
        both = [(FARGATE, P, True), (LAMBDA, P, True)]
        feed.today = {wid: both, other: both}
        for k in range(10):
            await run_day(owner_sql, w, k)
        assert [len(window_of(x, i)) for x in (wid, other) for i in (FARGATE, LAMBDA)] == [10] * 4
        # Days 10-12: Lambda can't be priced, Fargate is read; day 13 both are.
        feed.today = {wid: [(FARGATE, P, True)], other: both}
        for k in range(10, 13):
            await run_day(owner_sql, w, k)
        feed.today = {wid: both, other: both}
        await run_day(owner_sql, w, 13)
        assert window_of(wid, LAMBDA) == [P]  # a7c39aa: [P] * 11, read across Fargate's days
        assert window_of(wid, FARGATE) == [P] * 14
        # Days 14-16: no data for this workload (the other is read); day 17 both rows are.
        feed.today = {other: both}
        for k in range(14, 17):
            await run_day(owner_sql, w, k)
        feed.today = {wid: both, other: both}
        await run_day(owner_sql, w, 17)
        assert window_of(wid, FARGATE) == [P] * 15
        assert window_of(wid, LAMBDA) == [P] * 2
        assert [len(window_of(other, i)) for i in (FARGATE, LAMBDA)] == [18, 18]
    finally:
        clear(owner_sql, w)


async def test_job_skips_when_off(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, cw
) -> None:
    w, _group, _wid, feed, _ = await _drift_app(client, login, owner_sql, monkeypatch)
    try:
        await run_day(owner_sql, w, 0)
        calls = len(feed.calls)
        monkeypatch.setattr(get_settings(), "costmap_deploy_workspaces", str(uuid.uuid4()))
        assert (await run_day(owner_sql, w, 1)).status == "skipped"
        monkeypatch.setattr(get_settings(), "costmap_deploy_workspaces", w.tenant)
        owner_sql("UPDATE cloud_connection SET cw_accepted_at = NULL WHERE id = %s", w.connection)
        assert (await run_day(owner_sql, w, 1)).status == "skipped"
        assert len(feed.calls) == calls
    finally:
        clear(owner_sql, w)


async def test_gate_not_passing_is_no_reading_and_keeps_every_row(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, cw
) -> None:
    """S3 and B2: a day the application's gate fails or isn't judged gives no reading (the
    simulator isn't asked), steps nothing and deletes nothing; an item that drops out of the
    top three (a 3rd/4th swap) keeps its row, unstepped, and steps again when it returns."""
    w, group, wid, feed, queued = await _drift_app(client, login, owner_sql, monkeypatch)
    try:
        feed.today = {wid: [(FARGATE, P, True), (LAMBDA, P, True), (EXPRESS, LOW, True)]}
        for k in range(3):
            await run_day(owner_sql, w, k)
        before = states(owner_sql, w)
        assert set(before) == {FARGATE, LAMBDA, EXPRESS}
        for gate in (FAIL, NOT_JUDGED):
            feed.gate = gate
            calls = len(feed.calls)
            got = await run_day(owner_sql, w, 3)
            assert (got.status, got.readings, got.stepped, len(feed.calls)) == ("done", 0, 0, calls)
            assert states(owner_sql, w) == before
        feed.gate = PASS
        # The report swaps the 3rd and 4th: Express Mode is no longer followed but stays.
        swapped = _plan(wid)
        opts = swapped["workloads"][0]["options"]
        opts[2], opts[3] = opts[3], opts[2]
        owner_sql("UPDATE map_report SET plan = %s WHERE group_id = %s", json.dumps(swapped), group)
        await run_day(owner_sql, w, 4)
        now = states(owner_sql, w)
        assert set(now) == {FARGATE, LAMBDA, EXPRESS} and now[EXPRESS] == before[EXPRESS]
        assert now[FARGATE][:2] == ("watching", 4)  # day 4 joins days 0-2: no gap over 2 days
        back = json.dumps(_plan(wid))
        owner_sql("UPDATE map_report SET plan = %s WHERE group_id = %s", back, group)
        await run_day(owner_sql, w, 5)
        # Back in the top three: it steps again, its state never lost (3 days since its last
        # step restart its run, S4).
        assert states(owner_sql, w)[EXPRESS][:4] == ("clear", 1, LOW, at_day(0).date())
        assert queued == []
    finally:
        clear(owner_sql, w)


async def test_gap_restarts_the_run_and_stale_data_is_no_reading(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, cw
) -> None:
    """S4: more than two days since the last step restart the run (no crossing from it). S5:
    fresh means new tier-D data: a window that ended more than two days ago gives no reading,
    and the data_end stored with each step is what the next one must pass."""
    w, _group, wid, feed, queued = await _drift_app(client, login, owner_sql, monkeypatch)
    try:
        feed.today = {wid: [(FARGATE, P, True)]}
        stale = at_day(0) - timedelta(days=MAX_GAP_DAYS, minutes=1)
        got = await run_day(owner_sql, w, 0, end=stale)
        assert (got.readings, states(owner_sql, w)) == (0, {})
        for k in (1, 2, 4, 5, 6):
            await run_day(owner_sql, w, k)
        assert states(owner_sql, w)[FARGATE][:2] == ("watching", 5)  # days 1, 2, 4, 5, 6
        [(end,)] = owner_sql(
            "SELECT data_end FROM map_drift_state WHERE connection_id = %s AND option_id = %s",
            w.connection,
            FARGATE,
        )
        assert end == at_day(6) - timedelta(minutes=20)
        # Days 7-9 without a step, then day 10: 4 days since the last step, the run restarts.
        got = await run_day(owner_sql, w, 10)
        s = states(owner_sql, w)[FARGATE]
        assert (s[0], s[1], s[3]) == ("watching", 1, at_day(10).date()) and got.crossed == []
        assert queued == []
    finally:
        clear(owner_sql, w)


async def test_rows_go_only_when_really_gone(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, cw
) -> None:
    """N2: a row goes when its option leaves the workload's plan or the catalogue, or its
    workload leaves every application's plan, so a returning id starts afresh; a paused
    workload, a blocked option or a withdrawn one keeps its row."""
    w, group, wid, feed, _ = await _drift_app(client, login, owner_sql, monkeypatch)
    try:
        feed.today = {wid: [(FARGATE, P, True), (LAMBDA, P, True), (EXPRESS, LOW, True)]}
        await run_day(owner_sql, w, 0)
        owner_sql(
            "INSERT INTO map_drift_state (tenant_id, connection_id, workload_id, option_id, "
            "state, days_in_state, last_margin, since, shown, withdraw_days, data_end) VALUES "
            "(%s, %s, %s, 'no_such_option/x86_64', 'clear', 1, 0, %s, false, 0, %s), "
            "(%s, %s, 'w-00000000000000ff', %s, 'crossed', 0, 0.2, %s, true, 0, %s)",
            w.tenant,
            w.connection,
            wid,
            D0,
            at_day(0),
            w.tenant,
            w.connection,
            FARGATE,
            D0,
            at_day(0),
        )
        owner_sql(
            "UPDATE map_drift_state SET withdraw_days = %s "
            "WHERE connection_id = %s AND option_id = %s",
            WITHDRAW_DAYS,
            w.connection,
            LAMBDA,
        )
        later = _plan(wid)
        opts = later["workloads"][0]["options"]
        opts[1]["status"] = "blocked"  # Lambda: still in the plan, withdrawn: stays
        del opts[2]  # Express Mode: gone from the workload's plan
        owner_sql("UPDATE map_report SET plan = %s WHERE group_id = %s", json.dumps(later), group)
        got = await run_day(owner_sql, w, 1)
        assert got.swept == 3
        assert set(states(owner_sql, w)) == {FARGATE, LAMBDA}
        # A paused workload (no options this run) says nothing: its rows stay.
        paused = {
            "gate": {"status": "pass"},
            "workloads": [{"workload_id": wid, "reason_key": "profile_outdated", "options": []}],
        }
        owner_sql("UPDATE map_report SET plan = %s WHERE group_id = %s", json.dumps(paused), group)
        assert (await run_day(owner_sql, w, 2)).swept == 0
        assert set(states(owner_sql, w)) == {FARGATE, LAMBDA}
        # Out of every application (regrouped or removed): its rows go.
        other = {"gate": {"status": "pass"}, "workloads": [{"workload_id": "w-00000000000000ee"}]}
        owner_sql("UPDATE map_report SET plan = %s WHERE group_id = %s", json.dumps(other), group)
        assert (await run_day(owner_sql, w, 3)).swept == 2
        assert states(owner_sql, w) == {}
    finally:
        clear(owner_sql, w)


async def test_job_reads_in_utc(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, cw
) -> None:
    """N1: a naive time is UTC, any other is converted: the day is the UTC day."""
    w, _, wid, feed, _ = await _drift_app(client, login, owner_sql, monkeypatch)
    try:
        feed.today = {wid: [(FARGATE, P, True)]}
        late = at_day(0).replace(hour=23)
        owner_sql(
            "UPDATE map_profile SET window_h = tstzrange(lower(window_h), %s) "
            "WHERE connection_id = %s",
            late - timedelta(minutes=20),
            w.connection,
        )
        tz = timezone(timedelta(hours=5))
        await drift_jobs.drift_run(
            uuid.UUID(w.tenant), uuid.UUID(w.connection), now=late.astimezone(tz)
        )
        assert states(owner_sql, w)[FARGATE][3] == late.date()  # not the next day in +05:00
        assert drift_jobs.utc(late.replace(tzinfo=None)) == late
        assert drift_jobs.utc(late.astimezone(tz)).tzinfo == UTC
    finally:
        clear(owner_sql, w)


async def test_withdrawal_reaches_the_report(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, cw
) -> None:
    """14 days at or below zero while recommended: withdrawn once, a report queued, and the
    report job reads it at its boundary (the facts hash changes with it). A listed item is
    never counted. While the report still advises it the withdrawn item is followed, past the
    first three; once it is blocked its row stays, to reinstate it on crossing."""
    w, group, wid, feed, queued = await _drift_app(client, login, owner_sql, monkeypatch)
    try:
        feed.today = {wid: [(FARGATE, Decimal(0), False), (EXPRESS, Decimal(-1), False)]}
        for k in range(WITHDRAW_DAYS - 1):
            await run_day(owner_sql, w, k)
        s = states(owner_sql, w)
        assert (s[FARGATE][4:6], s[EXPRESS][4:6], queued) == ((True, 13), (False, 0), [])
        got = await run_day(owner_sql, w, WITHDRAW_DAYS - 1)
        assert got.withdrawn == [(wid, FARGATE)] and queued == [group]
        assert states(owner_sql, w)[FARGATE][4:6] == (False, WITHDRAW_DAYS)
        again = await run_day(owner_sql, w, WITHDRAW_DAYS)  # still withdrawn: nothing more
        assert again.withdrawn == [] and queued == [group]
        async with get_sessionmaker()() as db:
            read, assembled = await deploy_jobs._assemble(
                db, uuid.UUID(w.tenant), uuid.UUID(group), now=at_day(WITHDRAW_DAYS)
            )
        fargate, lam = (wid, "ecs_fargate", "x86_64"), (wid, "lambda_event", "x86_64")
        assert read.boundary == Boundary(
            held=frozenset({fargate}),  # the previous report's recommendation
            shown=frozenset(),
            crossed=frozenset(),
            withdrawn=frozenset({fargate}),
            seen=frozenset({wid}),
        )
        rid, t, g = uuid.uuid4(), uuid.UUID(w.tenant), uuid.UUID(group)
        hashed = deploy_jobs.report_rows(read, assembled, rid, t, g).facts_hash
        empty = replace(read, boundary=NO_BOUNDARY)
        assert hashed != deploy_jobs.report_rows(empty, assembled, rid, t, g).facts_hash
        assert deploy_jobs.report_rows(read, assembled, rid, t, g).facts_hash == hashed
        # The planner gets it (``plan_for`` hands it to ``make_plan``).
        handed: list[Any] = []

        def spy(*a: Any, **kw: Any) -> Any:
            handed.append(kw["boundary"])
            raise RuntimeError("stop")

        real_plan = deploy_jobs.make_plan
        monkeypatch.setattr(deploy_jobs, "make_plan", spy)
        with pytest.raises(RuntimeError, match="stop"):
            deploy_jobs.plan_for(read, assembled, deadline=0.0)
        monkeypatch.setattr(deploy_jobs, "make_plan", real_plan)
        assert handed == [read.boundary]
        # The next report lists it fourth (traffic changed): still followed, to reinstate it.
        later = _plan(wid, recommended="lambda_event")
        opts = later["workloads"][0]["options"]
        opts.append(opts.pop(0))
        owner_sql("UPDATE map_report SET plan = %s WHERE group_id = %s", json.dumps(later), group)
        await run_day(owner_sql, w, WITHDRAW_DAYS + 1)
        assert feed.calls[-1] == {
            wid: [
                ("lambda_event", "x86_64"),
                ("ecs_express_mode", "x86_64"),
                ("lambda_managed_instances", "x86_64"),
                ("ecs_fargate", "x86_64"),
            ]
        }
        async with get_sessionmaker()() as db:
            read, _ = await deploy_jobs._assemble(
                db, uuid.UUID(w.tenant), uuid.UUID(group), now=at_day(WITHDRAW_DAYS + 1)
            )
        assert read.boundary.held == {lam} and read.boundary.withdrawn == {fargate}
        # Blocked (not advised): not followed, but the withdrawn row stays.
        opts[-1]["status"] = "blocked"
        owner_sql("UPDATE map_report SET plan = %s WHERE group_id = %s", json.dumps(later), group)
        feed.today[wid].append((LAMBDA, Decimal("0.05"), True))
        await run_day(owner_sql, w, WITHDRAW_DAYS + 2)
        assert set(states(owner_sql, w)) == {FARGATE, LAMBDA, EXPRESS}
        assert states(owner_sql, w)[FARGATE][5] == WITHDRAW_DAYS
    finally:
        clear(owner_sql, w)


async def test_the_boundary_reads_the_last_report_whose_gate_passed(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, cw
) -> None:
    """S8: a later ready report whose gate failed recommends nothing and advises on nothing;
    the report job's boundary comes from the latest ready report whose gate passed, so its
    recommendation is still held and the workload still seen (a new option waits for its
    crossing), with no drift row at all."""
    w, group, wid, _feed, _ = await _drift_app(client, login, owner_sql, monkeypatch)
    try:
        failed = _plan(wid)
        failed["gate"] = {"status": "fail"}
        for o in failed["workloads"][0]["options"]:
            o["status"], o["reason_key"] = "listed", "gate_failed"
        [(snapshot,)] = owner_sql("SELECT snapshot_id FROM map_report WHERE group_id = %s", group)
        owner_sql(
            "INSERT INTO map_report (id, tenant_id, group_id, snapshot_id, status, created_at, "
            "plan) VALUES (%s, %s, %s, %s, 'ready', %s, %s)",
            uuid.uuid4(),
            w.tenant,
            group,
            snapshot,
            DAY1 + timedelta(hours=1),
            json.dumps(failed),
        )
        async with get_sessionmaker()() as db:
            read, _ = await deploy_jobs._assemble(
                db, uuid.UUID(w.tenant), uuid.UUID(group), now=at_day(1)
            )
        assert read.boundary == Boundary(
            held=frozenset({(wid, "ecs_fargate", "x86_64")}), seen=frozenset({wid})
        )
    finally:
        clear(owner_sql, w)


async def test_an_item_no_longer_advised_has_to_cross_again(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, cw
) -> None:
    """N5: an item the latest report still holds but no longer advises (blocked, say) loses
    its ``shown`` and its run at the next check (the sweep), so when it comes back it is a new
    option and has to cross again before it is recommended. An advised item keeps its run."""
    w, group, wid, feed, _ = await _drift_app(client, login, owner_sql, monkeypatch)
    try:
        feed.today = {wid: [(FARGATE, P, True), (LAMBDA, P, True), (EXPRESS, P, True)]}
        for k in range(WATCH_DAYS):
            await run_day(owner_sql, w, k)
        s = states(owner_sql, w)
        assert (s[FARGATE][0], s[FARGATE][4], s[LAMBDA][0]) == ("crossed", True, "crossed")
        # Lambda was withdrawn (say) and has passed again since: its withdrawal outlives a reset.
        owner_sql(
            "UPDATE map_drift_state SET withdraw_days = %s, shown = false "
            "WHERE connection_id = %s AND option_id = %s",
            WITHDRAW_DAYS,
            w.connection,
            LAMBDA,
        )
        blocked = _plan(wid)
        for o in blocked["workloads"][0]["options"][:2]:
            o["status"] = "blocked"
        owner_sql("UPDATE map_report SET plan = %s WHERE group_id = %s", json.dumps(blocked), group)
        got = await run_day(owner_sql, w, WATCH_DAYS)
        s = states(owner_sql, w)
        assert s[FARGATE][:2] + s[FARGATE][3:6] == ("clear", 0, at_day(WATCH_DAYS).date(), False, 0)
        assert s[LAMBDA][:2] + s[LAMBDA][4:6] == ("clear", 0, False, WITHDRAW_DAYS)
        assert s[EXPRESS][0] == "crossed" and got.reset == 2  # Express Mode: still advised
        # The reset empties the margin window too (3d-37b); Express Mode keeps its readings
        # (days 0-7).
        assert window(owner_sql, w, FARGATE) == window(owner_sql, w, LAMBDA) == []
        assert window(owner_sql, w, EXPRESS) == [P] * (WATCH_DAYS + 1)
        again = await run_day(owner_sql, w, WATCH_DAYS + 1)  # already reset: nothing more
        assert again.reset == 0
        async with get_sessionmaker()() as db:
            read, _ = await deploy_jobs._assemble(
                db, uuid.UUID(w.tenant), uuid.UUID(group), now=at_day(WATCH_DAYS + 1)
            )
        fargate = (wid, "ecs_fargate", "x86_64")
        b = read.boundary
        assert fargate not in b.held | b.shown | b.crossed and wid in b.seen
        express = (wid, "ecs_express_mode", "x86_64")
        assert b.crossed_margins == {express: (P,) * (WATCH_DAYS + 2)}  # day 8 stepped it too
        unblocked = ev("ecs_fargate", workload_id=wid, status="recommended")
        [e] = recommend([unblocked], PASS, False, False, boundary=b)
        assert (e.status, e.reason_key) == ("listed", SAVING_NOT_STEADY)
    finally:
        clear(owner_sql, w)


async def test_shown_is_the_reports_recommendation_and_sticky(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, cw
) -> None:
    """``shown`` is the latest ready report's recommendation, approved or not (the report holds
    an incumbent either way, so its days at or below zero must count), and it is sticky: a
    report that recommends another option leaves it shown; a listed item never is."""
    w, group, wid, feed, _ = await _drift_app(client, login, owner_sql, monkeypatch)
    monkeypatch.setattr(get_settings(), "costmap_deploy_review", True)
    try:
        feed.today = {wid: [(FARGATE, Decimal(0), False), (LAMBDA, Decimal(0), False)]}
        await run_day(owner_sql, w, 0)
        s = states(owner_sql, w)
        assert (s[FARGATE][4:6], s[LAMBDA][4:6]) == ((True, 1), (False, 0))
        other = json.dumps(_plan(wid, recommended="lambda_event"))
        owner_sql("UPDATE map_report SET plan = %s WHERE group_id = %s", other, group)
        await run_day(owner_sql, w, 1)
        s = states(owner_sql, w)
        assert (s[FARGATE][4:6], s[LAMBDA][4:6]) == ((True, 2), (True, 1))
    finally:
        clear(owner_sql, w)


async def test_withdrawal_keeps_build_request_and_marks_it_changed(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, cw
) -> None:
    """25b's rules: the withdrawn recommendation stays in the plan as listed (traffic
    changed), its approval stays live, the build request on it is kept and marked changed;
    reinstated, the approval holds again under the same key."""
    w, group, rid = await _ready(client, login, owner_sql, monkeypatch)
    try:
        contexts = two_workloads()
        plan = make_plan(contexts, PASS, review_on=True, n=N)
        e = _recommended(plan)
        req = await _approved_with_request(owner_sql, w, group, rid, plan, contexts)
        gone = Boundary(withdrawn=frozenset({(e.workload_id, e.option_id, e.variant)}))
        out = make_plan(contexts, PASS, review_on=True, n=N, boundary=gone)
        [now] = [
            o
            for wp in out.workloads
            for o in wp.options
            if (o.option_id, o.variant) == (e.option_id, e.variant)
            and o.workload_id == e.workload_id
        ]
        assert (now.status, now.reason_key, now.review_needed) == ("listed", TRAFFIC_CHANGED, False)
        assert REASON_TEXT[TRAFFIC_CHANGED]
        [nxt] = [o for wp in out.workloads for o in wp.options if o.status == "recommended"]
        got = await _sync(w.tenant, group, rid, out, contexts)
        # The next-best option is up for review; the withdrawn one's approval stays live.
        assert (got.created, got.withdrawn, got.superseded, got.requests_changed) == (1, 0, 0, 1)
        assert reviews(owner_sql, group) == sorted(
            [(e.option_id, e.variant, "approved"), (nxt.option_id, nxt.variant, "pending")]
        )
        assert owner_sql(
            "SELECT status, changed_at IS NOT NULL FROM map_build_request WHERE id = %s", req
        ) == [("open", True)]
        # Reinstated: the approval holds under the same key; the other stays in the plan, live.
        back = await _sync(w.tenant, group, rid, plan, contexts)
        assert (back.created, back.kept, back.withdrawn, back.superseded) == (0, 1, 0, 0)
        assert reviews(owner_sql, group) == sorted(
            [(e.option_id, e.variant, "approved"), (nxt.option_id, nxt.variant, "pending")]
        )
        [key] = [r[2] for r in _reviews(owner_sql, group) if r[0] == "approved"]
        assert key == decision_key(e, contexts[0].answers, _v(plan))
    finally:
        clear(owner_sql, w)


def reviews(owner_sql, group: str) -> list[tuple[str, str, str]]:  # type: ignore[no-untyped-def]
    return owner_sql(
        "SELECT option_id, variant, status FROM map_review WHERE group_id = %s "
        "ORDER BY option_id, variant, status",
        group,
    )


def test_withdrawn_option_lets_the_next_one_be_recommended() -> None:
    contexts = two_workloads()
    plan = make_plan(contexts, PASS, review_on=True, n=N)
    e = _recommended(plan)
    gone = Boundary(withdrawn=frozenset({(e.workload_id, e.option_id, e.variant)}))
    out = make_plan(contexts, PASS, review_on=True, n=N, boundary=gone)
    mine = next(wp for wp in out.workloads if wp.workload_id == e.workload_id)
    best = [o for o in mine.options if o.status == "recommended"]
    assert len(best) == 1 and (best[0].option_id, best[0].variant) != (e.option_id, e.variant)
    elsewhere = Boundary(withdrawn=frozenset({("w-x", "a", "b")}))
    other = make_plan(contexts, PASS, review_on=True, n=N, boundary=elsewhere)
    assert canonical(other) == canonical(plan)


# --- the route -------------------------------------------------------------------------------


def drift_path(w: W, group: str) -> str:
    return f"/v1/tenants/{w.tenant}/map/applications/{group}/drift"


def _review(  # type: ignore[no-untyped-def]
    owner_sql, w: W, group: str, wid: str, item: str, review: str | None, *, status: str
) -> None:
    """The latest ready report's option row for ``item`` with its ``review`` (0074): what the
    customer read routes gate on (#192)."""
    [(rid,)] = owner_sql(
        "SELECT id FROM map_report WHERE group_id = %s ORDER BY created_at DESC, id DESC LIMIT 1",
        group,
    )
    option, variant = drift.split_item(item)
    owner_sql(
        "INSERT INTO map_option_eval (tenant_id, report_id, workload_id, option_id, variant, "
        "status, review) VALUES (%s, %s, %s, %s, %s, %s, %s) ON CONFLICT (tenant_id, report_id, "
        "workload_id, option_id, variant) DO UPDATE SET review = EXCLUDED.review",
        w.tenant,
        rid,
        wid,
        option,
        variant,
        status,
        review,
    )


def _needed(owner_sql, group: str, wid: str, needed: bool) -> None:  # type: ignore[no-untyped-def]
    """Whether the latest report asked for review of its recommendation (``review_needed``)."""
    plan = _plan(wid)
    plan["workloads"][0]["options"][0]["review_needed"] = needed
    owner_sql("UPDATE map_report SET plan = %s WHERE group_id = %s", json.dumps(plan), group)


async def test_drift_route_roles_and_review_gate(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, cw
) -> None:
    w, group, wid, feed, _ = await _drift_app(client, login, owner_sql, monkeypatch)
    try:
        feed.today = {wid: [(FARGATE, P, True), (LAMBDA, Decimal("-0.04321"), False)]}
        await run_day(owner_sql, w, 0)
        viewer = await as_role(client, login, owner_sql, w.tenant, "viewer")
        r = await client.get(drift_path(w, group), headers=viewer)
        assert r.status_code == 200, r.text
        body = r.json()
        assert body == {
            "workloads": [
                {
                    "workloadId": wid,
                    "optionId": FARGATE,
                    "state": "watching",
                    "sinceDate": at_day(0).date().isoformat(),
                    "marginPct": "12.000",
                },
                {
                    "workloadId": wid,
                    "optionId": LAMBDA,
                    "state": "clear",
                    "sinceDate": at_day(0).date().isoformat(),
                    "marginPct": "-4.321",
                },
            ]
        }

        # N4 and #192: the customer read routes' gate (the report's option row and its review,
        # review on now); an approved review elsewhere (map_review) changes nothing.
        async def margins() -> list[str | None]:
            got = (await client.get(drift_path(w, group), headers=viewer)).json()["workloads"]
            return [x["marginPct"] for x in got]

        monkeypatch.setattr(get_settings(), "costmap_deploy_review", True)
        assert await margins() == [None, "-4.321"]  # no stored review: never approved
        for review, review_on, want in (
            ("pending", True, [None, "-4.321"]),
            ("approved", True, ["12.000", "-4.321"]),
        ):
            monkeypatch.setattr(get_settings(), "costmap_deploy_review", review_on)
            _review(owner_sql, w, group, wid, FARGATE, review, status="recommended")
            assert await margins() == want, (review, review_on)
        _review(owner_sql, w, group, wid, FARGATE, "pending", status="recommended")
        owner_sql(
            "INSERT INTO map_review (id, tenant_id, group_id, workload_id, option_id, "
            "variant, decision_key, status) VALUES (gen_random_uuid(), %s, %s, %s, "
            "'ecs_fargate', 'x86_64', %s, 'approved')",
            w.tenant,
            group,
            wid,
            bytes(32),
        )
        assert await margins() == [None, "-4.321"]
        _write("deploy.drift.json", body, {})
        # Off for the workspace: the exact 404.
        monkeypatch.setattr(get_settings(), "costmap_deploy", False)
        r = await client.get(drift_path(w, group), headers=w.headers)
        assert (r.status_code, r.json()) == (404, NOT_AVAILABLE)
    finally:
        clear(owner_sql, w)


def test_item_view_is_the_read_routes_gate() -> None:
    """#192's rule (``deploy_views.is_hidden``): a recommended option is hidden unless its row's
    review is approved, when it needed review or review is on now; listed options never; an
    item with no option in the report, or no report, is hidden (fail closed). Pending is only
    a hidden option whose review is pending."""
    wid = "w-0123456789abcdef"
    plan = _plan(wid)
    opts = plan["workloads"][0]["options"]

    def view(review: str | None, *, needed: bool, review_on: bool, item: str = FARGATE) -> Any:
        opts[0]["review_needed"] = needed
        stored = digest_views.Stored(
            report_id="r",
            created_at=DAY1,
            plan=plan,
            reviews={(wid, "ecs_fargate", "x86_64"): review},
            labels={},
            review_on=review_on,
        )
        return drift_digest.item_view(stored)(wid, item)

    assert view("approved", needed=True, review_on=True) == (False, False)
    assert view("pending", needed=True, review_on=True) == (True, True)
    assert view("pending", needed=True, review_on=False) == (True, True)
    assert view("rejected", needed=True, review_on=True) == (True, False)  # (a)
    assert view(None, needed=False, review_on=True) == (True, False)  # (b): gated at read time
    assert view(None, needed=False, review_on=False) == (False, False)
    assert view(None, needed=True, review_on=True, item=LAMBDA) == (False, False)  # listed
    assert view("approved", needed=True, review_on=True, item="x/y") == (True, False)
    assert drift_digest.item_view(None)(wid, FARGATE) == (True, False)


async def test_rejected_or_read_time_gated_options_show_no_margin_and_no_line(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, cw
) -> None:
    """#192 integration: (a) an option Cloudboosta rejected (the pack leaves it out) and (b) one
    the read-time gate hides since review was turned on (its report was made with review off:
    no stored review, and the pack looks normal) give no margin on the route and no digest
    line; approved, both show; pending, the digest says Cloudboosta is checking."""
    w, group, wid, feed, _ = await _drift_app(client, login, owner_sql, monkeypatch)
    try:
        feed.today = {wid: [(FARGATE, P, True)]}
        for k in range(WATCH_DAYS):
            await run_day(owner_sql, w, k)
        crossed = at_day(WATCH_DAYS - 1).date()
        week = crossed - timedelta(days=crossed.weekday())
        viewer = await as_role(client, login, owner_sql, w.tenant, "viewer")

        async def seen(review_on: bool) -> tuple[Any, list[drift_digest.DriftLine]]:
            monkeypatch.setattr(get_settings(), "costmap_deploy_review", review_on)
            got = (await client.get(drift_path(w, group), headers=viewer)).json()["workloads"]
            return [x["marginPct"] for x in got], await _lines(w, week, review_on=review_on)

        _needed(owner_sql, group, wid, True)
        _review(owner_sql, w, group, wid, FARGATE, "rejected", status="recommended")
        assert await seen(True) == ([None], [])  # (a)
        _needed(owner_sql, group, wid, False)
        _review(owner_sql, w, group, wid, FARGATE, None, status="recommended")
        assert await seen(True) == ([None], [])  # (b)
        margins, [line] = await seen(False)  # review off, as the report was made: shown
        assert (margins, line.saving_usd) == (["12.000"], Decimal("42.5"))
        _review(owner_sql, w, group, wid, FARGATE, "approved", status="recommended")
        margins, [line] = await seen(True)
        assert (margins, line.saving_usd) == (["12.000"], Decimal("42.5"))
        _review(owner_sql, w, group, wid, FARGATE, "pending", status="recommended")
        margins, [line] = await seen(True)
        assert (margins, line.saving_usd) == ([None], None)
    finally:
        clear(owner_sql, w)


async def test_drift_route_cross_tenant_404(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, cw
) -> None:
    w, group, wid, feed, _ = await _drift_app(client, login, owner_sql, monkeypatch)
    try:
        feed.today = {wid: [(FARGATE, P, True)]}
        await run_day(owner_sql, w, 0)
        tenant_b, _, headers_b = await connected(client, login, owner_sql)
        monkeypatch.setattr(get_settings(), "costmap_deploy_workspaces", f"{w.tenant},{tenant_b}")
        b = W(tenant_b, w.connection, headers_b, w.snapshot)
        for path in (drift_path(b, group), drift_path(w, group)):
            r = await client.get(path, headers=headers_b)
            assert r.status_code == 404, path
        r = await client.get(
            f"/v1/tenants/{w.tenant}/map/applications/{uuid.uuid4()}/drift", headers=w.headers
        )
        assert r.status_code == 404
    finally:
        clear(owner_sql, w)


# --- the weekly digest -----------------------------------------------------------------------


async def _lines(w: W, start: date, *, review_on: bool = False) -> list[drift_digest.DriftLine]:
    async with get_sessionmaker()() as db, db.begin():
        await scope(db, tenant_id=uuid.UUID(w.tenant))
        return await drift_digest.lines(db, start, start + timedelta(days=6), review_on=review_on)


async def test_digest_one_line_per_application(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, cw
) -> None:
    """One line per application for the week's crossings. Its number is the largest positive
    saving the latest ready report shows for a crossed item the pack doesn't hide, with the
    gate passed (S43); otherwise a hidden (pending) crossed item says Cloudboosta is checking
    (S2); otherwise no line. The amount is the exact Decimal in cents, half even (N3)."""
    w, group, wid, feed, _ = await _drift_app(client, login, owner_sql, monkeypatch)
    try:
        feed.today = {wid: [(FARGATE, P, True), (LAMBDA, P, True)]}
        for k in range(WATCH_DAYS):
            await run_day(owner_sql, w, k)
        crossed = at_day(WATCH_DAYS - 1).date()
        assert {v[0] for v in states(owner_sql, w).values()} == {"crossed"}
        week = crossed - timedelta(days=crossed.weekday())
        [line] = await _lines(w, week)  # two items crossed: one line for the application
        [(name,)] = owner_sql("SELECT name FROM map_group WHERE id = %s", group)
        assert (str(line.group_id), line.application, line.saving_usd) == (
            group,
            name,
            Decimal("42.5"),  # the larger saving the latest report shows
        )
        assert await _lines(w, week + timedelta(days=7)) == []  # crossed the week before
        assert await _lines(w, week - timedelta(days=7)) == []  # crosses the week after
        # The read routes' gate hides the recommended option (pending): the other one's number.
        _review(owner_sql, w, group, wid, FARGATE, "pending", status="recommended")
        [checked] = await _lines(w, week, review_on=True)
        assert checked.saving_usd == Decimal(30)
        # The other crossed item would cost more (P50 saving -3): a pending one remains, so
        # Cloudboosta is checking, with no number.
        _rename(owner_sql, w, LAMBDA, EXPRESS)
        [costs_more] = await _lines(w, week, review_on=True)
        assert costs_more.saving_usd is None
        # Nothing pending (approved: shown) but nothing to name either: no line (S2).
        _review(owner_sql, w, group, wid, FARGATE, "approved", status="recommended")
        _rename(owner_sql, w, FARGATE, "x/y")
        assert await _lines(w, week, review_on=True) == []
        _rename(owner_sql, w, "x/y", FARGATE)
        # The latest report's gate didn't pass: no number (S43), and nothing pending: no line.
        failed = {**_plan(wid), "gate": {"status": "fail"}}
        owner_sql("UPDATE map_report SET plan = %s WHERE group_id = %s", json.dumps(failed), group)
        assert await _lines(w, week) == []
        owner_sql(
            "UPDATE map_report SET plan = %s WHERE group_id = %s", json.dumps(_plan(wid)), group
        )
        [hidden] = [replace(line, saving_usd=None)]
        d = replace(_digest(("aws",)), drift=(line, hidden))
        _, text_body, html_body = digest.render(d, "https://app.example")
        saving = DRIFT_SAVING.format(application=name, amount="USD 42.50")
        checking = DRIFT_CHECKING.format(application=name)
        assert saving in text_body and checking in text_body
        assert text_body.count("traffic has changed") == 2
        assert "Applications" in text_body and "https://app.example/applications" in text_body
        assert "traffic has changed" in html_body
        none = replace(d, drift=())
        assert "traffic has changed" not in digest.render(none, "https://app.example")[1]
    finally:
        clear(owner_sql, w)


async def test_defer_drift_reads_naive_times_as_utc(monkeypatch: Any) -> None:
    """N1: the drift check's time is UTC; a naive time is read as UTC."""
    got: list[datetime] = []

    async def capture(*a: Any, schedule_at: datetime, **kw: Any) -> None:
        got.append(schedule_at)

    monkeypatch.setattr(costmap_jobs, "defer_once", capture)
    naive = datetime(2026, 12, 21, 4, 37)
    await costmap_jobs.defer_drift(None, "t", "c", naive)  # type: ignore[arg-type]
    await costmap_jobs.defer_drift(
        None,  # type: ignore[arg-type]
        "t",
        "c",
        naive.replace(tzinfo=UTC).astimezone(timezone(timedelta(hours=-3))),
    )
    assert got == [naive.replace(tzinfo=UTC)] * 2 and {g.utcoffset() for g in got} == {timedelta(0)}


def _rename(owner_sql, w: W, item: str, to: str) -> None:  # type: ignore[no-untyped-def]
    owner_sql(
        "UPDATE map_drift_state SET option_id = %s WHERE connection_id = %s AND option_id = %s",
        to,
        w.connection,
        item,
    )


def test_digest_amount_is_cents_half_even_never_a_float() -> None:
    """N3, in each reader's currency (PRD v2 CUR AC5, AC7): a monthly saving at today's rate,
    from the exact Decimal, rounded once, half to even, to the currency's minor unit; a float
    would print 0.125 as 0.12 or 0.13 by its binary value."""
    usd = digest.amounts(_digest(("aws",)), None).latest
    assert usd(Decimal("42.505")) == "USD 42.50"
    assert usd(Decimal("42.515")) == "USD 42.52"
    assert usd(Decimal("1234567.125")) == "USD 1,234,567.12"
    assert usd(Decimal("2.675")) == "USD 2.68"  # float(2.675) is 2.67499...
    day = date(2026, 11, 15)
    quote = book.ViewQuote("NGN", Decimal(50), day, "official", "manual", estimated=False)
    words = fx_view.Wording("NGN", book.RateBook("NGN", "official", day, day, {day: quote}, day))
    ngn = digest.amounts(_digest(("aws",)), words).latest
    # 1.09 x 50 is exactly 54.5; float(1.09) * 50.0 is 54.50000000000001.
    assert ngn(Decimal("1.09")) == "NGN 54.50"
    assert ngn(Decimal("0.0025")) == "NGN 0.12"  # 0.125 to even
    assert ngn(Decimal("0.0035")) == "NGN 0.18"  # 0.175 to even


# --- the table (S9) --------------------------------------------------------------------------


async def test_the_log_counts_unreadable_workloads_by_type_only(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, cw
) -> None:
    """N6: a workload whose numbers can't be worked out has no reading; the run's log line
    counts it, with the exception's type and never its message (public CI logs)."""
    w, _group, wid, _, _ = await _drift_app(client, login, owner_sql, monkeypatch)
    ctx = m13_app()
    ctx = replace(ctx, workload=replace(ctx.workload, workload_id=wid))
    real = deploy_jobs._assemble
    marker = "private-app-output-7f3a"

    async def m13(*a: Any, **kw: Any) -> Any:
        read, assembled = await real(*a, **kw)
        return read, replace(assembled, contexts=[ctx], gate=PASS)

    def broken(*a: Any, **kw: Any) -> Any:
        raise ValueError(marker)

    monkeypatch.setattr(drift_jobs, "_assemble", m13)
    monkeypatch.setattr(drift_jobs, "app_readings", drift.app_readings)
    monkeypatch.setattr(drift, "readings", broken)
    try:
        with capture_logs() as logs:
            run = await run_day(owner_sql, w, 0)
        [line] = [e for e in logs if e["event"] == "costmap.drift"]
        assert (run.unreadable, run.readings, run.stepped) == (1, 0, 0)
        assert (line["unreadable"], line["unreadable_errors"]) == (1, ["ValueError"])
        assert marker not in repr(logs) and run.status == "done"
    finally:
        clear(owner_sql, w)


def test_drift_table_is_a_deleted_tenant_table() -> None:
    from cloudoptics.privacy.deletion import TABLES

    assert TABLES["map_drift_state"].connection == "connection_id"


async def test_job_runs_the_simulator_on_the_assembled_application(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, cw
) -> None:
    """Not fed (S6): the real ``app_readings`` reads the assembled application, here the M13
    workload under the report's workload id with a passing gate, for the plan's followed items,
    and the job stores exactly the readings ``drift.readings`` gives on the same context."""
    w, _group, wid, _, queued = await _drift_app(client, login, owner_sql, monkeypatch)
    ctx = m13_app()
    ctx = replace(ctx, workload=replace(ctx.workload, workload_id=wid))
    real = deploy_jobs._assemble
    seen: list[dict[str, list[tuple[str, str]]]] = []

    async def m13(*a: Any, **kw: Any) -> Any:
        read, assembled = await real(*a, **kw)
        return read, replace(assembled, contexts=[ctx], gate=PASS)

    def spy(contexts: Any, gate: Any, pairs: Any, **kw: Any) -> Any:
        seen.append({k: list(v) for k, v in pairs.items()})
        return drift.app_readings(contexts, gate, pairs, **{**kw, "n": N})

    monkeypatch.setattr(drift_jobs, "_assemble", m13)
    monkeypatch.setattr(drift_jobs, "app_readings", spy)
    try:
        run = await run_day(owner_sql, w, 0)
        want = readings(ctx, PASS, followed(_plan(wid)).pairs[wid], n=N)
        assert seen == [{wid: followed(_plan(wid)).pairs[wid]}]
        assert [r.item_id for r in want] == sorted([EXPRESS, FARGATE, LAMBDA])
        assert run.readings == run.stepped == 3
        got = states(owner_sql, w)
        assert {k: (v[0], v[2]) for k, v in got.items()} == {
            r.item_id: (
                "watching" if r.margin >= ENTER and r.p10_saving_positive else "clear",
                r.margin,
            )
            for r in want
        }
        assert queued == []
    finally:
        clear(owner_sql, w)
