"""The planner: one application's whole decision, in order (ADR-024 §4.4, §4.9, §9; plan Task 25).

``make_plan`` runs, per workload in ``workload_id`` order:

1. the shared draws (``tune.draws_or_reason``) from the workload's ``History``: whole local days,
   each hour's local hour and weekday, the drawn month's hour 0 at local midnight. A profile the
   draws can't read (``ProfileOutdatedError``) gives no ranges, only its reason key
   (``profile_outdated``, ``profile_outdated_stopped``, ``profile_outdated_over_limit``);
2. ``tune.evaluate_tune`` (the bill-based moves are worked out even without draws);
3. ``tune.tuned_present`` (A7: re-platform options are compared with it, so a tune saving is
   never counted twice);
4. ``replatform.evaluate_replatform`` with one **report-wide** break-even deadline: the report's
   start (``time.monotonic``) plus ``BREAKEVEN_BUDGET_S``, shared by every workload;
5. then, over the whole application, ``rank.recommend`` (at most one recommendation per
   workload) and ``rank.order``.

The held commitments' daily figures (``commitment_days``) are the worst case the tune moves
already use: what the commitments covered on the workload (``bill.commitment_covered_usd``, else
all they can) is freed each day and floats nowhere else. Without the plan's rate (DC24) the
re-platform options then count every freed dollar as lost (``replatform``).

**Totals (S44, review I13).** ``total_range`` takes P10/P50/P90 of the per-draw **sum** across
workloads, never the sum of percentiles. ``tune_saving_total`` sums, per draw, the recommended tune
moves' savings of every workload (each move is measured against the moves kept before it, so
they add up); ``after_tune_total`` is the application's billed month minus that, per draw.

**Bytes (S49).** ``plan_bytes`` is canonical JSON: sorted keys, Decimals as strings, floats as
``format(x, ".9g")``, no per-draw arrays. The same facts in any order give the same bytes.

**Keys.** ``facts_hash`` identifies a report's exact inputs (reproducibility, S49). Approvals are
keyed on ``decision_key`` instead (review I4, S47 amended): the workload, option, variant, move,
status, the application's answers and the catalogue versions, never profiles, prices, the day
rate or commitments, which change almost every day. ``needs_regate`` reopens an approval when the
key changes or the saving moves beyond ``REGATE_SAVING_SHIFT`` (or ``REGATE_SAVING_FLOOR``), or
its P10 changes sign.

Pure (S40): no AWS, database or model calls.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import math
import time
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID

import numpy as np

from cloudoptics.costmap.deploy import draws
from cloudoptics.costmap.deploy.breakeven import BREAKEVEN_BUDGET_S
from cloudoptics.costmap.deploy.commitments import DAYS_PER_MONTH, Day
from cloudoptics.costmap.deploy.draws import (
    N_DRAWS,
    PROFILE_OUTDATED_OVER_LIMIT,
    SharedDraws,
    to_range,
)
from cloudoptics.costmap.deploy.gate import GateResult
from cloudoptics.costmap.deploy.rank import NO_BOUNDARY, Boundary, order, recommend
from cloudoptics.costmap.deploy.replatform import OptionEval, evaluate_replatform
from cloudoptics.costmap.deploy.simulate import SIMULATOR_VERSION
from cloudoptics.costmap.deploy.tune import (
    MoveEval,
    config_month,
    draws_or_reason,
    evaluate_tune,
    tuned_present,
)
from cloudoptics.costmap.deploy.types import (
    Answers,
    CouldntCheck,
    DeployContext,
    Held,
    History,
    OptionConfig,
    Range,
    TrafficRange,
)

__all__ = [
    "CONFLICT_ORDER",
    "REGATE_SAVING_FLOOR",
    "REGATE_SAVING_SHIFT",
    "SHORT_PERIOD",
    "SHORT_PERIOD_DAYS",
    "Plan",
    "PlanTimeoutError",
    "ReviewRow",
    "WorkloadPlan",
    "canonical",
    "commitment_days",
    "decision_key",
    "facts_hash",
    "make_plan",
    "needs_regate",
    "normalised",
    "plan_bytes",
    "present_month",
    "shared_for",
    "total_range",
]

#: ADR-023 §10.3's conflict order of the resilience and cost moves. The architecture planner
#: (``costmap/arch/plan.py``) runs the moves built in S5 (#233: M1-M8, M10-M12) in this order,
#: without M9, which waits for PR A2 (``arch.plan.ORDER``); this planner records it in each plan's
#: method (``conflict_order``).
CONFLICT_ORDER = ("M11", "M12", "M6", "M10", "M7", "M9", "M8", "M2", "M3", "M4", "M5", "M1")
#: An approval holds while the saving's P50 moves by at most this share of the approved P50 ...
REGATE_SAVING_SHIFT = Decimal("0.25")
#: ... or by at most this many US dollars a month, whichever is larger (plan X13). A review
#: threshold, not a price: DC2 keeps prices and rates out of code, not policy limits.
REGATE_SAVING_FLOOR = Decimal("50")
#: A bill period shorter than this many days is disclosed (``Plan.present_reason``).
SHORT_PERIOD_DAYS = 14
SHORT_PERIOD = "short_bill_period"
HOURS_PER_MONTH = Decimal(730)
SEED_RULE = (
    "workload stream: SeedSequence(stable_u128(workload_id)); option stream: spawn_key "
    "(stable_u32(option_id),) (X10)"
)


@dataclass(frozen=True)
class WorkloadPlan:
    workload_id: str
    tune: tuple[MoveEval, ...]
    options: tuple[OptionEval, ...]
    tuned_present_month_usd: Decimal | None
    #: Why the workload has no ranges (its draws couldn't be made), else ``None``.
    reason_key: str | None = None
    #: The last 12 weeks' traffic against today's (PRD 3d-4, ``traffic.traffic_range``), as the
    #: report job worked it out; ``None`` for a workload with no context (over the limit).
    traffic_range: TrafficRange | None = None


class PlanTimeoutError(TimeoutError):
    """The report's time ran out while planning (fix round 1, 6): ``make_plan`` checks its
    ``stop_at`` between steps, so the planner thread stops instead of outliving the job's
    timeout; the report job then saves a timeout, as for any other ``TimeoutError``."""


@dataclass(frozen=True)
class Plan:
    method: dict[str, object]
    gate: GateResult
    workloads: tuple[WorkloadPlan, ...]
    present_month_usd: Decimal
    after_tune_month_usd: Decimal
    couldnt_see: tuple[str, ...]
    tune_saving_total: Range | None = None
    after_tune_total: Range | None = None
    #: Why decisions have no day rate (``report/copy.py`` ``DAY_RATE_REASON``), else ``None``.
    day_rate_reason: str | None = None
    #: The bill period the present was read over, in days (scaled to a 730-hour month).
    period_days: int | None = None
    #: ``SHORT_PERIOD`` when that period is under ``SHORT_PERIOD_DAYS`` (the report says so).
    present_reason: str | None = None


@dataclass(frozen=True)
class ReviewRow:
    """The parts of an approved ``map_review`` row ``needs_regate`` reads."""

    decision_key: bytes
    approved_saving_p50: Decimal | None
    approved_saving_p10: Decimal | None


# --- canonical JSON ----------------------------------------------------------------------------


def canonical(value: Any) -> Any:
    """JSON-ready form: dataclasses as objects of their compared fields (per-draw arrays left out),
    Decimals as plain strings, floats as ``format(x, ".9g")``, bytes as hex, tuples as lists."""
    if isinstance(value, bool) or value is None or isinstance(value, str | int):
        return value
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, float):
        return format(value, ".9g") if math.isfinite(value) else None
    if isinstance(value, bytes):
        return value.hex()
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, datetime | date):
        return value.isoformat()
    if isinstance(value, np.ndarray):
        raise TypeError("per-draw arrays are never stored")
    if isinstance(value, np.generic):
        return canonical(value.item())
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {
            f.name: canonical(getattr(value, f.name))
            for f in dataclasses.fields(value)
            # per-draw fields are declared compare=False (``MoveEval.saving_draws``)
            if f.compare and not isinstance(getattr(value, f.name), np.ndarray)
        }
    if isinstance(value, Mapping):
        return {str(k): canonical(v) for k, v in value.items()}
    if isinstance(value, list | tuple | set | frozenset):
        items = [canonical(v) for v in value]
        if isinstance(value, set | frozenset):
            items.sort(key=lambda x: json.dumps(x, sort_keys=True))
        return items
    raise TypeError(f"not canonical: {type(value).__name__}")


def _dumps(value: Any) -> bytes:
    return json.dumps(
        canonical(value), sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode()


def plan_bytes(plan: Plan) -> bytes:
    """The plan as canonical JSON (S49)."""
    return _dumps(plan)


def _sha(value: Any) -> bytes:
    return hashlib.sha256(_dumps(value)).digest()


def facts_hash(
    contexts: Sequence[DeployContext],
    versions: Mapping[str, str],
    price_versions: Mapping[str, Mapping[str, str]],
    day_rate_usd: Decimal | None,
    held: Sequence[Held],
) -> bytes:
    """SHA-256 of everything a report's plan is worked out from (A8, S49): each workload's
    profile (features, calibration, demand, facts, bill), the answers, the versions, the Price
    List versions, the day rate and the commitments, all in a fixed order."""
    profiles = [
        {
            "workload": c.workload,
            "features": c.features,
            "static": c.static,
            "calib": c.calib,
            "present": c.present,
            "coverage": c.scaling_coverage,
            "demand": list(c.demand_h),
            "weekday": list(c.weekday_h),
            "start_how": c.start_how,
            "history": c.history,
            "traffic": c.traffic_range,
            "bill": dict(sorted(c.bill.items())),
            "facts": dict(sorted(c.extra_facts.items())),
            "caps": sorted([list(k), v] for k, v in c.roundtrip_caps.items()),
        }
        for c in sorted(contexts, key=lambda c: c.workload.workload_id)
    ]
    answers = contexts[0].answers if contexts else Answers()
    return _sha(
        {
            "profiles": profiles,
            "answers": answers,
            "versions": dict(sorted(versions.items())),
            "prices": {k: dict(sorted(v.items())) for k, v in sorted(price_versions.items())},
            "day_rate_usd": day_rate_usd,
            "held": sorted(held, key=lambda h: h.commitment_id),
        }
    )


def _catalogue_versions(versions: Mapping[str, str]) -> dict[str, str]:
    return {k: versions[k] for k in ("options", "vetoes", "moves") if k in versions}


def decision_key(e: OptionEval | MoveEval, answers: Answers, versions: Mapping[str, str]) -> bytes:
    """What an approval is tied to (S47 amended, review I4): the workload, option, variant, move
    and status, the application's answers and the options, vetoes and moves versions. A
    ``MoveEval``'s move id stands for the option and the variant."""
    if isinstance(e, MoveEval):
        option_id, variant, move_id = e.move_id, "", e.move_id
    else:
        option_id, variant, move_id = e.option_id, e.variant, e.move_id or ""
    return _sha(
        {
            "workload": e.workload_id,
            "option": option_id,
            "variant": variant,
            "move": move_id,
            "status": e.status,
            "answers": answers,
            "versions": _catalogue_versions(versions),
        }
    )


def _sign(x: Decimal | None) -> int | None:
    if x is None:
        return None
    return (x > 0) - (x < 0)


def needs_regate(approved: ReviewRow, e: OptionEval, key: bytes) -> bool:
    """True when the approval no longer holds: another ``decision_key``, a P50 saving that moved
    by more than max(25% of the approved P50, $50), or a P10 of the other sign."""
    if key != approved.decision_key:
        return True
    now = e.saving
    was50, was10 = approved.approved_saving_p50, approved.approved_saving_p10
    if now is None or was50 is None:
        return now is not None or was50 is not None
    allowed = max(REGATE_SAVING_SHIFT * abs(was50), REGATE_SAVING_FLOOR)
    if abs(now.p50 - was50) > allowed:
        return True
    return _sign(now.p10) != _sign(was10)


# --- totals ------------------------------------------------------------------------------------


def total_range(per_workload: Sequence[np.ndarray]) -> Range:
    """P10/P50/P90 of the per-draw sum across workloads (S44): never the sum of percentiles."""
    if not per_workload:
        raise ValueError("a total needs at least one workload")
    arrays = [np.asarray(a, dtype=np.float64) for a in per_workload]
    if len({a.shape for a in arrays}) != 1:
        raise ValueError("every workload must have the same draws")
    return to_range(np.sum(np.stack(arrays), axis=0))


# --- the planner -------------------------------------------------------------------------------


def _history(ctx: DeployContext) -> History:
    if ctx.history is not None:
        return ctx.history
    # No local calendar was joined: the demand as read, in UTC from ``start_how``.
    hours = len(ctx.demand_h)
    weekday = ctx.weekday_h if len(ctx.weekday_h) == hours else (True,) * hours
    return History(
        demand_h=tuple(ctx.demand_h),
        weekday_h=tuple(weekday),
        local_hour=tuple((ctx.start_how + h) % 24 for h in range(hours)),
        month_start_how=ctx.start_how,
    )


def commitment_days(ctx: DeployContext) -> tuple[Day, ...]:
    """The held commitments' daily figures for ``evaluate_replatform`` (module docstring): each
    live commitment that covers the present frees, in id order, what the bill says the
    commitments covered on the workload (all they can when the bill doesn't say), with nothing
    absorbed elsewhere (worst case). Thirty days back from the rate card's day."""
    present = ctx.present
    if not isinstance(present, OptionConfig):
        return ()
    today = ctx.rates.today
    family = present.context.get("$instance_type")
    held = sorted(
        (
            h
            for h in ctx.held
            if h.ends_at.date() > today
            and ctx.carries(h, present.option_id, present.variant, family)
        ),
        key=lambda h: h.commitment_id,
    )
    if not held:
        return ()
    covered = ctx.bill.get("commitment_covered_usd")
    month = (
        covered
        if isinstance(covered, Decimal)
        else sum((h.hourly_usd * 24 * DAYS_PER_MONTH for h in held), Decimal(0))
    )
    left = max(month, Decimal(0)) / DAYS_PER_MONTH
    out: list[Day] = []
    for h in held:
        freed = min(h.hourly_usd * 24, left)
        left -= freed
        out += [
            Day(freed, freed, Decimal(0), h.commitment_id, today - timedelta(days=i + 1))
            for i in range(30)
        ]
    return tuple(out)


def _saving_draws(tune: Sequence[MoveEval], n: int) -> np.ndarray:
    """Per draw, the sum of the recommended moves' savings: their draws, or the one figure of a
    bill-based move without draws (its P50; such a saving is one figure, P10 = P50 = P90)."""
    total = np.zeros(n)
    for m in tune:
        if m.status != "recommended":
            continue
        if m.saving_draws is not None:
            if m.saving_draws.shape != (n,):
                raise ValueError(f"{m.move_id} has {m.saving_draws.shape} draws, not {n}")
            total = total + m.saving_draws
        elif m.saving is not None:
            total = total + float(m.saving.p50)
    return total


def present_month(contexts: Sequence[DeployContext], period_days: int | None) -> Decimal:
    """The application's present cost a 730-hour month: the bill period's cost scaled as
    ``joined.bill_facts`` scales the bill (``period_days`` None: already a month)."""
    billed = sum((c.workload.month_cost_usd for c in contexts), Decimal(0))
    if period_days is None:
        return billed
    if period_days <= 0:
        raise ValueError("a bill period has at least one day")
    return (billed * HOURS_PER_MONTH / Decimal(period_days * 24)).quantize(Decimal("0.000001"))


def normalised(ctx: DeployContext) -> DeployContext:
    """The context with its order-free inputs sorted (S49)."""
    return replace(ctx, held=tuple(sorted(ctx.held, key=lambda h: h.commitment_id)))


def shared_for(
    ctx: DeployContext, gate: GateResult, *, running: bool = True, n: int = N_DRAWS
) -> SharedDraws | CouldntCheck:
    """Step 1: the workload's shared draws from its ``History`` (stable seeds, X10), or why
    there are none. The report and the daily drift check (``drift.readings``) both draw here,
    so on the same data they read the same numbers (S49)."""
    eps_abs = abs(float(gate.eps)) if gate.eps is not None else 0.0
    hist = _history(ctx)
    return draws_or_reason(
        ctx.workload.workload_id,
        hist.demand_h,
        hist.weekday_h,
        hist.local_hour,
        ctx.calib,
        eps_abs,
        running=running,
        over_limit=False,
        n=n,
    )


def make_plan(
    contexts: Sequence[DeployContext],
    gate: GateResult,
    *,
    review_on: bool,
    deadline: float | None = None,
    clock: Callable[[], float] = time.monotonic,
    running: bool = True,
    over_limit: Collection[str] = (),
    couldnt_see: Sequence[str] = (),
    day_rate_reason: str | None = None,
    period_days: int | None = None,
    stop_at: float | None = None,
    n: int = N_DRAWS,
    boundary: Boundary = NO_BOUNDARY,
) -> Plan:
    """The application's plan (module docstring). ``deadline`` is the report's break-even
    deadline on ``clock`` (default: ``clock()`` now plus ``BREAKEVEN_BUDGET_S``); ``running``
    whether the profile job runs for the connection and ``over_limit`` the workloads stored over
    the profiling limit (their outdated profiles' reason keys); ``couldnt_see`` the "What we
    couldn't see" keys (Task 41). An ``over_limit`` workload is never profiled again, so it has
    no plan, only ``profile_outdated_over_limit`` (a listed id with no context too: the report
    reads no lines for it). ``stop_at`` (``clock`` time) is the report job's own timeout:
    passed it, the planner stops at its next step with ``PlanTimeoutError``. ``boundary``:
    what the report carries over from the previous ready report and the daily drift check
    (``rank.recommend``)."""

    def in_time() -> None:
        if stop_at is not None and clock() >= stop_at:
            raise PlanTimeoutError("the report's time ran out while planning")

    when = deadline if deadline is not None else clock() + BREAKEVEN_BUDGET_S
    if stop_at is not None:
        when = min(when, stop_at)  # the break-even curves stop in time too
    ordered = [normalised(c) for c in sorted(contexts, key=lambda c: c.workload.workload_id)]
    day_rate_set = any(c.day_rate_usd is not None for c in ordered)
    staged: list[tuple[DeployContext, list[MoveEval], list[OptionEval], Decimal | None, str | None]]
    staged = []
    tune_draws: list[np.ndarray] = []
    for ctx in ordered:
        in_time()
        wid = ctx.workload.workload_id
        if wid in over_limit:
            staged.append((ctx, [], [], None, PROFILE_OUTDATED_OVER_LIMIT))
            continue
        shared = shared_for(ctx, gate, running=running, n=n)
        in_time()
        tune = evaluate_tune(ctx, shared, gate=gate)
        in_time()
        if not isinstance(shared, SharedDraws):
            if any(m.status == "recommended" and m.saving is not None for m in tune):
                tune_draws.append(_saving_draws(tune, n))
            staged.append((ctx, tune, [], None, shared.reason_key))
            continue
        draws_n = shared.months.shape[0]
        tp = tuned_present(ctx, tune, n=draws_n)
        tuned_month: Decimal | None = None
        if isinstance(tp.config, OptionConfig):
            month = config_month(ctx, shared, tp.config)
            if isinstance(month, np.ndarray):
                tuned_month = to_range(tp.month(month)).p50
        options = evaluate_replatform(
            ctx,
            tp,
            gate,
            shared,
            deadline=when,
            clock=clock,
            today=ctx.rates.today,
            days=commitment_days(ctx),
        )
        tune_draws.append(_saving_draws(tune, draws_n))
        staged.append((ctx, tune, options, tuned_month, None))
    in_time()
    ranked = recommend(
        [e for _, _, options, _, _ in staged for e in options],
        gate,
        day_rate_set,
        review_on,
        boundary=boundary,
    )
    by_workload: dict[str, list[OptionEval]] = {}
    for e in ranked:
        by_workload.setdefault(e.workload_id, []).append(e)
    workloads: list[WorkloadPlan] = []
    for ctx, tune, _, tuned_month, reason in staged:
        wid = ctx.workload.workload_id
        moves, options = order(tune, by_workload.get(wid, []))
        workloads.append(
            WorkloadPlan(wid, tuple(moves), tuple(options), tuned_month, reason, ctx.traffic_range)
        )
    seen = {w.workload_id for w in workloads}
    workloads.extend(
        WorkloadPlan(wid, (), (), None, PROFILE_OUTDATED_OVER_LIMIT)
        for wid in sorted(set(over_limit) - seen)
    )
    workloads.sort(key=lambda w: w.workload_id)
    present = present_month(ordered, period_days)
    saving_total = total_range(tune_draws) if tune_draws else None
    after_total = None
    if tune_draws:
        after_total = total_range([float(present) - np.sum(np.stack(tune_draws), axis=0)])
    versions: dict[str, object] = {}
    if ordered:
        versions = {
            "options": ordered[0].catalogue.options_version,
            "vetoes": ordered[0].catalogue.vetoes_version,
            "moves": ordered[0].moves.moves_version,
        }
    method: dict[str, object] = {
        **draws.method(),
        "n_draws": n,
        "seed_rule": SEED_RULE,
        "simulator": SIMULATOR_VERSION,
        "breakeven_budget_s": BREAKEVEN_BUDGET_S,
        "conflict_order": list(CONFLICT_ORDER),
        **versions,
    }
    return Plan(
        method=method,
        gate=gate,
        workloads=tuple(workloads),
        present_month_usd=present,
        after_tune_month_usd=after_total.p50 if after_total is not None else present,
        couldnt_see=tuple(couldnt_see),
        tune_saving_total=saving_total,
        after_tune_total=after_total,
        day_rate_reason=day_rate_reason,
        period_days=period_days,
        present_reason=(
            SHORT_PERIOD if period_days is not None and period_days < SHORT_PERIOD_DAYS else None
        ),
    )
