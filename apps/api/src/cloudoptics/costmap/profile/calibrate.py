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
or an unknown vCPU size give ``None`` (S49). ``calibration_with_reason`` says why, where the
cause is the capacity count or the service's age rather than the traffic (CALIB-REASON): an ECS
service younger than ``MIN_POINTS`` hours, Container Insights off for its cluster or on for
less than ``MIN_POINTS`` hours, or an Auto Scaling group's group metrics collection off. The
line is fitted on the door's own requests only, never a load balancer standing in for a
replaced target group (``features.demand_parts(stand_in=False)``, review round 1 T2). ``r2``
and ``se_b`` are stored so the report can say how well the line fits (R² below 0.5 caps
re-platform moves at low confidence, ADR-024 §2.5).

**The slope's uncertainty for the Monte Carlo draws** (PR 3 review note, plan Task 16). Hourly
points are autocorrelated (traffic and CPU move together over hours), so the OLS ``se_b``
understates how uncertain ``b`` is, and P10-P90 ranges drawn from it come out too narrow.
``se_b_hac`` is the Newey-West (HAC) standard error with a Bartlett kernel, taken over **days**
(#173 review I5), widened by the Kiefer-Vogelsang fixed-b critical value (round 3)::

    s_t     = (x_t - x̄) u_t on the full hourly grid, 0 for an hour not kept
    d_k     = Σ_{t in day k} s_t      (24-hour blocks, from the day of the first kept hour to
                                       the day of the last; days before or after are not days
                                       of the series)
    S       = Σ d_k² + 2 Σ_{l=1..L} (1 - l/(L+1)) Σ_k d_k d_{k-l},   L = min(7, max(D // 4, 1))
    se_raw  = sqrt(S / Sxx² x n / (n - 2))
    se_hac  = se_raw x cv_0.90(c) / 1.2816,    c = (L + 1) / D   (D the number of days)

Why days. The slope's variance is Var(Σ_t s_t) / Sxx², and Σ_t s_t = Σ_k d_k whatever the
grouping. Hourly scores share the day's pattern (a day busier or quieter in the same hours than
the line says), so an hourly kernel with a one-day lag misses the correlation from one day to
the next. Summed by day, every correlation inside a day is counted, and a 7-day lag reaches
across a week. Hours not kept stay on the grid as 0, so a lag is a whole number of days.

Why the critical value. With 28 days the bandwidth is a fixed share c of the sample, and the
t-statistic built on ``se_raw`` is not normal: its distribution depends on c (Kiefer and
Vogelsang 2005, "A new asymptotic theory for heteroskedasticity-autocorrelation robust tests",
Econometric Theory 21(6), https://cae.economics.cornell.edu/05-08.pdf). The draws use
Normal(b̂, se_hac), whose P10-P90 band is b̂ ± 1.2816 se_hac, so scaling by the fixed-b 90%
critical value over the normal one makes that band the fixed-b 80% interval. The values are
Table I of that paper ("Asymptotic Critical Values for t_b Using Bartlett Kernel", 90% row),
interpolated linearly in c, with c = 0 the normal value; ``M = bT`` there is ``L + 1`` here.
(Round 2 divided S by 1 - c + c²/3, which was derived for this note, not quoted from the
paper; simulated coverage of the nominal 80% band was 71.8% with it and 76.0% with the
critical values, #173 review round 3.) Newey and West (1987), Econometrica 55(3), for the
kernel. Task 16 draws ``b`` from ``se_b_hac`` only, never from ``se_b``.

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
    Known,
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
#: Why a workload has no calibration where the capacity count, not the traffic, is the cause
#: (CALIB-REASON; ``calibration_with_reason``). Each has its own words (``report.copy``).
CI_OFF, CI_NEW, CAPACITY_OFF, SERVICE_NEW = (
    "container_insights_off",
    "container_insights_new",
    "capacity_history",
    "service_new",
)
REFUSALS: frozenset[str] = frozenset({CI_OFF, CI_NEW, CAPACITY_OFF, SERVICE_NEW})
WINDOW_H = RECENT_DAYS * 24
UNITS_METRIC = "GroupInServiceInstances"
#: The HAC lag in days (design parameter, see the module docstring).
HAC_LAG_DAYS = 7
DAY_H = 24
Z_90 = 1.2816
#: Kiefer and Vogelsang (2005), Table I, Bartlett kernel, 90% row: (c = M/T, critical value).
#: c = 0 is the normal value. https://cae.economics.cornell.edu/05-08.pdf, read 22 Dec 2026.
KV_BARTLETT_90: tuple[tuple[float, float], ...] = (
    (0.0, Z_90),
    (0.02, 1.323), (0.04, 1.343), (0.06, 1.368), (0.08, 1.390), (0.10, 1.414),
    (0.12, 1.442), (0.14, 1.469), (0.16, 1.498), (0.18, 1.529), (0.20, 1.563),
    (0.22, 1.587), (0.24, 1.615), (0.26, 1.644), (0.28, 1.674), (0.30, 1.709),
    (0.32, 1.737), (0.34, 1.767), (0.36, 1.796), (0.38, 1.830), (0.40, 1.865),
    (0.42, 1.901), (0.44, 1.931), (0.46, 1.963), (0.48, 1.994), (0.50, 2.022),
    (0.52, 2.053), (0.54, 2.086), (0.56, 2.117), (0.58, 2.149), (0.60, 2.183),
    (0.62, 2.211), (0.64, 2.242), (0.66, 2.272), (0.68, 2.297), (0.70, 2.325),
    (0.72, 2.359), (0.74, 2.389), (0.76, 2.418), (0.78, 2.450), (0.80, 2.477),
    (0.82, 2.506), (0.84, 2.533), (0.86, 2.560), (0.88, 2.591), (0.90, 2.618),
    (0.92, 2.649), (0.94, 2.678), (0.96, 2.706), (0.98, 2.733), (1.0, 2.740),
)  # fmt: skip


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
    day = at // DAY_H
    days = np.bincount(day - day.min(), weights=s)  # first to last day with a kept hour
    n_days = len(days)
    lag = min(HAC_LAG_DAYS, max(n_days // 4, 1))
    long_run = float(days @ days)
    for j in range(1, lag + 1):
        long_run += 2 * (1 - j / (lag + 1)) * float(days[j:] @ days[:-j])
    # Bartlett weights keep the estimate non-negative; max() guards rounding only.
    se_raw = math.sqrt(max(long_run, 0.0) / (sxx * sxx) * n / (n - 2))
    return se_raw * kv_critical_90((lag + 1) / n_days) / Z_90


def kv_critical_90(c: float) -> float:
    """The fixed-b 90% critical value for the Bartlett kernel at bandwidth share ``c``
    (``KV_BARTLETT_90``, linear between rows; above 1 the c = 1 value)."""
    cs = [row[0] for row in KV_BARTLETT_90]
    vs = [row[1] for row in KV_BARTLETT_90]
    return float(np.interp(min(max(c, 0.0), 1.0), cs, vs))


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
    workload: Workload,
    series: Mapping[SeriesKey, Series],
    now: datetime,
    known: Known | None = None,
) -> tuple[list[float | None], list[float | None], list[float | None]] | None:
    """(cpu_avg_h, units_h, r_h) aligned hour by hour; ``None`` for kinds without an observed
    capacity (Lambda, databases, EKS, static sites). ``known``: what the map adds to the series
    (``features.Known``)."""
    f = frame(series, now=now, tz="UTC", known=known)
    if f is None:
        return None
    items = parsed(series, HOUR, known)
    # Review round 1 T2: never the load balancer standing in for a replaced target group. The
    # map shows today's layout only, so its requests then can be another app's too, which
    # makes the CPU per request too low: the unsafe side for sizing.
    r_parts = demand_parts(items, stand_in=False)
    if not r_parts:
        return None
    # YEAR-DEMAND: ``hourly`` leaves a count's hours unknown until its resource is known to
    # exist, so the hours before a new door (or before Container Insights was on) are not fitted
    # as hours of no requests (or no tasks) at whatever CPU the compute ran then.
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
    known: Known | None = None,
) -> Calibration | None:
    """The calibration of a workload from its stored series; ``None`` for kinds without an
    observed capacity (Lambda, databases, EKS, static sites)."""
    return calibration_with_reason(workload, series, static, now=now, known=known)[0]


def calibration_with_reason(
    workload: Workload,
    series: Mapping[SeriesKey, Series],
    static: StaticFacts,
    *,
    now: datetime,
    known: Known | None = None,
) -> tuple[Calibration | None, str | None]:
    """(calibration, ``None``), or (``None``, why) where the capacity count or the service's
    age is why (CALIB-REASON), counted over the fit's window (``WINDOW_H``):

    - ``service_new``: an ECS service whose own ``AWS/ECS`` CPU began less than ``MIN_POINTS``
      hours ago (a new service, or one made again under the same name, whose series the map's
      ``createdAt`` cuts), whatever its Container Insights (review round 1 E2);
    - ``container_insights_off``: an ECS service with ``MIN_POINTS`` hours of its own CPU in
      the window and no ``RunningTaskCount`` hour. The plan reads it only where Container
      Insights is on for the cluster ("Metrics do not appear before Container Insights has been
      set up completely", CloudWatch User Guide, read 1 Jan 2027), and "The metrics only
      reflect the resources with running tasks" (ECS Developer Guide, read 1 Jan 2027): tasks
      ran, so none means it is off (or was turned off more than 28 days ago);
    - ``container_insights_new``: an ECS service with ``MIN_POINTS`` hours of its own CPU and
      fewer of ``RunningTaskCount`` (Container Insights on for less than 72 hours);
    - ``capacity_history``: an Auto Scaling group with no ``GroupInServiceInstances`` hour
      (group metrics collection off).

    Every other refusal has no reason of its own (``None``): short traffic, no demand series,
    an unknown vCPU size, no variation in demand, a service older than 72 hours with fewer
    hours of CPU (scaled to zero for most of the window). The size is checked first: with it
    unknown, turning the count on would not give a line."""
    got = _aligned(workload, series, now, known)
    if got is None:
        return None, None
    cpu_avg_h, units_h, r_h = got
    fitted = None
    if any(u is not None for u in units_h):
        fitted = calibrate(cpu_avg_h, units_h, static.vcpu, r_h)
    if fitted is not None or static.vcpu is None or static.vcpu <= 0:
        return fitted, None
    if workload.kind == "ecs_service":
        return None, _ecs_reason(cpu_avg_h, units_h)
    lo = max(len(units_h) - WINDOW_H, 0)
    hours = sum(1 for u in units_h[lo:] if u is not None)
    if workload.kind == "asg" and hours == 0:
        return None, CAPACITY_OFF
    return None, None


def _ecs_reason(cpu_avg_h: Sequence[float | None], units_h: Sequence[float | None]) -> str | None:
    """Why an ECS service's line wasn't fitted (``calibration_with_reason``): its age first,
    then its Container Insights, each only where it is the cause."""
    ran = next((len(cpu_avg_h) - i for i, v in enumerate(cpu_avg_h) if v is not None), 0)
    if 0 < ran < MIN_POINTS:
        return SERVICE_NEW
    lo = max(len(units_h) - WINDOW_H, 0)
    cpu_hours = sum(1 for c in cpu_avg_h[lo:] if c is not None)
    tasks_hours = sum(1 for u in units_h[lo:] if u is not None)
    if cpu_hours < MIN_POINTS or tasks_hours >= MIN_POINTS:
        return None
    return CI_OFF if tasks_hours == 0 else CI_NEW


def weighted_cpu_for(
    workload: Workload,
    series: Mapping[SeriesKey, Series],
    *,
    now: datetime,
    known: Known | None = None,
) -> float | None:
    """The workload's capacity-weighted mean CPU (``capacity_weighted_cpu``), or ``None``."""
    return weighted_cpu_with_reason(workload, series, now=now, known=known)[0]


def weighted_cpu_with_reason(
    workload: Workload,
    series: Mapping[SeriesKey, Series],
    *,
    now: datetime,
    known: Known | None = None,
) -> tuple[float | None, str | None]:
    """(weighted CPU, ``None``) or (``None``, why): ``history`` when there is no demand series,
    ``cpu`` when the CPU series is empty over the window, ``capacity_history`` when the
    capacity series is (an Auto Scaling group with metrics collection off has no
    ``GroupInServiceInstances``; #172 review round 2 I-3)."""
    got = _aligned(workload, series, now, known)
    if got is None:
        return None, "history"
    cpu_avg_h, units_h, _ = got
    lo = max(len(units_h) - WINDOW_H, 0)
    if all(c is None for c in cpu_avg_h[lo:]):
        return None, "cpu"
    value = capacity_weighted_cpu(cpu_avg_h, units_h)
    return (value, None) if value is not None else (None, "capacity_history")
