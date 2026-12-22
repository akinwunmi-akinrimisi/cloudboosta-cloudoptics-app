"""Break-even by grid scan and bisection (ADR-024 §4.5; plan Task 18, reviews I8 and I9).

**One definition** (review): break-even is where

    d(k) = P50(C_P(k)) - P50(C_A(k))

changes sign, on the P50 curves (§4.5: "sign change of C_P - C_A on the P50 curves"), not the P50
of the per-draw difference. ``margin_k1 = d(1) / P50(C_P(1))``. d(k) > 0 means the present costs
more, so the alternative is cheaper.

- ``cost_at_k`` is the only bridge from the simulator: per-draw float costs at traffic multiple
  k, from the same draws at every k and for every option (common random numbers), so the curves
  are smooth in k and their difference is not noise.
- ``break_even`` scans ``K_GRID`` (41 points, 0.05x to 20x) for every sign change and bisects each
  bracket (geometrically, as the grid) until it is within ``BISECT_REL`` (0.1%) relative. A
  crossing where ``vetoed_at(k*)`` names a veto is not reported. No sign change gives
  ``always_cheaper``. ``curve`` keeps (k, present range, alternative range) at each grid point for
  the chart, and ``vetoed`` the stretches of the grid each veto blocks.
- **Time box (review I9, S50).** ``break_even_options`` computes the present's curve once per
  workload (memoised) and measures the first option's curve; when that time x the curves left in
  the report exceeds ``BREAKEVEN_BUDGET_S`` (60 s, half the 120 s report box), only the
  ``BREAKEVEN_TOP_N`` options with the largest P50 saving at k = 1 are worked out, and the rest
  carry ``computed = False`` ("Break-even not worked out for this option in this report").

Pure (S40): numpy and Decimal, no I/O. The clock is injected (``time.perf_counter`` by default).
"""

from __future__ import annotations

import math
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from decimal import ROUND_HALF_EVEN, Decimal
from typing import TYPE_CHECKING, Literal

import numpy as np

from cloudoptics.costmap.deploy.draws import QUANTILE_METHOD, OptionDraws, SharedDraws, to_range
from cloudoptics.costmap.deploy.simulate import PriceVector, cost_vec, simulate_curve
from cloudoptics.costmap.deploy.types import K_GRID, OptionConfig, Range, Stretch

if TYPE_CHECKING:
    from cloudoptics.costmap.profile.calibrate import Calibration

__all__ = [
    "BISECT_REL",
    "BREAKEVEN_BUDGET_S",
    "BREAKEVEN_TOP_N",
    "K_GRID",
    "BreakEven",
    "CostAtK",
    "Crossing",
    "PriceVector",
    "Stretch",
    "break_even",
    "break_even_options",
    "cost_at_k",
]

BISECT_REL = 0.001
#: Design parameters (review I9): how many options keep break-even when time runs short, and
#: the share of the 120 s report box break-even may take.
BREAKEVEN_TOP_N = 3
BREAKEVEN_BUDGET_S = 60.0
_MICRO = Decimal("0.000001")

#: Per-draw float64 costs, shape (N,), at traffic multiple k.
CostAtK = Callable[[float], np.ndarray]
#: The veto ids that block an option at traffic multiple k (Task 21).
VetoedAt = Callable[[float], tuple[str, ...]]


def cost_at_k(
    cfg: OptionConfig,
    pv: PriceVector,
    shared: SharedDraws,
    od: OptionDraws,
    calib: Calibration | None,
    *,
    start_how: int = 0,
) -> CostAtK:
    """``k -> cost_vec(simulate_vec(cfg, shared.months, calib, shared.b, k, od), pv,
    shared.eps)``, through ``simulate_curve`` (the same quantities, the k-independent work done
    once)."""
    curve = simulate_curve(
        cfg,
        shared.months,
        calib,
        shared.b,
        od,
        start_how=start_how,
        levels=shared.levels,
        codes=shared.codes,
    )
    return lambda k: cost_vec(curve(k), pv, shared.eps)


@dataclass(frozen=True)
class Crossing:
    k: float
    #: Above k the alternative is the cheaper one (d > 0).
    alt_cheaper_above: bool


@dataclass(frozen=True)
class BreakEven:
    crossings: tuple[Crossing, ...]
    always_cheaper: Literal["alt", "present"] | None
    vetoed: tuple[Stretch, ...]
    margin_k1: Decimal
    curve: tuple[tuple[float, Range, Range], ...]
    computed: bool


def _p50(values: np.ndarray) -> float:
    return float(np.quantile(np.asarray(values, dtype=np.float64), 0.5, method=QUANTILE_METHOD))


def _ratio(num: float, den: float) -> Decimal:
    if den == 0 or not math.isfinite(num / den):
        return Decimal(0).quantize(_MICRO)
    return Decimal(repr(num / den)).quantize(_MICRO, rounding=ROUND_HALF_EVEN)


def _stretches(vetoed_at: VetoedAt) -> tuple[Stretch, ...]:
    """Each veto's contiguous runs of grid points, inclusive."""
    runs: list[Stretch] = []
    open_runs: dict[str, float] = {}
    last_k = K_GRID[0]
    for k in K_GRID:
        now = set(vetoed_at(k))
        for veto in sorted(set(open_runs) - now):
            runs.append(Stretch(open_runs.pop(veto), last_k, veto))
        for veto in sorted(now - set(open_runs)):
            open_runs[veto] = k
        last_k = k
    for veto, lo in sorted(open_runs.items()):
        runs.append(Stretch(lo, K_GRID[-1], veto))
    return tuple(sorted(runs, key=lambda s: (s.k_lo, s.veto_id)))


def _bisect(d: Callable[[float], float], lo: float, hi: float, lo_positive: bool) -> float:
    while hi / lo - 1 > BISECT_REL:
        mid = math.sqrt(lo * hi)
        dm = d(mid)
        if dm == 0:
            return mid
        if (dm > 0) == lo_positive:
            lo = mid
        else:
            hi = mid
    return math.sqrt(lo * hi)


def break_even(cost_p: CostAtK, cost_a: CostAtK, vetoed_at: VetoedAt) -> BreakEven:
    """Every crossing of the P50 curves over ``K_GRID`` (module docstring). ``cost_p`` and
    ``cost_a`` must use the same draws."""

    def d(k: float) -> float:
        return _p50(cost_p(k)) - _p50(cost_a(k))

    curve: list[tuple[float, Range, Range]] = []
    ds: list[float] = []
    for k in K_GRID:
        cp, ca = cost_p(k), cost_a(k)
        curve.append((k, to_range(cp), to_range(ca)))
        ds.append(_p50(cp) - _p50(ca))

    crossings: list[Crossing] = []
    flipped = False
    last: tuple[int, bool] | None = None  # (grid index, sign) of the last non-zero d
    for i, value in enumerate(ds):
        if value == 0:
            continue
        positive = value > 0
        if last is not None and last[1] != positive:
            flipped = True
            j = last[0]
            # Bisect the bracket; when d is exactly 0 on the grid in between, that point.
            k_star = _bisect(d, K_GRID[j], K_GRID[i], last[1]) if j == i - 1 else K_GRID[j + 1]
            if not vetoed_at(k_star):
                crossings.append(Crossing(k_star, positive))
        last = (i, positive)

    always: Literal["alt", "present"] | None = None
    if not flipped and last is not None:
        always = "alt" if last[1] else "present"
    p1 = _p50(cost_p(1.0))
    return BreakEven(
        crossings=tuple(crossings),
        always_cheaper=always,
        vetoed=_stretches(vetoed_at),
        margin_k1=_ratio(p1 - _p50(cost_a(1.0)), p1),
        curve=tuple(curve),
        computed=True,
    )


def _memo(cost: CostAtK) -> CostAtK:
    seen: dict[float, np.ndarray] = {}

    def at(k: float) -> np.ndarray:
        k = float(k)
        if k not in seen:
            seen[k] = cost(k)
        return seen[k]

    return at


def break_even_options(
    present: CostAtK,
    options: Mapping[str, tuple[CostAtK, VetoedAt]],
    *,
    curves_in_report: int | None = None,
    clock: Callable[[], float] = time.perf_counter,
) -> dict[str, BreakEven]:
    """Break-even for each option against the present, in order of P50 saving at k = 1
    (largest first, then id), under the time box (module docstring). ``curves_in_report`` is the
    number of curves the report still has to work out (default: this workload's)."""
    shared_present = _memo(present)
    p1 = _p50(shared_present(1.0))
    saving = {o: p1 - _p50(cost(1.0)) for o, (cost, _) in options.items()}
    order = sorted(options, key=lambda o: (-saving[o], o))
    remaining = curves_in_report if curves_in_report is not None else len(options) + 1
    out: dict[str, BreakEven] = {}
    limited = False
    started = clock()
    for index, option in enumerate(order):
        cost, vetoed_at = options[option]
        if limited and index >= BREAKEVEN_TOP_N:
            out[option] = BreakEven((), None, (), _ratio(saving[option], p1), (), False)
            continue
        out[option] = break_even(shared_present, cost, vetoed_at)
        if index == 0:
            per_curve = (clock() - started) / 2  # the present's curve and the first option's
            budget = BREAKEVEN_BUDGET_S
            limited = budget <= 0 or per_curve * remaining > budget
    return {o: out[o] for o in sorted(out)}
