"""Types shared by every S5b decision step (ADR-024 §4; plan Task 13, frozen early for Tasks 16-25).

Every later task imports its inputs from here, so one definition holds for the simulator, the
gate, the Monte Carlo draws (Task 16), held commitments (Task 17), break-even (Task 18) and the
veto engine (Task 21):

- ``Answers``: the application's answers (ADR-023 §4 and Q-A5/Q-A6, which stay ``None`` until
  Task 22).
- ``CouldntCheck``: why a step could not be worked out ("couldn't check", never "missing").
- ``Range``: P10/P50/P90 in USD, 6 dp, always ordered (S44).
- ``Held``: one held commitment (Task 17 reads the utilisation check from it).
- ``UnitSize``, ``ScalingRule``, ``OptionConfig``: one configuration the simulator prices (the
  present, the tuned present or an alternative). They live here, not in ``simulate.py``, because
  ``DeployContext.present`` holds one; ``simulate`` re-exports them.
- ``DeployContext``: everything one workload's decision reads, with ``facts(k)``, the flat
  dotted-name mapping the catalogue predicates evaluate (``options/facts.yaml``).
- ``K_GRID`` and ``Stretch``: the break-even grid and a vetoed stretch of it (review I10: frozen
  here so the veto engine needs only PR 5).

**Task 16's slope draws** (PR 3 review note): ``b`` is drawn with a HAC or block-bootstrap error,
not the OLS ``se_b``. Nothing here fixes how ``b`` is drawn: the simulator takes ``b`` as an
input (``Sample.b``, or the ``b`` array of ``simulate_vec``), and ``Calibration`` keeps ``se_b``
only as the fit's own statistic.

Pure (S40): no AWS, database or model calls.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Literal

import numpy as np

if TYPE_CHECKING:
    from cloudoptics.costmap.deploy.workloads import Workload
    from cloudoptics.costmap.moves.catalogue import MoveCatalogue
    from cloudoptics.costmap.options.catalogue import Catalogue
    from cloudoptics.costmap.options.rates import RateCard
    from cloudoptics.costmap.profile.calibrate import Calibration
    from cloudoptics.costmap.profile.features import Features, StaticFacts

#: The map role's scaling-read coverage (``model.ScalingCoverage``, repeated here so this pure
#: package never imports ``model``, which imports botocore).
Coverage = Literal["ok", "denied", "not_called", "template_too_old"]
FrontDoor = Literal["alb", "nlb", "apigw_rest", "apigw_http", "function_url", "cloudfront", "none"]
HeldKind = Literal["compute_sp", "ec2_instance_sp", "ec2_ri", "rds_ri"]

#: Hours in a week; ``OptionConfig.floor_how`` holds one floor per hour of the week (UTC,
#: Monday 00:00 is index 0).
HOURS_PER_WEEK = 168

#: Task 18's traffic-multiple grid: 41 points from 0.05x to 20x, evenly spaced on a log scale
#: (S50: 41 grid points), as plain floats.
K_GRID: tuple[float, ...] = tuple(float(k) for k in np.geomspace(0.05, 20, 41))

#: A round-trip cap's key: the move and its target option (#177 review minor 6).
CapKey = tuple[str, str]
#: The roundtrip judge's default caps until judge (a2) passes for a translation (X14), by
#: (move, target option): Express Mode runs on Fargate, so the Fargate round trip judges it too.
DEFAULT_ROUNDTRIP_CAPS: Mapping[CapKey, Literal["medium", "low"] | None] = {
    ("M24", "ecs_fargate"): "medium",
    ("M24", "ecs_express_mode"): "medium",
    ("M25", "lambda_event"): "medium",
}


@dataclass(frozen=True)
class Answers:
    live: str | None = None
    downtime: str | None = None
    sensitivity: str | None = None
    busiest: str | None = None
    busiest_tz: str | None = None
    #: Q-A5 and Q-A6 (A3): ``None`` until Task 22 stores them.
    replaceable: str | None = None
    first_request_delay: str | None = None


@dataclass(frozen=True)
class CouldntCheck:
    """A step we could not work out. ``reason_key`` is stable (copy and tests key on it);
    ``detail`` is the plain sentence shown after "couldn't check: "."""

    reason_key: str
    detail: str


@dataclass(frozen=True)
class Range:
    """P10, P50 and P90 in USD, quantised to 6 dp and ordered (S44)."""

    p10: Decimal
    p50: Decimal
    p90: Decimal

    def __post_init__(self) -> None:
        if not self.p10 <= self.p50 <= self.p90:
            raise ValueError(f"range out of order: {self.p10} {self.p50} {self.p90}")


@dataclass(frozen=True)
class Held:
    """One held commitment (``commitment`` row); Task 17 checks its utilisation."""

    commitment_id: str
    kind: HeldKind
    hourly_usd: Decimal
    ends_at: datetime
    family: str | None
    region: str | None
    #: An RDS RI's engine as AWS names it ("postgresql", "aurora-postgresql", "sqlserver-se")
    #: and licence ("license-included", "bring-your-own-license"); ``None`` otherwise.
    engine: str | None = None
    licence: str | None = None


@dataclass(frozen=True)
class UnitSize:
    """One unit of capacity: an instance type, a task size or a Lambda Managed Instances host."""

    vcpu: float
    memory_gib: float
    label: str


@dataclass(frozen=True)
class ScalingRule:
    """How the configuration chooses its units each hour.

    - ``fixed``: ``fixed_units`` every hour (a fixed desired capacity, or a group with no policy);
    - ``target_tracking``: the units that keep average CPU at ``target_util`` (0-1);
    - ``emulated_step``: a step or simple policy, emulated as target tracking at the mean CPU
      observed (§4.2; ``target_util`` holds that mean).

    ``per_unit_rate``, when set, tracks requests instead of CPU: the units that keep each unit at
    ``per_unit_rate`` requests an hour (ALBRequestCountPerTarget, ECS ALBRequestCountPerTarget).

    ``also`` holds the group's other target tracking policies: each hour runs the most capacity
    any of them wants (AWS scales out if any policy is ready to and in only if all are; #172
    review M3).
    """

    kind: Literal["fixed", "target_tracking", "emulated_step"]
    target_util: float | None
    fixed_units: int | None
    per_unit_rate: float | None = None
    also: tuple[ScalingRule, ...] = ()


@dataclass(frozen=True)
class OptionConfig:
    """One configuration the simulator prices (ADR-024 §4.2).

    ``floor_how`` holds 168 hour-of-week floors; ``ceiling`` the most units. The fields after
    ``front_door`` are added by this plan's tasks (all optional): the price placeholders, quantities
    that do not move with demand (per month), the request shape the front-door and data options
    need, and notes on what was assumed (shown as "our estimate" lines)."""

    option_id: str
    variant: str
    unit: UnitSize | None
    floor_how: tuple[int, ...]
    ceiling: int
    rule: ScalingRule
    min_units: int
    mem_gb: float | None
    provisioned_concurrency: int
    front_door: FrontDoor
    #: Price List placeholders (``$instance_type``, ``$operating_system``, ``$db_class``).
    price_context: tuple[tuple[str, str], ...] = ()
    #: ECS on EC2 and ECS Managed Instances: the host the tasks (``unit``) are packed onto.
    host: UnitSize | None = None
    #: Monthly quantities that do not follow demand (EBS GB-months, storage), by driver name.
    fixed_monthly: tuple[tuple[str, float], ...] = ()
    #: Mean seconds per request (Lambda GB-s, Lambda Managed Instances concurrency).
    latency_avg_s: float | None = None
    #: Mean bytes per request (front doors, CloudFront).
    bytes_per_request: float | None = None
    #: Peak per-second rate in an hour over the hour's mean (DynamoDB provisioned, tier F).
    peak_ratio: float = 1.0
    #: DynamoDB: write units per read unit.
    write_ratio: float = 0.0
    #: "windows" gives Fargate's 5-minute minimum; anything else the 1-minute one.
    platform: str | None = None
    notes: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if len(self.floor_how) != HOURS_PER_WEEK:
            raise ValueError(f"floor_how has {len(self.floor_how)} hours, not {HOURS_PER_WEEK}")
        if self.ceiling < 0 or any(f < 0 for f in self.floor_how):
            raise ValueError("floors and the ceiling are never negative")

    @property
    def context(self) -> dict[str, str]:
        return dict(self.price_context)


@dataclass(frozen=True)
class Stretch:
    """A stretch of ``K_GRID`` where ``veto_id`` blocks an option (Task 21), inclusive; for
    ``vetoes.caveat_stretches``, where it is a caveat, with the "before you move" line shown
    there (a near caveat and an over-the-quota one are separate stretches)."""

    k_lo: float
    k_hi: float
    veto_id: str
    before_you_move: str | None = None


#: Demand-driven profile facts: multiplied by ``k`` in ``DeployContext.facts`` (§4.5).
DEMAND_FACTS = frozenset(
    {
        "profile.concurrency_p99",
        "profile.concurrency_mean",
        "profile.rate_max_m",
        "profile.rate_p50_m",
        "profile.rate_p95_m",
        "profile.rate_p99_m",
        "profile.rate_mean_h",
        "profile.rate_p99_h",
        "profile.req_month",
    }
)
#: ``workload.kind`` in facts.yaml's words, from ``Workload.kind``. A database's own kind
#: (rds, aurora, dynamodb) is set by the caller through ``extra_facts``.
FACT_KIND = {
    "asg": "asg",
    "ec2_set": "ec2",
    "ecs_service": "ecs_service",
    "lambda_fn": "lambda",
    "apprunner_svc": "apprunner_svc",
    "eks_cluster": "eks_nodegroup",
    "static_site": "static",
}
#: ``workload.kind`` of a ``db`` workload, by its primary node's kind (#177 review: without it
#: M35/M36 never detect from real data). An RDS cluster is ``aurora`` or ``rds`` by its engine
#: (``db_fact_kind``): a Multi-AZ DB cluster's engine is ``mysql`` or ``postgres``.
DB_FACT_KIND: Mapping[str, str] = {"dynamodb_table": "dynamodb", "rds_instance": "rds"}


def db_fact_kind(primary_kind: str | None, engine: str | None = None) -> str | None:
    """``workload.kind`` of a ``db`` workload: ``dynamodb``, ``rds`` or ``aurora``; ``None``
    (unknown) for an RDS cluster whose engine wasn't read and for any other data store."""
    if primary_kind == "rds_cluster":
        if not engine:
            return None
        return "aurora" if engine.strip().lower().startswith("aurora") else "rds"
    return DB_FACT_KIND.get(primary_kind or "")


_FEATURE_FACTS = (
    "req_month",
    "rate_p50_m",
    "rate_p95_m",
    "rate_p99_m",
    "rate_max_m",
    "rate_mean_h",
    "rate_p99_h",
    "peak_to_mean_h",
    "peak_to_mean_m",
    "latency_avg_s",
    "latency_p95_s",
    "latency_p99_s",
    "latency_max_s",
    "diurnal_amplitude",
    "weekend_ratio",
    "zero_hour_share",
    "quiet_hour_share",
    "burst_cv_m",
    "ramp_5m_p99",
    "concurrency_mean",
    "concurrency_p99",
    "busy_share",
    "cpu_avg",
    "cpu_p95",
    "headroom_p95",
    "floor_util",
    "queue_age_max_s",
    "queue_depth_p95",
    "bytes_per_req_avg",
    "conn_lifetime_est_s",
    "trend_month_pct",
)
_STATIC_FACTS = (
    "vcpu",
    "memory_gib",
    "platform",
    "arch",
    "gpu_family",
    "nonroot_volumes",
    "single_instance",
    "in_asg",
    "ami_owner",
    "idle_timeout_s",
    "lb_scheme",
    "nlb_present",
    "apigw_websocket_on_bill",
    "region",
    "eks_version",
    "rds_proxy_attached",
)


@dataclass(frozen=True)
class History:
    """The hourly demand the Monte Carlo draws pick whole local days from (Task 16,
    ``draws.shared_draws``): up to the last 57 days of the stored series ending with the bill
    period, each hour's weekday flag and local hour of the day in the application's time zone,
    and ``month_start_how``, the UTC hour of the week of the drawn month's hour 0: local
    midnight of the first of the last 30 complete local days (plan Task 25). The simulator's
    hour-of-week floors line up with the drawn months through it."""

    demand_h: tuple[float | None, ...]
    weekday_h: tuple[bool, ...]
    local_hour: tuple[int, ...]
    month_start_how: int

    def __post_init__(self) -> None:
        if not len(self.demand_h) == len(self.weekday_h) == len(self.local_hour):
            raise ValueError("demand, weekday and local hour must be aligned hour by hour")


@dataclass(frozen=True)
class TrafficRange:
    """The 12-week traffic range of the break-even view (ADR-024 §4.5.1, "The 12-week traffic
    range"; ``traffic.traffic_range``): the quietest (``lo``) and the busiest (``hi``) week of 7
    consecutive whole local days among the last 84, as multiples of today's traffic month, over
    ``blocks`` such weeks from ``days`` days with a reading, in the window ``first_day`` to
    ``last_day``; ``from_day`` is the first whole day read in it (``None`` with none), from
    which the page counts the weeks the range covers (``traffic.weeks_covered``). ``lo`` and
    ``hi`` are ``None`` with a ``reason`` (``traffic.HISTORY``, ``traffic.BEHIND``,
    ``traffic.NO_TRAFFIC_TODAY``)."""

    lo: float | None
    hi: float | None
    days: int
    blocks: int
    first_day: date | None
    last_day: date | None
    reason: str | None = None
    from_day: date | None = None


def _finite(value: object) -> object:
    """A NaN or infinite number is unknown, never a value (S49; the expression language also
    reads it as UNKNOWN)."""
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value


@dataclass(frozen=True)
class DeployContext:
    """Everything one workload's decision reads (ADR-024 §4.1)."""

    workload: Workload
    features: Features
    static: StaticFacts
    calib: Calibration | None
    present: OptionConfig | CouldntCheck
    scaling_coverage: Coverage
    answers: Answers
    rates: RateCard
    catalogue: Catalogue
    moves: MoveCatalogue
    held: tuple[Held, ...]
    region: str
    day_rate_usd: Decimal | None
    #: Hourly demand over the last 30 complete days (720 points, ``None`` is a missing hour).
    demand_h: tuple[float | None, ...]
    #: Whether each hour of ``demand_h`` is on a weekday in the application's time zone.
    weekday_h: tuple[bool, ...]
    #: The workload's billed figures over the same 30 days (``bill.*`` facts and the gate).
    bill: Mapping[str, Decimal | bool]
    roundtrip_caps: Mapping[CapKey, Literal["medium", "low"] | None] = field(
        default_factory=lambda: dict(DEFAULT_ROUNDTRIP_CAPS)
    )
    #: Facts the job joined that have no field above (``workload.*``, ``scaling.*``, ``node.*``
    #: from the snapshot), by dotted name. ``None`` is unknown.
    extra_facts: Mapping[str, object] = field(default_factory=dict)
    #: The hour of the week (UTC, Monday 00:00 is 0) of ``demand_h``'s first hour, so an
    #: hour-of-week floor (M14) lines up with the demand (plan Task 19).
    start_how: int = 0
    #: What the shared draws read (plan Task 25); ``None`` reads ``demand_h`` in UTC.
    history: History | None = None
    #: The last 12 weeks' traffic against today's (PRD 3d-4); ``None``: not worked out.
    traffic_range: TrafficRange | None = None

    @property
    def month_how(self) -> int:
        """The UTC hour of the week of the shared draws' month hour 0 (``History``); without a
        history, the draws read ``demand_h`` from ``start_how``."""
        return self.history.month_start_how if self.history is not None else self.start_how

    def carries(self, h: Held, option_id: str, variant: str, family: str | None) -> bool:
        """``commitments.carries_over`` for this workload: an RDS reservation is compared with
        the database's engine and licence from the snapshot (``node.db_engine``,
        ``node.db_licence``; plan Task 25). Unknown is not a match (worst case)."""
        from cloudoptics.costmap.deploy.commitments import carries_over

        engine = self.extra_facts.get("node.db_engine")
        licence = self.extra_facts.get("node.db_licence")
        return carries_over(
            h,
            option_id,
            variant,
            family,
            self.region,
            engine=engine if isinstance(engine, str) else None,
            licence=licence if isinstance(licence, str) else None,
        )

    def facts(self, k: float = 1.0) -> dict[str, object]:
        """The dotted fact names of ``facts.yaml`` with their values; demand-driven profile facts
        are multiplied by ``k``. A fact we couldn't read is absent or ``None`` (UNKNOWN)."""
        out: dict[str, object] = {}
        for name in _FEATURE_FACTS:
            value = getattr(self.features, name, None)
            key = f"profile.{name}"
            if value is not None and key in DEMAND_FACTS:
                value = value * k
            out[key] = value
        out["profile.history_days"] = self.features.history_days
        out["profile.coverage_share"] = self.features.coverage_share
        for name in _STATIC_FACTS:
            out[f"node.{name}"] = getattr(self.static, name, None)
        if self.calib is not None:
            out.update(
                {
                    "calib.a": self.calib.a,
                    "calib.b": self.calib.b,
                    "calib.r2": self.calib.r2,
                    "calib.se_b": self.calib.se_b,
                }
            )
        out["workload.kind"] = FACT_KIND.get(self.workload.kind)
        if isinstance(self.present, OptionConfig) and self.present.unit is not None:
            out["workload.unit_vcpu"] = self.present.unit.vcpu
            out["workload.unit_memory_gib"] = self.present.unit.memory_gib
        out["bill.bill_cost"] = self.workload.month_cost_usd
        for key, amount in self.bill.items():
            out[f"bill.{key}"] = amount
        for name in ("live", "downtime", "sensitivity", "busiest"):
            out[f"answers.{name}"] = getattr(self.answers, name)
        out["answers.replaceable"] = self.answers.replaceable
        out["answers.first_request_delay"] = self.answers.first_request_delay
        out.update(self.extra_facts)
        out["k"] = k
        return {key: _finite(value) for key, value in out.items()}
