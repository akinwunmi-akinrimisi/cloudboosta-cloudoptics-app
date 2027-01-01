"""Stay and tune: M13-M23 against the tuned present (ADR-024 §5, §4.4; plan Task 19).

``evaluate_tune(ctx, shared, *, gate)`` evaluates the tune moves of one workload in
``TUNE_ORDER``. Each move is evaluated against the configuration the moves kept before it
produced (A7: a saving is never counted twice); ``tuned_present`` is the present with every kept
(``recommended``) move applied (T-present, §4.4), which re-platform options are compared with:
a configuration plus, per draw, the savings of kept moves it can't hold (``TunedPresent``).

**Per move, in this order**

1. ``detect`` (the move's predicate over ``DeployContext.facts()`` plus the derived facts below)
   is screening only: false leaves the move out; only the cost model makes a recommendation.
2. The gate (§4.3, review I14): unless it passed, every move except the bill-based ones
   (``BILL_BASED``: M19, M21, M22, M23) is ``listed`` with ``gate_failed``. M19 and M21 then keep
   their saving from the bill's quantities, never the simulated present.
3. A move needing the map role's scaling reads (``template:…``) on a connection whose coverage
   is not ``ok`` is ``couldnt_check`` "update Cloudoptics access to 2.3.0" (Review Focus 1).
4. A detect we couldn't decide is ``couldnt_check`` with the fix for the first fact it couldn't
   read (``vetoes.fix_key``; a bill fact reads ``bill``; M16's start time reads ``boot_time``).
5. A move that conflicts with a kept move (M16/M17) is ``listed`` with ``conflicts``.
6. Vetoes the move requires (M17: V-LOCAL-STATE, V-SPOT) go through the veto engine
   (``vetoes.vetoes_at`` on the Spot variant): ``blocked`` blocks, ``unknown_block`` is
   ``couldnt_check`` with its fix (question 5 unanswered gives ``answer_q5``), caveats add their
   "before you move" line and cap confidence (``vetoes.confidence_cap``, X20a).
7. Answers the move requires: missing ones make it ``couldnt_check`` (``answer_four`` or
   ``answer_q6``) unless ``safe_without_answers`` says otherwise: ``yes`` and ``forecast_only``
   go ahead; ``target_tracking_only`` (M20) applies target tracking but not the lower floor.
8. The saving, per draw, on the effective basis (§4.6) where a held commitment stops covering
   the changed usage; a term that cannot be priced is ``couldnt_price``.
9. Status: ``recommended`` when P10 > 0 and confidence is not low; else ``listed`` with
   ``costs_more``, ``no_saving``, ``saving_uncertain`` or ``low_confidence``. M15 (forecast
   first) and M13 on a group that already tracks a target are recommended without an amount.

**The moves** (§5; formulas are the P50 core, every price from the rate card):

- **M13** target tracking at ``TARGET_UTIL_DEFAULT`` (the IaC's ``TargetValue: 50``) instead of
  fixed, step or simple scaling.
- **M14** an hour-of-week floor: the 95th-percentile need of each hour of the week over the
  stored series (``demand_h``: 30 days, so 4-5 samples each), never below the two-AZ floor and
  never above today's floor. §5 means 8 weeks: below 8 weeks of stored hours, confidence is
  at most medium (#176 review I5).
- **M15** no amount until forecast-only has run 7 days within 20% mean absolute percentage
  error. The forecast is not read yet (``scaling.forecast_mape`` is never set), so M15 is
  recommended as the forecast-only step with no amount; confidence medium.
- **M16** the floor lowered to the M18 floor, minus the stopped pool's EBS (the root volume's
  GB, ``node.ebs_gb_per_instance``, at the gp3 rate). The start time is the launches' time
  (``scaling.boot_time_s``, ``asg_activities``), else the group's ``DefaultInstanceWarmup``
  (``scaling.default_warmup_s``; confidence low and a "before you move" line), else
  ``couldnt_check`` ``boot_time``. Elastic IPs are not read, so the pool's cost omits them.
- **M17** units above the On-Demand base (the two-AZ floor, as the IaC's
  ``OnDemandBaseCapacity``) priced at the Spot P50 of 30 days of history
  (``RateCard.spot_p50``; one figure per report, not drawn per draw). After M19 the Spot price
  is the Arm type's.
- **M18** the minimum lowered to the two-AZ floor (``simulate.floor_for``); not shown below 28
  days of history (#176 review).
- **M19** the same size of the Graviton family of the same series (below), or Fargate on
  ``arm64``. Gate passed: the simulated current configuration; else the bill's quantities.
- **M20** an ECS service: target tracking and, with answers, the two-AZ floor.
- **M21** provisioned concurrency off in quiet hours (Q-A6 "no" or "dont_know": schedule only)
  or, with "yes", also halved in the hours its utilisation peaked at most at half; the
  provisioned GB-s removed at the provisioned rate, the duration they served moved from the
  provisioned duration rate to the on-demand rate. Nothing when the bill shows provisioned
  concurrency and no provisioned duration: rule R16_lambda_provisioned_idle says remove it.
- **M22** extended-support cluster-hours x (extended - standard) rate.
- **M23** the Aurora cluster's quantities priced under the other storage configuration.

**The Graviton type (M19).** "The first position of the instance family indicates the series
... The third position indicates the options", and the options letter "g - AWS Graviton
processors" (https://docs.aws.amazon.com/ec2/latest/instancetypes/instance-type-names.html, read
22 Dec 2026). So the Arm counterpart of ``m5.large`` is an ``m<generation>g.large`` with the same
other options (the processor letters a, i and g aside), the same vCPUs and memory in the cached
Price List, priced in the Region; the same generation or newer wins over an older one when
there is one (``m7i`` to ``m7g``, not ``m6g``), then the cheapest (#176 review I4). The detect
reads ``price.arm_twin`` (a twin exists). From ``t2``: "T9g, T8i, T4g, T3a, and T3 instances
launch as ``unlimited`` by default"; "If the average CPU usage over a 24-hour period exceeds the
baseline, you incur charges for surplus credits." (https://docs.aws.amazon.com/AWSEC2/latest/
UserGuide/burstable-performance-instances-unlimited-mode.html, read 22 Dec 2026), so the card
says so before the move. Fargate on Arm needs Linux: "The
applications can only use the Linux operating system."
(https://docs.aws.amazon.com/AmazonECS/latest/developerguide/ecs-arm64.html, read 22 Dec 2026).

**AWS rules this module relies on** (read 22 Dec 2026):

- Warm pools (M16): "With stopped instances, you pay only for the volumes that you use and the
  Elastic IP addresses attached to the instances."; "Warm pools don't support Spot Instances
  within mixed instance groups." (so M16 and M17 conflict).
  https://docs.aws.amazon.com/autoscaling/ec2/userguide/ec2-auto-scaling-warm-pools.html
- Lambda provisioned concurrency (M21): "You pay for the amount of concurrency you configure,
  and for the period of time you configure it."; the period is "rounded up to the nearest five
  minutes" (https://aws.amazon.com/lambda/pricing/).
- EKS (M22, DC29): "A minor version is under standard support in Amazon EKS for the first 14
  months after it's released."; extended support lists 1.34, 1.33 and 1.32; "Clusters upgraded
  through in-place upgrade can be rolled back to the previous minor version within 7 days of the
  upgrade completing." (https://docs.aws.amazon.com/eks/latest/userguide/kubernetes-versions.html)
- Aurora (M23, DC30, DC23): "Aurora I/O-Optimized can reduce your costs when your I/O spending
  is 25% or more of your total Aurora database spending."; "You can switch from Aurora Standard
  to Aurora I/O-Optimized once every 30 days."; "You can switch from Aurora I/O-Optimized to
  Aurora Standard at any time."
  (https://docs.aws.amazon.com/AmazonRDS/latest/AuroraUserGuide/Aurora.Overview.StorageReliability.html).
  The pricing page's savings percentage stays a claim in ``m23.yaml``; no formula reads it.

**Held commitments (§4.6).** A reservation or Savings Plan that covers today's servers but not
the changed ones (M19 to another family; M17 to Spot, which nothing covers) loses, each day,
what it covered on this workload beyond the usage the move leaves as it is (M17's On-Demand
base stays covered), never more than the usage that moves, worst case with nothing else to
float to (#176 review B1). That is
``commitments.effective_cost`` over 30 days with no absorption and no other usage. The monthly
loss comes off the saving; the stranded total until the commitment ends is reported on its own
and never added to the one-off cost (X19).

**Money.** Draws are float64; ranges are quantised once (``draws.to_range``, S44). A bill-based
saving is one figure, so its P10, P50 and P90 are equal. One-off cost is effort x day rate plus
dual-run days x the changed configuration's daily cost; without a day rate it is the cash part
only and there is no payback (Q11).

Pure (S40): no AWS, database or model calls. Deterministic (S49).
"""

from __future__ import annotations

import math
import re
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import date, timedelta
from decimal import ROUND_HALF_EVEN, Decimal
from functools import cached_property, lru_cache
from typing import Any, Literal

import numpy as np

from cloudoptics.costmap.deploy import vetoes
from cloudoptics.costmap.deploy.commitments import (
    DAYS_PER_MONTH,
    Day,
    effective_cost,
)
from cloudoptics.costmap.deploy.draws import (
    N_DRAWS,
    PROFILE_OUTDATED_OVER_LIMIT,
    PROFILE_OUTDATED_STOPPED,
    QUANTILE_METHOD,
    ProfileOutdatedError,
    SharedDraws,
    option_draws,
    shared_draws,
    to_range,
)
from cloudoptics.costmap.deploy.gate import GateResult
from cloudoptics.costmap.deploy.joined import aurora_variant
from cloudoptics.costmap.deploy.payback import PaybackRange, cash_one_off, one_off, payback
from cloudoptics.costmap.deploy.simulate import (
    HOURS_PER_MONTH,
    TARGET_UTIL_DEFAULT,
    cost_vec,
    floor_for,
    instance_unit,
    needs_calibration,
    per_month,
    price,
    price_vector,
    simulate_vec,
    term_rate,
)
from cloudoptics.costmap.deploy.types import (
    HOURS_PER_WEEK,
    CouldntCheck,
    DeployContext,
    OptionConfig,
    Range,
    ScalingRule,
    UnitSize,
)
from cloudoptics.costmap.options.expr import UNKNOWN, Expr, compile_expr, fact_specs
from cloudoptics.costmap.options.rates import CouldntPrice
from cloudoptics.costmap.report.copy import (
    REASON_TEXT,
    TUNE_BEFORE,
    TUNE_REASON,
    VETO_FIX,
)

__all__ = [
    "BILL_BASED",
    "REASONS",
    "TUNE_ORDER",
    "MoveEval",
    "TunedPresent",
    "config_month",
    "draws_or_reason",
    "evaluate_tune",
    "reason_text",
    "scaling_facts",
    "tuned_present",
]

#: M19 before M17 on the same instances (§5).
TUNE_ORDER = ("M13", "M14", "M15", "M16", "M18", "M20", "M21", "M22", "M23", "M19", "M17")
#: Moves worked out from the bill, shown even when the gate fails (§4.3, review I14).
BILL_BASED = frozenset({"M19", "M21", "M22", "M23"})
#: The reason keys this module adds (``report/copy.py`` ``TUNE_REASON``).
REASONS: tuple[str, ...] = tuple(TUNE_REASON)
#: Days of history below which M18 is not shown (§5).
M18_MIN_HISTORY_DAYS = 28
#: M16's detect threshold is in the YAML (300 s); M21 "yes": the share of provisioned
#: concurrency left unused in an hour whose utilisation peaked at most at half (design
#: parameter, from M21's own detect: Maximum <= 0.5).
PC_UNUSED_IN_LOW_HOUR = 0.5
DAYS_PER_SERIES_MONTH = 30
#: M14's percentiles are meant over 8 weeks (§5); below that many stored hours it is medium.
M14_FULL_HOURS = 8 * HOURS_PER_WEEK
Status = Literal["recommended", "listed", "blocked", "couldnt_check", "couldnt_price"]
Confidence = Literal["high", "medium", "low"]
_ORDER: dict[str, int] = {"low": 0, "medium": 1, "high": 2}
_MICRO = Decimal("0.000001")
#: Facts the report job joins from the snapshot (plan Task 25), by the fix that clears an
#: unknown one (#176 review I3): a map refresh, the root volume's one while the servers run.
SNAPSHOT_FACTS: dict[str, str] = {
    "node.az_ids": "snapshot",
    "node.ebs_gb_per_instance": "volumes",
    "node.db_class": "snapshot",
    "node.db_engine": "snapshot",
}
_FAMILY = re.compile(r"^([a-z]+?)(\d+)([a-z-]*)\.(\S+)$")
_PROCESSOR = frozenset("aig")


@dataclass(frozen=True)
class MoveEval:
    """One tune move's outcome for one workload (plan Task 19). ``evidence`` holds fact ids.

    Beyond the plan's fields: ``stranded_usd`` (commitment left unused until it ends, reported
    on its own, X19) and ``saving_draws`` (per-draw savings for Task 25's per-draw totals; kept
    in memory only, never stored or hashed)."""

    move_id: str
    workload_id: str
    status: Status
    reason_key: str | None
    saving: Range | None
    one_off: Range | None
    payback: PaybackRange | None
    effort_days: tuple[float, float, float] | None
    confidence: Confidence | None
    evidence: tuple[str, ...]
    config_after: OptionConfig | None
    before_you_move: tuple[str, ...]
    stranded_usd: Decimal | None = None
    saving_draws: np.ndarray | None = field(default=None, compare=False, repr=False)


def reason_text(key: str) -> str:
    """The customer sentence for a reason key (``report/copy.py``), "" when it has none."""
    return TUNE_REASON.get(key) or REASON_TEXT.get(key) or VETO_FIX.get(key) or ""


def draws_or_reason(
    workload_id: str,
    demand: Sequence[float | None],
    weekday: Sequence[bool],
    local_hour: Sequence[int],
    calib: Any,
    eps_abs: float,
    *,
    running: bool,
    over_limit: bool,
    n: int = N_DRAWS,
) -> SharedDraws | CouldntCheck:
    """The workload's shared draws, or why the profile can't give them (Task 16 I4): a profile
    from before the HAC error is ``profile_outdated``; ``profile_outdated_stopped`` when the
    daily usage check is not running for the connection (``running`` false);
    ``profile_outdated_over_limit`` when the workload is stored over the profiling limit."""
    try:
        return shared_draws(
            workload_id, demand, weekday, calib, eps_abs, n, local_hour=list(local_hour)
        )
    except ProfileOutdatedError as exc:
        key = exc.reason_key
        if over_limit:
            key = PROFILE_OUTDATED_OVER_LIMIT
        elif not running:
            key = PROFILE_OUTDATED_STOPPED
        return CouldntCheck(key, REASON_TEXT[key])


# --- scaling facts from the map role's reads (for the report job, Task 25) ------------------


def _items(config: Mapping[str, Any] | None) -> list[Mapping[str, Any]]:
    if not config:
        return []
    items = config.get("items")
    if isinstance(items, list):
        return [i for i in items if isinstance(i, Mapping)]
    return [config]


def _boot_seconds(activities: Sequence[Mapping[str, Any]]) -> float | None:
    """The median launch-to-end time of the successful launches (``DescribeScalingActivities``,
    §5 M16), in seconds; ``None`` without one."""
    times: list[float] = []
    for a in activities:
        if a.get("StatusCode") != "Successful":
            continue
        if not str(a.get("Description") or "").startswith("Launching"):
            continue
        start, end = a.get("StartTime"), a.get("EndTime")
        if start is None or end is None:
            continue
        try:
            seconds = (end - start).total_seconds()
        except TypeError:
            continue
        if seconds > 0:
            times.append(seconds)
    return float(np.median(times)) if times else None


def scaling_facts(rows: Sequence[Any], kind: str) -> dict[str, object]:
    """The ``scaling.*`` facts of one workload from its primary node's ``map_scaling_config``
    rows (``source``, ``config``, ``coverage``). A source not read (coverage other than ``ok``)
    leaves its facts unknown. Task 25 passes the result in ``DeployContext.extra_facts``.

    ``DefaultInstanceWarmup``: "specify a value, in seconds, from 0 to 3600. After it's
    enabled, a value of -1 will turn this setting off." (https://docs.aws.amazon.com/autoscaling/
    ec2/userguide/enable-default-instance-warmup.html, read 22 Dec 2026): 0 is set but is no
    start time for M16."""
    ok = {r.source: r.config for r in rows if r.coverage == "ok"}
    out: dict[str, object] = {}
    policies = _items(ok.get("asg_policies")) + _items(ok.get("aas_policies"))
    if "asg_policies" in ok or "aas_policies" in ok:
        types = {str(p.get("PolicyType")) for p in policies}
        out["scaling.has_target_tracking"] = "TargetTrackingScaling" in types
        out["scaling.has_step_or_simple"] = bool(types & {"StepScaling", "SimpleScaling"})
        out["scaling.has_predictive"] = "PredictiveScaling" in types
    if "asg_scheduled" in ok or "aas_scheduled" in ok:
        out["scaling.has_schedule"] = bool(
            _items(ok.get("asg_scheduled")) + _items(ok.get("aas_scheduled"))
        )
    group = ok.get("asg")
    if kind == "asg" and group:
        warmup = group.get("DefaultInstanceWarmup")
        out["scaling.warmup_configured"] = isinstance(warmup, int | float) and warmup >= 0
        out["scaling.default_warmup_s"] = (
            float(warmup) if isinstance(warmup, int | float) and warmup > 0 else None
        )
        out["scaling.has_mixed_instances"] = bool(group.get("MixedInstancesPolicy"))
        out["scaling.has_warm_pool"] = bool(group.get("WarmPoolConfiguration"))
        out["scaling.min_capacity"] = group.get("MinSize")
        out["scaling.instances"] = len(group.get("Instances") or [])
        dist = (group.get("MixedInstancesPolicy") or {}).get("InstancesDistribution") or {}
        if "OnDemandBaseCapacity" in dist:
            out["scaling.ondemand_base"] = dist["OnDemandBaseCapacity"]
    if kind == "asg" and "asg_activities" in ok:
        out["scaling.boot_time_s"] = _boot_seconds(_items(ok.get("asg_activities")))
    if kind == "ecs_service" and "aas_targets" in ok:
        targets = _items(ok.get("aas_targets"))
        out["scaling.has_scalable_target"] = bool(targets)
        out["scaling.desired_fixed"] = not targets
        if targets:
            out["scaling.min_capacity"] = targets[0].get("MinCapacity")
    return out


# --- evaluation ------------------------------------------------------------------------------


@lru_cache(maxsize=256)
def _compiled(src: str) -> Expr:
    return compile_expr(src, frozenset(fact_specs()))


def _lower(a: Confidence, b: str | None) -> Confidence:
    if b is None:
        return a
    return a if _ORDER[a] <= _ORDER[b] else b  # type: ignore[return-value]


def _q(x: Decimal) -> Decimal:
    return x.quantize(_MICRO, rounding=ROUND_HALF_EVEN)


def _point(value: Decimal) -> Range:
    v = _q(value)
    return Range(v, v, v)


def _price_reason(cp: CouldntPrice) -> str:
    if cp.reason == "stale":
        return "price_stale"
    if cp.reason in ("many_skus", "tiered"):
        return "price_ambiguous"
    if cp.reason == "edge_location":
        return "edge_location"
    return "price_not_cached"


def _dec(value: object) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        out = Decimal(str(value))
    except ArithmeticError:
        return None
    return out if out.is_finite() else None


@dataclass
class _Outcome:
    """What a move's own rule worked out (before status, one-off and payback)."""

    saving: np.ndarray | None = None  # per draw, or None for "no amount"
    after_month: np.ndarray | None = None  # the changed configuration's month, per draw
    config_after: OptionConfig | None = None
    lines: list[str] = field(default_factory=list)
    caps: list[str | None] = field(default_factory=list)
    reason: str | None = None  # a reason shown with an amount-less recommendation
    stranded: Decimal | None = None
    evidence: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class _Stop:
    status: Status
    reason_key: str


class _Run:
    """One workload's evaluation state: the current (tuned so far) configuration."""

    def __init__(
        self, ctx: DeployContext, shared: SharedDraws | CouldntCheck, gate: GateResult
    ) -> None:
        self.ctx = ctx
        self.shared = shared
        self.gate = gate
        self.current: OptionConfig | CouldntCheck = ctx.present
        self.kept: set[str] = set()
        self.n = shared.months.shape[0] if isinstance(shared, SharedDraws) else N_DRAWS
        self.two_az = floor_for(ctx.answers)
        self._twins: dict[OptionConfig, OptionConfig | None] = {}

    # facts ---------------------------------------------------------------------------------

    def facts(self) -> dict[str, object]:
        f = self.ctx.facts()
        if f.get("scaling.two_az_floor") is None:
            f["scaling.two_az_floor"] = self.two_az
        if f.get("scaling.ondemand_base") is None:
            f["scaling.ondemand_base"] = self.two_az  # M17's proposal: the two-AZ base
        if f.get("bill.extended_support_hours") is None and f.get("bill.read") is True:
            # A bill that was read is read whole: a usage type absent from it is none (M22).
            # Not read yet, it stays unknown (#176 review I2).
            f["bill.extended_support_hours"] = Decimal(0)
        if f.get("scaling.boot_time_s") is None and f.get("scaling.default_warmup_s"):
            f["scaling.boot_time_s"] = f["scaling.default_warmup_s"]
            f["_boot_fallback"] = True
        cur = self.current
        if isinstance(cur, OptionConfig) and f.get("scaling.min_above_m18_floor") is None:
            f["scaling.min_above_m18_floor"] = cur.min_units > self.two_az
        cfg = self.priced()
        if cfg is not None:
            f["price.arm_twin"] = self._arm(cfg) is not None
        else:  # no configuration to find a twin for: unknown, with the present's reason
            f["price.arm_twin"] = None
            if isinstance(self.current, CouldntCheck):
                f["_present_reason"] = _present_key(self.current)
        return f

    def priced(self) -> OptionConfig | None:
        """The configuration bill quantities are priced on: the current one, else (a present we
        couldn't build, such as unread scaling settings) the snapshot's (``snapshot``)."""
        if isinstance(self.current, OptionConfig):
            return self.current
        return self.snapshot

    @cached_property
    def snapshot(self) -> OptionConfig | None:
        """The workload's servers as the snapshot shows them, for pricing bill quantities only
        (M19 on an old template, #176 review minor): an Auto Scaling group's instance type
        (``node.instance_type``) On-Demand, or an x86 Fargate service. ``None`` otherwise."""
        f = self.ctx.facts()
        kind = f.get("workload.kind")
        if kind == "asg":
            itype = f.get("node.instance_type")
            if not isinstance(itype, str) or not itype:
                return None
            unit = instance_unit(self.ctx.rates, self.ctx.region, itype)
            if unit is None:
                return None
            context: tuple[tuple[str, str], ...] = (
                ("$instance_type", itype),
                ("$operating_system", "Linux"),
            )
            return _bare("ec2_on_demand", "on_demand", unit, context)
        if kind == "ecs_service" and f.get("workload.launch_type") == "fargate":
            bare = _bare("ecs_fargate", "x86_64", UnitSize(0.0, 0.0, "fargate"), ())
            platform = f.get("node.platform")
            return replace(bare, platform=platform if isinstance(platform, str) else None)
        return None

    # pricing -------------------------------------------------------------------------------

    def _option(self, cfg: OptionConfig) -> Any:
        return self.ctx.catalogue.options[cfg.option_id]

    def month(self, cfg: OptionConfig) -> np.ndarray | CouldntCheck | CouldntPrice:
        """The configuration's month per draw (list basis, x (1 + ε))."""
        shared = self.shared
        if not isinstance(shared, SharedDraws):
            return shared
        if needs_calibration(cfg) and self.ctx.calib is None:
            return CouldntCheck("not_enough_traffic", TUNE_REASON["not_enough_traffic"])
        od = option_draws(
            self.ctx.workload.workload_id, "tune", (0.0, 0.0, 0.0), (0.0, 0.0), self.n
        )
        q = simulate_vec(
            cfg, shared.months, self.ctx.calib, shared.b, 1.0, od, start_how=self.ctx.month_how
        )
        pv = price_vector(
            self._option(cfg),
            cfg.variant,
            self.ctx.region,
            self.ctx.rates,
            drivers=q.keys(),
            context=cfg.context,
            platform=cfg.platform,
        )
        if isinstance(pv, CouldntPrice):
            return pv
        # A 730-hour month, as the bill-based moves count one (fix round 1, 5).
        return per_month(cost_vec(q, pv, shared.eps), shared.months.shape[1])

    def rate(
        self, option_id: str, driver: str, variant: str, context: Mapping[str, str] | None = None
    ) -> Decimal | CouldntPrice:
        option = self.ctx.catalogue.options[option_id]
        term = next((t for t in option.cost if t.driver == driver), None)
        if term is None:
            return CouldntPrice("no_sku", f"{option_id} has no {driver}")
        return term_rate(term, self.ctx.region, variant, self.ctx.rates, context)

    # Graviton --------------------------------------------------------------------------------

    def _arm(self, cur: OptionConfig) -> OptionConfig | None:
        """``cur`` on Arm (module docstring), or ``None``; worked out once per configuration
        (``facts`` asks for it before every move)."""
        if cur not in self._twins:
            self._twins[cur] = self._find_arm(cur)
        return self._twins[cur]

    def _find_arm(self, cur: OptionConfig) -> OptionConfig | None:
        if cur.unit is None:
            return None
        if cur.option_id == "ecs_fargate":
            if cur.variant != "x86_64":
                return None
            arm = replace(cur, variant="arm64")
            for driver in ("vcpu_seconds", "mem_gb_seconds"):
                if isinstance(self.rate("ecs_fargate", driver, "arm64"), CouldntPrice):
                    return None
            return arm
        if cur.option_id != "ec2_on_demand":
            return None
        itype = cur.context.get("$instance_type", "")
        m = _FAMILY.match(itype.lower())
        if m is None or "g" in m[3]:
            return None
        series, generation, rest, size = m[1], int(m[2]), set(m[3]) - _PROCESSOR, m[4]
        rows = self.ctx.rates.service_rows("AmazonEC2", self.ctx.region)
        if isinstance(rows, CouldntPrice):
            return None
        # (older generation, $/h, name): the same Graviton generation or newer wins over an
        # older one (m7i maps to m7g, not m6g), then the cheapest (#176 review I4).
        best: tuple[bool, Decimal, str] | None = None
        for name in sorted({r.attrs.get("instanceType", "") for r in rows}):
            c = _FAMILY.match(name.lower())
            if c is None or c[1] != series or c[4] != size or "g" not in c[3]:
                continue
            if set(c[3]) - _PROCESSOR != rest:
                continue
            unit = instance_unit(self.ctx.rates, self.ctx.region, name)
            if unit is None or (unit.vcpu, unit.memory_gib) != (cur.unit.vcpu, cur.unit.memory_gib):
                continue
            usd = self.rate(
                "ec2_on_demand",
                "instance_hours",
                cur.variant,
                {**cur.context, "$instance_type": name},
            )
            if isinstance(usd, CouldntPrice):
                continue
            key = (int(c[2]) < generation, usd, name)
            if best is None or key < best:
                best = key
        if best is None:
            return None
        twin = best[2]
        context = tuple((k, twin if k == "$instance_type" else v) for k, v in cur.price_context)
        unit = replace(cur.unit, label=twin)
        return replace(cur, price_context=context, unit=unit)

    # commitments -----------------------------------------------------------------------------

    def lost(
        self,
        after_option: str,
        after_variant: str,
        after_family: str | None,
        moved_month: float,
        kept_month: float = 0.0,
        before: OptionConfig | None = None,
    ) -> tuple[float, Decimal | None, list[str]]:
        """The monthly loss and stranded total of commitments that cover today's usage but
        not the changed one (module docstring), with their "before you move" lines.

        ``kept_month`` is the usage the move leaves as it is (M17: the On-Demand base), which
        the commitments still cover first, so only what they cover beyond it can be freed, and
        never more than the usage that moves: freed = min(covered - kept, moved), at least 0
        (#176 review B1)."""
        cur = before or self.current
        if not isinstance(cur, OptionConfig):
            return 0.0, None, []
        before_family = cur.context.get("$instance_type")
        today = self.ctx.rates.today
        held = [
            h
            for h in self.ctx.held
            if h.ends_at.date() > today
            and self.ctx.carries(h, cur.option_id, cur.variant, before_family)
            and not self.ctx.carries(h, after_option, after_variant, after_family)
        ]
        if not held:
            return 0.0, None, []
        covered = _dec(self.ctx.bill.get("commitment_covered_usd"))
        if covered is None:  # worst case: the commitments cover all they can
            covered = sum((h.hourly_usd * 24 * DAYS_PER_MONTH for h in held), Decimal(0))
        moved = Decimal(repr(max(moved_month, 0.0)))
        cap = min(covered - Decimal(repr(max(kept_month, 0.0))), moved)
        if cap <= 0:
            return 0.0, None, []
        cap_daily = cap / DAYS_PER_MONTH
        days: list[Day] = []
        for h in sorted(held, key=lambda x: x.commitment_id):
            freed = min(h.hourly_usd * 24, cap_daily)
            cap_daily -= freed
            days += [
                Day(freed, Decimal(0), Decimal(0), h.commitment_id, today - timedelta(days=i + 1))
                for i in range(DAYS_PER_SERIES_MONTH)
            ]
        eff = effective_cost(
            Decimal(0), Decimal(0), Decimal(0), held, days, today, None, carried=()
        )
        ends = min(h.ends_at.date() for h in held)
        lines = [TUNE_BEFORE["commitment"].format(ends=_day(ends))]
        if self.ctx.bill.get("commitment_covered_usd") is None:
            lines.append(TUNE_BEFORE["commitment_unknown"])
        return float(eff.lost_month_usd), eff.stranded_usd, lines


def _bare(
    option_id: str, variant: str, unit: UnitSize, context: tuple[tuple[str, str], ...]
) -> OptionConfig:
    """A configuration for pricing bill quantities only: no floors or scaling."""
    return OptionConfig(
        option_id=option_id,
        variant=variant,
        unit=unit,
        floor_how=(0,) * HOURS_PER_WEEK,
        ceiling=0,
        rule=ScalingRule("fixed", None, 0),
        min_units=0,
        mem_gb=None,
        provisioned_concurrency=0,
        front_door="none",
        price_context=context,
        platform="linux",
    )


def _present_key(cur: CouldntCheck) -> str:
    return "scaling" if cur.reason_key == "scaling_settings" else cur.reason_key


def _day(d: date) -> str:
    return f"{d.day} {d.strftime('%b %Y')}"


def _saving(before: np.ndarray, after: np.ndarray) -> np.ndarray:
    out: np.ndarray = before - after
    return out


# --- the moves ---------------------------------------------------------------------------------


def _with_floor(cfg: OptionConfig, floor: int) -> OptionConfig:
    """``cfg`` with its floors lowered to ``floor`` (never raised)."""
    return replace(
        cfg,
        floor_how=tuple(min(f, floor) for f in cfg.floor_how),
        min_units=min(cfg.min_units, floor),
    )


def _simulated(run: _Run, before: OptionConfig, after: OptionConfig) -> _Outcome | _Stop:
    a = run.month(before)
    b = run.month(after)
    for got in (a, b):
        if isinstance(got, CouldntCheck):
            return _Stop("couldnt_check", got.reason_key)
        if isinstance(got, CouldntPrice):
            return _Stop("couldnt_price", _price_reason(got))
    assert isinstance(a, np.ndarray) and isinstance(b, np.ndarray)
    return _Outcome(saving=_saving(a, b), after_month=b, config_after=after)


def _current(run: _Run) -> OptionConfig | _Stop:
    cur = run.current
    if isinstance(cur, CouldntCheck):
        key = "scaling" if cur.reason_key == "scaling_settings" else cur.reason_key
        return _Stop("couldnt_check", key)
    if not isinstance(run.shared, SharedDraws):
        return _Stop("couldnt_check", run.shared.reason_key)
    return cur


def _m13(run: _Run, f: Mapping[str, object], partial: bool) -> _Outcome | _Stop:
    cur = _current(run)
    if isinstance(cur, _Stop):
        return cur
    if cur.rule.kind == "target_tracking":
        return _Outcome(config_after=cur, reason="warmup_only")
    after = replace(cur, rule=ScalingRule("target_tracking", TARGET_UTIL_DEFAULT, None))
    return _simulated(run, cur, after)


def _m14(run: _Run, f: Mapping[str, object], partial: bool) -> _Outcome | _Stop:
    cur = _current(run)
    if isinstance(cur, _Stop):
        return cur
    calib = run.ctx.calib
    if cur.unit is None or calib is None:
        return _Stop("couldnt_check", "not_enough_traffic")
    target = cur.rule.target_util or TARGET_UTIL_DEFAULT
    per_unit = cur.unit.vcpu * target * 3600.0
    by_how: dict[int, list[float]] = {}
    for i, r in enumerate(run.ctx.demand_h):
        need = math.ceil(max(calib.a + calib.b * (r or 0.0), 0.0) / per_unit - 1e-9)
        by_how.setdefault((run.ctx.start_how + i) % HOURS_PER_WEEK, []).append(float(need))
    floors = []
    for h, f_now in enumerate(cur.floor_how):
        seen = by_how.get(h)
        if not seen:
            floors.append(f_now)
            continue
        p95 = float(np.quantile(np.asarray(seen), 0.95, method=QUANTILE_METHOD))
        floors.append(min(f_now, max(run.two_az, math.ceil(p95 - 1e-9))))
    after = replace(cur, floor_how=tuple(floors), min_units=min(cur.min_units, run.two_az))
    got = _simulated(run, cur, after)
    if isinstance(got, _Outcome) and len(run.ctx.demand_h) < M14_FULL_HOURS:
        got.caps.append("medium")  # fewer than 8 weeks behind the percentiles (#176 review I5)
    return got


def _m15(run: _Run, f: Mapping[str, object], partial: bool) -> _Outcome | _Stop:
    cur = _current(run)
    if isinstance(cur, _Stop):
        return cur
    return _Outcome(config_after=cur, reason="forecast_first")


def _m16(run: _Run, f: Mapping[str, object], partial: bool) -> _Outcome | _Stop:
    cur = _current(run)
    if isinstance(cur, _Stop):
        return cur
    gb = f.get("node.ebs_gb_per_instance")
    if not isinstance(gb, int | float) or isinstance(gb, bool):
        return _Stop("couldnt_check", SNAPSHOT_FACTS["node.ebs_gb_per_instance"])
    after = _with_floor(cur, run.two_az)
    got = _simulated(run, cur, after)
    if isinstance(got, _Stop):
        return got
    gp3 = run.rate("ec2_on_demand", "ebs_gb_months", cur.variant, cur.context)
    if isinstance(gp3, CouldntPrice):
        return _Stop("couldnt_price", _price_reason(gp3))
    assert isinstance(run.shared, SharedDraws) and got.saving is not None
    pool = (cur.min_units - after.min_units) * float(gb) * float(gp3)  # GB-months, a month
    got.saving = got.saving - pool * (1.0 + run.shared.eps)
    if f.get("_boot_fallback"):
        got.caps.append("low")
        got.lines.append(TUNE_BEFORE["warmup_fallback"])
    return got


def _m17(run: _Run, f: Mapping[str, object], partial: bool) -> _Outcome | _Stop:
    cur = _current(run)
    if isinstance(cur, _Stop):
        return cur
    if cur.option_id != "ec2_on_demand":
        return _Stop("couldnt_check", "not_modelled")
    shared = run.shared
    assert isinstance(shared, SharedDraws)
    if needs_calibration(cur) and run.ctx.calib is None:
        return _Stop("couldnt_check", "not_enough_traffic")
    od = option_draws(run.ctx.workload.workload_id, "tune", (0.0, 0.0, 0.0), (0.0, 0.0), run.n)
    q = simulate_vec(
        cur, shared.months, run.ctx.calib, shared.b, 1.0, od, start_how=run.ctx.month_how
    )
    hours = shared.months.shape[1]
    base = run.two_az
    spot_hours = np.maximum(q["instance_hours"] - base * hours, 0.0)
    az_ids = f.get("node.az_ids")
    if not isinstance(az_ids, str) or not az_ids:
        return _Stop("couldnt_check", SNAPSHOT_FACTS["node.az_ids"])
    od_rate = run.rate("ec2_on_demand", "instance_hours", cur.variant, cur.context)
    os_name = cur.context.get("$operating_system", "Linux")
    spot_ctx = {
        **cur.context,
        # Spot history names the platform "Linux/UNIX" (DescribeSpotPriceHistory).
        "$operating_system": "Linux/UNIX" if os_name.lower() == "linux" else os_name,
        "az_ids": az_ids,
    }
    spot_rate = run.rate("ec2_on_demand", "spot_instance_hours", "spot", spot_ctx)
    for r in (od_rate, spot_rate):
        if isinstance(r, CouldntPrice):
            return _Stop("couldnt_price", _price_reason(r))
    assert isinstance(od_rate, Decimal) and isinstance(spot_rate, Decimal)
    saving = per_month(spot_hours * (float(od_rate) - float(spot_rate)) * (1.0 + shared.eps), hours)
    moved = float(np.median(per_month(spot_hours, hours))) * float(od_rate)  # 730-h month
    kept = base * HOURS_PER_MONTH * float(od_rate)  # the On-Demand base stays covered
    lost, stranded, lines = run.lost(
        "ec2_on_demand", "spot", cur.context.get("$instance_type"), moved, kept
    )
    before = per_month(q["instance_hours"] * float(od_rate) * (1.0 + shared.eps), hours)
    out = _Outcome(
        saving=saving - lost,
        after_month=before - saving,
        config_after=cur,
        stranded=stranded,
        lines=[TUNE_BEFORE["spot_base"], *lines],
    )
    if lost:
        out.caps.append("medium")
    return out


def _m18(run: _Run, f: Mapping[str, object], partial: bool) -> _Outcome | _Stop:
    cur = _current(run)
    if isinstance(cur, _Stop):
        return cur
    return _simulated(run, cur, _with_floor(cur, run.two_az))


def _m19(run: _Run, f: Mapping[str, object], partial: bool) -> _Outcome | _Stop:
    cur = run.priced()
    if cur is None:
        assert isinstance(run.current, CouldntCheck)
        return _Stop("couldnt_check", _present_key(run.current))
    simulated = isinstance(run.current, OptionConfig)
    arm = run._arm(cur)
    if arm is None:
        return _Stop("couldnt_price", "price_not_cached")
    family = arm.context.get("$instance_type")
    lines = [TUNE_BEFORE["graviton_test"]]
    before_type = (cur.context.get("$instance_type") or "").lower()
    if before_type.startswith("t2.") and (family or "").lower().startswith("t4g."):
        lines.append(TUNE_BEFORE["t4g_unlimited"])
    if simulated and run.gate.status == "pass" and isinstance(run.shared, SharedDraws):
        got = _simulated(run, cur, arm)
        if isinstance(got, _Stop):
            return got
        assert got.saving is not None and got.after_month is not None
        moved = float(np.median(got.after_month + got.saving))
    else:
        option = run._option(cur)
        q: dict[str, float] = {}
        for term in option.cost:
            qty = _dec(run.ctx.bill.get(f"qty:{term.driver}"))
            if qty is not None:
                q[term.driver] = float(qty)
        if not q:
            return _Stop("couldnt_check", "bill")
        ctx = run.ctx
        before = price(
            q,
            option,
            cur.variant,
            ctx.region,
            ctx.rates,
            context=cur.context,
            platform=cur.platform,
        )
        after = price(
            q,
            option,
            arm.variant,
            ctx.region,
            ctx.rates,
            context=arm.context,
            platform=arm.platform,
        )
        for p in (before, after):
            if isinstance(p, CouldntPrice):
                return _Stop("couldnt_price", _price_reason(p))
        assert isinstance(before, Decimal) and isinstance(after, Decimal)
        got = _Outcome(
            saving=np.full(run.n, float(_q(before - after))),
            after_month=np.full(run.n, float(after)),
            config_after=arm,
            evidence=["F-bill-quantities"],
        )
        moved = float(before)
    lost, stranded, more = run.lost(arm.option_id, arm.variant, family, moved, before=cur)
    assert got.saving is not None
    got.saving = got.saving - lost
    got.stranded = stranded
    got.lines = lines + more
    return got


def _m20(run: _Run, f: Mapping[str, object], partial: bool) -> _Outcome | _Stop:
    cur = _current(run)
    if isinstance(cur, _Stop):
        return cur
    ceiling = max(cur.ceiling, cur.rule.fixed_units or 0)
    after = replace(
        cur, rule=ScalingRule("target_tracking", TARGET_UTIL_DEFAULT, None), ceiling=ceiling
    )
    if not partial:
        after = _with_floor(after, run.two_az)
    return _simulated(run, cur, after)


def _bill_qty(run: _Run, *drivers: str) -> dict[str, Decimal] | _Stop:
    out: dict[str, Decimal] = {}
    for d in drivers:
        qty = _dec(run.ctx.bill.get(f"qty:{d}"))
        if qty is None:
            return _Stop("couldnt_check", "bill")
        out[d] = qty
    return out


def _m21(run: _Run, f: Mapping[str, object], partial: bool) -> _Outcome | _Stop | None:
    q = _bill_qty(run, "provisioned_gb_seconds", "provisioned_duration_gb_seconds")
    if isinstance(q, _Stop):
        return q
    if q["provisioned_duration_gb_seconds"] <= 0 < q["provisioned_gb_seconds"]:
        # Provisioned concurrency that served no request: removing it is rule
        # R16_lambda_provisioned_idle's advice (ADR-031); scheduling it would contradict it.
        return None
    quiet = f.get("profile.quiet_hour_share")
    if not isinstance(quiet, int | float):
        return _Stop("couldnt_check", vetoes.fix_key("profile.quiet_hour_share", f))
    share = float(quiet)
    if run.ctx.answers.first_request_delay == "yes":
        low = f.get("profile.pc_low_util_hour_share")
        if isinstance(low, int | float):
            share = max(share, PC_UNUSED_IN_LOW_HOUR * float(low))
    share = min(max(share, 0.0), 1.0)
    variant = "arm64" if run.ctx.static.arch == "arm64" else "x86_64"
    rates = [
        run.rate("lambda_event", d, variant)
        for d in ("provisioned_gb_seconds", "provisioned_duration_gb_seconds", "gb_seconds")
    ]
    for r in rates:
        if isinstance(r, CouldntPrice):
            return _Stop("couldnt_price", _price_reason(r))
    pc, pc_dur, on_demand = (r for r in rates if isinstance(r, Decimal))
    s = Decimal(repr(share))
    removed = q["provisioned_gb_seconds"] * s
    moved = q["provisioned_duration_gb_seconds"] * s
    saving = removed * pc + moved * pc_dur - moved * on_demand
    return _Outcome(
        saving=np.full(run.n, float(_q(saving))),
        after_month=np.zeros(run.n),
        config_after=None,
        lines=[TUNE_BEFORE["bill_figure"]],
        evidence=["F-bill-quantities"],
    )


def _m22(run: _Run, f: Mapping[str, object], partial: bool) -> _Outcome | _Stop:
    hours = _dec(run.ctx.bill.get("extended_support_hours"))
    if hours is None:
        return _Stop("couldnt_check", "bill")
    ext = run.rate("eks_control_plane", "extended_cluster_hours", "extended")
    std = run.rate("eks_control_plane", "standard_cluster_hours", "standard")
    for r in (ext, std):
        if isinstance(r, CouldntPrice):
            return _Stop("couldnt_price", _price_reason(r))
    assert isinstance(ext, Decimal) and isinstance(std, Decimal)
    return _Outcome(
        saving=np.full(run.n, float(_q(hours * (ext - std)))),
        after_month=np.full(run.n, float(hours * std)),
        lines=[TUNE_BEFORE["eks_upgrade"]],
        evidence=["F-bill-quantities"],
    )


def _m23(run: _Run, f: Mapping[str, object], partial: bool) -> _Outcome | _Stop | None:
    # The switch is priced on one instance class's hours (review #262 B1): a bill of several
    # classes, or of Serverless capacity, is couldn't check, never one class's price for all.
    # Checked before the quantities (RN1): a Serverless-only bill has no instance hours, and
    # "fills in at the next daily cost update" would never come true.
    mixed = f.get("bill.aurora_mixed")
    if mixed is True:
        return _Stop("couldnt_check", "aurora_mixed")
    # AWS charges no I/O on I/O-Optimized storage, so such a bill has no I/O line to price
    # Standard storage with; that too is for good, not for the next update (RN1).
    if (
        f.get("bill.aurora_io_optimized") is True
        and _dec(run.ctx.bill.get("qty:io_requests")) is None
    ):
        return _Stop("couldnt_check", "aurora_io_not_billed")
    q = _bill_qty(run, "instance_hours", "storage_gb_months", "io_requests")
    if isinstance(q, _Stop):
        return q
    if mixed is not False:
        return _Stop("couldnt_check", "bill")
    db_class = f.get("node.db_class")
    if not isinstance(db_class, str) or not db_class:
        return _Stop("couldnt_check", SNAPSHOT_FACTS["node.db_class"])
    standard = aurora_variant(f.get("node.db_engine"), "standard")
    optimized = aurora_variant(f.get("node.db_engine"), "io_optimized")
    if standard is None or optimized is None:  # each engine has its own instance price
        return _Stop("couldnt_check", SNAPSHOT_FACTS["node.db_engine"])
    option = run.ctx.catalogue.options["aurora_provisioned"]
    context = {"$db_class": db_class}
    qf = {k: float(v) for k, v in q.items()}
    std = price(qf, option, standard, run.ctx.region, run.ctx.rates, context=context)
    no_io = {k: v for k, v in qf.items() if k != "io_requests"}  # I/O-Optimized: no I/O charge
    io = price(no_io, option, optimized, run.ctx.region, run.ctx.rates, context=context)
    for p in (std, io):
        if isinstance(p, CouldntPrice):
            return _Stop("couldnt_price", _price_reason(p))
    assert isinstance(std, Decimal) and isinstance(io, Decimal)
    on_io = f.get("bill.aurora_io_optimized") is True
    saving, after, line = (
        (io - std, std, "aurora_to_standard") if on_io else (std - io, io, "aurora_to_io")
    )
    if on_io and saving <= 0:
        return None  # already on the cheaper storage: nothing to show (#176 review)
    return _Outcome(
        saving=np.full(run.n, float(_q(saving))),
        after_month=np.full(run.n, float(after)),
        lines=[TUNE_BEFORE[line]],
        evidence=["F-bill-quantities"],
    )


_RULES = {
    "M13": _m13,
    "M14": _m14,
    "M15": _m15,
    "M16": _m16,
    "M17": _m17,
    "M18": _m18,
    "M19": _m19,
    "M20": _m20,
    "M21": _m21,
    "M22": _m22,
    "M23": _m23,
}


def _unknown_reason(move_id: str, expr: Expr, f: Mapping[str, object]) -> str:
    names = sorted(n for n in expr.names if f.get(n) is None or f.get(n) is UNKNOWN)
    if move_id == "M16" and "scaling.boot_time_s" in names:
        return "boot_time"
    for name in names:
        if name == "price.arm_twin" and isinstance(f.get("_present_reason"), str):
            return str(f["_present_reason"])
        if name in SNAPSHOT_FACTS:
            return SNAPSHOT_FACTS[name]
        if name.startswith("bill."):
            return "bill"
        try:
            return vetoes.fix_key(name, f)
        except KeyError:
            continue
    return "snapshot"


def _confidence(move: Any, f: Mapping[str, object], caps: Sequence[str | None]) -> Confidence:
    level: Confidence = "high"
    for rule in move.confidence_rules:
        got = _compiled(rule.when).eval(f)
        if got is True or got is UNKNOWN:
            level = _lower(level, rule.cap)
    for cap in caps:
        level = _lower(level, cap)
    return level


def _effort(move: Any) -> tuple[float, float, float] | None:
    if move.effort_days is None:
        return None
    lo, mode, hi = move.effort_days
    return (float(lo), float(mode), float(hi))


def _stopped(run: _Run, move: Any, status: Status, key: str, lines: Sequence[str] = ()) -> MoveEval:
    return MoveEval(
        move_id=move.id,
        workload_id=run.ctx.workload.workload_id,
        status=status,
        reason_key=key,
        saving=None,
        one_off=None,
        payback=None,
        effort_days=_effort(move),
        confidence=None,
        evidence=(),
        config_after=None,
        before_you_move=tuple(lines),
    )


def _one(run: _Run, move_id: str) -> MoveEval | None:
    ctx = run.ctx
    move = ctx.moves.moves[move_id]
    f = run.facts()
    expr = _compiled(move.detect)
    detected = expr.eval(f)
    if detected is False:
        return None
    if move_id == "M18" and ctx.features.history_days < M18_MIN_HISTORY_DAYS:
        return None  # not shown below 28 days, whatever else holds (§5; #176 review)
    if run.gate.status != "pass" and move_id not in BILL_BASED:
        return _stopped(run, move, "listed", "gate_failed")
    needs_template = any(r.startswith("template:") for r in move.requires)
    if needs_template and ctx.scaling_coverage != "ok":
        return _stopped(run, move, "couldnt_check", "scaling")
    if detected is not True:
        return _stopped(run, move, "couldnt_check", _unknown_reason(move_id, expr, f))
    if set(move.conflicts_with) & run.kept:
        return _stopped(run, move, "listed", "conflicts")

    caps: list[str | None] = []
    lines: list[str] = []
    veto_ids = [r for r in move.requires if r.startswith("V-")]
    if veto_ids:
        hits = [
            h
            for h in vetoes.vetoes_at("ec2_on_demand", "spot", f, ctx.catalogue)
            if h.veto_id in veto_ids
        ]
        blocked = [h for h in hits if h.outcome == "blocked"]
        if blocked:
            return _stopped(run, move, "blocked", blocked[0].veto_id)
        unknown = [h for h in hits if h.outcome == "unknown_block"]
        if unknown:
            key = vetoes.fix_key(unknown[0].unknown[0], f) if unknown[0].unknown else "snapshot"
            return _stopped(run, move, "couldnt_check", key)
        caps.append(vetoes.confidence_cap(hits))
        lines += list(vetoes.caveats(hits))

    partial = False
    missing = [
        r
        for r in move.requires
        if r.startswith("answers.") and r != "answers.replaceable" and f.get(r) is None
    ]
    if missing:
        if move.safe_without_answers == "target_tracking_only":
            partial = True
        elif move.safe_without_answers not in ("yes", "forecast_only"):
            return _stopped(run, move, "couldnt_check", vetoes.fix_key(missing[0], f))

    got = _RULES[move_id](run, f, partial)
    if got is None:  # the rule found nothing to show
        return None
    if isinstance(got, _Stop):
        return _stopped(run, move, got.status, got.reason_key, lines)
    confidence = _confidence(move, f, [*caps, *got.caps])
    before = tuple(dict.fromkeys([*lines, *got.lines]))
    effort = _effort(move)
    evidence = tuple(got.evidence)
    if got.saving is None:
        status: Status = "recommended"
        reason = got.reason
        out = MoveEval(
            move_id,
            ctx.workload.workload_id,
            status,
            reason,
            None,
            None,
            None,
            effort,
            confidence,
            evidence,
            got.config_after,
            before,
            got.stranded,
        )
    else:
        saving = to_range(got.saving)
        if saving.p50 < 0:
            status, reason = "listed", "costs_more"
        elif saving.p50 == 0:
            status, reason = "listed", "no_saving"
        elif saving.p10 <= 0:
            status, reason = "listed", "saving_uncertain"
        elif confidence == "low":
            status, reason = "listed", "low_confidence"
        else:
            status, reason = "recommended", None
        cash, full, pb = _one_off(run, move, got)
        out = MoveEval(
            move_id,
            ctx.workload.workload_id,
            status,
            reason,
            saving,
            full or cash,
            pb,
            effort,
            confidence,
            evidence,
            got.config_after,
            before,
            got.stranded,
            got.saving,
        )
    if out.status == "recommended":
        run.kept.add(move_id)
        if got.config_after is not None:
            run.current = got.config_after
    return out


def _one_off(
    run: _Run, move: Any, got: _Outcome
) -> tuple[Range, Range | None, PaybackRange | None]:
    effort = _effort(move) or (0.0, 0.0, 0.0)
    dual = move.dual_run_days or (0, 0)
    od = option_draws(
        run.ctx.workload.workload_id,
        f"tune:{move.id}",
        effort,
        (float(dual[0]), float(dual[1])),
        run.n,
    )
    month = got.after_month if got.after_month is not None else np.zeros(run.n)
    daily = np.maximum(month, 0.0) / (HOURS_PER_MONTH / 24.0)  # a 730-hour month's day
    cash = cash_one_off(od.dual_run_days, daily)
    full = one_off(od.effort_days, run.ctx.day_rate_usd, od.dual_run_days, daily)
    if full is None or got.saving is None:
        return cash, None, None
    return cash, to_range(full), payback(full, got.saving)


def evaluate_tune(
    ctx: DeployContext,
    shared: SharedDraws | CouldntCheck,
    *,
    gate: GateResult,
    only: Collection[str] | None = None,
) -> list[MoveEval]:
    """The tune moves of one workload in ``TUNE_ORDER`` (module docstring). ``shared`` is the
    workload's draws, or why there are none (``draws_or_reason``): then the simulated moves are
    ``couldnt_check`` with that reason and the bill-based ones are still worked out. ``gate`` is
    the application's gate. ``only`` restricts the moves evaluated (the order stays)."""
    run = _Run(ctx, shared, gate)
    out: list[MoveEval] = []
    for move_id in TUNE_ORDER:
        if only is not None and move_id not in only:
            continue
        got = _one(run, move_id)
        if got is not None:
            out.append(got)
    return out


def config_month(
    ctx: DeployContext, shared: SharedDraws, cfg: OptionConfig
) -> np.ndarray | CouldntCheck | CouldntPrice:
    """``cfg``'s month per draw on the workload's shared draws (list basis, x (1 + ε)), as the
    tune moves price it; the planner reads the tuned present's month through it (Task 25)."""
    return _Run(ctx, shared, GateResult("not_judged", None, Decimal(0), None)).month(cfg)


@dataclass(frozen=True)
class TunedPresent:
    """The tuned present (T-present, §4.4) that re-platform options are compared with.

    ``config`` is the configuration the last kept (``recommended``) move left, or the present.
    ``offset_draws`` is, per draw and aligned with the shared draws (common random numbers),
    the monthly saving (USD) of the kept moves that ``config`` does not carry: M17 (its Spot
    share is not an ``OptionConfig``, so ``config`` stays On-Demand) and the bill-based M21,
    M22 and M23 (no configuration). ``offset_moves`` names them, in ``TUNE_ORDER``. The tuned
    present's month per draw is ``month(config) - offset_draws`` (``month``), so a
    re-platform saving (tuned present minus the option) never counts a tune saving twice (A7;
    #176 review I1)."""

    config: OptionConfig | CouldntCheck
    offset_draws: np.ndarray = field(compare=False, repr=False)
    offset_moves: tuple[str, ...]

    def month(self, config_month: np.ndarray) -> np.ndarray:
        """The tuned present's month per draw from ``config``'s month per draw."""
        out: np.ndarray = config_month - self.offset_draws
        return out


#: Kept moves whose saving the configuration does not carry (``TunedPresent``).
OFFSET_MOVES = frozenset({"M17", "M21", "M22", "M23"})


def tuned_present(
    ctx: DeployContext, evals: Sequence[MoveEval], *, n: int = N_DRAWS
) -> TunedPresent:
    """The present with every kept tune move applied (``TunedPresent``). Each move was evaluated
    against the ones kept before it, so the configuration is the last kept move's; the savings
    of kept moves the configuration can't hold (``OFFSET_MOVES``) are summed per draw. ``n`` is
    the number of draws (the shared draws'); a move's draws must have that length."""
    current = ctx.present
    offset = np.zeros(n)
    moves: list[str] = []
    for e in evals:
        if e.status != "recommended":
            continue
        if e.move_id in OFFSET_MOVES:
            if e.saving_draws is not None:
                if e.saving_draws.shape != (n,):
                    raise ValueError(f"{e.move_id} has {e.saving_draws.shape[0]} draws, not {n}")
                offset = offset + e.saving_draws
                moves.append(e.move_id)
        elif e.config_after is not None:
            current = e.config_after
    return TunedPresent(current, offset, tuple(moves))
