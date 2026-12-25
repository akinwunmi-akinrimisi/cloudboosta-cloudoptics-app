"""Break-even by grid scan and bisection (plan Task 18, ADR-024 §4.5; S40, S44, S49, S50).

Every rate here is made up for the test; none is an AWS price."""

from __future__ import annotations

import itertools
import time
import warnings
from collections.abc import Callable, Sequence
from dataclasses import replace
from decimal import Decimal

import numpy as np
import pytest
from deploy_helpers import card, ec2_rows
from test_deploy_draws import (
    PV_ASG,
    PV_LAMBDA,
    asg,
    calendar,
    calib,
    diurnal,
    lam,
    midnight_draws,
)
from test_deploy_simulate import CAT, asg_present

from cloudoptics.costmap.deploy import breakeven as be
from cloudoptics.costmap.deploy.breakeven import (
    BISECT_REL,
    BREAKEVEN_TOP_N,
    K_GRID,
    BreakEven,
    Candidate,
    Stretch,
    break_even,
    break_even_options,
    cost_at_k,
)
from cloudoptics.costmap.deploy.draws import OptionDraws, SharedDraws, option_draws
from cloudoptics.costmap.deploy.simulate import (
    OptionConfig,
    Sample,
    ScalingRule,
    UnitSize,
    drivers_for,
    price,
    price_vector,
    simulate,
    simulate_curve,
    simulate_vec,
)
from cloudoptics.costmap.options.rates import CouldntPrice
from cloudoptics.costmap.profile.calibrate import Calibration
from cloudoptics.costmap.report.copy import REASON_TEXT

N = 101
ONES = np.ones(N)
WL = "wl:asg:web"


def flat(f: Callable[[float], float]) -> be.CostAtK:
    """A cost curve with the same value in every draw."""
    return lambda k: np.full(N, float(f(k)))


def no_veto(k: float) -> tuple[str, ...]:
    return ()


# --- crossings ---------------------------------------------------------------------------------


def test_single_crossing_bisected_to_0_1_percent() -> None:
    got = break_even(flat(lambda k: 100 * k), flat(lambda k: 50 + 60 * k), no_veto)
    assert got.computed and got.always_cheaper is None
    (c,) = got.crossings
    assert abs(c.k / 1.25 - 1) <= BISECT_REL
    assert c.alt_cheaper_above  # above k*, the present costs more
    assert len(got.curve) == len(K_GRID)
    k, present, _ = got.curve[0]
    assert k == K_GRID[0] and present.p10 <= present.p50 <= present.p90
    # margin at k = 1: (100 - 110) / 100.
    assert got.margin_k1 == Decimal("-0.100000")


def test_two_crossings_both_reported() -> None:
    got = break_even(flat(lambda k: k * k + 2), flat(lambda k: 4.5 * k), no_veto)
    assert [round(c.k, 2) for c in got.crossings] == [0.5, 4.0]
    for c, want in zip(got.crossings, (0.5, 4.0), strict=True):
        assert abs(c.k / want - 1) <= BISECT_REL
    assert [c.alt_cheaper_above for c in got.crossings] == [False, True]


def test_no_crossing_says_always_cheaper() -> None:
    alt = break_even(flat(lambda k: 2 * k + 1), flat(lambda k: k), no_veto)
    assert alt.crossings == () and alt.always_cheaper == "alt"
    present = break_even(flat(lambda k: k), flat(lambda k: 2 * k + 1), no_veto)
    assert present.always_cheaper == "present"


def test_crossing_inside_vetoed_stretch_not_reported() -> None:
    def veto(k: float) -> tuple[str, ...]:
        return ("V-LAMBDA-CONCURRENCY",) if k > 1.0 else ()

    got = break_even(flat(lambda k: 100 * k), flat(lambda k: 50 + 60 * k), veto)
    assert got.crossings == () and got.always_cheaper is None
    (s,) = got.vetoed
    assert s == Stretch(min(k for k in K_GRID if k > 1.0), K_GRID[-1], "V-LAMBDA-CONCURRENCY")
    # Outside the stretch the crossing is reported.
    got = break_even(flat(lambda k: 100 * k), flat(lambda k: 50 + 60 * k), lambda k: ())
    assert len(got.crossings) == 1


def test_every_crossing_vetoed_has_its_own_state() -> None:
    """#173 review M1: the curves cross only where the option can't run. That is neither "no
    crossing" nor "always cheaper": the state says so and the report has words for it."""

    def veto(k: float) -> tuple[str, ...]:
        return ("V-LAMBDA-CONCURRENCY",) if k > 1.0 else ()

    got = break_even(flat(lambda k: 100 * k), flat(lambda k: 50 + 60 * k), veto)
    assert got.crossings == () and got.always_cheaper is None
    assert got.state == "crossings_all_vetoed"
    assert "can't run" in REASON_TEXT["crossings_all_vetoed"]
    # The other states.
    assert break_even(flat(lambda k: 100 * k), flat(lambda k: 50 + 60 * k), no_veto).state == (
        "crossings"
    )
    assert break_even(flat(lambda k: 2 * k + 1), flat(lambda k: k), no_veto).state == ("always_alt")
    assert break_even(flat(lambda k: k), flat(lambda k: 2 * k + 1), no_veto).state == (
        "always_present"
    )
    assert break_even(flat(lambda k: k), flat(lambda k: k), no_veto).state == "equal"
    late = break_even(flat(lambda k: k), flat(lambda k: k), no_veto, deadline=-1.0)
    assert late.state == "not_computed"


def test_break_even_uses_difference_of_p50_curves() -> None:
    """P50(C_P) - P50(C_A) = 0.5 k - 2 crosses at k = 4; P50(C_P - C_A) = 1.5 k - 2 would cross at
    4/3. The reported k* is the former's (ADR-024 §4.5)."""
    x = np.array([1.0, 2.0, 3.0, 4.0, 5.0])
    y = np.array([5.0, 1.0, 2.0, 3.0, 4.0])
    got = break_even(lambda k: k * x, lambda k: k * y + 2 - 0.5 * k, no_veto)
    (c,) = got.crossings
    assert abs(c.k / 4 - 1) <= BISECT_REL


# --- the simulator bridge ------------------------------------------------------------------------


def shared_and_od(n: int = 2000) -> tuple[SharedDraws, OptionDraws]:
    shared = midnight_draws(WL, diurnal(), calendar(), calib(b=0.2, se_hac=0.02), 0.03, n=n)
    od = option_draws(WL, "ec2_on_demand", (2.0, 4.0, 8.0), (1.0, 3.0), n=n)
    return shared, od


def test_vector_cost_matches_scalar_at_k() -> None:
    """``cost_at_k(...)(1.7)[i]`` equals the scalar path (``simulate`` + ``price``) for 10 draws
    (review I8): the fast curve keeps the scalar simulator as its reference."""
    config, _ = asg_present()
    rates = card(*ec2_rows())
    pv = price_vector(
        CAT.options["ec2_on_demand"],
        config.variant,
        "us-east-1",
        rates,
        drivers=drivers_for(config),
        context=config.context,
    )
    assert not isinstance(pv, CouldntPrice)
    shared, od = shared_and_od(n=10)
    c = calib(b=0.2, se_hac=0.02)
    got = cost_at_k(config, pv, shared, od, c)(1.7)
    for i in range(10):
        sample = Sample(float(shared.b[i]), 1.0, 0.8, 2.0, float(shared.eps[i]), 1.7)
        one = simulate(config, list(shared.months[i]), c, sample)
        dec = price(
            one,
            CAT.options["ec2_on_demand"],
            config.variant,
            "us-east-1",
            rates,
            context=config.context,
        )
        assert not isinstance(dec, CouldntPrice)
        assert got[i] == pytest.approx(float(dec) * (1 + float(shared.eps[i])), rel=1e-9)


WEEK_FLOORS = tuple(3 if 8 <= h % 24 < 18 and h < 120 else 1 for h in range(168))


@pytest.mark.parametrize(
    "config",
    [
        asg(),
        asg(floor_how=WEEK_FLOORS, min_units=1, ceiling=12),
        asg(
            rule=ScalingRule(
                "target_tracking",
                0.6,
                None,
                None,
                (ScalingRule("target_tracking", None, None, 900.0),),
            )
        ),
        asg(rule=ScalingRule("fixed", None, 4), floor_how=WEEK_FLOORS),
        asg(rule=ScalingRule("emulated_step", 0.35, None), variant="spot"),
        asg(option_id="ecs_fargate", unit=UnitSize(0.5, 1.0, "0.5vCPU-1GB"), floor_how=(1,) * 168),
        asg(
            option_id="ecs_express_mode", unit=UnitSize(1.0, 2.0, "1vCPU-2GB"), floor_how=(1,) * 168
        ),
        asg(
            option_id="ecs_ec2",
            unit=UnitSize(0.5, 1.0, "task"),
            host=UnitSize(2.0, 8.0, "t3.large"),
            floor_how=(1,) * 168,
            min_units=1,
        ),
        asg(
            option_id="ecs_managed_instances",
            unit=UnitSize(1.0, 2.0, "task"),
            host=UnitSize(4.0, 16.0, "m5.xlarge"),
        ),
        asg(
            option_id="lambda_managed_instances",
            latency_avg_s=0.2,
            floor_how=(0,) * 168,
            min_units=0,
        ),
        asg(fixed_monthly=(("ebs_gb_months", 30.0),)),
        lam(latency_avg_s=0.12),
        lam(latency_avg_s=0.05, mem_gb=1.0, provisioned_concurrency=1),
        OptionConfig(
            "alb",
            "default",
            None,
            (0,) * 168,
            0,
            ScalingRule("fixed", None, 0),
            0,
            None,
            0,
            "alb",
            bytes_per_request=40000.0,
        ),
        OptionConfig(
            "apigw_http",
            "default",
            None,
            (0,) * 168,
            0,
            ScalingRule("fixed", None, 0),
            0,
            None,
            0,
            "apigw_http",
            bytes_per_request=600000.0,
        ),
        OptionConfig(
            "dynamodb_provisioned",
            "default",
            None,
            (0,) * 168,
            0,
            ScalingRule("fixed", None, 0),
            0,
            None,
            0,
            "none",
            peak_ratio=1.7,
            write_ratio=0.3,
        ),
        OptionConfig(
            "s3_cloudfront",
            "default",
            None,
            (0,) * 168,
            0,
            ScalingRule("fixed", None, 0),
            0,
            None,
            0,
            "none",
            bytes_per_request=20000.0,
        ),
    ],
)
def test_curve_matches_simulate_vec(config: OptionConfig) -> None:
    shared, od = shared_and_od(n=300)
    c = calib(b=0.2, se_hac=0.02)
    curve = simulate_curve(config, shared.months, c, shared.b, od, start_how=5)
    for k in (0.05, 0.31, 1.0, 1.7, 6.2, 20.0):
        want = simulate_vec(config, shared.months, c, shared.b, k, od, start_how=5)
        got = curve(k)
        assert set(got) == set(want), (config.option_id, k)
        for key in want:
            assert np.allclose(got[key], want[key], rtol=1e-12, atol=0), (config.option_id, k, key)


def test_curve_uses_draw_levels_when_given() -> None:
    shared, od = shared_and_od(n=50)
    plain = replace(shared, levels=None, codes=None)
    c = calib()
    a = simulate_curve(
        asg(), shared.months, c, shared.b, od, levels=shared.levels, codes=shared.codes
    )(2.0)
    b = simulate_curve(asg(), plain.months, c, plain.b, od)(2.0)
    assert np.array_equal(a["instance_hours"], b["instance_hours"])


def test_curve_smooth_with_common_draws() -> None:
    """With common random numbers the P50 difference changes sign only at the crossings."""
    shared, od = shared_and_od()
    c = calib(b=0.2, se_hac=0.02)
    cp = cost_at_k(asg(), PV_ASG, shared, od, c)
    ca = cost_at_k(lam(latency_avg_s=0.12), PV_LAMBDA, shared, od, c)
    got = break_even(cp, ca, no_veto)
    d = [float(p.p50 - a.p50) for _, p, a in got.curve]
    changes = sum(1 for x, y in itertools.pairwise(d) if (x > 0) != (y > 0))
    assert changes == len(got.crossings) <= 1
    if got.crossings:
        lo = max(k for k in K_GRID if k <= got.crossings[0].k)
        hi = min(k for k in K_GRID if k >= got.crossings[0].k)
        assert lo <= got.crossings[0].k <= hi


@pytest.mark.timing
@pytest.mark.benchmark
def test_breakeven_benchmark() -> None:
    """Review I9: one full curve (41 points plus bisection) for an ASG option, N = 2,000, within
    0.3 s on the CI runner, so 200 curves fit the 60 s budget."""
    shared, od = shared_and_od()
    c = calib(b=0.2, se_hac=0.02)
    config = asg(unit=UnitSize(4.0, 16.0, "m5.xlarge"), ceiling=200)
    present = cost_at_k(asg(ceiling=200), PV_ASG, shared, od, c)
    for k in K_GRID:  # the present's curve is computed once per workload and shared
        present(k)
    best = float("inf")
    for _ in range(3):
        t0 = time.perf_counter()
        curve = cost_at_k(config, price_vector_two(), shared, od, c)
        for k in K_GRID:
            curve(k)
        for k in np.geomspace(0.9, 1.1, 12):  # about 10 bisection steps per crossing
            curve(float(k))
        best = min(best, time.perf_counter() - t0)
    warnings.warn(f"break-even benchmark: {best:.3f} s per curve (limit 0.3 s)", stacklevel=1)
    print(f"break-even benchmark: {best:.3f} s per curve")
    assert best <= 0.3


def price_vector_two() -> be.PriceVector:
    return be.PriceVector((("instance_hours", 0.16),))


# --- the time box ---------------------------------------------------------------------------


class FakeClock:
    """Time moves only when a curve is built (``build_step`` s) or evaluated (``step`` s each);
    ``builds`` and ``evals`` count both (#173 review round 3 B2)."""

    def __init__(self) -> None:
        self.now = 0.0
        self.builds = 0
        self.evals = 0

    def __call__(self) -> float:
        return self.now

    def curve(self, f: Callable[[float], float], step: float) -> be.CostAtK:
        def at(k: float) -> np.ndarray:
            self.now += step
            self.evals += 1
            return np.full(N, float(f(k)))

        return at

    def lazy(
        self, f: Callable[[float], float], step: float, build_step: float = 0.0
    ) -> Callable[[], be.CostAtK]:
        def build() -> be.CostAtK:
            self.builds += 1
            self.now += build_step
            return self.curve(f, step)

        return build


def line(i: int) -> Callable[[float], float]:
    return lambda k: 100 * k - 10 * i - 1


def ranked_options(
    clock: FakeClock, steps: Sequence[float], build_step: float = 0.0
) -> dict[str, Candidate]:
    """Option i saves 10 x i + 1 at k = 1 and never crosses (one curve = a fixed number of
    calls). The k = 1 P50 is the one the report already has."""
    return {
        f"opt{i}": Candidate(clock.lazy(line(i), step, build_step), no_veto, line(i)(1.0))
        for i, step in enumerate(steps)
    }


def run_options(
    clock: FakeClock,
    options: dict[str, Candidate],
    deadline: float,
    present_step: float = 0.0,
) -> dict[str, BreakEven]:
    present = clock.lazy(lambda k: 100 * k, present_step)
    return break_even_options(present, 100.0, options, deadline=deadline, clock=clock)


CALLS_PER_CURVE = len(K_GRID) + 1  # the grid and the margin at k = 1


def test_deadline_already_passed_computes_nothing() -> None:
    clock = FakeClock()
    options = ranked_options(clock, [0.01] * 6)
    got = run_options(clock, options, -1.0)
    assert not any(b.computed for b in got.values())  # the top 3 included (#173 review B2)
    assert got["opt0"] == BreakEven((), None, (), got["opt0"].margin_k1, (), False)
    assert got["opt5"].margin_k1 == Decimal("0.510000")  # still reported: (100 - 49) / 100


def test_past_the_deadline_nothing_is_built_or_evaluated() -> None:
    """#173 review round 3 B2: ranking uses the k = 1 costs the report already has, so past the
    deadline no curve is built (the present's included) and none is evaluated."""
    clock = FakeClock()
    options = ranked_options(clock, [0.01] * 6)
    run_options(clock, options, -1.0)
    assert (clock.builds, clock.evals) == (0, 0)
    # Once the deadline passes mid-report, nothing more is built either.
    clock = FakeClock()
    options = ranked_options(clock, [1.0] * 6)
    got = run_options(clock, options, CALLS_PER_CURVE + 0.5)
    assert [o for o, b in got.items() if b.computed] == ["opt5"]
    assert clock.builds == 2  # the present and opt5
    assert clock.now <= CALLS_PER_CURVE + 0.5


def test_curve_building_counts_inside_the_box() -> None:
    """Round 3 B2: building a curve is timed and projected like evaluating it."""
    clock = FakeClock()
    options = ranked_options(clock, [0.0] * 6, build_step=10.0)
    got = run_options(clock, options, 15.0)
    assert [o for o, b in got.items() if b.computed] == ["opt5"]
    assert clock.builds == 2 and clock.now <= 15.0


def test_deadline_for_two_curves_gives_exactly_the_top_two() -> None:
    clock = FakeClock()
    options = ranked_options(clock, [1.0] * 6)
    # Ranking reads nothing (the k = 1 costs are given); each curve costs CALLS_PER_CURVE s.
    deadline = 2 * CALLS_PER_CURVE + 0.5 * CALLS_PER_CURVE
    got = run_options(clock, options, deadline)
    assert sorted(o for o, b in got.items() if b.computed) == ["opt4", "opt5"]
    assert clock.now <= deadline


def test_mixed_fast_and_slow_curves_stay_within_the_deadline() -> None:
    """Regimes differ by about 90x (#173 review B2): the box re-measures every curve and never
    overruns, whatever the order of fast and slow options."""
    for steps in ([0.001, 0.09, 0.001, 0.09, 0.001, 0.09], [0.09] * 3 + [0.001] * 3):
        clock = FakeClock()
        options = ranked_options(clock, steps)
        deadline = 6.0
        got = run_options(clock, options, deadline, present_step=0.001)
        assert clock.now <= deadline, steps
        done = [o for o, b in got.items() if b.computed]
        assert done and len(done) < 6
        # Order of preference: largest saving first among what fits.
        assert "opt5" in done


def test_hard_stop_inside_a_curve() -> None:
    clock = FakeClock()
    slow = clock.curve(lambda k: 100 * k - 5, 1.0)
    got = break_even(flat(lambda k: 100 * k), slow, no_veto, deadline=10.0, clock=clock)
    assert not got.computed and got.curve == ()
    assert clock.now <= 10.0


def test_time_box_rule_still_prefers_the_top_three() -> None:
    """When the measured pace says the rest will not fit, only the top three are attempted."""
    clock = FakeClock()
    options = ranked_options(clock, [0.01] * 8)
    # Room for about 3.5 curves: the 4th and later are left out up front.
    deadline = 3.5 * CALLS_PER_CURVE * 0.01
    got = run_options(clock, options, deadline)
    assert sorted(o for o, b in got.items() if b.computed) == ["opt5", "opt6", "opt7"]
    assert BREAKEVEN_TOP_N == 3
    # With time to spare every option is worked out.
    clock = FakeClock()
    options = ranked_options(clock, [0.01] * 8)
    got = run_options(clock, options, 1e9)
    assert all(b.computed for b in got.values())


def test_present_curve_computed_once() -> None:
    calls: list[float] = []
    built: list[int] = []

    def present() -> be.CostAtK:
        built.append(1)

        def at(k: float) -> np.ndarray:
            calls.append(k)
            return np.full(N, 100 * k)

        return at

    def lin(i: int) -> Candidate:
        return Candidate(lambda: flat(lambda k: 90 * k + i), no_veto, 90.0 + i)

    options = {f"o{i}": lin(i) for i in range(3)}
    break_even_options(present, 100.0, options, deadline=1e18)
    assert built == [1]
    grid_calls = [k for k in calls if k in K_GRID]
    assert len(grid_calls) == len(set(grid_calls)) == len(K_GRID)


def test_curve_with_points_simulated_directly_is_slow() -> None:
    """Round 3 B2: a curve whose top grid points are simulated directly (more unit levels than
    hours) is not the fast kind, so it does not set the fast pace."""
    shared, od, c = big_draws(n=200)
    curve = simulate_curve(
        BIG_FARGATE, shared.months, c, shared.b, od, levels=shared.levels, codes=shared.codes
    )
    assert curve.fast is False
    small = simulate_curve(
        asg(), shared.months, c, shared.b, od, levels=shared.levels, codes=shared.codes
    )
    assert small.fast is True


def test_deterministic_curve() -> None:
    a = break_even(flat(lambda k: k * k + 2), flat(lambda k: 4.5 * k), no_veto)
    b = break_even(flat(lambda k: k * k + 2), flat(lambda k: 4.5 * k), no_veto)
    assert a == b
    assert ONES.shape == (N,)


# --- #173 review B1: memory bounded by hours, not by units ------------------------------------

BIG_FARGATE = asg(
    option_id="ecs_fargate",
    unit=UnitSize(0.25, 0.5, "0.25vCPU-0.5GB"),
    ceiling=10_000,
    floor_how=(1,) * 168,
)


def big_draws(n: int = 2000) -> tuple[SharedDraws, OptionDraws, Calibration]:
    c = calib(b=50.0, se_hac=1.0)  # thousands of tasks at k = 20
    shared = midnight_draws(WL, diurnal(), calendar(), c, 0.03, n=n)
    return shared, option_draws(WL, "ecs_fargate", (2.0, 4.0, 8.0), (1.0, 3.0), n=n), c


def test_large_ceiling_curve_matches_simulate_vec() -> None:
    shared, od, c = big_draws(n=200)
    assert float(shared.b.min()) > 40
    curve = simulate_curve(BIG_FARGATE, shared.months, c, shared.b, od)
    for k in (1.0, 6.2, 20.0):
        want = simulate_vec(BIG_FARGATE, shared.months, c, shared.b, k, od)
        got = curve(k)
        for key in want:
            assert np.allclose(got[key], want[key], rtol=1e-12, atol=0), (k, key)


def test_large_ceiling_curve_memory_bounded() -> None:
    """#173 review B1: a 0.25 vCPU Fargate service with MaxCapacity 10,000 runs about 4,000 tasks
    at k = 20. One curve point must stay within O(N x 720) memory (the reference simulate_vec
    peaks near 60 MB here), never O(N x units)."""
    import tracemalloc

    shared, od, c = big_draws()
    curve = simulate_curve(
        BIG_FARGATE, shared.months, c, shared.b, od, levels=shared.levels, codes=shared.codes
    )
    tracemalloc.start()
    try:
        curve(20.0)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert peak < 90e6, f"{peak / 1e6:.0f} MB"


# --- #173 review round 3 B1: memory bounded with many floor groups -------------------------------

#: A floor for every hour of the day (scheduled actions), 24 distinct values.
HOURLY_FLOORS = asg(floor_how=tuple(2 + (h % 24) for h in range(168)), ceiling=60)


def noisy_draws(n: int = 2000) -> tuple[SharedDraws, OptionDraws, Calibration]:
    """56 days of noisy demand: 1,344 distinct levels, as a real CloudWatch series has."""
    rng = np.random.default_rng(3)
    demand = [v * (1 + 0.1 * rng.standard_normal()) for v in diurnal()]
    c = calib(b=0.2, se_hac=0.02)
    shared = midnight_draws(WL, demand, calendar(), c, 0.03, n=n)
    return shared, option_draws(WL, "ec2_on_demand", (2.0, 4.0, 8.0), (1.0, 3.0), n=n), c


def test_many_floor_groups_curve_memory_bounded() -> None:
    """Round 3 B1: one cumulative count array per distinct floor made memory grow with the
    groups (24 groups x 1,344 levels: about 0.5 GB). Building the curve and evaluating it stay
    under 100 MB; such a curve is simulated directly (``fast`` False) and still equals
    ``simulate_vec``."""
    import tracemalloc

    shared, od, c = noisy_draws()
    assert len(shared.levels) > 1300
    tracemalloc.start()
    try:
        curve = simulate_curve(
            HOURLY_FLOORS, shared.months, c, shared.b, od, levels=shared.levels, codes=shared.codes
        )
        got = curve(1.0)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert peak < 100e6, f"{peak / 1e6:.0f} MB"
    assert curve.fast is False
    want = simulate_vec(HOURLY_FLOORS, shared.months, c, shared.b, 1.0, od)
    assert np.allclose(got["instance_hours"], want["instance_hours"], rtol=1e-12, atol=0)
    # One floor group stays on the fast path.
    one = simulate_curve(
        asg(), shared.months, c, shared.b, od, levels=shared.levels, codes=shared.codes
    )
    assert one.fast is True


# --- #173 review I6: the b = 0 branch and a ceiling below the floor ----------------------------


@pytest.mark.parametrize(
    "config",
    [
        asg(),
        asg(ceiling=1, floor_how=(3,) * 168),
        asg(ceiling=2, floor_how=WEEK_FLOORS, min_units=1),
        asg(
            option_id="ecs_ec2",
            unit=UnitSize(0.5, 1.0, "task"),
            host=UnitSize(2.0, 8.0, "t3.large"),
            ceiling=2,
            floor_how=(5,) * 168,
        ),
    ],
)
@pytest.mark.parametrize("a", [360.0, 7200.0])
def test_curve_matches_simulate_vec_flat_slope_and_low_ceiling(
    config: OptionConfig, a: float
) -> None:
    """b = 0 (every draw): the need is ``a`` whatever the demand; the ceiling may sit below the
    floor (the floor wins, as in simulate_vec)."""
    c = replace(calib(b=0.0, se_hac=0.0), a=a)
    shared = midnight_draws(WL, diurnal(), calendar(), c, 0.0, n=100)
    assert np.all(shared.b == 0.0)
    od = option_draws(WL, "ec2_on_demand", (2.0, 4.0, 8.0), (1.0, 3.0), n=100)
    curve = simulate_curve(config, shared.months, c, shared.b, od, start_how=3)
    for k in (0.05, 1.0, 20.0):
        want = simulate_vec(config, shared.months, c, shared.b, k, od, start_how=3)
        got = curve(k)
        for key in want:
            assert np.array_equal(got[key], want[key]), (k, key)


DDB = OptionConfig(
    "dynamodb_provisioned",
    "default",
    None,
    (0,) * 168,
    0,
    ScalingRule("fixed", None, 0),
    0,
    None,
    0,
    "none",
    peak_ratio=1.7,
    write_ratio=0.3,
)
LAMBDA_PC = lam(latency_avg_s=0.05, provisioned_concurrency=2)


@pytest.mark.timing
@pytest.mark.benchmark
@pytest.mark.parametrize(
    ("config", "pv"),
    [
        (DDB, be.PriceVector((("rcu_hours", 0.00013), ("wcu_hours", 0.00065)))),
        (
            LAMBDA_PC,
            be.PriceVector((("gb_seconds", 0.0000097), ("provisioned_gb_seconds", 0.0000042))),
        ),
    ],
)
def test_breakeven_benchmark_ddb_and_lambda_pc(config: OptionConfig, pv: be.PriceVector) -> None:
    """#173 review B2: DynamoDB provisioned and Lambda with provisioned concurrency took about
    1.7 s a curve through simulate_vec; their curves must meet the same 0.3 s."""
    shared, od = shared_and_od()
    c = calib(b=0.2, se_hac=0.02)
    best = float("inf")
    for _ in range(3):
        t0 = time.perf_counter()
        curve = cost_at_k(config, pv, shared, od, c)
        for k in K_GRID:
            curve(k)
        for k in np.geomspace(0.9, 1.1, 12):
            curve(float(k))
        best = min(best, time.perf_counter() - t0)
    assert curve.fast
    warnings.warn(f"break-even benchmark {config.option_id}: {best:.3f} s per curve", stacklevel=1)
    assert best <= 0.3
