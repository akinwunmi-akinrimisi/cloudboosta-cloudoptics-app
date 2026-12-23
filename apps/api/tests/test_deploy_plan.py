"""The planner (plan Task 25, ``deploy/plan.py``; S44, S47 as amended, S49).

Hard requirements from the reviews: one report-wide break-even deadline on ``time.monotonic``
(#173 round 3 B2); the profile-outdated reason keys (#173 I4); each hour's local hour reaches the
draws (#173 round 3 M2); totals from per-draw sums (review I13); approvals keyed on
``decision_key`` (review I4)."""

from __future__ import annotations

import random
import re
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from test_deploy_draws import calendar, diurnal
from test_deploy_replatform import PASS, ctx, lambda_config

from cloudoptics.costmap.deploy import plan as planner
from cloudoptics.costmap.deploy.breakeven import BREAKEVEN_BUDGET_S
from cloudoptics.costmap.deploy.draws import (
    PROFILE_OUTDATED,
    PROFILE_OUTDATED_OVER_LIMIT,
    PROFILE_OUTDATED_STOPPED,
)
from cloudoptics.costmap.deploy.plan import (
    CONFLICT_ORDER,
    Plan,
    PlanTimeoutError,
    ReviewRow,
    commitment_days,
    decision_key,
    facts_hash,
    make_plan,
    needs_regate,
    plan_bytes,
    total_range,
)
from cloudoptics.costmap.deploy.replatform import OptionEval
from cloudoptics.costmap.deploy.types import Answers, DeployContext, Held, History, Range
from cloudoptics.costmap.profile.calibrate import Calibration

N = 120
ROOT = Path(__file__).resolve().parents[3]
ENDS = datetime(2027, 12, 31, tzinfo=UTC)


def with_history(c: DeployContext, *, scale: float = 1.0) -> DeployContext:
    demand = tuple(diurnal(scale=scale))
    week = tuple(calendar())
    hist = History(demand, week, tuple(h % 24 for h in range(len(demand))), 0)
    return replace(c, demand_h=demand[-720:], weekday_h=week[-720:], history=hist)


def two_workloads() -> list[DeployContext]:
    web = with_history(ctx("asg"))
    fn = with_history(ctx("lambda_fn", present=lambda_config(), front=()), scale=0.3)
    return [web, fn]


def plan_of(contexts: list[DeployContext], **kw: Any) -> Plan:
    return make_plan(contexts, PASS, review_on=True, n=N, **kw)


def test_conflict_order_constant_matches_adr023() -> None:
    text = (ROOT / "docs/adr/023-aws-application-cost-map.md").read_text(encoding="utf-8")
    section = text[text.index("### 10.3 Planner") :]
    line = next(x for x in section.splitlines() if "Resolve conflicts by a fixed order" in x)
    line = line[: line.index("(M1)") + len("(M1)")]  # the order, not the example after it
    named: list[str] = []
    dash = "\N{EN DASH}"
    for part in re.findall(rf"M\d+(?:{dash}M\d+)?", line):
        if dash in part:
            lo, hi = (int(p[1:]) for p in part.split(dash))
            named += [f"M{i}" for i in range(lo, hi + 1)]
        else:
            named.append(part)
    assert tuple(named) == CONFLICT_ORDER
    assert make_plan([], PASS, review_on=True, n=N).method["conflict_order"] == list(CONFLICT_ORDER)


def test_identical_facts_identical_plan_bytes() -> None:
    """S49: the same facts in any order give the same bytes (50 shuffles of every input list)."""
    contexts = two_workloads()
    held = (
        Held("sp-b", "compute_sp", Decimal("0.01"), ENDS, None, None),
        Held("sp-a", "compute_sp", Decimal("0.02"), ENDS, None, None),
    )
    contexts = [
        replace(
            c,
            held=held,
            bill={**c.bill, "effective_cost_usd": Decimal(80), "list_cost_usd": Decimal(100)},
        )
        for c in contexts
    ]
    base = plan_bytes(plan_of(contexts))
    rng = random.Random(7)  # noqa: S311 (test shuffles, not secrets)
    for _ in range(50):
        shuffled = [replace(c, held=tuple(rng.sample(c.held, len(c.held)))) for c in contexts]
        rng.shuffle(shuffled)
        assert plan_bytes(plan_of(shuffled)) == base
    assert b"saving_draws" not in base


def test_facts_hash_changes_with_answers_day_rate_prices_commitments() -> None:
    contexts = two_workloads()
    versions = {"options": "o1", "vetoes": "v1", "moves": "m1"}
    prices = {"AmazonEC2": {"us-east-1": "p1"}}
    held = [Held("sp-1", "compute_sp", Decimal("0.01"), ENDS, None, None)]
    base = facts_hash(contexts, versions, prices, Decimal(500), held)
    assert facts_hash(list(reversed(contexts)), versions, prices, Decimal(500), held) == base
    other = [replace(c, answers=Answers(live="live")) for c in contexts]
    assert facts_hash(other, versions, prices, Decimal(500), held) != base
    assert facts_hash(contexts, versions, prices, Decimal(600), held) != base
    assert facts_hash(contexts, versions, prices, None, held) != base
    assert (
        facts_hash(contexts, versions, {"AmazonEC2": {"us-east-1": "p2"}}, Decimal(500), held)
        != base
    )
    assert facts_hash(contexts, {**versions, "moves": "m2"}, prices, Decimal(500), held) != base
    assert facts_hash(contexts, versions, prices, Decimal(500), []) != base
    busier = [with_history(contexts[0], scale=1.1), contexts[1]]
    assert facts_hash(busier, versions, prices, Decimal(500), held) != base


def test_tune_then_replatform_against_tuned_present(monkeypatch: Any) -> None:
    """A7: the re-platform step is handed the tuned present (``TunedPresent``) built from the
    tune moves the plan evaluated, never the untuned present."""
    seen: list[Any] = []
    real = planner.evaluate_replatform

    def spy(c: DeployContext, tuned: Any, *a: Any, **kw: Any) -> list[OptionEval]:
        seen.append(tuned)
        return real(c, tuned, *a, **kw)

    monkeypatch.setattr(planner, "evaluate_replatform", spy)
    got = plan_of(two_workloads())
    assert len(seen) == 2
    for tuned, wp in zip(seen, got.workloads, strict=True):
        assert isinstance(tuned, planner.tuned_present(ctx("asg"), []).__class__)
        kept = [m for m in wp.tune if m.status == "recommended" and m.config_after is not None]
        if kept:
            assert tuned.config == kept[-1].config_after
    assert [w.workload_id for w in got.workloads] == sorted(w.workload_id for w in got.workloads)


def test_one_report_wide_breakeven_deadline(monkeypatch: Any) -> None:
    """#173 round 3 B2: every workload's break-even gets the same deadline, the report's start
    plus ``BREAKEVEN_BUDGET_S`` on the clock given (``time.monotonic`` in the job)."""
    deadlines: list[float] = []
    clocks: list[Any] = []
    real = planner.evaluate_replatform

    def spy(*a: Any, **kw: Any) -> list[OptionEval]:
        deadlines.append(kw["deadline"])
        clocks.append(kw["clock"])
        return real(*a, **kw)

    monkeypatch.setattr(planner, "evaluate_replatform", spy)
    ticks = iter(range(1000, 100000, 7))
    clock = lambda: float(next(ticks))  # noqa: E731
    plan_of(two_workloads(), clock=clock)
    assert deadlines == [1000.0 + BREAKEVEN_BUDGET_S] * 2
    assert clocks == [clock, clock]
    deadlines.clear()
    plan_of(two_workloads(), deadline=42.0, clock=clock)
    assert deadlines == [42.0, 42.0]
    assert make_plan.__kwdefaults__ is not None
    import time

    assert make_plan.__kwdefaults__["clock"] is time.monotonic


def test_local_hour_reaches_the_draws(monkeypatch: Any) -> None:
    """#173 round 3 M2: the draws get each hour's local hour and weekday from the history."""
    got: list[tuple[Any, ...]] = []
    real = planner.draws_or_reason

    def spy(wid: str, demand: Any, weekday: Any, local_hour: Any, *a: Any, **kw: Any) -> Any:
        got.append((tuple(demand), tuple(weekday), tuple(local_hour)))
        return real(wid, demand, weekday, local_hour, *a, **kw)

    monkeypatch.setattr(planner, "draws_or_reason", spy)
    c = with_history(ctx("asg"))
    assert c.history is not None
    shifted = replace(
        c.history, local_hour=tuple((h + 5) % 24 for h in range(len(c.history.demand_h)))
    )
    plan_of([replace(c, history=shifted)])
    assert got == [(shifted.demand_h, shifted.weekday_h, shifted.local_hour)]


def test_the_drawn_month_starts_at_its_own_hour_of_the_week(monkeypatch: Any) -> None:
    """Task 25: the drawn month's hour 0 is local midnight of its first day, not the bill
    period's start, so the simulator reads ``history.month_start_how`` for it."""
    from cloudoptics.costmap.deploy import replatform, tune

    seen: list[int] = []
    for module in (tune, replatform):
        real = module.simulate_vec

        def spy(*a: Any, _real: Any = real, **kw: Any) -> Any:
            seen.append(kw["start_how"])
            return _real(*a, **kw)

        monkeypatch.setattr(module, "simulate_vec", spy)
    c = with_history(ctx("asg"))
    assert c.history is not None
    moved = (c.start_how + 37) % 168
    plan_of([replace(c, history=replace(c.history, month_start_how=moved))])
    assert seen and set(seen) == {moved}


@pytest.mark.parametrize(
    ("running", "over", "want"),
    [
        (True, False, PROFILE_OUTDATED),
        (False, False, PROFILE_OUTDATED_STOPPED),
        (True, True, PROFILE_OUTDATED_OVER_LIMIT),
    ],
)
def test_outdated_profile_gives_its_reason_and_no_ranges(
    running: bool, over: bool, want: str
) -> None:
    """#173 I4: a calibration without the HAC error gives no ranges, only its reason key."""
    old = Calibration(a=360.0, b=0.2, r2=0.95, se_b=0.01, n=672, se_b_hac=None)
    c = with_history(replace(ctx("asg"), calib=old))
    wid = c.workload.workload_id
    got = plan_of([c], running=running, over_limit={wid} if over else set())
    [wp] = got.workloads
    assert wp.reason_key == want
    assert wp.options == () and wp.tuned_present_month_usd is None
    assert all(m.saving is None for m in wp.tune if m.move_id not in ("M19", "M21", "M22", "M23"))
    if over:  # never profiled again: no plan at all (fix round 1, 7)
        assert wp.tune == ()


def test_total_range_from_per_draw_sums_not_summed_percentiles() -> None:
    """Review I13: two skewed workloads. The total's P10 is above the sum of P10s and its P90
    below the sum of P90s; its P50 is the median of the per-draw sums."""
    rng = np.random.default_rng(3)
    a = rng.lognormal(3.0, 1.0, 2000)
    b = rng.lognormal(2.0, 1.2, 2000)
    total = total_range([a, b])
    ra = total_range([a])
    rb = total_range([b])
    assert total.p10 > ra.p10 + rb.p10
    assert total.p90 < ra.p90 + rb.p90
    want = Decimal(repr(float(np.quantile(a + b, 0.5, method="linear")))).quantize(
        Decimal("0.000001")
    )
    assert total.p50 == want
    with pytest.raises(ValueError, match="same draws"):
        total_range([a, b[:10]])


def test_plan_totals_and_present() -> None:
    contexts = two_workloads()
    got = plan_of(contexts)
    assert got.present_month_usd == sum(c.workload.month_cost_usd for c in contexts)
    if got.tune_saving_total is not None:
        assert got.after_tune_total is not None
        assert got.after_tune_month_usd == got.after_tune_total.p50
        assert got.after_tune_total.p50 <= got.present_month_usd - got.tune_saving_total.p10


def test_decision_key_ignores_prices_and_profiles_not_answers_or_catalogue() -> None:
    e = OptionEval(
        "w-1", "ecs_fargate", "x86_64", "M24", "recommended", None, None, None,
        Range(Decimal(10), Decimal(20), Decimal(30)), None, None, None, (), "medium", (), True,
    )  # fmt: skip
    v = {"options": "o1", "vetoes": "v1", "moves": "m1", "prices": "p1"}
    a = Answers(live="live", replaceable="yes")
    key = decision_key(e, a, v)
    cheaper = replace(e, saving=Range(Decimal(11), Decimal(22), Decimal(33)))
    assert decision_key(cheaper, a, {**v, "prices": "p2"}) == key
    assert decision_key(e, replace(a, replaceable="no"), v) != key
    assert decision_key(e, a, {**v, "moves": "m2"}) != key
    assert decision_key(replace(e, status="listed"), a, v) != key
    assert decision_key(replace(e, variant="arm64"), a, v) != key


def test_needs_regate_thresholds() -> None:
    e = OptionEval(
        "w-1", "ecs_fargate", "x86_64", "M24", "recommended", None, None, None,
        Range(Decimal(10), Decimal(400), Decimal(600)), None, None, None, (), "medium", (), True,
    )  # fmt: skip
    key = b"k"
    row = ReviewRow(key, Decimal(400), Decimal(10))
    assert not needs_regate(row, e, key)
    assert needs_regate(row, e, b"other")
    # 25% of 400 = 100: a 30% move reopens it, a 10% one doesn't.
    moved = replace(e, saving=Range(Decimal(10), Decimal(520), Decimal(600)))
    assert needs_regate(row, moved, key)
    small = replace(e, saving=Range(Decimal(10), Decimal(440), Decimal(600)))
    assert not needs_regate(row, small, key)
    # Below $200 the $50 floor applies.
    low = ReviewRow(key, Decimal(40), Decimal(5))
    near = replace(e, saving=Range(Decimal(5), Decimal(85), Decimal(90)))
    assert not needs_regate(low, near, key)
    # P10 crosses zero.
    crossed = replace(e, saving=Range(Decimal(-1), Decimal(400), Decimal(600)))
    assert needs_regate(row, crossed, key)
    # #185 review M9: a 40% move of a $116 saving ($46.40) is inside the $50 floor and holds;
    # 60% ($69.60) is beyond it.
    approved = ReviewRow(key, Decimal(116), Decimal(20))
    forty = replace(e, saving=Range(Decimal(20), Decimal("162.4"), Decimal(200)))
    assert not needs_regate(approved, forty, key)
    sixty = replace(e, saving=Range(Decimal(20), Decimal("185.6"), Decimal(200)))
    assert needs_regate(approved, sixty, key)


def test_commitment_days_worst_case_from_the_bill() -> None:
    """The held commitments that cover the present free, in id order, what the bill says they
    covered (a 730-hour month over 730/24 days), floating nowhere else."""
    c = ctx("asg")
    sp = Held("sp-1", "compute_sp", Decimal("1"), ENDS, None, None)
    c = replace(c, held=(sp,), bill={"commitment_covered_usd": Decimal("365")})
    days = commitment_days(c)
    assert len(days) == 30 and {d.commitment_id for d in days} == {"sp-1"}
    assert days[0].freed_usd == Decimal("365") / (Decimal(730) / Decimal(24))
    assert all(d.elsewhere_usd == 0 for d in days)
    # Without the bill's figure: all the commitment can cover (24 USD a day).
    assert commitment_days(replace(c, bill={}))[0].freed_usd == Decimal(24)
    assert commitment_days(replace(c, held=())) == ()


def test_kept_tune_move_is_the_tuned_present_and_its_saving_the_total(monkeypatch: Any) -> None:
    """A7 and S44: with M13 kept, the re-platform step gets M13's configuration, and the tune
    total is M13's saving per draw (one workload: the same range)."""
    from test_deploy_tune import build

    seen: list[Any] = []
    real = planner.evaluate_replatform

    def spy(c: DeployContext, tuned: Any, *a: Any, **kw: Any) -> list[OptionEval]:
        seen.append(tuned)
        return real(c, tuned, *a, **kw)

    monkeypatch.setattr(planner, "evaluate_replatform", spy)
    got = make_plan([build("m13")], PASS, review_on=True, n=N)
    [wp] = got.workloads
    [m13] = [m for m in wp.tune if m.move_id == "M13"]
    assert m13.status == "recommended" and m13.config_after is not None
    [tuned] = seen
    assert tuned.config == m13.config_after
    assert got.tune_saving_total == m13.saving
    assert wp.tuned_present_month_usd is not None


def test_present_is_a_730_hour_month_whatever_the_bill_period() -> None:
    """Fix round 1, 1: the present is the bill period's cost scaled to a 730-hour month (as the
    bill facts are), and a period under 14 days is flagged for the report to say so."""
    contexts = two_workloads()
    billed = sum((c.workload.month_cost_usd for c in contexts), Decimal(0))
    ten = plan_of(contexts, period_days=10)
    assert ten.present_month_usd == (billed * Decimal(730) / Decimal(240)).quantize(
        Decimal("0.000001")
    )
    assert (ten.period_days, ten.present_reason) == (10, planner.SHORT_PERIOD)
    thirty = plan_of(contexts, period_days=30)
    assert thirty.present_month_usd == (billed * Decimal(730) / Decimal(720)).quantize(
        Decimal("0.000001")
    )
    assert thirty.present_reason is None
    assert plan_of(contexts, period_days=14).present_reason is None
    assert plan_of(contexts, period_days=13).present_reason == planner.SHORT_PERIOD


def test_totals_count_bill_based_moves_without_draws(monkeypatch: Any) -> None:
    """Fix round 1, 4: a workload with no shared draws (outdated profile) still adds its
    recommended bill-based moves (M19, M21-M23: one figure each) to the totals."""
    from cloudoptics.costmap.deploy.tune import MoveEval

    old = Calibration(a=360.0, b=0.2, r2=0.95, se_b=0.01, n=672, se_b_hac=None)
    c = with_history(replace(ctx("asg"), calib=old))
    point = Range(Decimal(40), Decimal(40), Decimal(40))
    move = MoveEval(
        "M22", c.workload.workload_id, "recommended", None, point, None, None, None, "high",
        (), None, ()
    )  # fmt: skip
    monkeypatch.setattr(planner, "evaluate_tune", lambda *a, **k: [move])
    got = plan_of([c], period_days=30)
    assert got.tune_saving_total == point
    assert got.after_tune_total is not None
    assert got.after_tune_total.p50 == got.present_month_usd - Decimal(40)


def test_over_limit_workloads_appear_with_their_reason_and_no_plan() -> None:
    """Fix round 1, 7: a workload over the profiling limit is never profiled again. Even with
    a readable profile it gets no moves or options, only ``profile_outdated_over_limit``; one
    the report read no lines for (not a context) is listed with that reason too, in order."""
    c = with_history(ctx("asg"))
    wid = c.workload.workload_id
    got = plan_of([c], over_limit={wid, "w-0000over", "w-zzzzover"})
    assert [w.workload_id for w in got.workloads] == sorted([wid, "w-0000over", "w-zzzzover"])
    for wp in got.workloads:
        assert wp.reason_key == PROFILE_OUTDATED_OVER_LIMIT
        assert wp.tune == () and wp.options == () and wp.tuned_present_month_usd is None
    # Not over the limit, the same workload is planned.
    [planned] = plan_of([c]).workloads
    assert planned.reason_key is None and planned.tune


def test_planner_stops_at_the_report_timeout(monkeypatch: Any) -> None:
    """Fix round 1, 6: the planner thread checks the report's ``stop_at`` between steps and
    stops with ``PlanTimeoutError`` (a ``TimeoutError``) instead of outliving the job's timeout;
    the break-even curves get the earlier of the two times."""
    now = [0.0]
    seen: list[str] = []
    tune = planner.evaluate_tune

    def slow_tune(c: DeployContext, *a: Any, **k: Any) -> Any:
        seen.append(c.workload.workload_id)
        now[0] += 50.0
        return tune(c, *a, **k)

    monkeypatch.setattr(planner, "evaluate_tune", slow_tune)
    a = with_history(ctx("asg"))
    b = replace(a, workload=replace(a.workload, workload_id="w-ffffffffffffffff"))
    with pytest.raises(PlanTimeoutError):
        plan_of([a, b], clock=lambda: now[0], stop_at=40.0)
    assert seen == [a.workload.workload_id]  # nothing after the step that ran past it
    assert issubclass(PlanTimeoutError, TimeoutError)
    deadlines: list[float] = []

    def spy(*args: Any, **kwargs: Any) -> Any:
        deadlines.append(kwargs["deadline"])
        return []

    monkeypatch.setattr(planner, "evaluate_tune", tune)
    monkeypatch.setattr(planner, "evaluate_replatform", spy)
    plan_of([a], clock=lambda: 0.0, deadline=60.0, stop_at=30.0)
    assert deadlines == [30.0]
