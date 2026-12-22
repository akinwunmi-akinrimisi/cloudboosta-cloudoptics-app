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

Pure (S40).
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING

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


@dataclass(frozen=True)
class Calibration:
    a: float
    b: float
    #: Share of the variance the line explains; None when CPU never moved (nothing to explain).
    r2: float | None
    se_b: float
    n: int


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
    for cpu, units, r in zip(cpu_avg_h[lo:], units_h[lo:], r_h[lo:], strict=True):
        if cpu is None or units is None or r is None:
            continue
        xs.append(r)
        ys.append(cpu / 100 * units * vcpu_per_unit * HOUR)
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
    return Calibration(a=a, b=b, r2=r2, se_b=se_b, n=n)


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
