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
  ``always_cheaper``. ``state`` names the outcome (#173 review M1): ``crossings``,
  ``always_alt``, ``always_present``, ``equal`` (the P50s never differ), ``not_computed``, and
  ``crossings_all_vetoed`` when the curves do cross but only where a veto stops the option
  (the report's reason key of the same name says so). ``curve`` keeps (k, present range,
  alternative range) at each grid point for the chart, and ``vetoed`` the stretches of the grid
  each veto blocks.
- **Time box (review I9, S50; #173 review B2, round 3 B2).** ``break_even_options`` ranks the
  options by P50 saving at k = 1 from the k = 1 costs the report already has, then builds each
  curve lazily (the present's once per workload, memoised) inside a report-wide ``deadline``
  (Task 25: deadline = report start + ``BREAKEVEN_BUDGET_S`` on ``time.monotonic``; curve
  building and ranking must fit inside it). It re-measures builds and each kind of curve as it
  goes, checks before every build, curve and evaluation (a hard stop), builds nothing once the
  deadline has passed, and tries options beyond the top ``BREAKEVEN_TOP_N`` only when all of
  them are projected to fit. A curve not worked out has ``computed = False`` ("Break-
  even not worked out for this option in this report"), the top three included once the
  deadline has passed.

Pure (S40): numpy and Decimal, no I/O. The clock is injected (``time.monotonic`` by default).
"""

from __future__ import annotations

import math
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from decimal import ROUND_HALF_EVEN, Decimal
from typing import TYPE_CHECKING, Literal, TypeVar

import numpy as np

from cloudoptics.costmap.deploy.draws import QUANTILE_METHOD, OptionDraws, SharedDraws, to_range
from cloudoptics.costmap.deploy.simulate import Curve, PriceVector, cost_vec, simulate_curve
from cloudoptics.costmap.deploy.types import K_GRID, OptionConfig, Range, Stretch

if TYPE_CHECKING:
    from cloudoptics.costmap.profile.calibrate import Calibration

__all__ = [
    "BISECT_REL",
    "BREAKEVEN_BUDGET_S",
    "BREAKEVEN_TOP_N",
    "K_GRID",
    "BreakEven",
    "BreakEvenState",
    "Candidate",
    "CostAtK",
    "Crossing",
    "PriceVector",
    "PricedCurve",
    "Stretch",
    "VetoedAt",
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

_T = TypeVar("_T")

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
) -> PricedCurve:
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
    return PricedCurve(curve, pv, shared.eps)


@dataclass(frozen=True)
class PricedCurve:
    """``cost_at_k``'s result: per-draw costs at k, and whether the curve is the fast kind (the
    time box projects fast and slow curves apart, #173 review B2)."""

    curve: Curve
    pv: PriceVector
    eps: np.ndarray

    @property
    def fast(self) -> bool:
        return self.curve.fast

    def __call__(self, k: float) -> np.ndarray:
        return cost_vec(self.curve(k), self.pv, self.eps)


BreakEvenState = Literal[
    "crossings",
    "crossings_all_vetoed",
    "always_alt",
    "always_present",
    "equal",
    "not_computed",
]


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
    #: The P50 curves change sign somewhere on the grid (reported or vetoed).
    crossed: bool = False

    @property
    def state(self) -> BreakEvenState:
        """The outcome by name (module docstring)."""
        if not self.computed:
            return "not_computed"
        if self.crossings:
            return "crossings"
        if self.crossed:
            return "crossings_all_vetoed"
        if self.always_cheaper is not None:
            return "always_alt" if self.always_cheaper == "alt" else "always_present"
        return "equal"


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


class _StopError(Exception):
    """The report's break-even deadline would pass before the next evaluation."""


@dataclass
class _Box:
    """A hard stop: before each evaluation, the time now plus the slowest evaluation so far must
    stay inside the deadline (#173 review B2)."""

    deadline: float | None
    clock: Callable[[], float]
    step: float = 0.0

    def run(self, f: Callable[[], _T]) -> _T:
        if self.deadline is not None and self.clock() + self.step > self.deadline:
            raise _StopError
        started = self.clock()
        out = f()
        self.step = max(self.step, self.clock() - started)
        return out


def _skipped(margin: Decimal) -> BreakEven:
    return BreakEven((), None, (), margin, (), False)


def break_even(
    cost_p: CostAtK,
    cost_a: CostAtK,
    vetoed_at: VetoedAt,
    *,
    deadline: float | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> BreakEven:
    """Every crossing of the P50 curves over ``K_GRID`` (module docstring). ``cost_p`` and
    ``cost_a`` must use the same draws. With a ``deadline`` (``clock`` time) the curve stops
    before an evaluation that would pass it and comes back ``computed = False``."""
    box = _Box(deadline, clock)
    try:
        return _break_even(cost_p, cost_a, vetoed_at, box)
    except _StopError:
        return _skipped(Decimal(0).quantize(_MICRO))


def _break_even(cost_p: CostAtK, cost_a: CostAtK, vetoed_at: VetoedAt, box: _Box) -> BreakEven:
    def pair(k: float) -> tuple[np.ndarray, np.ndarray]:
        return box.run(lambda: (cost_p(k), cost_a(k)))

    def d(k: float) -> float:
        cp, ca = pair(k)
        return _p50(cp) - _p50(ca)

    curve: list[tuple[float, Range, Range]] = []
    ds: list[float] = []
    for k in K_GRID:
        cp, ca = pair(k)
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
    cp1, ca1 = pair(1.0)
    p1 = _p50(cp1)
    return BreakEven(
        crossings=tuple(crossings),
        always_cheaper=always,
        vetoed=_stretches(vetoed_at),
        margin_k1=_ratio(p1 - _p50(ca1), p1),
        curve=tuple(curve),
        computed=True,
        crossed=flipped,
    )


def _memo(cost: CostAtK) -> CostAtK:
    seen: dict[float, np.ndarray] = {}

    def at(k: float) -> np.ndarray:
        k = float(k)
        if k not in seen:
            seen[k] = cost(k)
        return seen[k]

    return at


def _kind(cost: CostAtK) -> str:
    fast = getattr(cost, "fast", None)
    return "fast" if fast is True else "slow" if fast is False else "unknown"


@dataclass(frozen=True)
class Candidate:
    """An option for ``break_even_options``: how to build its cost curve (not built until the
    time box allows it), its vetoes, and the P50 cost at k = 1 the report already has (#173
    review round 3 B2)."""

    build: Callable[[], CostAtK]
    vetoed_at: VetoedAt
    p50_k1: float


def break_even_options(
    present: Callable[[], CostAtK],
    present_p50_k1: float,
    options: Mapping[str, Candidate],
    *,
    deadline: float,
    clock: Callable[[], float] = time.monotonic,
) -> dict[str, BreakEven]:
    """Break-even for each option against the present, in order of P50 saving at k = 1
    (largest first, then id), inside the report's break-even ``deadline`` (#173 review B2,
    round 3 B2).

    ``deadline`` is a ``clock`` time the caller sets for the whole report (Task 25: deadline =
    report start + ``BREAKEVEN_BUDGET_S`` on ``time.monotonic``; curve building and ranking must
    fit inside it), so earlier workloads' curves count. Ranking uses the k = 1 P50 costs the
    caller passes in (``present_p50_k1``, ``Candidate.p50_k1``) and evaluates nothing. Curves
    are built lazily, the present's on first need and once: before building, the time now plus
    the slowest build measured so far plus the quickest curve measured so far must fit; after
    building, the time now plus that kind of curve's measured time (fast or slow; the slowest
    measured when the kind has none yet) must fit, and every evaluation inside a curve is
    checked again (a hard stop). Past the deadline nothing is built or evaluated. Once the top
    ``BREAKEVEN_TOP_N`` are tried, the rest are tried only if all of them are projected to fit.
    A curve not worked out has ``computed = False``; its ``margin_k1`` is still given."""
    saving = {o: present_p50_k1 - c.p50_k1 for o, c in options.items()}
    order = sorted(options, key=lambda o: (-saving[o], o))
    pace: dict[str, float] = {}  # one whole curve's evaluations, by kind
    build_pace = 0.0  # the slowest build measured
    built_present: list[CostAtK] = []

    def guess(kind: str | None) -> float:
        if kind is None:  # not built yet: the quickest curve measured
            return build_pace + min(pace.values(), default=0.0)
        return pace.get(kind, max(pace.values(), default=0.0))

    def build(make: Callable[[], CostAtK]) -> CostAtK | None:
        nonlocal build_pace
        started = clock()
        if started + guess(None) > deadline:
            return None
        cost = make()
        build_pace = max(build_pace, clock() - started)
        return cost

    out: dict[str, BreakEven] = {}
    limited = False
    for index, option in enumerate(order):
        cand = options[option]
        margin = _ratio(saving[option], present_p50_k1)
        out[option] = _skipped(margin)
        if index == BREAKEVEN_TOP_N:
            limited = clock() + sum(guess(None) for _ in order[index:]) > deadline
        if limited:
            continue
        if not built_present:
            made = build(present)
            if made is None:
                continue
            built_present.append(_memo(made))
        cost = build(cand.build)
        if cost is None:
            continue
        now = clock()
        if now + guess(_kind(cost)) > deadline:
            continue
        got = break_even(built_present[0], cost, cand.vetoed_at, deadline=deadline, clock=clock)
        if got.computed:
            pace[_kind(cost)] = clock() - now
            out[option] = got
    return {o: out[o] for o in sorted(out)}
