"""Seeded Monte Carlo draws with common random numbers (ADR-024 §4.7; plan Task 16, X10).

**Two streams** (X10 resolves §4.7's "common random numbers across options" and "a seed per
(workload, option)"):

- the **workload stream**, ``SeedSequence(entropy=stable_u128(workload_id), spawn_key=())``,
  draws what every option of the workload shares: the traffic months, the slope ``b`` and ε.
  Every option, the present and every k read the same ``SharedDraws``;
- the **option stream**, ``SeedSequence(entropy=stable_u128(workload_id),
  spawn_key=(stable_u32(option_id),))``, draws what is option-specific: Lambda ``mem_gb``, the
  cache-hit share, LMI concurrency per vCPU, effort and dual-run days.

``stable_*`` is SHA-256 of the UTF-8 id, so a seed never depends on Python's hash salt or on the
day's data. Each stream consumes a **fixed** number of uniforms per draw whatever the data
(inverse-CDF sampling throughout, no rejection), so the same ids give the same stream state on
any data: drift moves only when the data moves (§4.7).

**What is drawn** (N = ``N_DRAWS`` = 2,000, S50):

- *Traffic month*: 30 days, each a whole local day (midnight to midnight in the application's
  time zone, #173 review M2) picked from the last 56 complete days,
  weekdays from weekdays and weekend days from weekend days (a stratified one-day block
  bootstrap; days keep their hour order). The month follows the calendar of the last 30
  complete local days, so its hour 0 is local midnight and the caller's hour-of-week offset for
  floors counts from the first of those days. A missing hour is 0
  (§2.2: CloudWatch omits hours with no traffic).
- ``b`` ~ Normal(b̂, se) truncated at 0, by inverse CDF (truncation, not clipping: no mass piled
  at 0). ``se`` is the calibration's **Newey-West** error ``se_b_hac`` (PR 3 review note: the
  OLS ``se_b`` understates the spread of autocorrelated hourly fits). A calibration without
  it is refused, never drawn from ``se_b``: ``ProfileOutdatedError`` (#173 review I4), whose
  reason key the report shows. The profile job writes such a profile again from the stored
  series at its next run, even the same day or in a paused month, so the reason says it is
  refreshed at the next daily usage check; when the check is not running for the account at
  all (connection unusable, map or deployment advice off, CloudWatch charge not accepted), the
  report shows ``PROFILE_OUTDATED_STOPPED``, which says what to do. A workload over the
  profiling limit is never written again, so its report shows ``PROFILE_OUTDATED_OVER_LIMIT``,
  which promises no refresh (#173 review round 3 I4).
- ε ~ U[-|ε|, +|ε|], the present's price-check error, applied as (1 + ε) to every option's
  cost (``cost_vec``), so it scales a saving and never widens it on its own.
- ``mem_gb`` uniform over {0.5, 1, 2}; cache hit U[0.5, 0.95]; LMI concurrency U[1, 4] per vCPU
  (the simulator multiplies by the unit's vCPUs); effort triangular (low, likely, high); dual run
  uniform over its range. All design parameters of §4.7.

**Percentiles** (S44): ``to_range`` takes P10/P50/P90 with ``np.quantile(...,
method=QUANTILE_METHOD)``, quantises once to 6 dp half-even and forces the order. ``method()``
is what a report records in ``plan.method`` (with the pinned numpy version, S49).

Pure (S40): numpy only, no I/O.
"""

from __future__ import annotations

import hashlib
import math
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import ROUND_HALF_EVEN, Decimal
from statistics import NormalDist
from typing import TYPE_CHECKING, Final

import numpy as np

from cloudoptics.costmap.deploy.types import Range

if TYPE_CHECKING:
    from cloudoptics.costmap.profile.calibrate import Calibration

__all__ = [
    "N_DRAWS",
    "PROFILE_OUTDATED",
    "PROFILE_OUTDATED_OVER_LIMIT",
    "PROFILE_OUTDATED_STOPPED",
    "QUANTILE_METHOD",
    "OptionDraws",
    "ProfileOutdatedError",
    "SharedDraws",
    "method",
    "option_draws",
    "shared_draws",
    "stable_u32",
    "stable_u128",
    "to_range",
]

N_DRAWS = 2000
#: Reason keys (``report/copy.py``) for a profile stored before the HAC error existed.
PROFILE_OUTDATED: Final = "profile_outdated"
PROFILE_OUTDATED_STOPPED: Final = "profile_outdated_stopped"
PROFILE_OUTDATED_OVER_LIMIT: Final = "profile_outdated_over_limit"
QUANTILE_METHOD: Final = "linear"
MONTH_DAYS = 30
SOURCE_DAYS = 56
DAY_H = 24
MEM_GB_CHOICES: tuple[float, ...] = (0.5, 1.0, 2.0)
CACHE_HIT = (0.5, 0.95)
LMI_CONC_PER_VCPU = (1.0, 4.0)
_MICRO = Decimal("0.000001")
_U_EDGE = 1e-12
_NORMAL = NormalDist()


def stable_u128(s: str) -> int:
    """The first 16 bytes of SHA-256 of the UTF-8 id, big-endian."""
    return int.from_bytes(hashlib.sha256(s.encode("utf-8")).digest()[:16], "big")


def stable_u32(s: str) -> int:
    """The first 4 bytes of SHA-256 of the UTF-8 id, big-endian."""
    return int.from_bytes(hashlib.sha256(s.encode("utf-8")).digest()[:4], "big")


def _workload_rng(workload_id: str) -> np.random.Generator:
    return np.random.Generator(
        np.random.PCG64(np.random.SeedSequence(entropy=stable_u128(workload_id), spawn_key=()))
    )


def _option_rng(workload_id: str, option_id: str) -> np.random.Generator:
    seq = np.random.SeedSequence(
        entropy=stable_u128(workload_id), spawn_key=(stable_u32(option_id),)
    )
    return np.random.Generator(np.random.PCG64(seq))


def method() -> dict[str, object]:
    """What a report records in ``plan.method`` (S49)."""
    return {
        "n_draws": N_DRAWS,
        "quantile_method": QUANTILE_METHOD,
        "numpy": np.__version__,
        "bit_generator": "PCG64",
        "b_error": "newey_west",
    }


@dataclass(frozen=True)
class SharedDraws:
    """What every option of a workload shares: ``months`` (N, 720) hourly demand, ``b`` (N,)
    and ``eps`` (N,).

    ``levels`` (the sorted distinct demand values) and ``codes`` (N, 720, each hour's index into
    ``levels``) describe the same months; break-even's fast curve (``simulate_curve``) counts
    hours by level instead of re-reading 1.44M hours at every k. ``levels[codes] == months``."""

    months: np.ndarray
    b: np.ndarray
    eps: np.ndarray
    levels: np.ndarray | None = None
    codes: np.ndarray | None = None


@dataclass(frozen=True)
class OptionDraws:
    """One option's own draws, each (N,). Satisfies ``simulate.OptionDrawsLike``."""

    mem_gb: np.ndarray
    cache_hit: np.ndarray
    lmi_conc: np.ndarray
    effort_days: np.ndarray
    dual_run_days: np.ndarray


def _days(
    demand: Sequence[float | None],
    weekday: Sequence[bool],
    local_hour: Sequence[int],
) -> tuple[np.ndarray, np.ndarray]:
    """(days x 24 demand, per-day weekday flag) over the last ``SOURCE_DAYS`` complete local
    days (#173 review M2). A day runs from a local midnight (``local_hour`` 0) through 23:00 in
    24 consecutive hours; the partial days at either end and a day a clock change makes 23 or 25
    hours long are dropped. After a clock change local midnight falls one UTC hour earlier or
    later, so the days before and after it start at different offsets into the hourly series;
    ``local_hour`` carries that shift, which is why it is required (#173 review round 3 M2)."""
    n = len(demand)
    if n != len(weekday):
        raise ValueError("demand and weekday must be aligned hour by hour")
    hours = list(local_hour)
    if len(hours) != n:
        raise ValueError("demand and local_hour must be aligned hour by hour")
    raw = np.nan_to_num(
        np.array([0.0 if v is None else float(v) for v in demand], dtype=np.float64),
        nan=0.0,
        posinf=0.0,
        neginf=0.0,
    )
    whole = list(range(DAY_H))  # a clock change repeats or skips an hour: not whole
    starts = [i for i in range(n - DAY_H + 1) if hours[i : i + DAY_H] == whole]
    if not starts:
        return np.zeros((0, DAY_H)), np.zeros(0, dtype=bool)
    values = np.stack([raw[i : i + DAY_H] for i in starts])
    flags = np.array([bool(weekday[i]) for i in starts], dtype=bool)
    return values[-SOURCE_DAYS:], flags[-SOURCE_DAYS:]


def _month_pattern(flags: np.ndarray) -> np.ndarray:
    """The weekday flags of the 30 output days: the input's last 30 days, extended back by whole
    weeks when the input is shorter."""
    d = len(flags)
    out = np.empty(MONTH_DAYS, dtype=bool)
    for j in range(MONTH_DAYS):
        i = d - MONTH_DAYS + j
        while i < 0:
            i += 7 if d >= 7 else d
        out[j] = flags[i]
    return out


def _truncated_normal(mean: float, sd: float, u: np.ndarray) -> np.ndarray:
    """Normal(mean, sd) truncated below at 0, by inverse CDF from uniforms ``u``."""
    if sd <= 0:
        return np.full(u.shape, max(mean, 0.0))
    lo = _NORMAL.cdf(-mean / sd)
    p = np.clip(lo + (1.0 - lo) * u, _U_EDGE, 1.0 - _U_EDGE)
    z = np.fromiter((_NORMAL.inv_cdf(float(x)) for x in p), dtype=np.float64, count=len(p))
    return np.maximum(mean + sd * z, 0.0)


def shared_draws(
    workload_id: str,
    demand_56d: Sequence[float | None],
    weekday: Sequence[bool],
    calib: Calibration | None,
    eps_abs: float,
    n: int = N_DRAWS,
    *,
    local_hour: Sequence[int],
) -> SharedDraws:
    """The workload stream's draws (module docstring). ``demand_56d`` is hourly demand ending on
    the last complete hour; ``weekday`` and ``local_hour`` are each hour's weekday flag and hour
    of the day in the application's time zone (Task 19 passes both). ``local_hour`` is required:
    on a clock change the day is 23 or 25 hours long and local midnight moves by one UTC hour,
    which a position in the series cannot tell (#173 review round 3 M2)."""
    rng = _workload_rng(workload_id)
    # Fixed consumption, whatever the data: (n, 30) for the days, then n for b, then n for ε.
    u_days = rng.random((n, MONTH_DAYS))
    u_b = rng.random(n)
    u_eps = rng.random(n)

    values, flags = _days(demand_56d, weekday, local_hour)
    if len(values) == 0:
        months = np.zeros((n, MONTH_DAYS * DAY_H))
        levels = np.zeros(1)
        codes = np.zeros(months.shape, dtype=np.int32)
    else:
        pattern = _month_pattern(flags)
        picks = np.empty((n, MONTH_DAYS), dtype=np.int64)
        for j, is_weekday in enumerate(pattern):
            pool = np.flatnonzero(flags == is_weekday)
            if len(pool) == 0:  # no day of this kind in the history: any day
                pool = np.arange(len(flags))
            picks[:, j] = pool[
                np.minimum((u_days[:, j] * len(pool)).astype(np.int64), len(pool) - 1)
            ]
        months = values[picks].reshape(n, MONTH_DAYS * DAY_H)
        levels = np.unique(values)
        source_codes = np.searchsorted(levels, values).astype(np.int32)
        codes = source_codes[picks].reshape(n, MONTH_DAYS * DAY_H)

    if calib is None:
        b = np.zeros(n)
    else:
        if calib.se_b_hac is None:
            raise ProfileOutdatedError()
        if not math.isfinite(calib.se_b_hac):
            raise ValueError("calibration has a non-finite HAC standard error")
        b = _truncated_normal(calib.b, calib.se_b_hac, u_b)
    eps = (2.0 * u_eps - 1.0) * abs(eps_abs)
    return SharedDraws(months=months, b=b, eps=eps, levels=levels, codes=codes)


class ProfileOutdatedError(ValueError):
    """The stored profile predates the HAC error (Task 16); its reason key is
    ``PROFILE_OUTDATED``. Task 25 shows ``PROFILE_OUTDATED_STOPPED`` instead when the profile
    job is not running for the connection, and ``PROFILE_OUTDATED_OVER_LIMIT`` when the workload
    is stored ``over_limit`` (never profiled again)."""

    reason_key: str = PROFILE_OUTDATED

    def __init__(self) -> None:
        super().__init__("calibration has no HAC standard error; b is never drawn from se_b")


def _triangular(low: float, mode: float, high: float, u: np.ndarray) -> np.ndarray:
    if not low <= mode <= high:
        raise ValueError(f"triangular needs low <= likely <= high, got {low}, {mode}, {high}")
    if high == low:
        return np.full(u.shape, float(low))
    width = high - low
    cut = (mode - low) / width
    left = low + np.sqrt(u * width * (mode - low))
    right = high - np.sqrt((1.0 - u) * width * (high - mode))
    out: np.ndarray = np.where(u < cut, left, right)
    return out


def option_draws(
    workload_id: str,
    option_id: str,
    effort: tuple[float, float, float],
    dual: tuple[float, float],
    n: int = N_DRAWS,
    *,
    mem_choices: tuple[float, ...] = MEM_GB_CHOICES,
) -> OptionDraws:
    """The option stream's draws (module docstring). ``effort`` is (low, likely, high)
    engineer-days, ``dual`` the (low, high) dual-run days, both from the catalogue."""
    if dual[0] > dual[1]:
        raise ValueError(f"dual-run range out of order: {dual}")
    rng = _option_rng(workload_id, option_id)
    u = rng.random((5, n))  # fixed consumption: mem, cache hit, LMI, effort, dual run
    choices = np.asarray(mem_choices, dtype=np.float64)
    idx = np.minimum((u[0] * len(choices)).astype(np.int64), len(choices) - 1)
    return OptionDraws(
        mem_gb=choices[idx],
        cache_hit=CACHE_HIT[0] + (CACHE_HIT[1] - CACHE_HIT[0]) * u[1],
        lmi_conc=LMI_CONC_PER_VCPU[0] + (LMI_CONC_PER_VCPU[1] - LMI_CONC_PER_VCPU[0]) * u[2],
        effort_days=_triangular(*effort, u[3]),
        dual_run_days=dual[0] + (dual[1] - dual[0]) * u[4],
    )


def _money(x: float) -> Decimal:
    return Decimal(repr(float(x))).quantize(_MICRO, rounding=ROUND_HALF_EVEN)


def to_range(values: np.ndarray) -> Range:
    """P10, P50 and P90 of per-draw USD values, quantised once to 6 dp and ordered (S44)."""
    arr = np.asarray(values, dtype=np.float64)
    if arr.size == 0 or not np.all(np.isfinite(arr)):
        raise ValueError("a range needs finite values")
    q = np.quantile(arr, [0.1, 0.5, 0.9], method=QUANTILE_METHOD)
    p10, p50, p90 = (_money(x) for x in q)
    return Range(p10=min(p10, p50), p50=p50, p90=max(p90, p50))
