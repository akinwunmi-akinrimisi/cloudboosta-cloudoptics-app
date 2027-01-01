"""Re-platform moves and the M25 front-door assemblies (ADR-024 §6.1, §6.2, §4.4-§4.8; plan
Task 23).

``evaluate_replatform`` evaluates every re-platform move (M24-M29, M31, M32, M35, M36) whose
``detect`` holds (unknown is not a match), for each target option and variant, against the
**T-present** (the tuned present Task 19 hands in). Ranking is ``rank.recommend``'s; this module
gives each option its status, money, vetoes and confidence.

**Status**, first that applies:

1. the T-present couldn't be modelled: ``couldnt_check:<its reason>``;
2. a veto is true at today's traffic: ``blocked``, ``blocked:<veto>``;
3. an answer the move requires is missing: ``couldnt_check:<fix>`` (``answer_four``,
   ``answer_q5``, ``answer_q6``; the fix keys of ``vetoes.fix_key``);
4. no calibration: ``couldnt_check``, ``couldnt_check:<why>`` where the profile says the
   capacity count is why (``calibrate.REFUSALS``: Container Insights off or newer than 72
   hours, group metrics collection off; CALIB-REASON), else ``not_enough_history``;
5. the alternative couldn't be configured: ``couldnt_check:<its reason>``;
6. a price couldn't be resolved: ``couldnt_price``, ``couldnt_price:<reason>``;
7. a held commitment is live and the bill doesn't give the present's effective and list cost:
   ``couldnt_check:present_discount`` (#177 review B1: fail closed);
8. a ``block`` veto is unknown: ``couldnt_check:<veto>`` (the hit's reason names the fix);
9. otherwise ``listed``; ``rank.recommend`` decides which one is recommended.

Every ``couldnt_check`` key has a sentence naming what clears it (``couldnt_check_text``).

**Money** (§4.4-§4.8). Per draw, on the shared draws (the gate's ε enters every simulated cost as
U[-|ε|, +|ε|] through ``SharedDraws.eps``):

    saving = (T-present + its front door) - (alternative + its front door + commitment change)

The commitment change is ``commitments.effective_cost``'s effective month minus the
alternative's list month at P50 (the freed commitment the alternative can't absorb is a loss
the alternative pays), plus the present's own discount from the bill when the bill gives it
(``bill.effective_cost_usd`` and ``bill.list_cost_usd``). The one-off is effort times the day rate
plus the dual run (X19: a stranded commitment is never part of it; its monthly loss is already in
the saving). Payback needs a day rate; without one the one-off is the cash part only.

**Break-even** is worked out once per workload, through ``break_even_options`` with one
``Candidate`` per option (the k = 1 P50 costs rank them; curves are built lazily inside the
report-wide ``deadline``). It compares effective costs: each curve is moved by its k = 1
effective adjustment (the present's discount from the bill, the alternative's commitment
change), constant in k, and nothing is reported whose side at k = 1 disagrees with the
saving's sign (#177 review I2).

**Vetoes** at k = 1 give the status; along the curve, block ``stretches`` feed break-even
(``vetoes.vetoed_at``) and ``caveat_stretches`` that start above today's traffic add "at more
than N times today's traffic" lines to "before you move".

**Confidence** (§6.1): high needs the gate passed, 56 days of history, R² ≥ 0.7 and no caveat;
each weaker one (28-55 days, R² 0.5-0.7, the gate not passed, the caveats as
``vetoes.confidence_cap`` counts them, X20a) lowers it a step, and two weaker give low. Fewer
than 28 days or R² < 0.5 is low. Then the caps: the move's and the option's ``confidence_rules``
(an unknown rule applies its cap), the estimated plan rate (``commitments.confidence_cap``,
DC24), DC9 for the DynamoDB moves, and the round-trip judge's caps for the translations it
tests (``ROUNDTRIP_PAIRS``; review I11). The lowest wins.

**Not modelled yet** (stated as such, never guessed): Lambda Managed Instances and ECS Managed
Instances need a host instance choice; App Runner, static sites and DynamoDB presents have no
present model (``present_config``). Those options are ``couldnt_check:not_modelled``.

**DC9 and DC19** (read 22 Dec 2026):

- https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/on-demand-capacity-mode.html:
  read and write request units have the same sizes as capacity units (4 KB a read, 1 KB a
  write); switching is allowed "up to four times in a 24-hour rolling window".
- https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/metrics-dimensions.html:
  the ``Consumed*CapacityUnits`` ``Maximum`` is the largest single request, not a rate; the
  per-second rate is the 1-minute ``Sum`` divided by 60. DC9 is therefore **not confirmed** as
  the ADR wrote it (an hourly Maximum), so M35 and M36 stay capped at medium.
- https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/bp-switching-capacity-modes.html:
  the console's auto scaling default is "Target utilization: 70%" (``simulate.DDB_TARGET``).

Pure (S40): no AWS, database or model calls. Deterministic (S49): moves, options and variants
in catalogue order, draws seeded by workload and option.
"""

from __future__ import annotations

import math
import time
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime
from decimal import Decimal
from functools import cache
from typing import Literal

import numpy as np

from cloudoptics.costmap.deploy import vetoes as veto_engine
from cloudoptics.costmap.deploy.breakeven import (
    BREAKEVEN_BUDGET_S,
    BreakEven,
    Candidate,
    CostAtK,
    break_even_options,
    cost_at_k,
)
from cloudoptics.costmap.deploy.commitments import Day, Effective, effective_cost
from cloudoptics.costmap.deploy.commitments import confidence_cap as rate_cap
from cloudoptics.costmap.deploy.draws import OptionDraws, SharedDraws, option_draws, to_range
from cloudoptics.costmap.deploy.gate import GateResult
from cloudoptics.costmap.deploy.payback import PaybackRange, cash_one_off, one_off, payback
from cloudoptics.costmap.deploy.roundtrip import CAPS_BY_PAIR
from cloudoptics.costmap.deploy.simulate import (
    GB_S_PER_VCPU_S,
    HOUR_S,
    HOURS_PER_MONTH,
    INSTANCE_OPTIONS,
    TARGET_UTIL_DEFAULT,
    TASK_OPTIONS,
    PriceVector,
    cost_vec,
    drivers_for,
    floor_for,
    per_month,
    pick_unit,
    price_vector,
    provisioned_for,
    simulate_vec,
)
from cloudoptics.costmap.deploy.tune import TunedPresent
from cloudoptics.costmap.deploy.types import (
    DEFAULT_ROUNDTRIP_CAPS,
    HOURS_PER_WEEK,
    K_GRID,
    CouldntCheck,
    DeployContext,
    OptionConfig,
    Range,
    ScalingRule,
    UnitSize,
)
from cloudoptics.costmap.deploy.vetoes import VetoHit
from cloudoptics.costmap.moves.schema import Move
from cloudoptics.costmap.options.expr import UNKNOWN, Expr, compile_expr, fact_specs
from cloudoptics.costmap.options.rates import CouldntPrice
from cloudoptics.costmap.profile.calibrate import REFUSALS
from cloudoptics.costmap.report.copy import (
    ALB_MAY_GO,
    AT_MORE_TRAFFIC,
    REPLATFORM_COULDNT_CHECK,
    VETO_FIX,
)

__all__ = [
    "FARGATE_SIZES",
    "REPLATFORM_MOVES",
    "ROUNDTRIP_PAIRS",
    "Confidence",
    "OptionEval",
    "couldnt_check_text",
    "evaluate_replatform",
    "judged_contexts",
    "m25_assemblies",
    "present_cost",
]

Confidence = Literal["high", "medium", "low"]
Status = Literal["recommended", "listed", "blocked", "couldnt_price", "couldnt_check"]

#: The re-platform moves of ADR-024 §6.1, in report order.
REPLATFORM_MOVES = ("M24", "M25", "M26", "M27", "M28", "M29", "M31", "M32", "M35", "M36")

#: Judge (a2)'s translations (Task 39's stacks) and the moves each one caps (review I11): ADR
#: §6.1 M24 is ASG or EC2 to ECS on Fargate or Express Mode, M25 is ASG, EC2 or ECS to Lambda.
#: Derived from ``roundtrip.PAIRS`` (#179 follow-up F4: one source); Express Mode runs on
#: Fargate, so a failed Fargate round trip caps it too.
ROUNDTRIP_PAIRS: Mapping[str, tuple[tuple[str, str], ...]] = CAPS_BY_PAIR

#: DC9 is not confirmed (module docstring): these moves stay at medium at most.
DC9_MOVES = frozenset({"M35", "M36"})

#: Targets whose configuration needs a choice this task doesn't make yet (a host instance type
#: for Lambda Managed Instances and ECS Managed Instances).
HOSTED_TARGETS = frozenset({"lambda_managed_instances", "ecs_managed_instances"})

#: The front doors of M25 (§6.2): (option, variant). The existing ALB with a Lambda target is
#: an assembly only when the app has an ALB today.
ASSEMBLIES: tuple[tuple[str, str], ...] = (
    ("alb", "lambda_target"),
    ("apigw_http", ""),
    ("lambda_function_url", ""),
)

#: Design parameter: the most tasks an alternative may scale to (a generous ceiling: the
#: alternative is sized by its scaling rule, never by today's ceiling).
ALT_CEILING = 1000
#: Present front doors priced as part of the present (#177 review I5); an NLB or CloudFront
#: door isn't simulated and is left out of both sides.
PRICED_DOORS = frozenset({"alb", "apigw_http", "apigw_rest"})

#: §6.1 thresholds (design parameters of the ADR).
HISTORY_LOW_DAYS = 28
HISTORY_HIGH_DAYS = 56
R2_LOW = 0.5
R2_HIGH = 0.7

#: Linux Fargate task sizes (vCPU, memory GB), read 22 Dec 2026 from
#: https://docs.aws.amazon.com/AmazonECS/latest/developerguide/fargate-tasks-services.html
#: ("Supported configurations"): 0.25 vCPU with 0.5, 1 or 2 GB; 0.5 vCPU with 1-4 GB; 1 vCPU with
#: 2-8 GB; 2 vCPU with 4-16 GB and 4 vCPU with 8-30 GB, in 1 GB steps; 8 vCPU with 16-60 GB in 4 GB
#: steps; 16 vCPU with 32-120 GB in 8 GB steps; 32 vCPU with 60, 120 or 244 GB (#177 review
#: minor 5; "32768 (32 vCPU) ... 60 GB, 120 GB, 244 GB ... Linux"). Nothing above 244 GB fits.
FARGATE_SIZES: tuple[UnitSize, ...] = tuple(
    UnitSize(vcpu, float(gb), f"{vcpu:g} vCPU {gb:g} GB")
    for vcpu, sizes in (
        (0.25, (0.5, 1, 2)),
        (0.5, range(1, 5)),
        (1.0, range(2, 9)),
        (2.0, range(4, 17)),
        (4.0, range(8, 31)),
        (8.0, range(16, 61, 4)),
        (16.0, range(32, 121, 8)),
        (32.0, (60, 120, 244)),
    )
    for gb in sizes
)

FOUR_ANSWERS = ("answers.live", "answers.downtime", "answers.sensitivity", "answers.busiest")
_ORDER: dict[str, int] = {"low": 0, "medium": 1, "high": 2}
_DECLARED = frozenset(fact_specs())
_HOURS_PER_DAY = 24


@dataclass(frozen=True)
class OptionEval:
    """One re-platform option for one workload; maps one-to-one onto a ``map_option_eval`` row
    (``front_door`` and ``effort_days`` added: the M25 assembly chosen, and the move's effort
    range, which ranking divides the saving by)."""

    workload_id: str
    option_id: str
    variant: str
    move_id: str | None
    status: Status
    reason_key: str | None
    list_month_usd: Decimal | None
    effective_month_usd: Decimal | None
    saving: Range | None
    one_off: Range | None
    payback: PaybackRange | None
    break_even: BreakEven | None
    vetoes: tuple[VetoHit, ...]
    confidence: Confidence | None
    before_you_move: tuple[str, ...]
    review_needed: bool
    front_door: str | None = None
    effort_days: tuple[float, float, float] | None = None


def couldnt_check_text(reason_key: str, hits: Sequence[VetoHit] = ()) -> str:
    """The sentence for a ``couldnt_check:<what>`` reason key: a veto's own reason (which names
    its fix), a fix of ``VETO_FIX``, or this module's (``REPLATFORM_COULDNT_CHECK``)."""
    what = reason_key.split(":", 1)[1] if ":" in reason_key else reason_key
    for h in hits:
        if h.veto_id == what:
            return h.reason
    if what in VETO_FIX:
        return VETO_FIX[what]
    return REPLATFORM_COULDNT_CHECK[what]


# --- helpers -----------------------------------------------------------------------------------


@cache
def _expr(src: str) -> Expr:
    return compile_expr(src, _DECLARED)


def _truth(src: str, facts: Mapping[str, object]) -> bool | None:
    got = _expr(src).eval(facts)
    if got is UNKNOWN or got is None:
        return None
    return bool(got)


def _lower(a: Confidence, b: Literal["medium", "low"] | Confidence | None) -> Confidence:
    return b if b is not None and _ORDER[b] < _ORDER[a] else a


def _blank(kind: str) -> OptionConfig:
    return OptionConfig(
        option_id=kind,
        variant="",
        unit=None,
        floor_how=(0,) * HOURS_PER_WEEK,
        ceiling=0,
        rule=ScalingRule("fixed", None, 0),
        min_units=0,
        mem_gb=None,
        provisioned_concurrency=0,
        front_door="none",
    )


def _door(ctx: DeployContext, option_id: str, variant: str) -> OptionConfig:
    return replace(
        _blank(option_id), variant=variant, bytes_per_request=ctx.features.bytes_per_req_avg
    )


@dataclass(frozen=True)
class _Leg:
    """One priced configuration and its own draws."""

    cfg: OptionConfig
    pv: PriceVector
    od: OptionDraws


class _Sum:
    """Cost curves added per draw; fast only when every part is (break-even's time box)."""

    def __init__(self, parts: Sequence[CostAtK]) -> None:
        self.parts = tuple(parts)
        self.fast = all(getattr(p, "fast", None) is True for p in self.parts)

    def __call__(self, k: float) -> np.ndarray:
        total = np.zeros(0)
        for i, part in enumerate(self.parts):
            total = part(k) if i == 0 else total + part(k)
        return total


class _Shift:
    """A cost curve moved by a constant a month: the k = 1 effective adjustment (the present's
    commitment discount, or the alternative's commitment change), so break-even compares the
    same effective costs the saving does (#177 review I2)."""

    def __init__(self, cost: CostAtK, by: float | np.ndarray) -> None:
        self.cost, self.by = cost, by
        self.fast = getattr(cost, "fast", None)

    def __call__(self, k: float) -> np.ndarray:
        return self.cost(k) + self.by


def _agreeing(be: BreakEven, saving: Range | None) -> BreakEven:
    """Keep the break-even only when its side at k = 1 is the saving's (#177 review I2,
    verify N2). Crossings alternate, so only the nearest crossing on each side of k = 1 says
    which option is cheaper today: the alternative is just above the nearest one below
    (``alt_cheaper_above``) and just below the nearest one above (``not alt_cheaper_above``).
    A vetoed crossing isn't reported, so a crossing with a vetoed stretch between it and
    k = 1 says nothing; a crossing at k = 1 itself is on both sides. The curves' own side at
    k = 1 (the sign of ``margin_k1``, when not zero) and ``always_cheaper`` say it too. When
    every one of these agrees with the saving, all crossings are kept; when one doesn't, or
    there are crossings and none can say, nothing is claimed (not worked out). The P50 of the
    difference and the difference of the P50s can differ in sign only when both are near
    zero."""
    if not be.computed or saving is None or saving.p50 == 0:
        return be
    alt = saving.p50 > 0
    sides: list[bool] = []
    if be.always_cheaper is not None:
        sides.append(be.always_cheaper == "alt")
    if be.crossings and be.margin_k1 != 0:
        sides.append(be.margin_k1 > 0)

    def clear(lo: float, hi: float) -> bool:
        return not any(v.k_lo <= hi and v.k_hi >= lo for v in be.vetoed)

    below = sorted((c for c in be.crossings if c.k < 1.0), key=lambda c: c.k)
    above = sorted((c for c in be.crossings if c.k > 1.0), key=lambda c: c.k)
    if len(below) + len(above) < len(be.crossings):
        sides.append(alt)  # today's traffic is a crossing: either side is today's
    else:
        if below and clear(below[-1].k, 1.0):
            sides.append(below[-1].alt_cheaper_above)
        if above and clear(1.0, above[0].k):
            sides.append(not above[0].alt_cheaper_above)
    if (sides or not be.crossings) and all(side == alt for side in sides):
        return be
    return replace(be, crossings=(), always_cheaper=None, computed=False)


class _Month:
    """A cost curve over the draws' simulated hours as a 730-hour month (``per_month``): the
    shifts break-even adds to a curve (the present's bill discount, the kept tune moves'
    offset, the alternative's commitment change) are 730-hour figures, so the curves must be
    too, and at k = 1 a curve is exactly the cost the saving reads (``_cost``)."""

    def __init__(self, cost: CostAtK, hours: int) -> None:
        self.cost, self.hours = cost, hours
        self.fast = getattr(cost, "fast", None)

    def __call__(self, k: float) -> np.ndarray:
        return per_month(self.cost(k), self.hours)


def _curve(ctx: DeployContext, legs: Sequence[_Leg], shared: SharedDraws) -> CostAtK:
    hours = np.asarray(shared.months).shape[1]
    return _Sum(
        [
            _Month(
                cost_at_k(leg.cfg, leg.pv, shared, leg.od, ctx.calib, start_how=ctx.month_how),
                hours,
            )
            for leg in legs
        ]
    )


def _cost(ctx: DeployContext, legs: Sequence[_Leg], shared: SharedDraws) -> np.ndarray:
    total = np.zeros(len(shared.eps))
    for leg in legs:
        q = simulate_vec(
            leg.cfg, shared.months, ctx.calib, shared.b, 1.0, leg.od, start_how=ctx.month_how
        )
        total = total + cost_vec(q, leg.pv, shared.eps)
    # A 730-hour month, as the bill and the commitments count one (fix round 1, 5).
    return per_month(total, np.asarray(shared.months).shape[1])


def _price(ctx: DeployContext, cfg: OptionConfig) -> PriceVector | CouldntPrice:
    option = ctx.catalogue.options[cfg.option_id]
    return price_vector(
        option,
        cfg.variant,
        ctx.region,
        ctx.rates,
        drivers=drivers_for(cfg),
        context=cfg.context,
        platform=cfg.platform,
    )


def _n(shared: SharedDraws) -> int:
    return int(np.asarray(shared.b).shape[0])


def _draws(
    ctx: DeployContext,
    option_id: str,
    effort: tuple[float, float, float],
    dual: tuple[float, float],
    shared: SharedDraws,
) -> OptionDraws:
    return option_draws(ctx.workload.workload_id, option_id, effort, dual, _n(shared))


def _effort(
    ctx: DeployContext, move: Move, option_id: str, facts: Mapping[str, object]
) -> tuple[tuple[float, float, float], tuple[float, float]]:
    """The move's effort and dual-run days: the target option's migration row for this source
    (``ecs_ec2`` or ``ecs_managed_instances`` for an ECS service on them), else the move's."""
    kind = facts.get("workload.kind")
    launch = facts.get("workload.launch_type")
    source = (
        {
            "ec2": "ecs_ec2",
            "managed_instances": "ecs_managed_instances",
            "fargate": "ecs_fargate",
        }.get(str(launch))
        if kind == "ecs_service"
        else kind
    )
    for row in ctx.catalogue.options[option_id].migration:
        if row.from_ in (source, kind):
            lo, mode, hi = (float(x) for x in row.effort_days)
            return (lo, mode, hi), (float(row.dual_run_days[0]), float(row.dual_run_days[1]))
    if move.effort_days is not None and move.dual_run_days is not None:
        lo, mode, hi = (float(x) for x in move.effort_days)
        return (lo, mode, hi), (float(move.dual_run_days[0]), float(move.dual_run_days[1]))
    return (0.0, 0.0, 0.0), (0.0, 0.0)


def _derived(
    ctx: DeployContext, tuned: OptionConfig | CouldntCheck, shared: SharedDraws
) -> dict[str, object]:
    """Facts the detect predicates read that come from the simulated T-present: the mean units
    (M24) and an ECS service's mean vCPU (M28), at P50 over the draws."""
    out: dict[str, object] = {}
    if not isinstance(tuned, OptionConfig) or tuned.option_id not in INSTANCE_OPTIONS:
        return out
    if tuned.unit is None or (ctx.calib is None and _cpu_rule(tuned)):
        return out
    od = _draws(ctx, tuned.option_id, (0.0, 0.0, 0.0), (0.0, 0.0), shared)
    q = simulate_vec(tuned, shared.months, ctx.calib, shared.b, 1.0, od, start_how=ctx.month_how)
    hours = float(np.asarray(shared.months).shape[1])
    if tuned.option_id in TASK_OPTIONS:
        units = q["vcpu_seconds"] / (tuned.unit.vcpu * HOUR_S * hours)
    else:
        units = q.get("instance_hours", np.zeros(1)) / hours
    mean = float(np.median(units))
    out["workload.units_mean"] = mean
    if ctx.workload.kind == "ecs_service":
        out["workload.service_vcpu_mean"] = mean * tuned.unit.vcpu
    return out


def _cpu_rule(cfg: OptionConfig) -> bool:
    return any(r.kind != "fixed" and r.per_unit_rate is None for r in (cfg.rule, *cfg.rule.also))


def _variants(ctx: DeployContext, option_id: str) -> list[str]:
    return list(ctx.catalogue.options[option_id].variants) or [""]


def _with(ctx: DeployContext, extra: Mapping[str, object]) -> DeployContext:
    return replace(ctx, extra_facts={**ctx.extra_facts, **extra})


# --- the alternatives ------------------------------------------------------------------------


def _task_alt(
    ctx: DeployContext, tuned: OptionConfig, option_id: str, variant: str
) -> OptionConfig | CouldntCheck:
    """ECS on Fargate or Express Mode (§4.2): the smallest task size that holds the present's
    memory per unit, target tracking at the default CPU target, the two-AZ floor."""
    if tuned.unit is not None:
        present = tuned.unit
    elif tuned.option_id == "lambda_event":
        if tuned.mem_gb is None:
            return CouldntCheck("lambda_memory", REPLATFORM_COULDNT_CHECK["lambda_memory"])
        present = UnitSize(tuned.mem_gb / GB_S_PER_VCPU_S, tuned.mem_gb, "function")
    else:
        return CouldntCheck("not_modelled", REPLATFORM_COULDNT_CHECK["not_modelled"])
    unit = pick_unit(FARGATE_SIZES, present, None)
    if unit is None:
        return CouldntCheck("task_too_large", REPLATFORM_COULDNT_CHECK["task_too_large"])
    floor = floor_for(ctx.answers)
    return OptionConfig(
        option_id=option_id,
        variant=variant,
        unit=unit,
        floor_how=(floor,) * HOURS_PER_WEEK,
        ceiling=ALT_CEILING,
        rule=ScalingRule("target_tracking", TARGET_UTIL_DEFAULT, None),
        min_units=floor,
        mem_gb=None,
        provisioned_concurrency=0,
        front_door="none",
        platform=ctx.static.platform,
    )


def _lambda_alt(ctx: DeployContext, variant: str) -> OptionConfig:
    """Lambda (§4.2): memory drawn, provisioned concurrency when the first request may not wait
    (Q-A6), the observed mean response time."""
    return replace(
        _blank("lambda_event"),
        variant=variant,
        provisioned_concurrency=provisioned_for(ctx.answers),
        latency_avg_s=ctx.features.latency_avg_s,
    )


def _alternative(
    ctx: DeployContext, tuned: OptionConfig, option_id: str, variant: str
) -> OptionConfig | CouldntCheck:
    if option_id in TASK_OPTIONS:
        return _task_alt(ctx, tuned, option_id, variant)
    if option_id == "lambda_event":
        return _lambda_alt(ctx, variant)
    return CouldntCheck("not_modelled", REPLATFORM_COULDNT_CHECK["not_modelled"])


# --- one option ------------------------------------------------------------------------------


@dataclass(frozen=True)
class _Present:
    legs: tuple[_Leg, ...]
    cost: np.ndarray
    door: tuple[_Leg, ...]


@dataclass
class _Job:
    """What one workload's evaluation shares between its options."""

    ctx: DeployContext
    tuned: OptionConfig | CouldntCheck
    gate: GateResult
    shared: SharedDraws
    facts: dict[str, object]
    present: _Present | CouldntCheck | CouldntPrice
    today: date
    days: Sequence[Day]
    observed_share: Decimal | None
    candidates: dict[str, Candidate]
    #: ``TunedPresent.offset_draws`` (zeros when an ``OptionConfig`` is handed in).
    offset: np.ndarray


def _present(
    ctx: DeployContext, tuned: OptionConfig | CouldntCheck, shared: SharedDraws
) -> _Present | CouldntCheck | CouldntPrice:
    if isinstance(tuned, CouldntCheck):
        return tuned
    if ctx.calib is None and tuned.option_id in INSTANCE_OPTIONS and _cpu_rule(tuned):
        return CouldntCheck("history", REPLATFORM_COULDNT_CHECK["history"])
    pv = _price(ctx, tuned)
    if isinstance(pv, CouldntPrice):
        return pv
    od = _draws(ctx, tuned.option_id, (0.0, 0.0, 0.0), (0.0, 0.0), shared)
    legs = [_Leg(tuned, pv, od)]
    door: list[_Leg] = []
    if tuned.front_door in PRICED_DOORS:
        # The present's own door, from its node kind (#177 review I5): an ALB in front of
        # servers routes to IP or instance targets; an API Gateway API is priced by request.
        variant = "ip_target" if tuned.front_door == "alb" else ""
        cfg = _door(ctx, tuned.front_door, variant)
        door_pv = _price(ctx, cfg)
        if isinstance(door_pv, CouldntPrice):
            return door_pv
        od = _draws(ctx, tuned.front_door, (0, 0, 0), (0, 0), shared)
        door.append(_Leg(cfg, door_pv, od))
    all_legs = (*legs, *door)
    return _Present(all_legs, _cost(ctx, all_legs, shared), tuple(door))


def _missing_answer(move: Move, facts: Mapping[str, object]) -> str | None:
    """The fix key for the first answer the move requires that is missing."""
    for req in move.requires:
        if req.startswith("answers.") and facts.get(req) is None:
            return veto_engine.fix_key(req, facts)
    return None


def _status_from_hits(hits: Sequence[VetoHit], outcome: str) -> VetoHit | None:
    return next((h for h in hits if h.outcome == outcome), None)


def _blank_eval(
    job: _Job,
    move: Move,
    option_id: str,
    variant: str,
    status: Status,
    reason: str | None,
    hits: tuple[VetoHit, ...] = (),
    door: str | None = None,
) -> OptionEval:
    return OptionEval(
        workload_id=job.ctx.workload.workload_id,
        option_id=option_id,
        variant=variant,
        move_id=move.id,
        status=status,
        reason_key=reason,
        list_month_usd=None,
        effective_month_usd=None,
        saving=None,
        one_off=None,
        payback=None,
        break_even=None,
        vetoes=hits,
        confidence=None,
        before_you_move=(),
        review_needed=False,
        front_door=door,
    )


def _option_ctx(
    ctx: DeployContext, option_id: str, alt: OptionConfig | CouldntCheck, priced: bool | None
) -> DeployContext:
    """The context the veto engine judges one option in: whether its prices resolve, and for a
    Lambda target whether it keeps provisioned concurrency (V-COLD-START reads the target's)."""
    extra: dict[str, object] = {"price.region_priced": priced}
    if (
        option_id == "lambda_event"
        and isinstance(alt, OptionConfig)
        and ctx.facts(1.0).get("workload.kind") != "lambda"
    ):
        extra["workload.provisioned_concurrency"] = alt.provisioned_concurrency > 0
    return _with(ctx, extra)


def judged_contexts(
    ctx: DeployContext, tuned: OptionConfig | CouldntCheck, shared: SharedDraws, e: OptionEval
) -> list[tuple[str, str, DeployContext]]:
    """The (option, variant, context) the veto engine judged a priced option ``e`` in, its M25
    front door included, so judge (d) can ask the engine again at any k (plan Task 24)."""
    base = _with(ctx, _derived(ctx, tuned, shared))
    alt: OptionConfig | CouldntCheck = (
        _lambda_alt(base, e.variant)
        if e.option_id == "lambda_event"
        else _alternative(base, tuned, e.option_id, e.variant)
        if isinstance(tuned, OptionConfig)
        else tuned
    )
    out = [(e.option_id, e.variant, _option_ctx(base, e.option_id, alt, True))]
    if e.front_door:
        variant = "lambda_target" if e.front_door == "alb" else ""
        door = _door(base, e.front_door, variant)
        out.append((e.front_door, variant, _option_ctx(base, e.front_door, door, True)))
    return out


def _confidence(
    job: _Job,
    move: Move,
    option_id: str,
    hits: Sequence[VetoHit],
    facts: Mapping[str, object],
    eff: Effective | None,
) -> Confidence:
    ctx = job.ctx
    days = ctx.features.history_days
    r2 = ctx.calib.r2 if ctx.calib is not None else None
    if days < HISTORY_LOW_DAYS or r2 is None or not math.isfinite(r2) or r2 < R2_LOW:
        return "low"
    weak = (days < HISTORY_HIGH_DAYS) + (r2 < R2_HIGH) + (job.gate.status != "pass")
    weak += {None: 0, "medium": 1, "low": 2}[veto_engine.confidence_cap(hits)]
    got: Confidence = "high" if weak == 0 else "medium" if weak == 1 else "low"
    rules = [*move.confidence_rules, *ctx.catalogue.options[option_id].confidence_rules]
    for rule in rules:
        if _truth(rule.when, facts) is not False:
            got = _lower(got, rule.cap)
    if eff is not None:
        got = _lower(got, rate_cap(eff))
    if move.id in DC9_MOVES:
        got = _lower(got, "medium")
    if (move.id, option_id) in DEFAULT_ROUNDTRIP_CAPS:
        got = _lower(got, ctx.roundtrip_caps.get((move.id, option_id), "medium"))
    return got


def _times(k: float) -> str:
    """The multiple rounded down to one decimal, so "more than" stays true."""
    return f"{math.floor(k * 10) / 10:.1f}"


def _before_you_move(
    ctx: DeployContext,
    option_id: str,
    variant: str,
    hits: Sequence[VetoHit],
    found: veto_engine.HitsAt,
) -> list[str]:
    """Today's caveat lines, then each caveat stretch that starts above today's traffic as
    "at more than N times today's traffic" (N the last grid point where it is clear)."""
    out = list(veto_engine.caveats(hits))
    today = {(h.veto_id, h.before_you_move) for h in hits if h.outcome == "caveat"}
    for s in veto_engine.caveat_stretches(option_id, variant, ctx, ctx.catalogue, hits=found):
        if s.k_lo <= 1.0 or s.before_you_move is None or (s.veto_id, s.before_you_move) in today:
            continue
        before = max((k for k in K_GRID if k < s.k_lo), default=s.k_lo)
        line = AT_MORE_TRAFFIC.format(k=_times(before), line=s.before_you_move)
        if line not in out:
            out.append(line)
    return out


#: Most severe first, for one veto hit by the function and its door (#177 review minor 2).
_SEVERITY = {"blocked": 0, "unknown_block": 1, "caveat": 2}


def _merged(*founds: veto_engine.HitsAt) -> veto_engine.HitsAt:
    """The function's and its door's hits at each k, one per veto (the most severe), sorted by
    veto id: a veto both apply counts once in ``confidence_cap`` and the caveat stretches come
    from both (#177 review minor 2)."""

    def at(k: float) -> tuple[VetoHit, ...]:
        best: dict[str, VetoHit] = {}
        for found in founds:
            for h in found(k):
                held = best.get(h.veto_id)
                if held is None or _SEVERITY.get(h.outcome, 3) < _SEVERITY.get(held.outcome, 3):
                    best[h.veto_id] = h
        return tuple(best[v] for v in sorted(best))

    return at


def _vetoed_union(
    ats: Sequence[Callable[[float], tuple[str, ...]]],
) -> Callable[[float], tuple[str, ...]]:
    def at(k: float) -> tuple[str, ...]:
        return tuple(sorted({v for f in ats for v in f(k)}))

    return at


_ELIGIBLE = frozenset(
    {
        "instance_hours",
        "vcpu_seconds",
        "mem_gb_seconds",
        "gb_seconds",
        "provisioned_gb_seconds",
        "provisioned_duration_gb_seconds",
    }
)


def _parts(
    ctx: DeployContext, legs: Sequence[_Leg], shared: SharedDraws
) -> tuple[float, float, float]:
    """Mean (list, eligible, fees) of the alternative's legs at k = 1, without ε."""
    total = eligible = fees = 0.0
    zero = np.zeros(len(shared.eps))
    for leg in legs:
        q = simulate_vec(
            leg.cfg, shared.months, ctx.calib, shared.b, 1.0, leg.od, start_how=ctx.month_how
        )
        for driver, rate in leg.pv.terms:
            if driver not in q:
                continue
            cost = float(
                np.mean(cost_vec({driver: q[driver]}, PriceVector(((driver, rate),)), zero))
            )
            total += cost
            if "fee" in driver:
                fees += cost
            elif driver in _ELIGIBLE:
                eligible += cost
    return total, eligible, fees


def _dec(x: float) -> Decimal:
    return Decimal(repr(float(x)))


def _effective(
    job: _Job,
    option_id: str,
    variant: str,
    list_p50: Decimal,
    legs: Sequence[_Leg],
    door_legs: Sequence[_Leg],
) -> Effective:
    """``list_p50`` is the P50 of every leg, the front door's included, so the shares are of
    that same total: the door's list cost counts in it and is never eligible (#177 verify N1;
    door drivers are none of ``_ELIGIBLE``, and its fees still count as fees)."""
    ctx = job.ctx
    total, eligible, fees = _parts(ctx, legs, job.shared)
    door_total, _, door_fees = _parts(ctx, door_legs, job.shared)
    total, fees = total + door_total, fees + door_fees
    share_e = eligible / total if total > 0 else 0.0
    share_f = fees / total if total > 0 else 0.0
    alt_eligible = max(Decimal(0), list_p50 * _dec(share_e))
    alt_fee = max(Decimal(0), list_p50 * _dec(share_f))
    if alt_eligible + alt_fee > list_p50:
        alt_eligible = max(Decimal(0), list_p50 - alt_fee)
    carried = {h.commitment_id for h in ctx.held if ctx.carries(h, option_id, variant, None)}
    if job.observed_share is None:
        carried = set()  # no rate to cover it with: the worst case, every freed dollar lost
    return effective_cost(
        max(list_p50, Decimal(0)),
        alt_eligible,
        alt_fee,
        ctx.held,
        job.days,
        job.today,
        None,
        carried=carried,
        observed_share=job.observed_share,
    )


def _present_discount_unread(job: _Job) -> bool:
    """A held commitment is live but the bill doesn't give the present's effective and list
    cost (#177 review B1, decided: fail closed). The alternative's commitment change would be
    counted while the present's own discount would not, so the saving would read too high."""
    bill = job.ctx.bill
    if bill.get("effective_cost_usd") is not None and bill.get("list_cost_usd") is not None:
        return False
    return any(h.ends_at.date() > job.today for h in job.ctx.held)


def _present_discount(ctx: DeployContext) -> float:
    """The present's own commitment discount a month, from the bill (0 when not given)."""
    eff, lst = ctx.bill.get("effective_cost_usd"), ctx.bill.get("list_cost_usd")
    if eff is None or lst is None:
        return 0.0
    return float(min(Decimal(0), eff - lst))


def _present_month_draws(present: _Present, offset: np.ndarray) -> np.ndarray:
    """The tuned present's monthly cost per draw: the one place a re-platform saving reads it.

    ``offset`` is ``tune.TunedPresent.offset_draws``: the kept moves the configuration doesn't
    carry (M17, M21-M23), per draw on the shared draws, subtracted here once so the re-platform
    saving (tuned present - alternative) never counts a tune saving twice (A7; #176 review I1).
    Nothing else in this module or in ``rank`` adds tune savings to a re-platform saving."""
    out: np.ndarray = present.cost - offset
    return out


def _priced_eval(
    job: _Job,
    move: Move,
    option_id: str,
    variant: str,
    legs: Sequence[_Leg],
    door_legs: Sequence[_Leg],
    hits: tuple[VetoHit, ...],
    octx: DeployContext,
    vetoed: Callable[[float], tuple[str, ...]],
    found: veto_engine.HitsAt,
    door: str | None,
    effort: tuple[float, float, float],
) -> tuple[OptionEval, Candidate]:
    present = job.present
    assert isinstance(present, _Present)
    ctx = job.ctx
    alt_legs = (*legs, *door_legs)
    alt = _cost(ctx, alt_legs, job.shared)
    list_range = to_range(alt)
    eff = _effective(job, option_id, variant, list_range.p50, legs, door_legs)
    adj = float(eff.month_usd - list_range.p50)
    saving_draws = _present_month_draws(present, job.offset) + _present_discount(ctx) - (alt + adj)
    od = legs[0].od
    alt_daily = alt / (HOURS_PER_MONTH / _HOURS_PER_DAY)  # ``alt`` is a 730-hour month
    cost = one_off(od.effort_days, ctx.day_rate_usd, od.dual_run_days, alt_daily)
    if cost is None:
        once, back = cash_one_off(od.dual_run_days, alt_daily), None
    else:
        once, back = to_range(cost), payback(cost, saving_draws)
    facts = {**octx.facts(1.0)}
    reason = "not_enough_history" if ctx.features.history_days < HISTORY_LOW_DAYS else None
    got = OptionEval(
        workload_id=ctx.workload.workload_id,
        option_id=option_id,
        variant=variant,
        move_id=move.id,
        status="listed",
        reason_key=reason,
        list_month_usd=list_range.p50,
        effective_month_usd=eff.month_usd,
        saving=to_range(saving_draws),
        one_off=once,
        payback=back,
        break_even=None,
        vetoes=hits,
        confidence=_confidence(job, move, option_id, hits, facts, eff),
        before_you_move=tuple(_before_you_move(octx, option_id, variant, hits, found)),
        review_needed=False,
        front_door=door,
        effort_days=effort,
    )
    shared = job.shared

    def build() -> CostAtK:
        return _Shift(_curve(ctx, alt_legs, shared), adj)

    return got, Candidate(build, vetoed, float(list_range.p50) + adj)


def _with_break_even(e: OptionEval, be: BreakEven | None) -> OptionEval:
    return replace(e, break_even=None if be is None else _agreeing(be, e.saving))


def _key(e: OptionEval) -> str:
    return f"{e.move_id}|{e.option_id}|{e.variant}|{e.front_door or ''}"


def _evaluate(job: _Job, move: Move, option_id: str, variant: str) -> OptionEval:
    """One target option and variant of a move (statuses as the module docstring orders)."""
    ctx, tuned = job.ctx, job.tuned
    if isinstance(tuned, CouldntCheck):
        return _blank_eval(
            job, move, option_id, variant, "couldnt_check", f"couldnt_check:{tuned.reason_key}"
        )
    if option_id in HOSTED_TARGETS:
        alt: OptionConfig | CouldntCheck = CouldntCheck(
            "not_modelled", REPLATFORM_COULDNT_CHECK["not_modelled"]
        )
    else:
        alt = _alternative(ctx, tuned, option_id, variant)
    pv = _price(ctx, alt) if isinstance(alt, OptionConfig) else None
    priced = None if pv is None or isinstance(pv, CouldntPrice) else True
    octx = _option_ctx(job.ctx, option_id, alt, priced)
    found = veto_engine.hits_at(option_id, variant, octx, ctx.catalogue)
    hits = tuple(found(1.0))
    early = _early(job, move, option_id, variant, hits, alt, pv)
    if early is not None:
        return early
    assert isinstance(alt, OptionConfig) and isinstance(pv, PriceVector)
    present = job.present
    assert isinstance(present, _Present)
    effort, dual = _effort(ctx, move, option_id, job.facts)
    od = _draws(ctx, option_id, effort, dual, job.shared)
    vetoed = veto_engine.vetoed_at(option_id, variant, octx, ctx.catalogue, hits=found)
    got, cand = _priced_eval(
        job,
        move,
        option_id,
        variant,
        [_Leg(alt, pv, od)],
        present.door,
        hits,
        octx,
        vetoed,
        found,
        None,
        effort,
    )
    job.candidates[_key(got)] = cand
    return got


def _early(
    job: _Job,
    move: Move,
    option_id: str,
    variant: str,
    hits: tuple[VetoHit, ...],
    alt: OptionConfig | CouldntCheck,
    pv: PriceVector | CouldntPrice | None,
    door: str | None = None,
) -> OptionEval | None:
    """Statuses 2-8 of the module docstring; ``None`` when the option can be priced."""
    blocked = _status_from_hits(hits, "blocked")
    if blocked is not None:
        return _blank_eval(
            job, move, option_id, variant, "blocked", f"blocked:{blocked.veto_id}", hits, door
        )
    missing = _missing_answer(move, job.facts)
    if missing is not None:
        return _blank_eval(
            job, move, option_id, variant, "couldnt_check", f"couldnt_check:{missing}", hits, door
        )
    if job.ctx.calib is None:
        # CALIB-REASON: the profile's own reason where the capacity count is why, with words
        # that name what clears it; otherwise (or a profile from before it) short traffic.
        why = job.ctx.features.calibration_missing
        key = f"couldnt_check:{why}" if why in REFUSALS else "not_enough_history"
        return _blank_eval(job, move, option_id, variant, "couldnt_check", key, hits, door)
    if isinstance(alt, CouldntCheck):
        return _blank_eval(
            job,
            move,
            option_id,
            variant,
            "couldnt_check",
            f"couldnt_check:{alt.reason_key}",
            hits,
            door,
        )
    for failed in (pv, job.present):
        if isinstance(failed, CouldntPrice):
            return _blank_eval(
                job,
                move,
                option_id,
                variant,
                "couldnt_price",
                f"couldnt_price:{failed.reason}",
                hits,
                door,
            )
    if _present_discount_unread(job):
        return _blank_eval(
            job,
            move,
            option_id,
            variant,
            "couldnt_check",
            "couldnt_check:present_discount",
            hits,
            door,
        )
    unknown = _status_from_hits(hits, "unknown_block")
    if unknown is not None:
        return _blank_eval(
            job,
            move,
            option_id,
            variant,
            "couldnt_check",
            f"couldnt_check:{unknown.veto_id}",
            hits,
            door,
        )
    return None


# --- M25 --------------------------------------------------------------------------------------


def _m25(job: _Job, variant: str) -> OptionEval:
    """M25 for one Lambda variant: every assembly (§6.2) evaluated, the cheapest that no veto
    blocks chosen; with none unblocked, the first assembly's own status."""
    ctx, tuned = job.ctx, job.tuned
    move = ctx.moves.moves["M25"]
    if isinstance(tuned, CouldntCheck):
        return _blank_eval(
            job, move, "lambda_event", variant, "couldnt_check", f"couldnt_check:{tuned.reason_key}"
        )
    alt = _lambda_alt(ctx, variant)
    pv = _price(ctx, alt)
    octx = _option_ctx(job.ctx, "lambda_event", alt, None if isinstance(pv, CouldntPrice) else True)
    fn_found = veto_engine.hits_at("lambda_event", variant, octx, ctx.catalogue)
    fn_hits = tuple(fn_found(1.0))
    fn_vetoed = veto_engine.vetoed_at("lambda_event", variant, octx, ctx.catalogue, hits=fn_found)
    present = job.present
    doors: list[tuple[str, str]] = []
    if tuned.front_door == "alb":
        doors.append(ASSEMBLIES[0])
    if tuned.front_door != "none":
        doors.extend(ASSEMBLIES[1:])
    options: list[tuple[OptionEval, Candidate | None]] = []
    for door_id, door_variant in doors or [("", "")]:
        door_legs: list[_Leg] = []
        hits = fn_hits
        found = fn_found
        door_pv: PriceVector | CouldntPrice | None = None
        vetoed = [fn_vetoed]
        dctx = octx
        if door_id:
            cfg = _door(ctx, door_id, door_variant)
            door_pv = _price(ctx, cfg)
            dctx = _option_ctx(
                job.ctx, door_id, cfg, None if isinstance(door_pv, CouldntPrice) else True
            )
            door_found = veto_engine.hits_at(door_id, door_variant, dctx, ctx.catalogue)
            found = _merged(fn_found, door_found)
            hits = tuple(found(1.0))
            vetoed.append(
                veto_engine.vetoed_at(door_id, door_variant, dctx, ctx.catalogue, hits=door_found)
            )
            if isinstance(door_pv, PriceVector):
                door_legs.append(
                    _Leg(cfg, door_pv, _draws(ctx, door_id, (0, 0, 0), (0, 0), job.shared))
                )
        label = door_id or None
        early = _early(
            job,
            move,
            "lambda_event",
            variant,
            hits,
            alt,
            pv
            if isinstance(pv, CouldntPrice) or not isinstance(door_pv, CouldntPrice)
            else door_pv,
            label,
        )
        if early is not None:
            options.append((early, None))
            continue
        assert isinstance(pv, PriceVector) and isinstance(present, _Present)
        if door_id != tuned.front_door and not (
            tuned.front_door == "alb" and job.facts.get("node.alb_sole_user")
        ):
            # The present's door stays unless the assembly reuses it or (an ALB) nothing else
            # uses it: we can't see what else an API serves, so its cost stays (I5).
            door_legs.extend(present.door)
        effort, dual = _effort(ctx, move, "lambda_event", job.facts)
        od = _draws(ctx, "lambda_event", effort, dual, job.shared)
        got, cand = _priced_eval(
            job,
            move,
            "lambda_event",
            variant,
            [_Leg(alt, pv, od)],
            door_legs,
            hits,
            octx,  # the function's rules read the function's facts (minor 2)
            _vetoed_union(vetoed),
            found,
            label,
            effort,
        )
        kept_alb = tuned.front_door == "alb" and door_id != "alb"
        if kept_alb and job.facts.get("node.alb_sole_user") is None:
            # Minor 1 (#177 review): kept in the estimate, but it may go away.
            got = replace(got, before_you_move=(*got.before_you_move, ALB_MAY_GO))
        options.append((got, cand))
    # The cheapest on effective cost, the saving's basis (#177 verify N4); a tie goes to the
    # earlier assembly (the existing ALB first, §6.2).
    ready = [(i, e, c) for i, (e, c) in enumerate(options) if e.status == "listed"]
    if not ready:
        return options[0][0]
    _, best, chosen = min(ready, key=lambda iec: (iec[1].effective_month_usd or Decimal(0), iec[0]))
    if chosen is not None:
        job.candidates[_key(best)] = chosen
    return best


def m25_assemblies(
    ctx: DeployContext,
    tuned: OptionConfig,
    shared: SharedDraws,
    *,
    variant: str | None = None,
    gate: GateResult | None = None,
) -> OptionEval:
    """The cheapest unblocked M25 assembly (§6.2) for ``variant`` (default: the present's
    architecture), without break-even (``evaluate_replatform`` adds it), as of today's UTC
    date."""
    job = _job(
        ctx,
        tuned,
        gate or GateResult("pass", None, Decimal(1), None),
        shared,
        datetime.now(UTC).date(),
        (),
        None,
    )
    arch = variant or ("arm64" if ctx.static.arch == "arm64" else "x86_64")
    return _m25(job, arch)


def _job(
    ctx: DeployContext,
    handed: OptionConfig | CouldntCheck | TunedPresent,
    gate: GateResult,
    shared: SharedDraws,
    today: date,
    days: Sequence[Day],
    observed_share: Decimal | None,
) -> _Job:
    n = _n(shared)
    if isinstance(handed, TunedPresent):
        tuned, offset = handed.config, np.asarray(handed.offset_draws, dtype=np.float64)
        if offset.shape != (n,):
            raise ValueError(f"the tuned present's offset has {offset.shape} draws, not {n}")
    else:
        tuned, offset = handed, np.zeros(n)
    derived = {k: v for k, v in _derived(ctx, tuned, shared).items() if k not in ctx.extra_facts}
    ctx = _with(ctx, derived)
    return _Job(
        ctx=ctx,
        tuned=tuned,
        gate=gate,
        shared=shared,
        facts=ctx.facts(1.0),
        present=_present(ctx, tuned, shared),
        today=today,
        days=days,
        observed_share=observed_share,
        candidates={},
        offset=offset,
    )


def evaluate_replatform(
    ctx: DeployContext,
    tuned: OptionConfig | CouldntCheck | TunedPresent,
    gate: GateResult,
    shared: SharedDraws,
    *,
    deadline: float | None = None,
    clock: Callable[[], float] = time.monotonic,
    today: date | None = None,
    days: Sequence[Day] = (),
    observed_share: Decimal | None = None,
    only: Collection[tuple[str, str]] | None = None,
) -> list[OptionEval]:
    """Every detected re-platform move's options for one workload (module docstring), with
    break-even inside ``deadline`` (a ``clock`` time; default now + ``BREAKEVEN_BUDGET_S``).
    ``days`` and ``observed_share`` are the held commitments' daily figures and the moved
    usage's observed discount (``commitments.effective_cost``). ``only`` restricts the
    (option, variant) pairs worked out (the daily drift check's targets); each option draws
    on its own stream (X10), so the others' numbers don't change with it. ``today`` defaults to
    the UTC date, not the process's local one; the planner and the drift check pass
    ``ctx.rates.today``."""
    job = _job(ctx, tuned, gate, shared, today or datetime.now(UTC).date(), days, observed_share)
    out: list[OptionEval] = []
    for move_id in REPLATFORM_MOVES:
        move = ctx.moves.moves.get(move_id)
        if move is None or _truth(move.detect, job.facts) is not True:
            continue
        for option_id in move.target_options:
            for variant in _variants(ctx, option_id):
                if only is not None and (option_id, variant) not in only:
                    continue
                if move_id == "M25" and option_id == "lambda_event":
                    out.append(_m25(job, variant))
                else:
                    out.append(_evaluate(job, move, option_id, variant))
    if job.candidates and isinstance(job.present, _Present):
        present = job.present
        when = deadline if deadline is not None else clock() + BREAKEVEN_BUDGET_S
        # The present's curve on the same basis as the saving: its discount from the bill and
        # the kept tune moves' offset per draw, both constant in k (#177 review I2; A7).
        shift = _present_discount(ctx) - job.offset
        got = break_even_options(
            lambda: _Shift(_curve(ctx, present.legs, shared), shift),
            float(to_range(present.cost + shift).p50),
            job.candidates,
            deadline=when,
            clock=clock,
        )
        out = [_with_break_even(e, got.get(_key(e))) for e in out]
    return out


def present_cost(
    ctx: DeployContext,
    tuned: OptionConfig | CouldntCheck | TunedPresent,
    gate: GateResult,
    shared: SharedDraws,
    *,
    today: date,
    days: Sequence[Day] = (),
    observed_share: Decimal | None = None,
) -> Decimal | None:
    """The (tuned) present's monthly cost, P50 per draw on the shared draws: its own legs and
    front door, less the kept tune moves' offset, with its own commitment discount from the
    bill. It is the base every re-platform saving of the workload is measured against
    (``_priced_eval``), the daily drift check's C_present (ADR-024 §7). None when the present
    couldn't be modelled or priced."""
    job = _job(ctx, tuned, gate, shared, today, days, observed_share)
    present = job.present
    if not isinstance(present, _Present):
        return None
    month = _present_month_draws(present, job.offset) + _present_discount(job.ctx)
    return to_range(month).p50
