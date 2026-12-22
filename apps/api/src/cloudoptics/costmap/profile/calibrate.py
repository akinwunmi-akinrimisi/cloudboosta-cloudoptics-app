"""CPU per request: the calibration line of a workload (ADR-024 §2.5; plan Task 7).

Fitted by ordinary least squares on the complete hours of the last 28 days of tier H::

    vcpu_seconds_used_h = cpu_avg_h / 100 x units_h x vcpu_per_unit x 3600
    vcpu_seconds_used_h ~= a + b x r_h

``b`` is the vCPU-seconds per request: the work, independent of how capacity was provisioned.
``units_h``, the capacity observed in service each hour (``GroupInServiceInstances`` for an
Auto Scaling group, Container Insights ``RunningTaskCount`` for an ECS service, the instances
reporting CPU for an instance set), is read only here, as the amount of capacity the CPU
percentage refers to (S43): nothing else may use the observed capacity, because a
recommendation must not inherit today's provisioning.

Small samples are not fitted: fewer than ``MIN_POINTS`` complete hours, no variation in demand,
or an unknown vCPU size give ``None`` (S49). ``r2`` and ``se_b`` are stored so the report can say
how well the line fits (R² below 0.5 caps re-platform moves at low confidence, ADR-024 §2.5).

**The slope's uncertainty for the Monte Carlo draws** (PR 3 review note, plan Task 16). Hourly
points are autocorrelated (traffic and CPU move together over hours), so the OLS ``se_b``
understates how uncertain ``b`` is, and P10-P90 ranges drawn from it come out too narrow.
``se_b_hac`` is the Newey-West (HAC) standard error with a Bartlett kernel, taken over **days**
(#173 review I5)::

    s_t     = (x_t - x̄) u_t on the full hourly grid of the window, 0 for an hour not kept
    d_k     = Σ_{t in day k} s_t                   (24-hour blocks from the window's start)
    S       = Σ d_k² + 2 Σ_{l=1..L} (1 - l/(L+1)) Σ_k d_k d_{k-l},   L = 7 days
    S'      = S / (1 - c + c²/3),   c = (L + 1) / D   (D the number of days)
    se_hac  = sqrt(S' / Sxx² x n / (n - 2))

Why days. The slope's variance is Var(Σ_t s_t) / Sxx², and Σ_t s_t = Σ_k d_k whatever the
grouping. Hourly scores share the day's pattern (a day busier or quieter in the same hours than
the line says), so an hourly kernel with a one-day lag misses the correlation from one day to
the next, and an hourly lag long enough to reach it gives tiny Bartlett weights. Summed by day,
every correlation inside a day is counted exactly, and a 7-day lag reaches across a week. Hours
not kept stay on the grid as 0, so a lag is always a whole number of days (the old estimator
closed the gaps up). With 28 days the Bartlett estimate is biased down by the fixed-b factor
``1 - c + c²/3`` for a series that sums to zero, as OLS scores do (Kiefer and Vogelsang 2005,
"A new asymptotic theory for heteroskedasticity-autocorrelation robust tests", Econometric
Theory 21(6), Bartlett kernel); ``S'`` divides it out. Newey and West (1987), Econometrica
55(3), for the kernel. Task 16 draws ``b`` from ``se_b_hac`` only, never from ``se_b``.

Pure (S40).
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING

import numpy as np

from cloudoptics.costmap.profile.features import (
    ECS_CI,
    HOUR,
    RECENT_DAYS,
    StaticFacts,
    cpu_parts,
    demand_parts,
    fleet_cpu,
    frame,
    hourly,
    parsed,
    pick,
)
from cloudoptics.costmap.profile.series import Series, SeriesKey

if TYPE_CHECKING:
    from cloudoptics.costmap.deploy.workloads import Workload

MIN_POINTS = 72
WINDOW_H = RECENT_DAYS * 24
UNITS_METRIC = "GroupInServiceInstances"
#: The HAC lag in days (design parameter, see the module docstring).
HAC_LAG_DAYS = 7
DAY_H = 24


@dataclass(frozen=True)
class Calibration:
    a: float
    b: float
    #: Share of the variance the line explains; None when CPU never moved (nothing to explain).
    r2: float | None
    se_b: float
    n: int
    #: Newey-West (HAC) standard error of ``b``: the one Monte Carlo draws use (Task 16).
    #: ``None`` only on a calibration stored before it existed.
    se_b_hac: float | None = None


def calibrate(
    cpu_avg_h: Sequence[float | None],
    units_h: Sequence[float | None],
    vcpu_per_unit: float | None,
    r_h: Sequence[float | None],
) -> Calibration | None:
    """OLS of vCPU-seconds used on requests over the complete hours of the last 28 days (the
    sequences are aligned hour by hour and end on the same hour)."""
    if vcpu_per_unit is None or vcpu_per_unit <= 0:
        return None
    if not len(cpu_avg_h) == len(units_h) == len(r_h):
        raise ValueError("cpu_avg_h, units_h and r_h must be aligned")
    lo = max(len(r_h) - WINDOW_H, 0)
    xs: list[float] = []
    ys: list[float] = []
    hours: list[int] = []  # each kept point's hour in the window (I5: the full grid)
    for i, (cpu, units, r) in enumerate(zip(cpu_avg_h[lo:], units_h[lo:], r_h[lo:], strict=True)):
        if cpu is None or units is None or r is None:
            continue
        xs.append(r)
        ys.append(cpu / 100 * units * vcpu_per_unit * HOUR)
        hours.append(i)
    n = len(xs)
    if n < MIN_POINTS:
        return None
    mx, my = sum(xs) / n, sum(ys) / n
    sxx = sum((x - mx) ** 2 for x in xs)
    if sxx == 0:
        return None
    sxy = sum((x - mx) * (y - my) for x, y in zip(xs, ys, strict=True))
    b = sxy / sxx
    a = my - b * mx
    sse = sum((y - a - b * x) ** 2 for x, y in zip(xs, ys, strict=True))
    syy = sum((y - my) ** 2 for y in ys)
    r2 = 1 - sse / syy if syy else None  # review M5: no variance, the fit is unknown
    se_b = math.sqrt(sse / (n - 2) / sxx)
    se_hac = newey_west_se(xs, ys, a, b, hours)
    return Calibration(a=a, b=b, r2=r2, se_b=se_b, n=n, se_b_hac=se_hac)


def newey_west_se(
    xs: Sequence[float],
    ys: Sequence[float],
    a: float,
    b: float,
    hours: Sequence[int] | None = None,
) -> float:
    """The Newey-West standard error of the OLS slope ``b`` of ``ys`` on ``xs``, over daily sums
    of the scores (module docstring). ``hours`` is each point's hour on the window's grid
    (default: consecutive)."""
    x = np.asarray(xs, dtype=np.float64)
    y = np.asarray(ys, dtype=np.float64)
    n = len(x)
    at = np.arange(n) if hours is None else np.asarray(hours, dtype=np.int64)
    if at.shape != x.shape:
        raise ValueError("hours must give one hour per point")
    xc = x - x.mean()
    sxx = float(xc @ xc)
    s = xc * (y - a - b * x)
    days = np.bincount(at // DAY_H, weights=s)
    n_days = len(days)
    lag = min(HAC_LAG_DAYS, max(n_days // 4, 1))
    long_run = float(days @ days)
    for j in range(1, lag + 1):
        long_run += 2 * (1 - j / (lag + 1)) * float(days[j:] @ days[:-j])
    c = (lag + 1) / n_days
    long_run /= 1 - c + c * c / 3  # fixed-b bias of the Bartlett kernel (Kiefer-Vogelsang)
    # Bartlett weights keep the estimate non-negative; max() guards rounding only.
    return math.sqrt(max(long_run, 0.0) / (sxx * sxx) * n / (n - 2))


def capacity_weighted_cpu(
    cpu_avg_h: Sequence[float | None], units_h: Sequence[float | None]
) -> float | None:
    """Σ cpu x units / Σ units over the hours of the last 28 days that have both (#172 review
    I5): the mean CPU of an instance-hour. The plain mean gives a quiet hour at the group's
    minimum the same weight as a busy hour at four times the capacity."""
    if len(cpu_avg_h) != len(units_h):
        raise ValueError("cpu_avg_h and units_h must be aligned")
    lo = max(len(units_h) - WINDOW_H, 0)
    num = den = 0.0
    for cpu, units in zip(cpu_avg_h[lo:], units_h[lo:], strict=True):
        if cpu is None or units is None or units <= 0:
            continue
        num += cpu * units
        den += units
    return num / den if den > 0 else None


def _aligned(
    workload: Workload, series: Mapping[SeriesKey, Series], now: datetime
) -> tuple[list[float | None], list[float | None], list[float | None]] | None:
    """(cpu_avg_h, units_h, r_h) aligned hour by hour; ``None`` for kinds without an observed
    capacity (Lambda, databases, EKS, static sites)."""
    f = frame(series, now=now, tz="UTC")
    if f is None:
        return None
    items = parsed(series, HOUR)
    r_parts = demand_parts(items)
    if not r_parts:
        return None
    r_h = hourly(r_parts, f)
    cpu_avg_h = fleet_cpu(items, f)
    if workload.kind == "asg":
        units_h = hourly(pick(items, "AWS/AutoScaling", UNITS_METRIC, ("Average",)), f)
    elif workload.kind == "ecs_service":
        units_h = hourly(pick(items, ECS_CI, "RunningTaskCount", ("Average",)), f)
    elif workload.kind == "ec2_set":
        cpus = [hourly([p], f) for p in cpu_parts(items)]
        units_h = [
            float(sum(1 for col in cpus if col[i] is not None)) or None for i in range(f.hours)
        ]
    else:
        return None
    if not units_h:
        # No capacity series at all (group metrics collection off): every hour unknown, so the
        # caller can tell it from a missing demand series (#172 review round 2 I-3).
        units_h = [None] * f.hours
    return list(cpu_avg_h), list(units_h), list(r_h)


def calibration_for(
    workload: Workload,
    series: Mapping[SeriesKey, Series],
    static: StaticFacts,
    *,
    now: datetime,
) -> Calibration | None:
    """The calibration of a workload from its stored series; ``None`` for kinds without an
    observed capacity (Lambda, databases, EKS, static sites)."""
    got = _aligned(workload, series, now)
    if got is None:
        return None
    cpu_avg_h, units_h, r_h = got
    if all(u is None for u in units_h):
        return None
    return calibrate(cpu_avg_h, units_h, static.vcpu, r_h)


def weighted_cpu_for(
    workload: Workload, series: Mapping[SeriesKey, Series], *, now: datetime
) -> float | None:
    """The workload's capacity-weighted mean CPU (``capacity_weighted_cpu``), or ``None``."""
    return weighted_cpu_with_reason(workload, series, now=now)[0]


def weighted_cpu_with_reason(
    workload: Workload, series: Mapping[SeriesKey, Series], *, now: datetime
) -> tuple[float | None, str | None]:
    """(weighted CPU, ``None``) or (``None``, why): ``history`` when there is no demand series,
    ``cpu`` when the CPU series is empty over the window, ``capacity_history`` when the
    capacity series is (an Auto Scaling group with metrics collection off has no
    ``GroupInServiceInstances``; #172 review round 2 I-3)."""
    got = _aligned(workload, series, now)
    if got is None:
        return None, "history"
    cpu_avg_h, units_h, _ = got
    lo = max(len(units_h) - WINDOW_H, 0)
    if all(c is None for c in cpu_avg_h[lo:]):
        return None, "cpu"
    value = capacity_weighted_cpu(cpu_avg_h, units_h)
    return (value, None) if value is not None else (None, "capacity_history")
