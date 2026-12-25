"""The report boundary (ADR-024 §7 as amended by PR 11's fix round 1; ARC-AC6 "without
flapping", for what the client sees).

``rank.recommend`` with a ``rank.Boundary``: the incumbent re-platform recommendation stays until
the drift check withdraws it (the numbers update, with a note), and an option not shown before
is recommended only on the workload's first ready report or once crossed. Then the report and
the drift check day after day (``simulate``): the report reads the previous report and the
drift state, the drift check reads the report, exactly as the jobs hand them over. Last, the
review gate and the build requests under the new statuses (``deploy_reviews.sync_report``).
"""

from __future__ import annotations

import calendar
import itertools
import math
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import date, timedelta
from decimal import ROUND_DOWN, ROUND_UP, Decimal, localcontext
from typing import Any

import pytest
from httpx import AsyncClient
from test_deploy_plan import PASS as PLAN_PASS
from test_deploy_plan import plan_of, two_workloads
from test_deploy_rank import FAIL, NOT_JUDGED, PASS, ev, rng
from test_deploy_reviews import _ready, _recommended, _reviews, _sync, _v
from test_profile_job import clear, cw

from cloudoptics.costmap.deploy.drift import (
    CLEAR_DAYS,
    ENTER,
    MAX_GAP_DAYS,
    WATCH_DAYS,
    WINDOW_GAP_DAYS,
    WITHDRAW_DAYS,
    DriftState,
    boundary,
    followed,
    gone,
    item_of,
    not_advised,
    step,
)
from cloudoptics.costmap.deploy.gate import GateResult
from cloudoptics.costmap.deploy.plan import Plan, canonical, decision_key, make_plan
from cloudoptics.costmap.deploy.rank import (
    KEEPS_CURRENT,
    LONG_BAND,
    LONG_WINDOW,
    NO_BOUNDARY,
    SAVING_NOT_STEADY,
    SWAP_GAP,
    SWAP_WINDOW,
    TRAFFIC_CHANGED,
    TRAFFIC_RECHECKING,
    Boundary,
    order,
    recommend,
)
from cloudoptics.costmap.deploy.replatform import OptionEval
from cloudoptics.costmap.report.copy import REASON_TEXT
from cloudoptics.costmap.report.pack import plan_item_id

__all__ = ["cw"]  # fixtures, used by name

D1 = date(2026, 12, 1)
WL = "wl:a"
A, B, C = "ecs_fargate", "lambda_event", "ecs_express_mode"


def key(option: str, workload: str = WL) -> tuple[str, str, str]:
    return (workload, option, "x86_64")


def statuses(evals: list[OptionEval]) -> dict[str, tuple[str, str | None]]:
    return {e.option_id: (e.status, e.reason_key) for e in evals}


# --- recommend at the boundary ------------------------------------------------------------------


def test_reason_texts_are_plain() -> None:
    assert REASON_TEXT[TRAFFIC_RECHECKING] == (
        "Traffic has changed; we're re-checking this recommendation."
    )
    for k in (SAVING_NOT_STEADY, KEEPS_CURRENT, TRAFFIC_CHANGED):
        assert REASON_TEXT[k] and "P10" not in REASON_TEXT[k] and "margin" not in REASON_TEXT[k]


def test_no_boundary_is_todays_rank() -> None:
    """The workload's first ready report: today's rank stands (the old behaviour)."""
    evals = [ev(A), ev(B, saving=rng("1", "2", "3"))]
    assert recommend(evals, PASS, False, True) == recommend(
        evals, PASS, False, True, boundary=NO_BOUNDARY
    )
    assert statuses(recommend(evals, PASS, False, True)) == {
        A: ("recommended", None),
        B: ("listed", "lower_ranked"),
    }
    assert NO_BOUNDARY.is_empty() and not Boundary(seen=frozenset({WL})).is_empty()


def test_incumbent_stays_with_a_note_when_todays_rank_would_demote_it() -> None:
    held = Boundary(held=frozenset({key(A)}), seen=frozenset({WL}))
    costs_more = ev(A, saving=rng("-5", "3", "9"))
    for demoted, why in (
        (costs_more, "costs_more"),
        (ev(A, payback=None), "payback_too_long"),
    ):
        today = recommend([demoted], PASS, True, True)
        assert statuses(today)[A] == ("listed", why)  # what today's rank alone would say
        [got] = recommend([demoted], PASS, True, True, boundary=held)
        assert (got.status, got.reason_key, got.review_needed) == (
            "recommended",
            TRAFFIC_RECHECKING,
            True,
        )
        assert got.saving == demoted.saving  # the numbers update
    # Today's rank prefers B: the incumbent stays, B gives way (no review asked for it).
    better = ev(B, saving=rng("50", "90", "99"))
    got = recommend([ev(A), better], PASS, False, True, boundary=held)
    assert statuses(got) == {A: ("recommended", TRAFFIC_RECHECKING), B: ("listed", KEEPS_CURRENT)}
    assert [e.review_needed for e in got] == [True, False]
    # Today's rank keeps it too: no note.
    assert statuses(recommend([ev(A)], PASS, False, False, boundary=held))[A] == (
        "recommended",
        None,
    )


def test_incumbent_needs_every_gate_but_the_days_numbers() -> None:
    held = Boundary(held=frozenset({key(A)}), seen=frozenset({WL}))
    # S43: a gate that didn't pass recommends nothing, incumbent or not.
    for gate in (FAIL, NOT_JUDGED):
        assert statuses(recommend([ev(A)], gate, False, True, boundary=held))[A] == (
            "listed",
            "gate_failed",
        )
    # Confidence, a veto (blocked) or a price that can't be worked out: not held.
    low = recommend([ev(A, confidence="low")], PASS, False, True, boundary=held)
    assert statuses(low)[A] == ("listed", "low_confidence")
    blocked = recommend(
        [ev(A, status="blocked", reason_key="blocked:v1")], PASS, False, True, boundary=held
    )
    assert statuses(blocked)[A] == ("blocked", "blocked:v1")
    # Withdrawn by the drift check: listed, traffic changed, never held.
    gone_ = replace(held, withdrawn=frozenset({key(A)}))
    got = recommend([ev(A), ev(B)], PASS, False, True, boundary=gone_)
    assert statuses(got)[A] == ("listed", TRAFFIC_CHANGED)
    assert statuses(got)[B] == ("listed", SAVING_NOT_STEADY)  # not crossed: waits


def test_new_option_needs_the_first_report_or_a_crossing() -> None:
    seen = Boundary(seen=frozenset({WL}))
    got = recommend([ev(A)], PASS, False, True, boundary=seen)
    assert (got[0].status, got[0].reason_key, got[0].review_needed) == (
        "listed",
        SAVING_NOT_STEADY,
        False,
    )
    crossed = replace(seen, crossed=frozenset({key(A)}))
    assert statuses(recommend([ev(A)], PASS, False, True, boundary=crossed))[A] == (
        "recommended",
        None,
    )
    # Another workload's history says nothing about this one: its first report.
    other = Boundary(seen=frozenset({"wl:b"}), crossed=frozenset({key(B, "wl:b")}))
    assert statuses(recommend([ev(A)], PASS, False, True, boundary=other))[A] == (
        "recommended",
        None,
    )
    # A crossing of another option of the workload doesn't let this one in.
    assert statuses(
        recommend([ev(A)], PASS, False, True, boundary=replace(seen, crossed=frozenset({key(B)})))
    )[A] == ("listed", SAVING_NOT_STEADY)


def test_two_candidates_for_incumbent_pick_the_previous_reports() -> None:
    """The previous report's recommendation comes first; the drift state's ``shown`` (after a
    day the gate failed) only when the report had none; between two of one pool, today's
    rank's choice, else its key."""
    b = Boundary(held=frozenset({key(B)}), shown=frozenset({key(A), key(B)}), seen=frozenset({WL}))
    got = recommend([ev(A, saving=rng("50", "90", "99")), ev(B)], PASS, False, False, boundary=b)
    assert statuses(got) == {A: ("listed", KEEPS_CURRENT), B: ("recommended", TRAFFIC_RECHECKING)}
    shown_only = Boundary(shown=frozenset({key(A), key(B)}), seen=frozenset({WL}))
    got = recommend(
        [ev(A, saving=rng("50", "90", "99")), ev(B)], PASS, False, False, boundary=shown_only
    )
    assert statuses(got) == {A: ("recommended", None), B: ("listed", "lower_ranked")}
    both_demoted = [ev(A, saving=rng("-1", "90", "99")), ev(B, saving=rng("-1", "9", "99"))]
    got = recommend(both_demoted, PASS, False, False, boundary=shown_only)
    assert statuses(got) == {A: ("recommended", TRAFFIC_RECHECKING), B: ("listed", "costs_more")}
    # Today's choice beats a demoted one that would rank higher on its P50 per day.
    mixed = [ev(A, saving=rng("1", "5", "9")), ev(B, saving=rng("-1", "90", "99"))]
    got = recommend(mixed, PASS, False, False, boundary=shown_only)
    assert statuses(got) == {A: ("recommended", None), B: ("listed", "costs_more")}


def test_status_driven_move_keeps_todays_rank() -> None:
    """M31 (App Runner, AWS's reason): recommended on its first sight with no crossing, and
    never withdrawn by traffic; an incumbent still holds against it."""
    m31 = ev(C, move_id="M31", saving=rng("-9", "-5", "-1"))
    seen = Boundary(seen=frozenset({WL}), withdrawn=frozenset({key(C)}))
    assert statuses(recommend([m31], PASS, False, True, boundary=seen))[C] == (
        "recommended",
        "status_driven",
    )
    held = Boundary(held=frozenset({key(A)}), seen=frozenset({WL}))
    got = recommend([ev(A, saving=rng("-1", "1", "2")), m31], PASS, False, True, boundary=held)
    assert statuses(got) == {A: ("recommended", TRAFFIC_RECHECKING), C: ("listed", KEEPS_CURRENT)}


def test_boundary_keeps_ids_and_decision_keys() -> None:
    """The boundary changes statuses and reasons only: every option keeps its pack id, its
    numbers and, recommended, its ``decision_key`` (the key leaves the reason out)."""
    contexts = two_workloads()
    plan = make_plan(contexts, PLAN_PASS, review_on=True, n=120)
    e = _recommended(plan)
    seen = frozenset(wp.workload_id for wp in plan.workloads)
    held = make_plan(
        contexts,
        PLAN_PASS,
        review_on=True,
        n=120,
        boundary=Boundary(held=frozenset({(e.workload_id, e.option_id, e.variant)}), seen=seen),
    )
    waiting = make_plan(contexts, PLAN_PASS, review_on=True, n=120, boundary=Boundary(seen=seen))
    answers, versions = contexts[0].answers, _v(plan)
    for other in (held, waiting):
        a = [(plan_item_id(o), o.saving) for wp in plan.workloads for o in wp.options]
        b = [(plan_item_id(o), o.saving) for wp in other.workloads for o in wp.options]
        assert sorted(a, key=str) == sorted(b, key=str)
    assert canonical(held) == canonical(plan)  # today's rank agrees: nothing moves
    [now] = [
        o
        for wp in waiting.workloads
        for o in wp.options
        if (o.workload_id, o.option_id, o.variant) == (e.workload_id, e.option_id, e.variant)
    ]
    assert (now.status, now.reason_key) == ("listed", SAVING_NOT_STEADY)
    assert decision_key(_recommended(held), answers, versions) == decision_key(e, answers, versions)


# --- the drift side of the boundary -------------------------------------------------------------


def test_shown_is_sticky_until_withdrawal_or_the_next_crossing() -> None:
    s = step(None, Decimal("0.05"), True, D1, shown=True)
    assert s.shown
    # No longer recommended in the report (a gate-fail day, a low-confidence day): still shown.
    s = step(s, Decimal("0.05"), True, D1 + timedelta(days=1), shown=False)
    assert s.shown and s.withdraw_days == 0
    days = [step(s, Decimal(0), False, D1 + timedelta(days=2), shown=False)]
    for k in range(3, WITHDRAW_DAYS + 2):
        days.append(step(days[-1], Decimal("-0.1"), False, D1 + timedelta(days=k)))
    assert [d.withdraw_days for d in days] == list(range(1, WITHDRAW_DAYS + 1))
    assert all(d.shown for d in days[:-1]) and days[-1].withdrawn and not days[-1].shown
    # Withdrawn: not shown, whatever the report says, until it crosses again.
    w = step(days[-1], Decimal("0.05"), True, D1 + timedelta(days=30), shown=True)
    assert w.withdrawn and not w.shown
    # The crossing takes the day's value.
    c = DriftState("watching", WATCH_DAYS - 1, Decimal("0.2"), D1, True, 0, D1)
    assert step(c, Decimal("0.2"), True, D1 + timedelta(days=1), shown=False).shown is False
    assert step(c, Decimal("0.2"), True, D1 + timedelta(days=1), shown=True).shown is True


def test_a_gap_of_more_than_two_days_restarts_the_run() -> None:
    """S4: a run restarts after more than two days without a step; the restart itself never
    makes a transition."""
    p = Decimal("0.12")
    w = DriftState("watching", WATCH_DAYS - 1, p, D1, False, 0, D1 + timedelta(days=5))
    two = step(w, p, True, D1 + timedelta(days=7))  # 2 days since the last step: no restart
    assert two.state == "crossed"
    three = step(w, p, True, D1 + timedelta(days=8))  # 3 days: the run restarts
    assert (three.state, three.days_in_state, three.since) == (
        "watching",
        1,
        D1 + timedelta(days=8),
    )
    c = DriftState("crossed", CLEAR_DAYS - 1, Decimal("0.01"), D1, False, 0, D1)
    assert step(c, Decimal("0.01"), True, D1 + timedelta(days=2)).state == "clear"
    late = step(c, Decimal("0.01"), True, D1 + timedelta(days=3))
    assert (late.state, late.days_in_state, late.since) == ("crossed", 1, D1)
    shown = DriftState("crossed", 0, Decimal(0), D1, True, WITHDRAW_DAYS - 1, D1)
    assert step(shown, Decimal(0), False, D1 + timedelta(days=2)).withdrawn
    restarted = step(shown, Decimal(0), False, D1 + timedelta(days=3))
    assert (restarted.withdraw_days, restarted.withdrawn) == (1, False)
    out = DriftState("crossed", 0, Decimal(0), D1, False, WITHDRAW_DAYS, D1)
    assert step(out, Decimal(0), False, D1 + timedelta(days=9)).withdraw_days == WITHDRAW_DAYS
    clear_ = DriftState("clear", 5, Decimal(0), D1, False, 0, D1)
    assert step(clear_, Decimal(0), False, D1 + timedelta(days=3)).days_in_state == 1
    assert step(clear_, Decimal(0), False, D1 + timedelta(days=2)).days_in_state == 6
    assert step(clear_, Decimal(0), False, D1 + timedelta(days=9)).since == D1
    unknown = replace(w, updated=None)
    assert step(unknown, p, True, D1 + timedelta(days=30)).state == "crossed"


def test_a_restart_keeps_the_window_only_across_a_gap_the_workload_shared() -> None:
    """Round 6 verify 2 (review of a7c39aa): a run restart keeps the margin window only when
    the gap was the workload's (an outage: none of its other drift rows was stepped after this
    one's last step). When another row was stepped since (during the gap, or earlier today),
    this item missed readings the others have: its window starts again with today's margin,
    so it can't be compared on weeks-old readings against a rival read throughout."""
    p, q = Decimal("0.12"), Decimal("0.30")
    s = None
    for k in range(10):
        s = step(s, p, True, D1 + timedelta(days=k))
    assert s is not None and s.margins == (p,) * 10
    last = D1 + timedelta(days=9)
    back = last + timedelta(days=MAX_GAP_DAYS + 2)  # the run restarts
    # Shared: no other row, or none stepped after this one (before it, or on its last day).
    for others in ((), (last,), (last - timedelta(days=5), last)):
        kept = step(s, q, True, back, others=others)
        assert (kept.margins, kept.days_in_state) == ((*(p,) * 10, q), 0)
    # One-sided: another row stepped the day after, the day before today, or earlier today.
    for d in (last + timedelta(days=1), back - timedelta(days=1), back):
        gone_ = step(s, q, True, back, others=(last, d))
        assert (gone_.margins, gone_.days_in_state, gone_.state) == ((q,), 0, s.state)
    # No restart (at most MAX_GAP_DAYS since the last step): the window goes on regardless.
    near = last + timedelta(days=MAX_GAP_DAYS)
    assert step(s, q, True, near, others=(near,)).margins == (*(p,) * 10, q)
    # A whole window without a step empties it, shared or not.
    far = last + timedelta(days=WINDOW_GAP_DAYS + 1)
    assert step(s, q, True, far).margins == (q,)


def test_boundary_reads_the_previous_report_and_the_drift_state() -> None:
    contexts = two_workloads()
    plan = canonical(make_plan(contexts, PLAN_PASS, review_on=True, n=120))
    e = next(
        (wp["workload_id"], o["option_id"], o["variant"])
        for wp in plan["workloads"]
        for o in wp["options"]
        if o["status"] == "recommended"
    )
    advised = {wp["workload_id"] for wp in plan["workloads"] if wp["options"]}
    window = (Decimal("0.1"), Decimal("0.2"))
    s = DriftState("crossed", 0, Decimal("0.2"), D1, False, 0, D1, window)
    rows = [
        ("w-r", "a/x", s),
        ("w-r", "b", replace(s, state="watching", shown=True, last_margin=Decimal("0.3"))),
        ("w-r", "c/y", replace(s, shown=True, withdraw_days=WITHDRAW_DAYS)),
    ]
    got = boundary(plan, rows, today=D1 + timedelta(days=MAX_GAP_DAYS))
    assert got.held == {e}
    assert got.shown == {("w-r", "b", "")}
    assert got.crossed == {("w-r", "a", "x")}  # withdrawn wins over its state
    assert got.crossed_margins == {("w-r", "a", "x"): window}  # crossed items only
    assert got.withdrawn == {("w-r", "c", "y")}
    assert got.seen == advised | {"w-r"}
    # A report whose gate didn't pass advised on nothing: nothing is seen from it.
    failed = {**plan, "gate": {**plan["gate"], "status": "fail"}}
    assert boundary(failed, [], today=D1).seen == frozenset()
    assert boundary(failed, [], today=D1).held == {e}
    assert boundary(None, [], today=D1) == NO_BOUNDARY
    assert set(got.as_json()) == {
        *("held", "shown", "crossed", "withdrawn", "seen", "crossed_margins")
    }
    assert got.as_json()["crossed_margins"] == [["w-r", "a", "x", "0.1", "0.2"]]
    # A window stepped more than MAX_GAP_DAYS before the report's day is frozen: the item
    # stays crossed, without its window (fix round 6); so is one whose step day isn't known.
    for stale in (
        boundary(plan, rows, today=D1 + timedelta(days=MAX_GAP_DAYS + 1)),
        boundary(plan, [(w, i, replace(r, updated=None)) for w, i, r in rows], today=D1),
    ):
        assert stale.crossed == got.crossed and stale.crossed_margins == {}


def test_followed_includes_options_waiting_for_their_saving() -> None:
    def opt(o: str, status: str, reason: str | None = None) -> dict[str, Any]:
        return {"option_id": o, "variant": "", "status": status, "reason_key": reason}

    plan = {
        "workloads": [
            {
                "workload_id": "w-1",
                "options": [
                    opt("a", "recommended"),
                    opt("b", "listed", "payback_too_long"),
                    opt("c", "listed", "costs_more"),
                    opt("d", "listed", "costs_more"),
                    opt("e", "listed", SAVING_NOT_STEADY),
                ],
            }
        ]
    }
    assert followed(plan).pairs == {"w-1": [("a", ""), ("b", ""), ("c", ""), ("e", "")]}


def test_really_gone_follows_25bs_rule() -> None:
    def plan(*workloads: tuple[str, list[str], str | None]) -> dict[str, Any]:
        return {
            "workloads": [
                {
                    "workload_id": w,
                    "reason_key": why,
                    "options": [{"option_id": o, "variant": "x86_64"} for o in opts],
                }
                for w, opts, why in workloads
            ]
        }

    catalogue = {A, B, C}
    rows = [
        ("w-1", "ecs_fargate/x86_64"),  # advised or not, still in the plan: stays
        ("w-1", "lambda_event/x86_64"),  # no longer in the workload's plan: gone
        ("w-2", "ecs_fargate/x86_64"),  # regrouped or removed: gone
        ("w-3", "lambda_event/x86_64"),  # paused (no options this run): stays
        ("w-4", "ecs_fargate/x86_64"),  # in the other application's plan: stays
        ("w-1", "old_option/x86_64"),  # left the catalogue: gone
    ]
    plans = [plan(("w-1", [A], None), ("w-3", [], "profile_outdated")), plan(("w-4", [A], None))]
    assert gone(plans, rows, catalogue) == [
        ("w-1", "lambda_event/x86_64"),
        ("w-2", "ecs_fargate/x86_64"),
        ("w-1", "old_option/x86_64"),
    ]
    # No ready plan at all: only the catalogue says what is gone.
    assert gone([], rows, catalogue) == [("w-1", "old_option/x86_64")]


def test_items_no_longer_advised_lose_their_run() -> None:
    """N5: rows whose item the latest plans hold but no longer advise. Two moves reaching one
    option advise it when either does; a paused workload and a workload in no plan (``gone``'s
    case) say nothing; an advised item is never reset."""
    plan = {
        "workloads": [
            {
                "workload_id": "w1",
                "options": [
                    {"option_id": "a", "variant": "x", "status": "blocked"},
                    {"option_id": "b", "variant": "", "status": "listed"},
                    {"option_id": "c", "variant": "x", "status": "couldnt_price"},
                    {"option_id": "c", "variant": "x", "status": "recommended"},
                    {"option_id": "d", "variant": "", "status": "couldnt_check"},
                ],
            },
            {
                "workload_id": "w2",
                "reason_key": "profile_outdated",
                "options": [{"option_id": "a", "variant": "x", "status": "blocked"}],
            },
        ]
    }
    rows = [("w1", "a/x"), ("w1", "b"), ("w1", "c/x"), ("w1", "d"), ("w2", "a/x"), ("w3", "a/x")]
    assert not_advised([plan], rows) == [("w1", "a/x"), ("w1", "d")]
    assert not_advised([], rows) == []


# --- day after day: the report and the drift check ----------------------------------------------


@dataclass
class Today:
    """One option's numbers on one day: the saving's P10 and P50 and the drift margin."""

    p10: str
    p50: str
    m: str


@dataclass
class World:
    """The report and the drift check of one workload, day after day (``simulate``)."""

    reports: list[tuple[int, dict[str, tuple[str, str | None]]]] = field(default_factory=list)
    states: dict[str, DriftState] = field(default_factory=dict)
    crossed: list[tuple[int, str]] = field(default_factory=list)
    withdrawn: list[tuple[int, str]] = field(default_factory=list)
    boundaries: list[tuple[int, Boundary]] = field(default_factory=list)

    def status(self, option: str) -> list[str]:
        return [r[option][0] for _, r in self.reports]

    def first(self, option: str, status: str) -> int | None:
        return next((k for k, r in self.reports if r[option][0] == status), None)


def simulate(
    days: int,
    numbers: Callable[[int], dict[str, Today]],
    *,
    gate: Callable[[int], GateResult] = lambda _k: PASS,
    move: Callable[[str], str] = lambda _o: "M24",
    effort: Callable[[str], tuple[float, float, float]] = lambda _o: (5.0, 10.0, 20.0),
    read: Callable[[int], bool] = lambda _k: True,
    unreadable: Callable[[int, str], bool] = lambda _k, _o: False,
    reset: Callable[[int, str], bool] = lambda _k, _o: False,
) -> World:
    """Each day: the report (the latest ready report whose gate passed and the drift rows give
    the boundary, then ``recommend`` and ``order``, stored as ``plan.canonical`` would), then
    the drift check on the latest ready report (its followed items step with the day's margin,
    ``shown`` when it recommends them; nothing when the gate didn't pass or, ``read`` false,
    the day brought no new data); a crossing or a withdrawal queues a report the same day, as
    the job does. ``unreadable(k, option)``: that option has no reading on day k (it couldn't
    be priced, say); ``reset(k, option)``: the day's sweep resets the option's row as
    ``drift_jobs.RESET_ROW`` does (N5: no longer advised that day, so no step either)."""
    world = World()
    previous: dict[str, Any] | None = None  # the latest ready report whose gate passed

    def report(k: int) -> dict[str, Any]:
        today = numbers(k)
        evals = [
            ev(o, saving=rng(t.p10, t.p50, "999"), move_id=move(o), effort_days=effort(o))
            for o, t in sorted(today.items())
        ]
        rows = [(WL, item_of(o, "x86_64"), s) for o, s in sorted(world.states.items())]
        b = boundary(previous, rows, today=D1 + timedelta(days=k))
        _, ranked = order([], recommend(evals, gate(k), False, False, boundary=b))
        world.reports.append((k, statuses(ranked)))
        world.boundaries.append((k, b))
        return {
            "gate": {"status": gate(k).status},
            "workloads": [
                {
                    "workload_id": WL,
                    "options": [
                        {
                            "option_id": e.option_id,
                            "variant": e.variant,
                            "status": e.status,
                            "reason_key": e.reason_key,
                            "saving": {"p50": str(e.saving.p50)} if e.saving else None,
                        }
                        for e in ranked
                    ],
                }
            ],
        }

    for k in range(1, days + 1):
        latest = report(k)
        if gate(k).status != "pass":
            continue  # S43: no reading
        previous = latest
        if not read(k):
            continue  # no new tier-D data: no reading
        got = followed(latest)
        today = numbers(k)
        queue = False
        for option, s in list(world.states.items()):
            if reset(k, option):  # RESET_ROW: clear, run and window gone, a withdrawal kept
                kept = s.withdraw_days if s.withdrawn else 0
                day = D1 + timedelta(days=k)
                world.states[option] = replace(
                    s,
                    state="clear",
                    days_in_state=0,
                    shown=False,
                    since=day,
                    withdraw_days=kept,
                    margins=(),
                )
        # The rows' last step days as the job reads them, once, before the day's steps.
        last = {o: s.updated for o, s in world.states.items() if s.updated is not None}
        for option, _ in got.pairs.get(WL, []):
            if unreadable(k, option) or reset(k, option):
                continue
            t = today[option]
            before = world.states.get(option)
            shown = item_of(option, "x86_64") in got.recommended.get(WL, set())
            others = [d for o, d in last.items() if o != option]
            after = step(
                before,
                Decimal(t.m),
                Decimal(t.p10) > 0,
                D1 + timedelta(days=k),
                shown=shown,
                others=others,
            )
            world.states[option] = after
            if after.state == "crossed" and (before is None or before.state != "crossed"):
                world.crossed.append((k, option))
                queue = True
            if after.withdrawn and (before is None or not before.withdrawn):
                world.withdrawn.append((k, option))
                queue = True
        if queue:
            previous = report(k)
    return world


def flips(statuses_: list[str]) -> int:
    return sum(1 for a, b in itertools.pairwise(statuses_) if a != b)


def test_sixty_days_of_p10_around_zero_never_flap() -> None:
    """ARC-AC6: P10 oscillating around zero every day for 60 days. The incumbent stays
    recommended every day (a note on the days its rank would demote it), never withdrawn since
    its days at or below zero never run to 14; the other option, whose own P10 oscillates, is
    never recommended."""

    def numbers(k: int) -> dict[str, Today]:
        up = k % 2 == 0
        if k == 1:
            return {A: Today("5", "40", "0.15"), B: Today("-1", "10", "0.02")}
        return {
            A: Today("1" if up else "-1", "20", "0.01" if up else "-0.01"),
            B: Today("2" if not up else "-2", "60", "0.12" if not up else "0.02"),
        }

    world = simulate(60, numbers)
    assert world.status(A) == ["recommended"] * 60 and world.status(B) == ["listed"] * 60
    notes = [r[A][1] for _, r in world.reports]
    assert notes[0] is None and TRAFFIC_RECHECKING in notes
    assert {r[B][1] for _, r in world.reports[1:]} <= {KEEPS_CURRENT, "costs_more"}
    assert world.withdrawn == [] and world.crossed == []
    # Long runs at or below zero, each broken before the 14th day: still never withdrawn.
    world = simulate(
        60,
        lambda k: {
            A: Today("5", "40", "0.15")
            if k == 1
            else Today("-1", "20", "0.01" if k % 13 == 0 else "-0.2"),
            B: Today("-1", "10", "-0.1"),
        },
    )
    assert world.status(A) == ["recommended"] * 60 and world.withdrawn == []


def test_demoted_on_day_two_is_withdrawn_on_its_fourteenth_day_at_or_below_zero() -> None:
    """Recommended on day 1; from day 2 every day is at or below zero. The report keeps it, with
    the note, while the drift check counts; day 15 is the 14th day at or below zero (days
    2-15), the check withdraws it and the report it queues lists it (traffic changed). The other
    option saves a little every day but never crosses: it gives way to the incumbent, and after
    the withdrawal it still waits for its crossing."""

    def numbers(k: int) -> dict[str, Today]:
        a = Today("5", "40", "0.15") if k == 1 else Today("-5", "2", "-0.05")
        return {A: a, B: Today("3", "30", "0.05")}

    world = simulate(40, numbers)
    assert world.crossed == []
    assert world.withdrawn == [(1 + WITHDRAW_DAYS, A)]
    by_day = [(k, r[A]) for k, r in world.reports]
    held = [k for k, (s, why) in by_day if (s, why) == ("recommended", TRAFFIC_RECHECKING)]
    assert held == list(range(2, 2 + WITHDRAW_DAYS))
    assert world.first(A, "listed") == 1 + WITHDRAW_DAYS
    after = [r[A] for k, r in world.reports if k > 1 + WITHDRAW_DAYS]
    assert set(after) == {("listed", TRAFFIC_CHANGED)} and world.reports[-1][1][A] == after[-1]
    assert [r[A] for k, r in world.reports if k == 1 + WITHDRAW_DAYS] == [
        ("recommended", TRAFFIC_RECHECKING),  # the day's report, before the check
        ("listed", TRAFFIC_CHANGED),  # the report the withdrawal queued
    ]
    assert {r[B] for k, r in world.reports if 2 <= k < 15} == {("listed", KEEPS_CURRENT)}
    assert {r[B] for k, r in world.reports if k > 15} == {("listed", SAVING_NOT_STEADY)}
    assert flips(world.status(A)) == 1 and world.first(B, "recommended") is None


def test_a_crossed_rival_today_prefers_replaces_the_incumbent() -> None:
    """X16 1(d): the incumbent no longer rides out ``lower_ranked`` for ever. A rival today's
    rank recommends replaces it once its drift state is crossed when the incumbent's isn't; when
    both crossed, only when the rival's mean margin over its last 7 readings beats the
    incumbent's by at least ENTER (round 5), whichever crossed first (fix round 4)."""
    held = Boundary(held=frozenset({key(A)}), seen=frozenset({WL}))
    today = [ev(A, saving=rng("1", "5", "9")), ev(B, saving=rng("400", "600", "700"))]
    assert statuses(recommend(today, PASS, False, True, boundary=held)) == {
        A: ("recommended", TRAFFIC_RECHECKING),
        B: ("listed", KEEPS_CURRENT),
    }
    crossed = replace(held, crossed=frozenset({key(B)}))
    got = recommend(today, PASS, False, True, boundary=crossed)
    assert statuses(got) == {A: ("listed", "lower_ranked"), B: ("recommended", None)}
    assert [e.review_needed for e in got] == [False, True]
    # Crossed, but today's rank prefers the incumbent: nothing moves.
    a_best = [ev(A, saving=rng("700", "900", "999")), today[1]]
    assert statuses(recommend(a_best, PASS, False, True, boundary=crossed)) == {
        A: ("recommended", None),
        B: ("listed", "lower_ranked"),
    }
    # The incumbent crossed too: the rival wins only when its mean margin over its last 7
    # readings beats the incumbent's by at least ENTER. Round 3 also let a later crossing with
    # a margin no lower win (the equal-margin row); round 4 dropped that: it brought the flap
    # back. Round 5 compares the week's means, not the last margins.
    both = replace(crossed, crossed=frozenset({key(A), key(B)}))

    def week(*m: str) -> tuple[Decimal, ...]:
        """Seven readings: the ones given, the last repeated."""
        return tuple(Decimal(x) for x in (*m, *[m[-1]] * (SWAP_WINDOW - len(m))))

    for a_w, b_w, winner in (
        (week("0.12"), week("0.6"), B),  # the gap, 0.48
        (week("0.15"), week("0.25"), B),  # exactly ENTER
        (week("0.15"), week("0.24999"), A),  # just under
        (week("0.2"), week("0.2"), A),  # equal margins, whichever crossed later
        (week("0.2"), week("0.19999"), A),  # a lower margin
        (week("0.2"), week("0.29"), A),
        (week("0.6"), week("0.12"), A),  # the incumbent far ahead
        (week("-0.05"), week("0.05"), B),  # the gap, below zero
        # The means, not the last margins: a mean gap of exactly 0.10 (0.70 over the week)...
        (week("0.2"), week("0.9", "0.2"), B),
        # ... and just under it, though B is 0.70 ahead on one reading;
        (week("0.2"), week("0.89999", "0.2"), A),
        # B 0.30 ahead on its last reading, 0.08 behind on the six before (mean gap -0.026);
        (week("0.28"), (*week("0.2")[1:], Decimal("0.58")), A),
        # B 0.20 behind on its last reading, 0.30 ahead on the six before (mean gap 0.229).
        (week("0.2"), (*week("0.5")[1:], Decimal("0.0")), B),
    ):
        b = replace(both, crossed_margins={key(A): a_w, key(B): b_w})
        got = recommend(today, PASS, False, True, boundary=b)
        assert [e.option_id for e in got if e.status == "recommended"] == [winner], (a_w, b_w)
    assert SWAP_GAP == ENTER and SWAP_WINDOW == 7
    # Without a week of readings each (a run restart empties the window) the incumbent stays,
    # whatever the rival's lead.
    far, six = week("0.9"), week("0.9")[1:]
    for margins in (
        {},
        {key(B): far},
        {key(A): week("0.01")},
        {key(A): week("0.01")[1:], key(B): far},
        {key(A): week("0.01"), key(B): six},
    ):
        unknown = replace(both, crossed_margins=margins)
        assert statuses(recommend(today, PASS, False, True, boundary=unknown))[A][0] == (
            "recommended"
        ), margins
    # The thread's decimal context changes nothing: the sums are exact (at 2 digits rounded up,
    # the just-under week would sum to 2.1 and swap).
    for b_w, winner in ((week("0.9", "0.2"), B), (week("0.89999", "0.2"), A)):
        exact = replace(both, crossed_margins={key(A): week("0.2"), key(B): b_w})
        for rounding in (ROUND_DOWN, ROUND_UP):
            with localcontext(prec=2, rounding=rounding):
                got = recommend(today, PASS, False, True, boundary=exact)
            assert [e.option_id for e in got if e.status == "recommended"] == [winner], rounding
    # Round 6, the veto: the week's gap must hold over the long window too. The rival's mean
    # over the last min(n, LONG_WINDOW) readings both have must beat the incumbent's by
    # LONG_BAND (0.05): over 28 readings, a sum gap of 1.40.

    def runs(*parts: tuple[str, int]) -> tuple[Decimal, ...]:
        """Readings, oldest first: each margin repeated its count."""
        return tuple(Decimal(m) for m, n in parts for _ in range(n))

    for a_w, b_w, winner in (
        # B 0.10 ahead this week, 0.10 behind the three weeks before: the long gap is -1.40.
        (runs(("0.3", 28)), runs(("0.2", 21), ("0.4", 7)), A),
        # ... and with the three weeks level, a long gap of 0.70, half the band: A stays.
        (runs(("0.3", 28)), runs(("0.3", 21), ("0.4", 7)), A),
        # A long gap of exactly 0 under a week's gap of 0.70: A stays.
        (runs(("0.2", 28)), runs(("0.15", 14), ("0.2", 7), ("0.3", 7)), A),
        # Exactly the band over the 28 (+0.70 on the oldest, 0 on 20, +0.70 over the week),
        # with a 29th reading, older, 1.00 behind (outside the window): B replaces A...
        (runs(("0.2", 29)), runs(("-0.8", 1), ("0.9", 1), ("0.2", 20), ("0.3", 7)), B),
        # ... and just under the band: A stays.
        (runs(("0.2", 29)), runs(("-0.8", 1), ("0.89999", 1), ("0.2", 20), ("0.3", 7)), A),
        # Unequal windows. The long window is the incumbent's (min(its readings, 28)), and the
        # rival waits until it has as many (round 6 verify). A restarted (10 readings): over
        # those 10, B's last 10 (0.10 behind on 3, 0.10 ahead on 7: a gap of 0.40, under
        # 10 x 0.05): A stays, though B's 28 readings sum 5.80 more than A's 10.
        (runs(("0.3", 10)), runs(("0.3", 18), ("0.2", 3), ("0.4", 7)), A),
        # B restarted, 10 readings 0.10 ahead, against A's 28: A stays until B has 28.
        (runs(("0.3", 28)), runs(("0.4", 10)), A),
        # B back from a restart with a week 0.10 ahead; A's 28 had A 0.20 ahead of that on 21:
        # over B's week alone B would win (it did, before); it waits for A's 28...
        (runs(("0.4", 21), ("0.2", 7)), runs(("0.3", SWAP_WINDOW)), A),
        # ... still with 27 (0.60 each, far ahead), and wins with 28: 16.80 - 9.80 >= 1.40.
        (runs(("0.4", 21), ("0.2", 7)), runs(("0.6", 27)), A),
        (runs(("0.4", 21), ("0.2", 7)), runs(("0.6", 28)), B),
        # A week each, both restarted: the long window is the week, the week's rule decides.
        (week("0.2"), week("0.3"), B),
    ):
        b = replace(both, crossed_margins={key(A): a_w, key(B): b_w})
        with localcontext(prec=2, rounding=ROUND_UP):  # exact whatever the context
            got = recommend(today, PASS, False, True, boundary=b)
        assert [e.option_id for e in got if e.status == "recommended"] == [winner], (a_w, b_w)
    assert LONG_BAND * 2 == SWAP_GAP and LONG_WINDOW == 4 * SWAP_WINDOW


def test_a_rival_saving_far_more_replaces_the_incumbent_at_its_crossing() -> None:
    """The reviewer's case: the incumbent saves 5 a month, a rival 600. The rival gives way
    while its run lasts (days 2-8), crosses on day 8 and the report that crossing queues
    recommends it; the old incumbent is listed (lower ranked), and nothing flips back."""

    def numbers(k: int) -> dict[str, Today]:
        b = Today("-1", "10", "0.02") if k == 1 else Today("400", "600", "0.6")
        return {A: Today("1", "5", "0.005"), B: b}

    world = simulate(30, numbers)
    assert world.crossed == [(1 + WATCH_DAYS, B)]
    assert {r[B] for k, r in world.reports if 2 <= k < 8} == {("listed", KEEPS_CURRENT)}
    assert [r[B] for k, r in world.reports if k == 8] == [
        ("listed", KEEPS_CURRENT),  # the day's report, before the check
        ("recommended", None),  # the report the crossing queued
    ]
    assert world.reports[-1][1] == {A: ("listed", "lower_ranked"), B: ("recommended", None)}
    assert flips(world.status(A)) == 1 and flips(world.status(B)) == 1
    # Preferred every day but never crossed (its P10 keeps changing sign): never swaps.
    unsteady = simulate(
        30,
        lambda k: {
            A: Today("1", "5", "0.005"),
            B: Today("400", "600", "0.6") if k % 4 > 1 else Today("-1", "600", "0.6"),
        },
    )
    assert unsteady.crossed == [] and set(unsteady.status(A)) == {"recommended"}


def test_two_crossed_options_whose_rank_alternates_never_flap() -> None:
    """Both options cross on day 7 with the same margin; today's rank alternates between them
    every day. The gap is 0, so the incumbent stays: no flap for 40 days. A rival 0.3 ahead,
    crossing on day 11, takes over once on that gap, and the old incumbent, preferred every
    other day, doesn't come back."""

    def alternating(k: int) -> dict[str, Today]:
        up = k % 2 == 0
        return {
            A: Today("10", "50" if up else "45", "0.2"),
            B: Today("10", "45" if up else "50", "0.2"),
        }

    world = simulate(40, alternating)
    assert sorted(world.crossed) == [(WATCH_DAYS, A), (WATCH_DAYS, B)]
    assert set(world.status(B)) == {"recommended"} and set(world.status(A)) == {"listed"}

    def later(k: int) -> dict[str, Today]:
        b = Today("-1", "10", "0.02") if k < 5 else Today("20", "90" if k % 2 else "40", "0.5")
        return {A: Today("10", "50", "0.2"), B: b}

    world = simulate(40, later)
    assert world.crossed == [(WATCH_DAYS, A), (4 + WATCH_DAYS, B)]
    assert world.first(B, "recommended") == 4 + WATCH_DAYS
    assert flips(world.status(A)) == 1 and flips(world.status(B)) == 1


def test_a_new_option_is_recommended_only_after_crossing() -> None:
    """No recommendation on day 1 (both cost more). From day 3, B saves money: today's rank
    would recommend it at once, but the report waits (saving not steady) until the drift check
    has seen 7 passing days in a row (days 3-9); then the report it queues recommends B. A new
    option whose P10 keeps changing sign never crosses, so is never recommended."""

    def numbers(k: int) -> dict[str, Today]:
        b = Today("-2", "5", "-0.02") if k < 3 else Today("4", "50", "0.12")
        return {A: Today("-1", "3", "-0.01"), B: b}

    world = simulate(30, numbers)
    assert world.crossed == [(2 + WATCH_DAYS, B)]
    waits = [k for k, r in world.reports if r[B] == ("listed", SAVING_NOT_STEADY)]
    assert waits == list(range(3, 3 + WATCH_DAYS))  # days 3-9, the crossing day's first report
    assert world.first(B, "recommended") == 2 + WATCH_DAYS
    assert flips(world.status(B)) == 1
    unsteady = simulate(
        60,
        lambda k: {
            A: Today("-1", "3", "-0.01"),
            B: Today("4", "50", "0.12") if k % 4 > 1 else Today("-1", "50", "0.12"),
        },
    )
    assert unsteady.crossed == [] and "recommended" not in unsteady.status(B)
    assert world.first(A, "recommended") is None


def test_a_gate_fail_day_recommends_nothing_then_the_incumbent_returns() -> None:
    """S43 wins on the day: listed (gate failed), no reading, no state lost; the next day the
    latest report whose gate passed brings the incumbent back, without a new crossing."""

    def numbers(k: int) -> dict[str, Today]:
        b = Today("-1", "90", "0.02") if k == 1 else Today("6", "90", "0.02")
        return {A: Today("5", "40", "0.15"), B: b}

    world = simulate(6, numbers, gate=lambda k: FAIL if k == 3 else PASS)
    assert (
        world.status(A)
        == ["recommended", "recommended", "listed", "recommended"] + ["recommended"] * 2
    )
    assert world.reports[2][1][A] == ("listed", "gate_failed")
    assert world.reports[3][1][A] == ("recommended", TRAFFIC_RECHECKING)
    assert world.status(B) == ["listed"] * 6


def test_a_far_better_crossed_rival_replaces_a_crossed_incumbent_once() -> None:
    """The reviewer's round-3 cases. A saves 120 (m 0.12), B 600 (m 0.6), both measured
    against the same T-present. Both cross on day 7 and B, preferred from day 2, takes over
    in the report that crossing queues, then stays for the 60 days. And when B crosses on day
    7 but is preferred only from day 13, after A crossed on day 12: B takes over on day 13."""

    def same_day(k: int) -> dict[str, Today]:
        b = Today("50", "100", "0.6") if k == 1 else Today("500", "600", "0.6")
        return {A: Today("100", "120", "0.12"), B: b}

    world = simulate(60, same_day)
    assert sorted(world.crossed) == [(WATCH_DAYS, A), (WATCH_DAYS, B)]
    assert [r[B] for k, r in world.reports if k == WATCH_DAYS] == [
        ("listed", KEEPS_CURRENT),
        ("recommended", None),
    ]
    assert world.reports[-1][1] == {A: ("listed", "lower_ranked"), B: ("recommended", None)}
    assert flips(world.status(A)) == 1 and flips(world.status(B)) == 1

    def a_later(k: int) -> dict[str, Today]:
        a = Today("100", "120", "0.05") if k < 6 else Today("100", "120", "0.12")
        b = Today("50", "100", "0.6") if k < 13 else Today("500", "600", "0.6")
        return {A: a, B: b}

    world = simulate(60, a_later)
    assert world.crossed == [(WATCH_DAYS, B), (5 + WATCH_DAYS, A)]
    assert world.first(B, "recommended") == 13
    assert flips(world.status(A)) == 1 and flips(world.status(B)) == 1


def test_a_crossed_rival_whose_margin_gap_is_under_enter_doesnt_replace() -> None:
    """Both cross on day 7; B is preferred from day 2 but beats A's margin by 0.07 only: A
    stays recommended (with the note) for 40 days."""

    def numbers(k: int) -> dict[str, Today]:
        b = Today("5", "40", "0.22") if k == 1 else Today("10", "90", "0.22")
        return {A: Today("10", "50", "0.15"), B: b}

    world = simulate(40, numbers)
    assert sorted(world.crossed) == [(WATCH_DAYS, A), (WATCH_DAYS, B)]
    assert set(world.status(A)) == {"recommended"} and set(world.status(B)) == {"listed"}


def test_a_later_crossing_with_a_lower_margin_never_flaps() -> None:
    """A newer crossing alone doesn't take over from an incumbent with the higher margin. B
    (m 0.6, 15 engineer-days) is recommended from day 1 and crosses on day 7; A (m 0.12, 3
    engineer-days) crosses on day 12; from day 13 today's rank alternates between them (A's
    saving per engineer-day moves around B's). Were a newer crossing enough, A would take over
    on its days and B, 0.48 ahead, on the next: a flap every day. B stays all 40 days."""

    def numbers(k: int) -> dict[str, Today]:
        a_m = "0.05" if k < 6 else "0.12"
        a_p50 = "100" if k < 13 else ("130" if k % 2 == 0 else "110")
        return {A: Today("50", a_p50, a_m), B: Today("400", "600", "0.6")}

    world = simulate(
        40, numbers, effort=lambda o: (2.0, 3.0, 4.0) if o == A else (10.0, 15.0, 20.0)
    )
    assert world.crossed == [(WATCH_DAYS, B), (5 + WATCH_DAYS, A)]
    assert {r[A] for k, r in world.reports if k >= 14 and k % 2 == 0} == {
        ("listed", KEEPS_CURRENT)
    }  # preferred today, still not recommended
    assert set(world.status(B)) == {"recommended"} and set(world.status(A)) == {"listed"}


def test_a_weekly_cycle_between_two_crossed_options_never_flaps() -> None:
    """The reviewer's round-4 case: a weekly traffic cycle (Fargate against Lambda, say). A
    is recommended on day 1. B crosses on day 7 and A on day 12. On weekdays B is preferred
    and its margin is 0.15 ahead; at weekends (days 6-7, 13-14, ...) A is preferred and 0.02
    ahead. B, crossed while A isn't, takes over on day 8; from then on both are crossed and
    only a margin gap of 0.10 swaps, so A's weekend lead never brings it back. Were a later
    crossing with a margin no lower enough (round 3), A would return every weekend and B
    every week: two flips a week, 15 each in these 60 days."""

    def numbers(k: int) -> dict[str, Today]:
        a_m = "0.05" if k < 6 else "0.2"  # A's run starts on day 6
        if k == 1 or k % 7 in (6, 0):  # day 1 and the weekends: A preferred
            return {A: Today("50", "500", a_m), B: Today("50", "300", "0.18")}
        return {A: Today("50", "400", a_m), B: Today("50", "600", "0.35")}  # weekdays: B

    world = simulate(60, numbers)
    assert world.crossed == [(WATCH_DAYS, B), (5 + WATCH_DAYS, A)]
    assert world.first(B, "recommended") == 1 + WATCH_DAYS
    assert {r[B][0] for k, r in world.reports if k > WATCH_DAYS} == {"recommended"}
    # Every weekend after A's crossing: A preferred, crossed and 0.02 ahead, still not
    # recommended; B held with the note.
    weekends = {(r[A], r[B]) for k, r in world.reports if k > 5 + WATCH_DAYS and k % 7 in (6, 0)}
    assert weekends == {(("listed", KEEPS_CURRENT), ("recommended", TRAFFIC_RECHECKING))}
    assert flips(world.status(A)) == 1 and flips(world.status(B)) == 1


def weekend(k: int) -> bool:
    """``simulate``'s day ``k`` (D1 + k days) is a Saturday or a Sunday."""
    return (D1 + timedelta(days=k)).weekday() >= 5


def crossed_pair(margins: Callable[[int], tuple[str, str]]) -> Callable[[int], dict[str, Today]]:
    """Both options' margins (A, B) on day ``k``; both pass every day (P10 > 0, m >= ENTER), so
    both cross on day 7, and today's rank prefers the higher margin (same effort, the higher
    P50; B on a tie)."""

    def numbers(k: int) -> dict[str, Today]:
        a_m, b_m = margins(k)
        a_p50, b_p50 = ("500", "300") if Decimal(a_m) > Decimal(b_m) else ("300", "500")
        return {A: Today("50", a_p50, a_m), B: Today("50", b_p50, b_m)}

    return numbers


def weekly(
    weekdays: tuple[str, str], weekends: tuple[str, str], *, day_one: str = "weekday"
) -> Callable[[int], dict[str, Today]]:
    """Both options' margins (A, B) on weekdays and at weekends (``crossed_pair``).
    ``day_one``: which of the two day 1 (a Wednesday) looks like."""
    return crossed_pair(
        lambda k: weekends if weekend(k) or (k == 1 and day_one == "weekend") else weekdays
    )


def blocks(days: int, gap: str, *, phase: int = 0) -> Callable[[int], tuple[str, str]]:
    """B ``gap`` ahead of A for ``days`` days, then A ``gap`` ahead for ``days`` days, and so on
    (0.20 against 0.20 + gap); ``phase`` days of the first block already gone on day 1."""
    low, high = "0.20", str(Decimal("0.20") + Decimal(gap))
    return lambda k: (low, high) if (k - 1 + phase) // days % 2 == 0 else (high, low)


def month_end(k: int) -> tuple[str, str]:
    """A 0.20 ahead in the last 7 days of each calendar month (a month-end batch, say), B 0.12
    ahead the rest of the month."""
    d = D1 + timedelta(days=k)
    last = calendar.monthrange(d.year, d.month)[1]
    return ("0.40", "0.20") if d.day > last - 7 else ("0.20", "0.32")


# The reviewer's round-6 cycles, longer than a week: on the mean of the last 7 readings each
# flipped the recommendation twice a cycle (16, 8 and 7 flips in 120 days).
LONG_CYCLES: dict[str, Callable[[int], tuple[str, str]]] = {
    "fortnightly, 0.14 each way": blocks(7, "0.14"),
    "fortnightly, 0.14 each way, 3 days on": blocks(7, "0.14", phase=3),
    "4-weekly, 0.10 each way": blocks(14, "0.10"),
    "4-weekly, 0.10 each way, a week on": blocks(14, "0.10", phase=7),
    "month-end week": month_end,
}

UNREAD: dict[str, Callable[[int], bool]] = {
    "every third day": lambda k: k % 3 == 0,
    "Saturdays": lambda k: (D1 + timedelta(days=k)).weekday() == 5,
    "Mondays": lambda k: (D1 + timedelta(days=k)).weekday() == 0,
}


@pytest.mark.parametrize(
    ("weekdays", "weekends", "day_one", "first", "swap_day"),
    [
        # The reviewer's round-5 case: B 0.15 ahead on weekdays, A 0.10 ahead at weekends.
        # The week's mean gap is (5 x 0.15 - 2 x 0.10) / 7 = 0.079 < 0.10: B, recommended on
        # day 1, stays all 120 days.
        (("0.20", "0.35"), ("0.30", "0.20"), "weekday", B, None),
        # A pure swing of 0.20 each way (mean (5 x 0.20 - 2 x 0.20) / 7 = 0.086): B stays.
        (("0.20", "0.40"), ("0.40", "0.20"), "weekday", B, None),
        # The same swing the other way round: A, ahead on weekdays, stays.
        (("0.40", "0.20"), ("0.20", "0.40"), "weekday", A, None),
        # A mean lead above the gap (B 0.30 ahead on weekdays, A 0.10 at weekends: 0.186). A,
        # recommended on day 1, gives way once, when both cross on day 7 (days 1-7 hold three
        # A-days and four B-days: (4 x 0.30 - 3 x 0.10) / 7 = 0.129); A's weekend lead never
        # brings it back.
        (("0.20", "0.50"), ("0.30", "0.20"), "weekend", A, WATCH_DAYS),
    ],
)
def test_a_weekly_cycle_swaps_the_recommendation_at_most_once(
    weekdays: tuple[str, str],
    weekends: tuple[str, str],
    day_one: str,
    first: str,
    swap_day: int | None,
) -> None:
    """Round 5 (S9 again): two crossed options whose margins follow a weekly traffic cycle
    (Lambda against Fargate, say). On the last margins, a gap that swings by 0.20 or more each
    week flipped the recommendation twice a week; on the mean of the last 7 readings, a weekly
    cycle averages out, so the recommendation changes at most once in 120 days."""
    world = simulate(120, weekly(weekdays, weekends, day_one=day_one))
    assert sorted(world.crossed) == [(WATCH_DAYS, A), (WATCH_DAYS, B)]
    swaps = 0 if swap_day is None else 1
    assert (flips(world.status(A)), flips(world.status(B))) == (swaps, swaps)
    other = B if first == A else A
    assert world.reports[0][1][first][0] == "recommended"
    if swap_day is None:
        assert set(world.status(first)) == {"recommended"}
    else:
        assert world.first(other, "recommended") == swap_day
        assert world.reports[-1][1][other][0] == "recommended"


def test_missed_readings_dont_bring_the_weekly_flap_back() -> None:
    """The window holds readings, not calendar days: a day without a reading shifts it. The
    cycles above with every third day, every Saturday or every Monday unread still never swap
    (a missed day moves the mean by at most a seventh of the daily swing)."""
    for weekdays, weekends in (
        (("0.20", "0.35"), ("0.30", "0.20")),
        (("0.20", "0.40"), ("0.40", "0.20")),
    ):
        for unread in (
            lambda k: k % 3 == 0,
            lambda k: (D1 + timedelta(days=k)).weekday() == 5,
            lambda k: (D1 + timedelta(days=k)).weekday() == 0,
        ):
            world = simulate(120, weekly(weekdays, weekends), read=lambda k, u=unread: not u(k))
            assert set(world.status(B)) == {"recommended"}, (weekdays, weekends)
            assert flips(world.status(A)) == 0


@pytest.mark.parametrize("cycle", list(LONG_CYCLES))
def test_a_cycle_longer_than_a_week_swaps_the_recommendation_at_most_once(cycle: str) -> None:
    """Round 6 (S9 again): the mean of the last 7 readings averages a weekly cycle out, not a
    longer one; any cycle whose 7-reading mean gap moves by 0.20 or more swapped twice a
    cycle. Over 120 days each of the reviewer's cycles swaps the recommendation at most once,
    and never back, with every day read or with a day a week or every third day unread."""
    margins = crossed_pair(LONG_CYCLES[cycle])
    for name, unread in {"no day": lambda _k: False, **UNREAD}.items():
        world = simulate(120, margins, read=lambda k, u=unread: not u(k))
        assert sorted(o for _, o in world.crossed) == [A, B]
        assert (flips(world.status(A)), flips(world.status(B))) in {(0, 0), (1, 1)}, name


def test_a_sustained_lead_swaps_after_at_most_four_weeks_of_readings() -> None:
    """The bound (round 6). Both cross on day 7 and A, preferred and 0.10 ahead, stays. From
    day 21, B is preferred and exactly 0.10 ahead every day. The week's gap holds after 7 of
    B's readings (round 5's bound, day 28), but the long window still holds A's lead: the mean
    over the last 28 readings beats A's by LONG_BAND (0.05) once 21 of the 28 are B's, so B is
    recommended in day 42's report and stays. A lead of 0.70, seven times the gap, swaps after
    5 readings, in day 26's report: the window then holds 25 readings, and 5 x 0.70 - 20 x
    0.10 = 1.50 >= 25 x 0.05 (after 4, 4 x 0.70 - 20 x 0.10 = 0.80 < 24 x 0.05)."""

    def shift(lead: str) -> Callable[[int], dict[str, Today]]:
        b_m = str(Decimal("0.30") + Decimal(lead))
        return crossed_pair(lambda k: ("0.30", "0.20") if k < 21 else ("0.30", b_m))

    world = simulate(50, shift("0.10"))
    assert sorted(world.crossed) == [(WATCH_DAYS, A), (WATCH_DAYS, B)]
    assert world.first(B, "recommended") == 21 + 21
    assert flips(world.status(A)) == 1 and flips(world.status(B)) == 1
    world = simulate(40, shift("0.70"))
    assert world.first(B, "recommended") == 21 + 5
    assert flips(world.status(A)) == 1 and flips(world.status(B)) == 1


@pytest.mark.parametrize(
    ("led", "leads", "readings"),
    [
        ("0.05", "0.10", 19),  # 28 x 0.10 / 0.15 = 18.7
        ("0.10", "0.10", 21),  # 28 x 0.15 / 0.20, exactly
        ("0.20", "0.10", 24),  # 28 x 0.25 / 0.30 = 23.3: the reviewer's reversal
        ("0.20", "0.20", 18),  # 28 x 0.25 / 0.40 = 17.5
        ("0.70", "0.10", 27),  # 28 x 0.75 / 0.80 = 26.25
        ("9.80", "0.10", 28),  # 28 x 9.85 / 9.90 = 27.9: the worst case, LONG_WINDOW readings
    ],
)
def test_a_reversal_after_a_long_lead_swaps_within_the_long_window(
    led: str, leads: str, readings: int
) -> None:
    """The worst case (round 6): A is recommended and ``led`` ahead for 60 days, then B is
    preferred and ``leads`` ahead every day. The long window lags: B replaces A after the
    first j readings with j x leads - (28 - j) x led >= 28 x 0.05, i.e. j = the ceiling of 28
    (led + 0.05) / (led + leads), and at least 7 (the week's gap). However long or large A's
    lead was, after 28 of B's readings the window holds B's lead alone: at most LONG_WINDOW
    readings, four weeks of daily readings. Once, and never back."""
    g, p = Decimal(led), Decimal(leads)
    assert readings == max(SWAP_WINDOW, math.ceil(LONG_WINDOW * (g + LONG_BAND) / (g + p)))
    a_hi, b_hi = str(Decimal("0.20") + g), str(Decimal("0.30") + p)
    world = simulate(
        61 + LONG_WINDOW + 3,
        crossed_pair(lambda k: (a_hi, "0.20") if k < 61 else ("0.30", b_hi)),
    )
    assert world.reports[0][1][A][0] == "recommended"
    assert world.first(B, "recommended") == 61 + readings
    assert flips(world.status(A)) == 1 and flips(world.status(B)) == 1


@pytest.mark.parametrize(
    "readings",
    [
        10,  # round 6: B left after 10 readings, fewer than A's 28
        28,  # a full window (round 6 verify 2)
        35,  # the verifier's probe on a7c39aa: B replaced A on day 57
    ],
)
def test_a_crossed_option_that_left_the_top_three_cant_win_on_its_frozen_window(
    readings: int,
) -> None:
    """Round 6, the frozen window. B crosses on day 7 at 0.90 (A, recommended, at 0.20), 0.70
    ahead, but today's rank prefers A (the higher P50). After ``readings`` days C and D save
    more than B: B drops out of the top three for 20 days, the drift check stops following it,
    and its row keeps its state (crossed) and its window of 0.90s. Then B saves the most, at
    A's margin: no lead. The report ignores a window stepped more than MAX_GAP_DAYS before its
    day, so B can't replace A on readings three weeks old. Round 6 verify 2: the next day's
    step restarts B's run, and A was read throughout B's gap, so B's window starts again with
    the day's margin (a7c39aa kept it: with 28 readings of 0.90 three to seven weeks old and one
    new one, B replaced A the day after it came back). B waits until it has as many readings as
    A's 28, and at A's margin its week never beats A's: B never replaces A."""
    d = "app_runner"
    leave, back = readings + 1, readings + 21
    end = back + LONG_WINDOW + 2  # B has its full window again at A's margin

    def numbers(k: int) -> dict[str, Today]:
        b = Today("50", "200", "0.90") if k < back else Today("50", "900", "0.20")
        cd = "300" if leave <= k < back else "100"
        return {
            A: Today("50", "500", "0.20"),
            B: b,
            C: Today("50", cd, "0.05"),
            d: Today("50", cd, "0.05"),
        }

    world = simulate(end, numbers)
    assert sorted(world.crossed) == [(WATCH_DAYS, A), (WATCH_DAYS, B)]
    frozen = [b for k, b in world.boundaries if leave < k <= back]
    assert {b.crossed for b in frozen} == {frozenset({key(A), key(B)})}
    assert key(B) not in frozen[-1].crossed_margins  # day ``back``: frozen since it left
    assert {r[B] for k, r in world.reports if k >= back} == {("listed", KEEPS_CURRENT)}
    assert set(world.status(A)) == {"recommended"}
    # Its run restarted the day it came back, and its window with it: the next day's report
    # has B's one new reading (a7c39aa: its old 0.90s too), and only A's margin since.
    assert dict(world.boundaries)[back + 1].crossed_margins[key(B)] == (Decimal("0.20"),)
    assert world.states[B].margins == (Decimal("0.20"),) * LONG_WINDOW


def with_others(
    margins: Callable[[int], tuple[str, str]], away: Callable[[int], bool]
) -> Callable[[int], dict[str, Today]]:
    """``crossed_pair`` plus C and D, which never cross (m 0.05); on ``away`` days they save the
    most, so the option not recommended drops out of the top three and isn't followed."""
    pair = crossed_pair(margins)

    def numbers(k: int) -> dict[str, Today]:
        p50 = "600" if away(k) else "100"
        return {**pair(k), C: Today("50", p50, "0.05"), "app_runner": Today("50", p50, "0.05")}

    return numbers


@pytest.mark.parametrize(
    ("cycle", "every", "length", "first"),
    [
        ("4-weekly, 0.20 each way", 40, 2, None),
        ("4-weekly, 0.20 each way", 40, 3, None),
        ("4-weekly, 0.10 each way", 40, 2, None),
        ("4-weekly, 0.20 each way, a week on", 25, 2, 18),  # day 1 unread: the swap is day 18
        # The bound: the longest outage under 0.70 / a for each amplitude a.
        ("4-weekly, 0.10 each way", 40, 6, None),
        ("4-weekly, 0.14 each way", 40, 4, None),
        ("4-weekly, 0.30 each way", 40, 2, None),
    ],
)
def test_a_short_outage_doesnt_reopen_the_fill_period(
    cycle: str, every: int, length: int, first: int | None
) -> None:
    """Round 6 verify, hole 1: no data at all for ``length`` days every ``every`` days (an
    outage). More than MAX_GAP_DAYS without a step restarts the runs; it emptied the margin
    windows too, so after each outage the long window was short again and the cycle flipped
    the recommendation while it refilled (2 flips in 120 days, 3 in the reviewer's 150). The
    window now outlives a short outage, so over 150 days the recommendation changes at most
    once (``first``: A's fill-period swap in the first four weeks) and never back.

    How short: a cycle that repeats within 28 days (a gap of +a and -a here) has the same sum over
    any 28 days in a row; an outage of k days moves the window's 28 readings k days on, which
    shifts that sum by at most k x 2a. Under the band's 1.40 (28 x 0.05) no swap can follow, so
    an outage of k < 0.70 / a days is harmless: 6 days at 0.10, 4 at 0.14, 3 at 0.20, 2 at 0.30
    (the last three rows; the round-6 code flipped 3 times on each). One day more can swap
    (ADR-024 X16 1(d), the residual), and repeated outages add up
    (``test_unread_days_within_the_window_add_up``)."""
    cycles = {
        "4-weekly, 0.20 each way": blocks(14, "0.20"),
        "4-weekly, 0.10 each way": blocks(14, "0.10"),
        "4-weekly, 0.14 each way": blocks(14, "0.14"),
        "4-weekly, 0.30 each way": blocks(14, "0.30"),
        "4-weekly, 0.20 each way, a week on": blocks(14, "0.20", phase=7),
    }
    world = simulate(150, crossed_pair(cycles[cycle]), read=lambda k: k % every >= length)
    swaps = 0 if first is None else 1
    assert (flips(world.status(A)), flips(world.status(B))) == (swaps, swaps)
    if first is not None:
        assert world.first(A, "recommended") == first


UNREAD_EVERY: dict[str, Callable[[int], bool]] = {
    "1 day in 10": lambda k: k % 10 != 0,
    "2 days in 10": lambda k: k % 10 >= 2,
    "3 days in 10": lambda k: k % 10 >= 3,
    "2 days in 14": lambda k: k % 14 >= 2,
    "weekends": lambda k: (D1 + timedelta(days=k)).weekday() < 5,
}


@pytest.mark.parametrize(
    ("gap", "pattern", "under", "swaps"),
    [
        ("0.20", "1 day in 10", True, 0),
        ("0.14", "1 day in 10", True, 0),
        ("0.10", "2 days in 14", True, 0),
        # Over the bound, repeated outages can swap: the residual (ADR-024 X16 1(d)).
        ("0.30", "2 days in 10", False, 2),
        ("0.20", "3 days in 10", False, 2),
        # Weekends unread put up to 12 days in the span, yet swap nothing: a worst case.
        ("0.30", "weekends", False, 0),
    ],
)
def test_unread_days_within_the_window_add_up(
    gap: str, pattern: str, under: bool, swaps: int
) -> None:
    """Round 6 verify 2: the outage bound is on the total. The days without a reading inside
    the span of the last 28 readings (u) shift a 4-weekly cycle's 28-reading sum by at most
    u x 2a (a gap of +a and -a), so while u x 2a stays under the band's 1.40 (28 x 0.05) no
    swap can follow, however the unread days are spread (``under``: the most u over the 150
    days is under it). Repeated outages add up: over it, 2 days in 10 at 0.30 and 3 days in 10
    at 0.20 swap twice in 150 days, where the cycle alone never swaps; the bound is a worst
    case, and weekends unread swap nothing."""
    read = UNREAD_EVERY[pattern]
    got: list[int] = []
    most = 0
    for k in range(1, 151):
        if read(k):
            got.append(k)
            if len(got) >= LONG_WINDOW:
                most = max(most, got[-1] - got[-LONG_WINDOW] + 1 - LONG_WINDOW)
    assert (most * 2 * Decimal(gap) < LONG_WINDOW * LONG_BAND) is under
    world = simulate(150, crossed_pair(blocks(14, gap)), read=read)
    assert (flips(world.status(A)), flips(world.status(B))) == (swaps, swaps)


RESTARTS: dict[str, dict[str, Any]] = {
    # B drops out of the top three on days 44-47 (C and D save more): not followed, no step.
    "B out of the top three for 4 days": {"away": lambda k: 44 <= k < 48},
    # B can't be priced on days 44-46: no reading for B, A read as usual.
    "B unreadable for 3 days": {"unreadable": lambda k, o: o == B and 44 <= k < 47},
    # B blocked for a day (N5): its row is reset (run, shown and window gone).
    "B back after an N5 reset": {"reset": lambda k, o: o == B and k == 44},
}


@pytest.mark.parametrize("restart", list(RESTARTS))
def test_a_restarted_rival_waits_for_a_full_comparison(restart: str) -> None:
    """Round 6 verify, hole 2: one option restarted. The 4-weekly cycle at 0.20 each way, a week
    on: B is recommended on day 1 and A takes over once while the windows fill (day 20). Then
    B, the rival, restarts around day 44, mid-cycle: its readings stop for a few days, or its
    row is reset. Its window was emptied, or with the span taken from the shorter window the
    long window shrank to B's few readings, and B came back on a week or two of its good
    phase: a second flip. B's window now outlives the gap, the long window is the incumbent's
    (up to 28 readings), and a rival with fewer readings than that waits: over 120 days A's
    swap on day 20 is the only one."""
    kw = RESTARTS[restart]
    margins = blocks(14, "0.20", phase=7)
    numbers = with_others(margins, kw["away"]) if "away" in kw else crossed_pair(margins)
    extra = {k: v for k, v in kw.items() if k != "away"}
    world = simulate(120, numbers, **extra)
    assert world.first(A, "recommended") == 20
    assert (flips(world.status(A)), flips(world.status(B))) == (1, 1)


def test_withdrawal_after_a_crossed_rival_took_over() -> None:
    """Fix round 1's withdrawal numbers again: A is recommended on day 1, then at or below zero
    every day; B (m 0.12) crosses on day 7 and the report that crossing queues recommends it
    (A not crossed). A, still shown, is listed (costs more) on days 7-14, withdrawn on day 15
    (its 14th day at or below zero) and traffic changed after that; each flips once."""

    def numbers(k: int) -> dict[str, Today]:
        a = Today("5", "40", "0.15") if k == 1 else Today("-5", "2", "-0.05")
        return {A: a, B: Today("3", "30", "0.12")}

    world = simulate(40, numbers)
    assert world.crossed == [(WATCH_DAYS, B)]
    assert world.withdrawn == [(1 + WITHDRAW_DAYS, A)]
    assert not world.states[A].shown and world.states[B].shown  # withdrawal ends "shown"
    assert [r[B] for k, r in world.reports if k == WATCH_DAYS] == [
        ("listed", KEEPS_CURRENT),
        ("recommended", None),
    ]
    days_7_14 = [r[A] for k, r in world.reports if WATCH_DAYS <= k <= WITHDRAW_DAYS][1:]
    assert set(days_7_14) == {("listed", "costs_more")}
    assert [r[A] for k, r in world.reports if k == 1 + WITHDRAW_DAYS] == [
        ("listed", "costs_more"),  # the day's report, before the check
        ("listed", TRAFFIC_CHANGED),  # the report the withdrawal queued
    ]
    assert {r[A] for k, r in world.reports if k > 1 + WITHDRAW_DAYS} == {
        ("listed", TRAFFIC_CHANGED)
    }
    assert flips(world.status(A)) == 1 and flips(world.status(B)) == 1


def test_a_gate_failed_latest_report_keeps_the_last_passed_ones_boundary() -> None:
    """S8: the boundary comes from the latest ready report whose gate passed. Day 1's report
    recommends A, but day 1 brings no new data (no drift row at all) and day 2's report failed
    its gate. On day 3 A is still held (today's rank prefers B: A carries the note, B gives
    way) and B waits for its crossing (days 3-9) before it replaces A. With no recommendation
    in the last passed report, a new option still waits for its crossing."""

    def numbers(k: int) -> dict[str, Today]:
        if k == 1:
            return {A: Today("5", "40", "0.15"), B: Today("-1", "10", "0.02")}
        return {A: Today("5", "40", "0.01"), B: Today("4", "90", "0.12")}

    def gate_2(k: int) -> GateResult:
        return FAIL if k == 2 else PASS

    world = simulate(12, numbers, gate=gate_2, read=lambda k: k != 1)
    assert world.reports[1] == (2, {A: ("listed", "gate_failed"), B: ("listed", "gate_failed")})
    day3 = dict(world.boundaries)[3]
    assert (day3.held, day3.seen, day3.shown) == (frozenset({key(A)}), frozenset({WL}), frozenset())
    assert world.reports[2] == (
        3,
        {A: ("recommended", TRAFFIC_RECHECKING), B: ("listed", KEEPS_CURRENT)},
    )
    assert world.crossed == [(2 + WATCH_DAYS, B)]
    assert world.first(B, "recommended") == 2 + WATCH_DAYS

    def none_then_b(k: int) -> dict[str, Today]:
        b = Today("-1", "10", "0.02") if k == 1 else Today("4", "90", "0.12")
        return {A: Today("-1", "5", "-0.01"), B: b}

    world = simulate(12, none_then_b, gate=gate_2, read=lambda k: k != 1)
    assert [r[B] for k, r in world.reports if k == 3] == [("listed", SAVING_NOT_STEADY)]
    assert world.first(B, "recommended") == 2 + WATCH_DAYS


def test_status_driven_move_on_first_sight_and_never_withdrawn() -> None:
    world = simulate(
        40,
        lambda k: {C: Today("-9", "-5", "-0.3"), B: Today("-1", "1", "-0.1")},
        move=lambda o: "M31" if o == C else "M24",
    )
    # The drift check counts its days at or below zero and queues a report on the 14th; the
    # report ignores that withdrawal for a status-driven move.
    assert world.withdrawn == [(WITHDRAW_DAYS, C)] and len(world.reports) == 41
    assert set(world.status(C)) == {"recommended"}
    assert {r[C][1] for _, r in world.reports} == {"status_driven"}


# --- the review gate and the build requests under the new statuses -------------------------------


def _rerank(plan: Plan, b: Boundary, *, review_on: bool = True) -> Plan:
    """``plan`` re-ranked at ``b`` (what ``make_plan`` does with today's evaluations)."""
    options = [o for wp in plan.workloads for o in wp.options]
    ranked = recommend(options, plan.gate, False, review_on, boundary=b)
    workloads = []
    for wp in plan.workloads:
        mine = [o for o in ranked if o.workload_id == wp.workload_id]
        workloads.append(replace(wp, options=tuple(order([], mine)[1])))
    return replace(plan, workloads=tuple(workloads))


def _demoted(plan: Plan, e: OptionEval, p10: str) -> Plan:
    """``plan`` with ``e``'s saving P10 at ``p10`` (today's evaluation, before ranking)."""
    assert e.saving is not None
    new = replace(e, status="listed", reason_key=None, saving=replace(e.saving, p10=Decimal(p10)))
    workloads = tuple(
        replace(wp, options=tuple(new if o == e else o for o in wp.options))
        for wp in plan.workloads
    )
    return replace(plan, workloads=workloads)


def _option(plan: Plan, e: OptionEval) -> OptionEval:
    return next(
        o
        for wp in plan.workloads
        for o in wp.options
        if (o.workload_id, o.option_id, o.variant) == (e.workload_id, e.option_id, e.variant)
    )


async def test_review_gate_under_the_boundary_statuses(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, cw
) -> None:
    """Approved, then held with a note while its P10 is still positive: the approval stands
    under the same key (pack shows it). Its P10 changes sign: ARC-AC7 reopens it (superseded,
    a new pending one, the pack says being checked) while the status stays recommended. An
    option waiting for its saving, or giving way to the incumbent, asks for no review; a
    crossed one does."""
    w, group, rid = await _ready(client, login, owner_sql, monkeypatch)
    try:
        contexts = two_workloads()
        plan = plan_of(contexts)
        e = _recommended(plan)
        answers, versions = contexts[0].answers, _v(plan)
        mine = (e.workload_id, e.option_id, e.variant)
        seen = frozenset(wp.workload_id for wp in plan.workloads)
        await _sync(w.tenant, group, rid, plan, contexts)
        owner_sql("UPDATE map_review SET status = 'approved' WHERE group_id = %s", group)
        held = Boundary(held=frozenset({mine}), seen=seen)
        # Another option outranks it today: it is held (lower_ranked would demote it).
        assert e.saving is not None
        rival = next(
            o
            for wp in plan.workloads
            for o in wp.options
            if o.workload_id == e.workload_id
            and o.status == "listed"
            and o.reason_key in ("lower_ranked", "costs_more", "payback_too_long")
        )
        boosted = replace(rival, status="listed", reason_key=None, saving=rng("99", "999", "9999"))
        today = replace(
            plan,
            workloads=tuple(
                replace(wp, options=tuple(boosted if o == rival else o for o in wp.options))
                for wp in plan.workloads
            ),
        )
        kept = _rerank(today, held)
        assert (_option(kept, e).status, _option(kept, e).reason_key) == (
            "recommended",
            TRAFFIC_RECHECKING,
        )
        assert (_option(kept, rival).status, _option(kept, rival).reason_key) == (
            "listed",
            KEEPS_CURRENT,
        )
        got = await _sync(w.tenant, group, rid, kept, contexts)
        assert (got.created, got.superseded, got.kept) == (0, 0, 1)
        assert [r[0] for r in _reviews(owner_sql, group)] == ["approved"]
        assert decision_key(_option(kept, e), answers, versions) == decision_key(
            e, answers, versions
        )
        pid = next(k for k in got.pack.items if k.endswith("lambda_event-x86-64"))
        assert got.pack.items[pid]["status"] == "recommended"  # type: ignore[index]
        assert got.pack.items[pid]["reason_key"] == TRAFFIC_RECHECKING  # type: ignore[index]
        # Its P10 changes sign: reopened, the status stays.
        flipped = _rerank(_demoted(plan, e, "-1"), held)
        assert _option(flipped, e).status == "recommended"
        got = await _sync(w.tenant, group, rid, flipped, contexts)
        assert (got.created, got.superseded) == (1, 1)
        assert sorted(r[0] for r in _reviews(owner_sql, group)) == ["pending", "superseded"]
        assert got.pack.items[pid] == {"item_id": plan_item_id(e), "status": "being_checked"}
        # Not steady, or giving way: no review asked; the live pending one stays (still advised).
        waiting = _rerank(plan, Boundary(seen=seen))
        assert (_option(waiting, e).status, _option(waiting, e).reason_key) == (
            "listed",
            SAVING_NOT_STEADY,
        )
        got = await _sync(w.tenant, group, rid, waiting, contexts)
        assert (got.created, got.superseded, got.withdrawn) == (0, 0, 0)
        assert sorted(r[0] for r in _reviews(owner_sql, group)) == ["pending", "superseded"]
        # Crossed: recommended again under the same key; its P10 is positive again, so the
        # pending review recorded at -1 is reopened with today's numbers (ARC-AC7).
        crossed = _rerank(plan, Boundary(seen=seen, crossed=frozenset({mine})))
        assert (_option(crossed, e).status, _option(crossed, e).review_needed) == (
            "recommended",
            True,
        )
        got = await _sync(w.tenant, group, rid, crossed, contexts)
        assert (got.created, got.superseded) == (1, 1)
        assert decision_key(_option(crossed, e), answers, versions) == decision_key(
            e, answers, versions
        )
    finally:
        clear(owner_sql, w)
