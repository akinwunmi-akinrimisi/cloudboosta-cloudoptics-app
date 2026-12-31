"""One capacity simulator for the present, the tuned present and every option (ADR-024 §4.2;
plan Task 13).

``simulate(cfg, demand_h, calib, sample)`` turns an hourly demand series into the option's driver
quantities (instance-hours, vCPU-seconds, requests, GB-seconds, ...), keyed by the catalogue's
driver names; ``price`` prices them from the rate card in Decimal. Monte Carlo and break-even price
thousands of points, so they use the float twins ``simulate_vec``, ``price_vector`` and
``cost_vec`` (review I8). Both paths run the **same** code: ``simulate`` is ``simulate_vec`` on one
draw, so the scalar and vector answers cannot drift apart.

**Instance and task options** (EC2, ECS on EC2, ECS Managed Instances, Fargate, Express Mode,
Lambda Managed Instances, EKS nodes), hour by hour::

    need_vcpu_s_h = a + b x k x r_h                                      (§2.5 calibration)
    units(h)      = clamp(floor_h, ceiling,
                          ceil(need_vcpu_s_h / (vcpu_per_unit x target_util x 3600)))

- A fixed rule gives its units every hour (clamped the same way); a request-tracking rule gives
  ``ceil(k x r_h / per_unit_rate)``.
- ``floor_h`` is the configuration's hour-of-week floor (``floor_how``), never below
  ``min_units``. ``k`` scales demand, never floors or fees (§4.5).
- Lambda Managed Instances keeps at least ``LMI_FLOOR`` instances, and enough vCPUs for the hour's
  concurrency (``k x r_h / 3600 x latency``) at the drawn concurrency per vCPU.
- ECS on EC2 and Managed Instances pack tasks onto hosts first-fit-decreasing. With one task size
  per service, first-fit-decreasing places ``tasks_per_host = min(floor(host vCPU / task vCPU),
  floor(host GiB / task GiB))`` tasks on each host, so ``hosts_h = ceil(tasks_h / tasks_per_host)``.
- Fargate bills each task start for at least ``FARGATE_MIN_S`` (5 minutes on Windows). At hourly
  resolution a started task runs the whole hour, so the minimum binds only in callers that
  simulate shorter runs (``billed_task_seconds``).

**Lambda event functions.** ``requests = k x r_h``; GB-seconds per hour
``k x r_h x max(b x GB_S_PER_VCPU_S, latency_avg_s x mem_gb)``. The present passes ``b = 0`` and its
derived memory (``profile/lambda_memory.py``: billed GB-s / summed Duration, ADR-024 §2.6), which
gives Duration x memory; a target draws ``mem_gb``. Provisioned concurrency, when configured,
bills ``pc x mem x 3600`` GB-s an hour and serves that much duration at its own rate.

**Front doors, DynamoDB and static** follow §4.2: an ALB bills its hours and, per hour, the
largest of its LCU dimensions the profile can see (new connections, one per request as an upper
bound, at 25 a second; processed bytes at 1 GB an hour, 0.4 GB for Lambda targets; DC17); an HTTP
API meters a request per 512 KB (DC18); DynamoDB provisioned keeps ``ceil(peak per second /
DDB_TARGET)`` units each hour (DC19); static sites serve ``1 - cache_hit`` of requests from S3.

**Constants and their sources** (each re-read live on 22 Dec 2026; values consumed from Task 10's
catalogue entries, DC17, DC18 and DC32 confirmed):

- ``GB_S_PER_VCPU_S = 1769 / 1024`` (DC32): "At 1,769 MB, a function has the equivalent of one
  vCPU (one vCPU-second of credits per second)."
  (https://docs.aws.amazon.com/lambda/latest/dg/configuration-memory.html, read 22 Dec 2026).
  Lambda's memory is set in MB and billed in GB of 1,024 MB, so one vCPU is 1.7275390625 GB
  (#172 review I6; 1.769 was the MB figure read as GB).
- ``ALB_NEW_CONN_PER_S = 25``, ``ALB_GB_PER_H = 1``, ``ALB_GB_PER_H_LAMBDA = 0.4`` (DC17): "25 new
  connections per second.", "1 GB per hour for Amazon Elastic Compute Cloud (EC2) instances,
  containers, and IP addresses as targets, and 0.4 GB per hour for Lambda functions as targets",
  "You are charged only on the dimension with the highest usage."
  (https://aws.amazon.com/elasticloadbalancing/pricing/, read 22 Dec 2026).
- ``HTTP_API_METER_BYTES = 512 KB`` (DC18): "4.5 MB/512 KB/request = 9,720,000 requests per month"
  (https://aws.amazon.com/api-gateway/pricing/, HTTP API example 2, read 22 Dec 2026). From the
  mean size only, metering is the upper bound r x (1 + mean / 512 KB) (#172 review M5).
- ``DDB_TARGET = 0.7`` (DC19): "We recommend setting target utilization to 70%."
  (https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/provisioned-capacity-mode.html,
  read 22 Dec 2026).
- ``FARGATE_MIN_S = 60``: "Pricing is calculated per second with a 1-minute minimum."; Windows:
  "billing is calculated per second with a 5-minute minimum."
  (https://aws.amazon.com/fargate/pricing/, read 22 Dec 2026).
- ``LMI_FLOOR = 3``: "It launches three instances by default for AZ resiliency"
  (https://docs.aws.amazon.com/lambda/latest/dg/lambda-managed-instances.html, read 22 Dec 2026).
- ``floor_for``: REL10-BP01 "Deploy and operate all production workloads in at least two
  Availability Zones (AZs) in a Region."
  (https://docs.aws.amazon.com/wellarchitected/latest/reliability-pillar/rel_fault_isolation_multiaz_region_system.html,
  read 22 Dec 2026).
- ``TARGET_UTIL_DEFAULT = 0.5`` is our design parameter (§4.2), not an AWS figure.

**No hard-coded price.** Every rate comes from the rate card (§3.2). A term that cannot be priced
makes the whole option ``CouldntPrice``: never a partial sum, never 0. A tiered SKU is priced at
its **list** rate, the highest tier, as CUR 2.0's ``pricing_public_on_demand_cost`` is ("If you
have SKUs with multiple On-Demand public costs, the equivalent cost for the highest tier is
displayed.", https://docs.aws.amazon.com/cur/latest/userguide/table-dictionary-cur2-pricing.html,
read 22 Dec 2026): the highest priced tier, never a free one (``list_rate``). Which tier AWS
means (the highest price or the last ``beginRange``) is confirmed against a real bill by owner
action O5; until then the price check (Task 14) leaves a SKU whose two readings differ by more
than 1% not judged.

Pure (S40): numpy for the vector maths, Decimal for money, no I/O.
"""

from __future__ import annotations

import math
from collections import Counter
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, replace
from decimal import ROUND_HALF_EVEN, Decimal
from typing import TYPE_CHECKING, Any, Protocol

import numpy as np

from cloudoptics.costmap.deploy.types import (
    HOURS_PER_WEEK,
    K_GRID,
    Answers,
    CouldntCheck,
    Coverage,
    FrontDoor,
    OptionConfig,
    ScalingRule,
    UnitSize,
)
from cloudoptics.costmap.options.rates import CouldntPrice, RateCard, RateRow, _convert
from cloudoptics.costmap.report.copy import REASON_TEXT

if TYPE_CHECKING:
    from cloudoptics.costmap.deploy.workloads import Workload
    from cloudoptics.costmap.model import ScalingRow
    from cloudoptics.costmap.options.catalogue import Catalogue
    from cloudoptics.costmap.options.schema import CostTerm, Option, PriceRef
    from cloudoptics.costmap.profile.calibrate import Calibration
    from cloudoptics.costmap.profile.features import Features, StaticFacts

__all__ = [
    "DDB_TARGET",
    "GB_S_PER_VCPU_S",
    "SIMULATOR_VERSION",
    "TARGET_UTIL_DEFAULT",
    "OptionConfig",
    "PriceVector",
    "Sample",
    "ScalingRule",
    "UnitSize",
    "cost_vec",
    "drivers_for",
    "floor_for",
    "list_rate",
    "needs_calibration",
    "per_month",
    "pick_unit",
    "present_config",
    "price",
    "price_vector",
    "provisioned_for",
    "simulate",
    "simulate_curve",
    "simulate_vec",
]

#: The simulator's and the gate's behaviour version: bump it when a formula, a tolerance (the
#: gate's 1%, 5% and 80%) or the default target utilisation changes. Reports hash it (S49,
#: #172 review M7).
SIMULATOR_VERSION = "sim-2026-12-23.1"
TARGET_UTIL_DEFAULT = 0.5
GB_S_PER_VCPU_S = 1769 / 1024  # DC32: 1,769 MB in GB of 1,024 MB
DDB_TARGET = 0.7  # DC19
LMI_FLOOR = 3
FARGATE_MIN_S = 60
FARGATE_MIN_S_WINDOWS = 300
ALB_NEW_CONN_PER_S = 25.0  # DC17
ALB_GB_PER_H = 1.0  # DC17
ALB_GB_PER_H_LAMBDA = 0.4  # DC17
HTTP_API_METER_BYTES = 512 * 1024  # DC18
GIB = float(1024**3)
HOUR_S = 3600.0
#: AWS's 730-hour month: ``fixed_monthly`` quantities are spread over the series by it.
HOURS_PER_MONTH = 730.0


def per_month(values: np.ndarray, hours: int | float) -> np.ndarray:
    """A cost over ``hours`` simulated hours (the draws' 720-hour months) as a 730-hour month,
    the month every bill-based figure uses, so no total mixes the two (fix round 1, 5)."""
    out: np.ndarray = np.asarray(values) * (HOURS_PER_MONTH / float(hours))
    return out


#: Two list-rate readings closer than this are the same rate (the 1% price check tolerance).
TIER_AGREE = Decimal("0.01")
MICRO = Decimal("0.000001")
#: ceil() of a float that should be whole but lands a hair above it (0.1 x 3 = 0.30000000000000004).
_CEIL_SLACK = 1e-9

INSTANCE_OPTIONS = frozenset(
    {
        "ec2_on_demand",
        "ecs_ec2",
        "ecs_managed_instances",
        "ecs_fargate",
        "ecs_express_mode",
        "lambda_managed_instances",
        "eks_ec2_nodes",
    }
)
TASK_OPTIONS = frozenset({"ecs_fargate", "ecs_express_mode"})
PACKED_OPTIONS = frozenset({"ecs_ec2", "ecs_managed_instances"})
CONSTANT_OUTPUT_OPTIONS = frozenset({"lambda_function_url"})
SCALING_NEEDED = frozenset({"asg", "ecs_service"})
SCALING_CHECK = CouldntCheck("scaling_settings", "update Cloudoptics access to 2.3.0")


@dataclass(frozen=True)
class Sample:
    """One point of the uncertain inputs (Task 16 draws them; the present uses fixed values)."""

    b: float
    mem_gb: float
    cache_hit: float
    lmi_conc_per_vcpu: float
    eps: float
    k: float


class OptionDrawsLike(Protocol):
    """What ``simulate_vec`` reads from Task 16's option draws, one value per draw."""

    @property
    def mem_gb(self) -> np.ndarray: ...

    @property
    def cache_hit(self) -> np.ndarray: ...

    @property
    def lmi_conc(self) -> np.ndarray: ...


@dataclass(frozen=True)
class _Draws:
    mem_gb: np.ndarray
    cache_hit: np.ndarray
    lmi_conc: np.ndarray


@dataclass(frozen=True)
class PriceVector:
    """USD per unit x factor for each driver, as float64, built once per (option, variant,
    Region) for Monte Carlo and break-even (review I8)."""

    terms: tuple[tuple[str, float], ...]


def floor_for(answers: Answers) -> int:
    """Two units across two Availability Zones for a live application that tolerates minutes or
    hours of downtime, else one (REL10-BP01; ADR-024 §4.2)."""
    return 2 if answers.live == "live" and answers.downtime in {"minutes", "hours"} else 1


#: Provisioned environments added to a Lambda target when the first request may not wait
#: (design parameter: one warm environment removes the first-request delay at low traffic).
PC_DEFAULT = 1


def provisioned_for(answers: Answers) -> int:
    """§4.2: provisioned concurrency for a Lambda target when Q-A6 ("may the first request after
    a quiet spell take longer?") is "no", or unanswered for a live application."""
    if answers.first_request_delay == "no":
        return PC_DEFAULT
    if answers.first_request_delay is None and answers.live == "live":
        return PC_DEFAULT
    return 0


def needs_calibration(cfg: OptionConfig) -> bool:
    """Whether simulating ``cfg`` needs the CPU-per-request line: an instance or task option
    scaling on CPU (a fixed rule, or one tracking requests, does not)."""
    return cfg.option_id in INSTANCE_OPTIONS and _needs_unit(cfg.rule)


def billed_task_seconds(run_seconds: float, platform: str | None = None) -> float:
    """Fargate's per-start minimum (1 minute; 5 on Windows)."""
    least = FARGATE_MIN_S_WINDOWS if platform == "windows" else FARGATE_MIN_S
    return max(run_seconds, float(least)) if run_seconds > 0 else 0.0


def pick_unit(
    candidates: Sequence[UnitSize], present: UnitSize, mem_used_p95: float | None
) -> UnitSize | None:
    """§4.2: the smallest candidate whose memory is at least the present's memory per unit times
    its p95 memory use (the present's whole memory when that couldn't be checked). Smallest by
    memory, then vCPU, then label; ``None`` when nothing fits."""
    share = 1.0 if mem_used_p95 is None or not math.isfinite(mem_used_p95) else mem_used_p95
    need = present.memory_gib * min(max(share, 0.0), 1.0)
    fits = [c for c in candidates if c.memory_gib >= need]
    if not fits:
        return None
    return min(fits, key=lambda c: (c.memory_gib, c.vcpu, c.label))


def _ceil(x: np.ndarray) -> np.ndarray:
    out: np.ndarray = np.ceil(np.maximum(x - _CEIL_SLACK, 0.0))
    return out


def _floors(cfg: OptionConfig, hours: int, start_how: int) -> np.ndarray:
    how = (np.arange(hours) + start_how) % HOURS_PER_WEEK
    floors = np.maximum(np.asarray(cfg.floor_how, dtype=np.float64)[how], float(cfg.min_units))
    if cfg.option_id == "lambda_managed_instances":
        floors = np.maximum(floors, float(LMI_FLOOR))
    return floors


def _units(
    cfg: OptionConfig,
    r: np.ndarray,
    calib: Calibration | None,
    b: np.ndarray,
    draws: OptionDrawsLike,
    start_how: int,
) -> np.ndarray:
    """Units in service each hour, shape (N, H)."""
    hours = r.shape[1]
    raw = _rule_units(cfg, cfg.rule, r, calib, b)
    for other in cfg.rule.also:
        # Several target tracking policies: the most capacity any of them wants (M3).
        raw = np.maximum(raw, _rule_units(cfg, other, r, calib, b))
    if cfg.option_id == "lambda_managed_instances" and cfg.latency_avg_s is not None:
        if cfg.unit is None:
            raise ValueError("lambda_managed_instances needs a unit size")
        concurrency = r / HOUR_S * cfg.latency_avg_s
        per_unit = draws.lmi_conc[:, None] * cfg.unit.vcpu
        raw = np.maximum(raw, _ceil(concurrency / per_unit))
    floors = _floors(cfg, hours, start_how)[None, :]
    ceiling = np.maximum(float(cfg.ceiling), floors)
    units: np.ndarray = np.minimum(np.maximum(raw, floors), ceiling)
    return units


def _rule_units(
    cfg: OptionConfig,
    rule: ScalingRule,
    r: np.ndarray,
    calib: Calibration | None,
    b: np.ndarray,
) -> np.ndarray:
    """The units one rule wants each hour, before floors and the ceiling, shape (N, H)."""
    n, hours = r.shape
    if rule.kind == "fixed":
        return np.full((n, hours), float(rule.fixed_units or 0))
    if rule.per_unit_rate is not None:
        if rule.per_unit_rate <= 0:
            raise ValueError("per_unit_rate must be positive")
        return _ceil(r / rule.per_unit_rate)
    if calib is None:
        raise ValueError(f"{cfg.option_id}: CPU scaling needs a calibration")
    if cfg.unit is None:
        raise ValueError(f"{cfg.option_id}: CPU scaling needs a unit size")
    target = rule.target_util if rule.target_util is not None else TARGET_UTIL_DEFAULT
    if not 0 < target <= 1:
        raise ValueError(f"target_util {target} is not in (0, 1]")
    need = calib.a + b[:, None] * r
    return _ceil(need / (cfg.unit.vcpu * target * HOUR_S))


def _per_host(task: UnitSize, host: UnitSize) -> int:
    fit = min(math.floor(host.vcpu / task.vcpu), math.floor(host.memory_gib / task.memory_gib))
    if fit < 1:
        raise ValueError(f"task {task.label} does not fit on host {host.label}")
    return fit


def _instances(
    cfg: OptionConfig,
    r: np.ndarray,
    calib: Calibration | None,
    b: np.ndarray,
    draws: OptionDrawsLike,
    start_how: int,
) -> dict[str, np.ndarray]:
    units = _units(cfg, r, calib, b, draws, start_how)
    out: dict[str, np.ndarray] = {}
    if cfg.option_id in TASK_OPTIONS:
        if cfg.unit is None:
            raise ValueError(f"{cfg.option_id} needs a task size")
        # Every started task bills at least the minimum; at hourly resolution it runs the hour.
        seconds = billed_task_seconds(HOUR_S, cfg.platform)
        out["vcpu_seconds"] = (units * cfg.unit.vcpu * seconds).sum(axis=1)
        out["mem_gb_seconds"] = (units * cfg.unit.memory_gib * seconds).sum(axis=1)
        if cfg.option_id == "ecs_express_mode":
            out["alb_share"] = np.full(units.shape[0], float(units.shape[1]))
        return out
    if cfg.option_id in PACKED_OPTIONS and cfg.host is not None:
        if cfg.unit is None:
            raise ValueError(f"{cfg.option_id} needs a task size to pack")
        hosts = _ceil(units / _per_host(cfg.unit, cfg.host))
        hours = hosts.sum(axis=1)
    else:
        hours = units.sum(axis=1)
    if cfg.option_id == "ec2_on_demand" and cfg.variant == "spot":
        out["spot_instance_hours"] = hours
    else:
        out["instance_hours"] = hours
    if cfg.option_id == "ecs_managed_instances":
        out["management_fee_instance_hours"] = hours
    if cfg.option_id == "lambda_managed_instances":
        out["fee_gpu_g_instance_hours" if cfg.variant == "gpu_g" else "fee_cpu_instance_hours"] = (
            hours
        )
        out["requests"] = r.sum(axis=1)
    return out


def _lambda(cfg: OptionConfig, r: np.ndarray, b: np.ndarray, mem: np.ndarray) -> dict[str, Any]:
    latency = cfg.latency_avg_s if cfg.latency_avg_s is not None else 0.0
    per_request = np.maximum(b * GB_S_PER_VCPU_S, latency * mem)  # (N,)
    gb_s_h = r * per_request[:, None]
    out = {"requests": r.sum(axis=1)}
    pc = cfg.provisioned_concurrency
    if pc > 0:
        capacity = pc * mem * HOUR_S  # GB-s an hour the provisioned environments hold
        served = np.minimum(gb_s_h, capacity[:, None])
        out["provisioned_gb_seconds"] = capacity * r.shape[1]
        out["provisioned_duration_gb_seconds"] = served.sum(axis=1)
        out["gb_seconds"] = (gb_s_h - served).sum(axis=1)
    else:
        out["gb_seconds"] = gb_s_h.sum(axis=1)
    return out


def _bytes(cfg: OptionConfig) -> float:
    if cfg.bytes_per_request is None or not math.isfinite(cfg.bytes_per_request):
        raise ValueError(f"{cfg.option_id}: bytes per request are needed")
    return max(cfg.bytes_per_request, 0.0)


def _front_door(cfg: OptionConfig, r: np.ndarray) -> dict[str, np.ndarray]:
    n, hours = r.shape
    if cfg.option_id == "alb":
        new_conn = r / HOUR_S / ALB_NEW_CONN_PER_S
        per_gb = ALB_GB_PER_H_LAMBDA if cfg.variant == "lambda_target" else ALB_GB_PER_H
        dims = [new_conn]
        if cfg.bytes_per_request is not None:
            dims.append(r * _bytes(cfg) / GIB / per_gb)
        lcu = dims[0] if len(dims) == 1 else np.maximum(dims[0], dims[1])
        return {"alb_hours": np.full(n, float(hours)), "lcu_hours": lcu.sum(axis=1)}
    if cfg.option_id == "apigw_http":
        # Each request meters ceil(size / 512 KB) (DC18). The profile keeps the mean size only
        # (no per-request distribution), and ceil(mean / 512 KB) under-counts when sizes vary;
        # ceil(x) <= 1 + x, so r x (1 + mean / 512 KB) is a conservative upper bound (#172
        # review M5). Without a size, one meter a request (the API's minimum).
        meters = 1.0
        if cfg.bytes_per_request is not None:
            meters = 1.0 + _bytes(cfg) / HTTP_API_METER_BYTES
        return {"metered_requests": r.sum(axis=1) * meters}
    if cfg.option_id == "apigw_rest":
        return {"requests": r.sum(axis=1)}
    raise ValueError(f"{cfg.option_id} is not a simulated front door")


def _data(cfg: OptionConfig, r: np.ndarray, cache_hit: np.ndarray) -> dict[str, np.ndarray]:
    if cfg.option_id == "dynamodb_provisioned":
        peak = r / HOUR_S * cfg.peak_ratio
        return {
            "rcu_hours": _ceil(peak / DDB_TARGET).sum(axis=1),
            "wcu_hours": _ceil(peak * cfg.write_ratio / DDB_TARGET).sum(axis=1),
        }
    if cfg.option_id == "dynamodb_on_demand":
        return {
            "read_request_units": r.sum(axis=1),
            "write_request_units": r.sum(axis=1) * cfg.write_ratio,
        }
    total = r.sum(axis=1)
    gb = total * _bytes(cfg) / GIB
    if cfg.option_id == "s3_cloudfront":
        return {
            "cf_requests": total,
            "cf_gb_out": gb,
            "s3_get_requests": total * (1.0 - cache_hit),
        }
    if cfg.option_id == "cloudfront_payg":
        return {"requests": total, "gb_out": gb}
    raise ValueError(f"{cfg.option_id} is not simulated")


def _as_demand(months: Any) -> np.ndarray:
    arr = np.asarray(
        [[0.0 if v is None else float(v) for v in row] for row in months]
        if not isinstance(months, np.ndarray)
        else months,
        dtype=np.float64,
    )
    if arr.ndim != 2:
        raise ValueError("demand must be (draws, hours)")
    # CloudWatch omits the points of hours with no traffic: a missing demand hour is 0 (§2.2).
    return np.nan_to_num(arr, nan=0.0, posinf=0.0, neginf=0.0)


def simulate_vec(
    cfg: OptionConfig,
    months: np.ndarray,
    calib: Calibration | None,
    b: np.ndarray,
    k: float,
    od: OptionDrawsLike,
    *,
    start_how: int = 0,
) -> dict[str, np.ndarray]:
    """Each driver's quantity over the series, per draw: ``months`` is (N, H) hourly demand,
    ``b`` (N,) the drawn slope, ``od`` the option's draws; the result is {driver: (N,)}."""
    r = _as_demand(months) * float(k)
    n, hours = r.shape
    b = np.broadcast_to(np.asarray(b, dtype=np.float64), (n,))
    if cfg.option_id in INSTANCE_OPTIONS:
        out = _instances(cfg, r, calib, b, od, start_how)
    elif cfg.option_id == "lambda_event":
        mem = np.full(n, cfg.mem_gb) if cfg.mem_gb is not None else od.mem_gb
        out = _lambda(cfg, r, b, np.broadcast_to(np.asarray(mem, dtype=np.float64), (n,)))
    elif cfg.option_id in ("alb", "apigw_http", "apigw_rest"):
        out = _front_door(cfg, r)
    elif cfg.option_id in CONSTANT_OUTPUT_OPTIONS:
        out = {}
    else:
        out = _data(cfg, r, np.broadcast_to(np.asarray(od.cache_hit, dtype=np.float64), (n,)))
    for driver, monthly in cfg.fixed_monthly:
        out[driver] = out.get(driver, np.zeros(n)) + monthly * hours / HOURS_PER_MONTH
    return {key: np.asarray(out[key], dtype=np.float64) for key in sorted(out)}


def simulate(
    cfg: OptionConfig,
    demand_h: Sequence[float | None],
    calib: Calibration | None,
    sample: Sample,
    *,
    start_how: int = 0,
) -> dict[str, float]:
    """Driver quantities over ``demand_h`` for one sample: ``simulate_vec`` on one draw."""
    draws = _Draws(
        mem_gb=np.array([sample.mem_gb], dtype=np.float64),
        cache_hit=np.array([sample.cache_hit], dtype=np.float64),
        lmi_conc=np.array([sample.lmi_conc_per_vcpu], dtype=np.float64),
    )
    months = _as_demand([list(demand_h)])
    q = simulate_vec(cfg, months, calib, np.array([sample.b]), sample.k, draws, start_how=start_how)
    return {key: float(value[0]) for key, value in q.items()}


# --- the curve over k (break-even, Task 18; review I9) -----------------------------------------

#: One option's driver quantities at traffic multiple k, per draw: ``simulate_vec`` at k.
CurveFn = Callable[[float], dict[str, np.ndarray]]


@dataclass(frozen=True)
class Curve:
    """A ``CurveFn`` that says whether it is the fast kind (k-independent work done once) or
    runs ``simulate_vec`` at every k; break-even's time box projects each kind on its own
    (#173 review B2)."""

    at: CurveFn
    fast: bool

    def __call__(self, k: float) -> dict[str, np.ndarray]:
        return self.at(k)


#: Options whose drivers are a constant plus a multiple of k (no ceiling, minimum or cap on
#: demand), so q(k) = q(0) + k x (q(1) - q(0)).
LINEAR_IN_K = frozenset(
    {"alb", "apigw_http", "apigw_rest", "dynamodb_on_demand", "s3_cloudfront", "cloudfront_payg"}
)


#: Count cells per hour of the month the fast instance curve may hold (N x 4 x hours int64 is
#: about 46 MB at N = 2,000 and 720 hours; round 3 B1).
GROUP_CELLS_PER_HOUR = 4


def simulate_curve(
    cfg: OptionConfig,
    months: np.ndarray,
    calib: Calibration | None,
    b: np.ndarray,
    od: OptionDrawsLike,
    *,
    start_how: int = 0,
    levels: np.ndarray | None = None,
    codes: np.ndarray | None = None,
) -> Curve:
    """``simulate_vec`` as a function of k, with the k-independent work done once (review I9:
    break-even evaluates about 51 values of k on the same draws).

    ``simulate_vec`` stays the reference; this returns the same quantities (the tests compare
    them option by option, to 1e-12 relative; they differ only in the last bits of float sums,
    or where an hour's demand lands exactly on a unit boundary to the last bit).

    - Instance and task options: an hour's units are a non-decreasing step function of its
      demand, so the month's unit-hours are a count of hours above each unit's demand threshold. The
      months hold at most 56 x 24 distinct demand values (``levels``; Task 16's bootstrap), so the
      hours of each draw are counted once by level (per hour-of-week floor), and at each k the
      sum is ``Σ_g (n_g x floor_g + Σ_{u > floor_g} #{hours of g with demand above t_u / k})``,
      a search of the thresholds in ``levels`` instead of 1.44M hour evaluations. A point that
      would need more unit levels than hours (thousands of small tasks) is simulated directly,
      so memory stays O(N x hours) (#173 review B1); a curve that reaches such points on
      ``K_GRID`` is not the fast kind (``fast`` False; round 3 B2). The counts take
      N x (levels + 1) whole numbers per distinct floor; when floors x (levels + 1) exceeds
      ``GROUP_CELLS_PER_HOUR`` x hours (about 46 MB at N = 2,000) the whole curve is simulated
      directly instead (``fast`` False; #173 review round 3 B1).
    - Options linear in demand (``LINEAR_IN_K``; Lambda without provisioned concurrency):
      ``q(0) + k x (q(1) - q(0))``.
    - DynamoDB provisioned: an hour's units depend on its demand only, so they are worked
      out once per demand level and summed with each draw's hour counts by level (a matrix-vector
      product of whole numbers, exact) (#173 review B2).
    - Lambda with provisioned concurrency: the provisioned environments serve
      ``min(r_h x per_request, capacity)`` an hour, a per-draw cap on demand, so the served
      GB-s are the demand below the cap plus the cap times the hours above it, from cumulative
      counts and sums by level (#173 review B2).
    - A negative slope (draws never give one): ``simulate_vec`` at each k (``fast = False``).
    """
    m = _as_demand(months)
    n, _ = m.shape
    bb = np.broadcast_to(np.asarray(b, dtype=np.float64), (n,))
    if cfg.option_id in INSTANCE_OPTIONS and not (bb < 0).any():
        # (A negative slope makes units fall with demand; draws never give one, and
        # simulate_vec below still handles it.)
        n_levels = len(levels) if levels is not None else len(np.unique(m))
        n_groups = len(np.unique(_floors(cfg, m.shape[1], start_how)))
        if n_groups * (n_levels + 1) <= GROUP_CELLS_PER_HOUR * m.shape[1]:
            return _instance_curve(cfg, m, calib, bb, od, start_how, levels, codes)
        # Many distinct floors (scheduled actions) times many demand levels: the count arrays
        # (N x levels per floor) would outgrow the month (round 3 B1), so simulate directly.
    if cfg.option_id == "dynamodb_provisioned":
        return Curve(_ddb_curve(cfg, m, levels, codes), True)
    if cfg.option_id == "lambda_event" and cfg.provisioned_concurrency > 0:
        return Curve(_lambda_pc_curve(cfg, m, bb, od, levels, codes), True)
    linear = cfg.option_id in LINEAR_IN_K or cfg.option_id in CONSTANT_OUTPUT_OPTIONS
    if cfg.option_id == "lambda_event" and cfg.provisioned_concurrency <= 0:
        linear = True
    if linear:
        q0 = simulate_vec(cfg, m, calib, bb, 0.0, od, start_how=start_how)
        q1 = simulate_vec(cfg, m, calib, bb, 1.0, od, start_how=start_how)
        slope = {key: q1[key] - q0[key] for key in q1}
        return Curve(lambda k: {key: q0[key] + float(k) * slope[key] for key in q1}, True)
    return Curve(lambda k: simulate_vec(cfg, m, calib, bb, k, od, start_how=start_how), False)


def _levels(
    m: np.ndarray, levels: np.ndarray | None, codes: np.ndarray | None
) -> tuple[np.ndarray, np.ndarray]:
    if levels is None or codes is None:
        found, inverse = np.unique(m, return_inverse=True)
        return found, inverse.reshape(m.shape)
    if codes.shape != m.shape:
        raise ValueError("codes must match the months")
    return levels, codes


def _level_counts(codes: np.ndarray, n_levels: int) -> np.ndarray:
    """(N, L): how many hours of each draw sit at each demand level."""
    n = codes.shape[0]
    offsets = (np.arange(n, dtype=np.int64) * n_levels)[:, None]
    flat = (codes.astype(np.int64) + offsets).ravel()
    out: np.ndarray = np.bincount(flat, minlength=n * n_levels).reshape(n, n_levels)
    return out


def _ddb_curve(
    cfg: OptionConfig, m: np.ndarray, levels: np.ndarray | None, codes: np.ndarray | None
) -> CurveFn:
    levels, codes = _levels(m, levels, codes)
    counts = _level_counts(codes, len(levels)).astype(np.float64)
    n, hours = m.shape

    def at(k: float) -> dict[str, np.ndarray]:
        # The same operations as _data on each level, then each draw's hours by level.
        peak = levels * float(k) / HOUR_S * cfg.peak_ratio
        out = {
            "rcu_hours": counts @ _ceil(peak / DDB_TARGET),
            "wcu_hours": counts @ _ceil(peak * cfg.write_ratio / DDB_TARGET),
        }
        for driver, monthly in cfg.fixed_monthly:
            out[driver] = out.get(driver, np.zeros(n)) + monthly * hours / HOURS_PER_MONTH
        return {key: np.asarray(out[key], dtype=np.float64) for key in sorted(out)}

    return at


def _lambda_pc_curve(
    cfg: OptionConfig,
    m: np.ndarray,
    b: np.ndarray,
    od: OptionDrawsLike,
    levels: np.ndarray | None,
    codes: np.ndarray | None,
) -> CurveFn:
    levels, codes = _levels(m, levels, codes)
    n, hours = m.shape
    counts = _level_counts(codes, len(levels))
    cum_n = np.zeros((n, len(levels) + 1))
    np.cumsum(counts, axis=1, out=cum_n[:, 1:])
    cum_r = np.zeros((n, len(levels) + 1))
    np.cumsum(counts * levels[None, :], axis=1, out=cum_r[:, 1:])
    demand = cum_r[:, -1]
    mem = np.full(n, cfg.mem_gb) if cfg.mem_gb is not None else np.asarray(od.mem_gb, float)
    mem = np.broadcast_to(mem, (n,))
    latency = cfg.latency_avg_s if cfg.latency_avg_s is not None else 0.0
    per_request = np.maximum(b * GB_S_PER_VCPU_S, latency * mem)
    capacity = cfg.provisioned_concurrency * mem * HOUR_S
    rows = np.arange(n)

    def at(k: float) -> dict[str, np.ndarray]:
        k = float(k)
        total = demand * k * per_request
        if k <= 0:
            excess = np.zeros(n)
        else:
            with np.errstate(divide="ignore", invalid="ignore"):
                cut = np.where(per_request > 0, capacity / (k * per_request), np.inf)
            pos = np.searchsorted(levels, cut, side="right")
            # Hours over the cap bill their excess at the on-demand rate (exactly 0 when none).
            over_r = demand - cum_r[rows, pos]
            over_n = hours - cum_n[rows, pos]
            excess = np.maximum(over_r * k * per_request - over_n * capacity, 0.0)
        served = total - excess
        out = {
            "requests": demand * k,
            "provisioned_gb_seconds": capacity * hours,
            "provisioned_duration_gb_seconds": served,
            "gb_seconds": excess,
        }
        for driver, monthly in cfg.fixed_monthly:
            out[driver] = out.get(driver, np.zeros(n)) + monthly * hours / HOURS_PER_MONTH
        return {key: np.asarray(out[key], dtype=np.float64) for key in sorted(out)}

    return at


def _instance_curve(
    cfg: OptionConfig,
    m: np.ndarray,
    calib: Calibration | None,
    b: np.ndarray,
    od: OptionDrawsLike,
    start_how: int,
    levels: np.ndarray | None,
    codes: np.ndarray | None,
) -> Curve:
    n, hours = m.shape
    if levels is None or codes is None:
        levels, inverse = np.unique(m, return_inverse=True)
        codes = inverse.reshape(n, hours)
    if codes.shape != m.shape:
        raise ValueError("codes must match the months")
    n_levels = len(levels)
    lmi = cfg.option_id == "lambda_managed_instances" and cfg.latency_avg_s is not None
    if lmi and cfg.unit is None:
        raise ValueError("lambda_managed_instances needs a unit size")
    rules = (cfg.rule, *cfg.rule.also)

    def raw_at(r: np.ndarray) -> np.ndarray:
        """The units the rules want at demand ``r`` (n, 1), as ``_units`` before floors."""
        raw = _rule_units(cfg, rules[0], r, calib, b)
        for other in rules[1:]:
            raw = np.maximum(raw, _rule_units(cfg, other, r, calib, b))
        if lmi:
            assert cfg.unit is not None and cfg.latency_avg_s is not None
            per_unit = od.lmi_conc[:, None] * cfg.unit.vcpu
            raw = np.maximum(raw, _ceil(r / HOUR_S * cfg.latency_avg_s / per_unit))
        out: np.ndarray = raw[:, 0]
        return out

    raw_at(np.zeros((n, 1)))  # the same errors as simulate_vec (no calibration, no unit, ...)
    floors = _floors(cfg, hours, start_how)
    ceiling = float(cfg.ceiling)
    # Grid points with more unit levels than hours are simulated directly (below), so a curve
    # that reaches them at the top of the grid is not the fast kind (#173 review round 3 B2).
    u_grid_top = min(ceiling, float(np.max(raw_at(np.full((n, 1), levels[-1] * K_GRID[-1])))))
    fast = u_grid_top <= hours
    rows = np.arange(n)[:, None]
    offsets = (np.arange(n, dtype=np.int64) * n_levels)[:, None]
    groups: list[tuple[float, int, np.ndarray]] = []
    for value in np.unique(floors):
        idx = np.flatnonzero(floors == value)
        counts = np.bincount(
            (codes[:, idx].astype(np.int64) + offsets).ravel(), minlength=n * n_levels
        ).reshape(n, n_levels)
        cum = np.zeros((n, n_levels + 1), dtype=np.int64)
        np.cumsum(counts, axis=1, out=cum[:, 1:])
        groups.append((float(value), len(idx), cum))
    demand_sum = m.sum(axis=1)
    per_host = (
        _per_host(cfg.unit, cfg.host)
        if cfg.option_id in PACKED_OPTIONS and cfg.host is not None and cfg.unit is not None
        else None
    )
    if cfg.option_id in PACKED_OPTIONS and cfg.host is not None and cfg.unit is None:
        raise ValueError(f"{cfg.option_id} needs a task size to pack")

    def thresholds(us: np.ndarray, k: float) -> np.ndarray:
        """(n, U): an hour's rules want at least ``us[j]`` units iff its demand (before k) is
        above column j."""
        out = np.full((n, len(us)), np.inf)
        step = us - 1 + _CEIL_SLACK
        for rule in rules:
            if rule.kind == "fixed":
                t = np.where(float(rule.fixed_units or 0) >= us, -np.inf, np.inf)[None, :]
            elif rule.per_unit_rate is not None:
                t = (step * rule.per_unit_rate / k)[None, :]
            else:
                assert calib is not None and cfg.unit is not None
                target = rule.target_util if rule.target_util is not None else TARGET_UTIL_DEFAULT
                cap = cfg.unit.vcpu * target * HOUR_S
                num = step * cap - calib.a  # need above this many vCPU-seconds
                with np.errstate(divide="ignore", invalid="ignore"):
                    t = num[None, :] / (b[:, None] * k)
                flat_rows = b <= 0  # b = 0: the need is a, whatever the demand
                if flat_rows.any():
                    want = np.where(calib.a / cap - _CEIL_SLACK > us - 1, -np.inf, np.inf)
                    t = np.where(flat_rows[:, None], want[None, :], t)
            out = np.minimum(out, t)
        if lmi:
            assert cfg.unit is not None and cfg.latency_avg_s is not None
            if cfg.latency_avg_s > 0:
                per = od.lmi_conc[:, None] * cfg.unit.vcpu * HOUR_S / cfg.latency_avg_s
                out = np.minimum(out, step[None, :] * per / k)
        return out

    def at(k: float) -> dict[str, np.ndarray]:
        k = float(k)
        if k <= 0:
            return simulate_vec(cfg, m, calib, b, k, od, start_how=start_how)
        top = float(np.max(raw_at(np.full((n, 1), levels[-1] * k))))
        u_top = int(min(ceiling, top))
        if u_top > hours:
            # More unit levels than hours: the threshold arrays (N x u_top) would outgrow the
            # month itself (#173 review B1), so this point is simulated directly, in
            # O(N x hours) memory like every other.
            return simulate_vec(cfg, m, calib, b, k, od, start_how=start_how)
        us = np.arange(1, u_top + 1, dtype=np.float64)
        pos = (
            np.searchsorted(levels, thresholds(us, k).ravel(), side="right").reshape(n, u_top)
            if u_top > 0
            else np.zeros((n, 0), dtype=np.int64)
        )

        def at_least(w: int) -> np.ndarray:
            """Hours with at least ``w`` units, per draw (w >= 1)."""
            total = np.zeros(n)
            for value, size, cum in groups:
                if w <= value:
                    total += size
                elif w <= u_top:
                    total += size - cum[rows[:, 0], pos[:, w - 1]]
            return total

        units = np.zeros(n)
        for value, size, cum in groups:
            units += size * value
            if u_top > value:
                lo = int(value)  # floors are whole units
                units += (size - cum[rows, pos[:, lo:]]).sum(axis=1)
        out: dict[str, np.ndarray] = {}
        if cfg.option_id in TASK_OPTIONS:
            if cfg.unit is None:
                raise ValueError(f"{cfg.option_id} needs a task size")
            seconds = billed_task_seconds(HOUR_S, cfg.platform)
            out["vcpu_seconds"] = units * cfg.unit.vcpu * seconds
            out["mem_gb_seconds"] = units * cfg.unit.memory_gib * seconds
            if cfg.option_id == "ecs_express_mode":
                out["alb_share"] = np.full(n, float(hours))
        else:
            if per_host is not None:
                top_w = int(max(max(v for v, _, _ in groups), u_top))
                billed = np.zeros(n)
                for w in range(1, top_w + 1, per_host):
                    billed += at_least(w)
            else:
                billed = units
            if cfg.option_id == "ec2_on_demand" and cfg.variant == "spot":
                out["spot_instance_hours"] = billed
            else:
                out["instance_hours"] = billed
            if cfg.option_id == "ecs_managed_instances":
                out["management_fee_instance_hours"] = billed
            if cfg.option_id == "lambda_managed_instances":
                fee = (
                    "fee_gpu_g_instance_hours"
                    if cfg.variant == "gpu_g"
                    else "fee_cpu_instance_hours"
                )
                out[fee] = billed
                out["requests"] = demand_sum * k
        for driver, monthly in cfg.fixed_monthly:
            out[driver] = out.get(driver, np.zeros(n)) + monthly * hours / HOURS_PER_MONTH
        return {key: np.asarray(out[key], dtype=np.float64) for key in sorted(out)}

    return Curve(at, fast)


def drivers_for(cfg: OptionConfig) -> tuple[str, ...]:
    """The drivers ``simulate`` gives for ``cfg`` (so a price vector prices only those)."""
    one = np.ones(1)
    draws = _Draws(mem_gb=one, cache_hit=one * 0.5, lmi_conc=one)
    probe = replace(cfg, bytes_per_request=cfg.bytes_per_request or 0.0, latency_avg_s=None)
    if needs_calibration(probe):
        probe = replace(probe, rule=ScalingRule("fixed", None, 0))
    return tuple(simulate_vec(probe, np.zeros((1, 1)), None, one * 0, 1.0, draws))


# --- pricing ------------------------------------------------------------------------------


def list_rate(
    rows: Sequence[RateRow], unit_convert: str = "none", *, strict: bool = False
) -> Decimal | CouldntPrice:
    """The list (highest-tier) rate of one SKU's price dimensions, unit-converted.

    One dimension is its rate. With tiers, the list rate is the highest price among the priced
    tiers (never a free tier), so a list cost is never understated. ``strict`` (the price check
    against the bill, Task 14): the two readings of "highest tier" (the highest price; the last
    ``beginRange``) must also agree within 1%, else "couldn't price" until owner action O5
    settles which one CUR uses. A SKU whose only rate is 0 is never a rate."""
    priced = [r for r in rows if r.usd > 0]
    if not priced:
        return CouldntPrice("no_sku", "only a free tier is listed for this SKU")
    if len(rows) == 1:
        return _convert(rows[0].usd, unit_convert)
    highest = max(r.usd for r in priced)
    if strict:

        def begin(row: RateRow) -> Decimal:
            try:
                return Decimal(row.attrs.get("begin_range", "0") or "0")
            except ArithmeticError:
                return Decimal(0)

        last = max(rows, key=begin).usd
        if last <= 0 or abs(highest - last) > TIER_AGREE * highest:
            return CouldntPrice(
                "tiered",
                f"SKU {rows[0].sku}: the highest-price and the last tier differ; not judged yet",
            )
    return _convert(highest, unit_convert)


def term_rate(
    term: CostTerm,
    region: str,
    variant: str | None,
    rates: RateCard,
    context: Mapping[str, str] | None = None,
) -> Decimal | CouldntPrice:
    """USD per driver unit x factor for one cost term, or why it couldn't be priced."""
    if term.price_ref is None:
        return CouldntPrice("no_sku", term.unpriced or f"{term.driver} is not priced")
    ref: PriceRef = term.price_ref
    got = rates.resolve(ref, region, variant, context)
    if isinstance(got, CouldntPrice):
        if got.reason != "tiered":
            return got
        rows = rates.sku_rows(ref, region, variant, context)
        if isinstance(rows, CouldntPrice):
            return rows
        listed = list_rate(rows, ref.unit_convert)
        if isinstance(listed, CouldntPrice):
            return listed
        return listed * term.factor
    return got.usd * term.factor


def _wanted(option: Option, drivers: Collection[str] | None) -> list[CostTerm]:
    return [t for t in option.cost if drivers is None or t.driver in drivers]


#: Windows tasks on Fargate bill their own vCPU and memory rows plus an OS licence per vCPU
#: (Price List, read 22 Dec 2026); the catalogue prices Linux only, so never at Linux rates.
WINDOWS_FARGATE = "Windows tasks on Fargate aren't priced yet"


def platform_unpriced(option_id: str, platform: str | None) -> CouldntPrice | None:
    """Why an option can't be priced for the workload's platform (#181 review B1), else None."""
    if option_id in TASK_OPTIONS and platform == "windows":
        return CouldntPrice("no_sku", WINDOWS_FARGATE)
    return None


def price(
    q: Mapping[str, float],
    option: Option,
    variant: str,
    region: str,
    rates: RateCard,
    *,
    context: Mapping[str, str] | None = None,
    platform: str | None = None,
) -> Decimal | CouldntPrice:
    """Σ quantity x rate x factor over the option's cost terms whose driver is in ``q``, in
    Decimal and not yet rounded (the caller rounds once). Any term that cannot be priced makes
    the whole option ``CouldntPrice``; a quantity that is not a finite number is never priced.
    ``platform``: the configuration's platform (``platform_unpriced``)."""
    unpriced = platform_unpriced(option.id, platform)
    if unpriced is not None:
        return unpriced
    total = Decimal(0)
    for term in _wanted(option, q.keys()):
        quantity = q[term.driver]
        if not math.isfinite(quantity):
            return CouldntPrice("no_sku", f"{term.driver}: the quantity is not a number")
        rate = term_rate(term, region, variant, rates, context)
        if isinstance(rate, CouldntPrice):
            return rate
        total += Decimal(repr(float(quantity))) * rate
    return total


def price_vector(
    option: Option,
    variant: str,
    region: str,
    rates: RateCard,
    *,
    drivers: Collection[str] | None = None,
    context: Mapping[str, str] | None = None,
    platform: str | None = None,
) -> PriceVector | CouldntPrice:
    """The float price vector of ``option`` for ``drivers`` (default: every cost term);
    ``platform`` as in ``price``."""
    unpriced = platform_unpriced(option.id, platform)
    if unpriced is not None:
        return unpriced
    terms: list[tuple[str, float]] = []
    for term in _wanted(option, drivers):
        rate = term_rate(term, region, variant, rates, context)
        if isinstance(rate, CouldntPrice):
            return rate
        terms.append((term.driver, float(rate)))
    return PriceVector(tuple(terms))


def cost_vec(q: Mapping[str, np.ndarray], pv: PriceVector, eps: np.ndarray) -> np.ndarray:
    """Σ quantity x rate per draw, times (1 + ε): float64, shape (N,)."""
    eps = np.asarray(eps, dtype=np.float64)
    total = np.zeros(eps.shape, dtype=np.float64)
    for driver, rate in pv.terms:
        if driver in q:
            total = total + q[driver] * rate
    out: np.ndarray = total * (1.0 + eps)
    return out


# --- the present (§4.2: configured settings, never observed capacity) ---------------------


def _items(config: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    items = config.get("items")
    if isinstance(items, list):
        return [i for i in items if isinstance(i, Mapping)]
    return [config] if config else []


def _num(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return float(value) if math.isfinite(float(value)) else None


def _dig(item: Mapping[str, Any], *path: str) -> Any:
    node: Any = item
    for part in path:
        if not isinstance(node, Mapping):
            return None
        node = node.get(part)
    return node


def _os(static: StaticFacts) -> tuple[str, tuple[str, ...]]:
    if static.platform == "windows":
        return "Windows", ()
    if static.platform == "linux":
        return "Linux", ()
    # The price check against the bill catches a wrong guess: it stops the workload.
    return "Linux", ("operating system assumed Linux; the price check confirms it",)


def _unit(static: StaticFacts, label: str) -> UnitSize | None:
    if static.vcpu and static.memory_gib:
        return UnitSize(float(static.vcpu), float(static.memory_gib), label)
    return None


def _tracking_rule(
    policies: Sequence[Mapping[str, Any]], config_key: str, cpu_metrics: Collection[str]
) -> ScalingRule | CouldntCheck | None:
    """Every enabled target tracking policy. With several, each hour runs the most capacity any
    wants: "It will scale out the Auto Scaling group if any of the target tracking policies are
    ready to scale out. It will scale in only if all of the target tracking policies (with the
    scale in portion enabled) are ready to scale in."
    (https://docs.aws.amazon.com/autoscaling/ec2/userguide/as-scaling-target-tracking.html,
    read 22 Dec 2026; #172 review M3). One policy on a metric we can't model may be the one
    that wins, so it makes the whole configuration couldn't-check."""
    rules: list[ScalingRule] = []
    for p in policies:
        if p.get("PolicyType") != "TargetTrackingScaling" or p.get("Enabled") is False:
            continue
        target = _num(_dig(p, config_key, "TargetValue"))
        metric = _dig(p, config_key, "PredefinedMetricSpecification", "PredefinedMetricType")
        if target is None or target <= 0:
            continue
        if metric in cpu_metrics:
            rules.append(ScalingRule("target_tracking", min(target / 100.0, 1.0), None))
        elif metric == "ALBRequestCountPerTarget":
            # Requests per target per minute; the simulator works per hour.
            rules.append(ScalingRule("target_tracking", None, None, per_unit_rate=target * 60.0))
        else:
            return CouldntCheck("scaling_metric", "we can't model scaling on this metric yet")
    if not rules:
        return None
    return replace(rules[0], also=tuple(rules[1:]))


def _needs_unit(rule: ScalingRule) -> bool:
    return any(x.kind != "fixed" and x.per_unit_rate is None for x in (rule, *rule.also))


def _step_rule(
    policies: Sequence[Mapping[str, Any]], features: Features
) -> ScalingRule | CouldntCheck | None:
    if not any(
        p.get("PolicyType") in ("StepScaling", "SimpleScaling") and p.get("Enabled") is not False
        for p in policies
    ):
        return None
    cpu = features.cpu_capacity_weighted
    if cpu is None:
        # Say which reading is missing (#172 review round 2 I-3): a profile from before the
        # field has no reason and was not read for this.
        key = features.cpu_weighted_missing or "not_profiled"
        return CouldntCheck(key, REASON_TEXT.get(key, REASON_TEXT["not_profiled"]))
    if not math.isfinite(cpu) or not 0 < cpu <= 100:
        return CouldntCheck("cpu", REASON_TEXT["cpu"])
    # §4.2: the mean CPU observed while capacity was changing, weighted by capacity
    # (Σ cpu x units / Σ units over 28 days, #172 review I5). The profile works it out in
    # calibrate.weighted_cpu_for, the one reader of the observed capacity (S43).
    return ScalingRule("emulated_step", cpu / 100.0, None)


def _worst(coverage: Coverage) -> bool:
    return coverage != "ok"


def _asg(
    workload: Workload,
    rows: Sequence[ScalingRow],
    coverage: Coverage,
    static: StaticFacts,
    features: Features,
    door: FrontDoor,
) -> OptionConfig | CouldntCheck:
    if _worst(coverage):
        return SCALING_CHECK
    group = next(
        (r.config for r in rows if r.source == "asg" and r.coverage == "ok" and r.config), None
    )
    if group is None:
        return SCALING_CHECK
    lo = _num(group.get("MinSize"))
    hi = _num(group.get("MaxSize"))
    desired = _num(group.get("DesiredCapacity"))
    if lo is None or hi is None or desired is None:
        return SCALING_CHECK
    types = Counter(
        str(i.get("InstanceType"))
        for i in group.get("Instances") or []
        if isinstance(i, Mapping) and i.get("InstanceType")
    )
    if not types:
        return CouldntCheck("unit_size", "we couldn't read the group's instance type")
    itype = sorted(types.items(), key=lambda kv: (-kv[1], kv[0]))[0][0]
    policies = [i for r in rows if r.source == "asg_policies" for i in _items(r.config)]
    rule: ScalingRule | CouldntCheck | None = _tracking_rule(
        policies, "TargetTrackingConfiguration", {"ASGAverageCPUUtilization"}
    )
    if rule is None:
        rule = _step_rule(policies, features)
    if rule is None:
        predictive = [p for p in policies if p.get("PolicyType") == "PredictiveScaling"]
        if any(
            _dig(p, "PredictiveScalingConfiguration", "Mode") == "ForecastAndScale"
            for p in predictive
        ):
            return CouldntCheck("scaling_metric", "we can't model predictive scaling yet")
        rule = ScalingRule("fixed", None, int(desired))
    if isinstance(rule, CouldntCheck):
        return rule
    unit = _unit(static, itype)
    if unit is None and _needs_unit(rule):
        return CouldntCheck("unit_size", "we couldn't read the instance size")
    os_name, notes = _os(static)
    return OptionConfig(
        option_id="ec2_on_demand",
        variant="on_demand",
        unit=unit,
        floor_how=(int(lo),) * HOURS_PER_WEEK,
        ceiling=int(hi),
        rule=rule,
        min_units=int(lo),
        mem_gb=None,
        provisioned_concurrency=0,
        front_door=door,
        price_context=(("$instance_type", itype), ("$operating_system", os_name)),
        platform=static.platform,
        notes=notes,
    )


def _ec2_set(
    workload: Workload, static: StaticFacts, attrs: Mapping[str, Any], door: FrontDoor
) -> OptionConfig | CouldntCheck:
    itype = attrs.get("InstanceType")
    if not isinstance(itype, str) or not itype:
        return CouldntCheck("unit_size", "we couldn't read the instance type")
    count = len(workload.compute_ids)
    os_name, notes = _os(static)
    return OptionConfig(
        option_id="ec2_on_demand",
        variant="on_demand",
        unit=_unit(static, itype),
        floor_how=(count,) * HOURS_PER_WEEK,
        ceiling=count,
        rule=ScalingRule("fixed", None, count),
        min_units=count,
        mem_gb=None,
        provisioned_concurrency=0,
        front_door=door,
        price_context=(("$instance_type", itype), ("$operating_system", os_name)),
        platform=static.platform,
        notes=notes,
    )


def _ecs(
    workload: Workload,
    rows: Sequence[ScalingRow],
    coverage: Coverage,
    static: StaticFacts,
    features: Features,
    attrs: Mapping[str, Any],
    door: FrontDoor,
) -> OptionConfig | CouldntCheck:
    if _worst(coverage):
        return SCALING_CHECK
    if str(attrs.get("launchType") or "").upper() != "FARGATE":
        return CouldntCheck(
            "not_modelled", "ECS services on EC2 or Managed Instances aren't modelled yet"
        )
    if not (static.vcpu and static.memory_gib):
        return CouldntCheck("task_size", "we couldn't read the task size")
    targets = [i for r in rows if r.source == "aas_targets" for i in _items(r.config)]
    policies = [i for r in rows if r.source == "aas_policies" for i in _items(r.config)]
    desired = _num(attrs.get("desiredCount"))
    if targets:
        lo = _num(targets[0].get("MinCapacity"))
        hi = _num(targets[0].get("MaxCapacity"))
        if lo is None or hi is None:
            return SCALING_CHECK
        rule = _tracking_rule(
            policies,
            "TargetTrackingScalingPolicyConfiguration",
            {"ECSServiceAverageCPUUtilization"},
        ) or _step_rule(policies, features)
        if rule is None:
            if desired is None:
                return SCALING_CHECK
            rule = ScalingRule("fixed", None, int(desired))
    else:
        if desired is None:
            return SCALING_CHECK
        lo = hi = desired
        rule = ScalingRule("fixed", None, int(desired))
    if isinstance(rule, CouldntCheck):
        return rule
    arch = "arm64" if static.arch == "arm64" else "x86_64"
    return OptionConfig(
        option_id="ecs_fargate",
        variant=arch,
        unit=UnitSize(float(static.vcpu), float(static.memory_gib), "task"),
        floor_how=(int(lo),) * HOURS_PER_WEEK,
        ceiling=int(hi),
        rule=rule,
        min_units=int(lo),
        mem_gb=None,
        provisioned_concurrency=0,
        front_door=door,
        platform=static.platform,
    )


def _lambda_present(
    workload: Workload,
    static: StaticFacts,
    features: Features,
    mem_gb: float | None,
    door: FrontDoor,
) -> OptionConfig:
    return OptionConfig(
        option_id="lambda_event",
        variant="arm64" if static.arch == "arm64" else "x86_64",
        unit=None,
        floor_how=(0,) * HOURS_PER_WEEK,
        ceiling=0,
        rule=ScalingRule("fixed", None, 0),
        min_units=0,
        mem_gb=mem_gb,
        provisioned_concurrency=0,
        front_door=door,
        latency_avg_s=features.latency_avg_s,
        notes=() if mem_gb is not None else ("memory couldn't be derived from the bill",),
    )


#: The present's door by the front-door node kinds, first that applies (#177 review I5): a
#: load balancer before an API in front of it, never a door the graph didn't show.
_DOOR_ORDER: tuple[FrontDoor, ...] = ("alb", "apigw_rest", "apigw_http", "nlb", "cloudfront")


def door_of(kinds: Collection[str]) -> FrontDoor:
    """The present's front door from the kinds of its front-door nodes; ``none`` when there
    are none (or none we know)."""
    return next((d for d in _DOOR_ORDER if d in kinds), "none")


def present_config(
    workload: Workload,
    scaling: Sequence[ScalingRow],
    coverage: Coverage,
    static: StaticFacts,
    features: Features,
    answers: Answers,
    cat: Catalogue,
    *,
    primary_attrs: Mapping[str, Any] | None = None,
    lambda_mem_gb: float | None = None,
    door_kinds: Collection[str] = (),
) -> OptionConfig | CouldntCheck:
    """The present's configuration from its **configured** settings (§4.2), never its observed
    capacity: target tracking at its target; step and simple policies emulated at the mean CPU;
    no policy (or forecast-only predictive scaling) as the fixed desired capacity.

    Auto Scaling groups and ECS services need the map role's scaling reads: with coverage other
    than ``ok`` they are ``CouldntCheck("scaling_settings", "update Cloudoptics access to
    2.3.0")`` (Review Focus 1). ``primary_attrs`` are the primary node's snapshot attributes
    (instance type, ECS launch type); ``lambda_mem_gb`` the derived memory (§2.6). The present
    keeps its own floor: the two-AZ floor (``floor_for``) applies to alternatives, so the gate
    measures today's settings. Scheduled actions are not applied yet (Task 19's M14 reads them);
    the gate measures what that leaves out. ``answers`` and ``cat`` are part of the frozen
    interface for the tasks that tune the present. ``door_kinds`` are the kinds of the
    workload's front-door nodes (``door_of``; #177 review I5)."""
    del answers, cat
    attrs = primary_attrs or {}
    door = door_of(door_kinds)
    rows = [r for r in scaling if r.node_id == workload.primary_node]
    if workload.kind == "asg":
        return _asg(workload, rows, coverage, static, features, door)
    if workload.kind == "ec2_set":
        return _ec2_set(workload, static, attrs, door)
    if workload.kind == "ecs_service":
        return _ecs(workload, rows, coverage, static, features, attrs, door)
    if workload.kind == "lambda_fn":
        return _lambda_present(workload, static, features, lambda_mem_gb, door)
    return CouldntCheck("not_modelled", "this kind of workload isn't modelled yet")


def instance_unit(rates: RateCard, region: str, instance_type: str) -> UnitSize | None:
    """An EC2 instance type's vCPUs and memory from the cached Price List attributes (``vcpu``,
    ``memory`` such as "8 GiB"); ``None`` when no cached row names it."""
    for row in rates.rows:
        if row.service != "AmazonEC2" or row.region != region:
            continue
        if row.attrs.get("instanceType", "").lower() != instance_type.lower():
            continue
        try:
            vcpu = float(row.attrs.get("vcpu", ""))
            memory = float(row.attrs.get("memory", "").replace(",", "").split()[0])
        except (ValueError, IndexError):
            continue
        if vcpu > 0 and memory > 0:
            return UnitSize(vcpu, memory, instance_type)
    return None


def quantise(value: Decimal) -> Decimal:
    """Money rounded once, to 6 dp, half-even (S44)."""
    return value.quantize(MICRO, rounding=ROUND_HALF_EVEN)
