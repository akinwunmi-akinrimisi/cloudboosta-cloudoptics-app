"""Ranking and the recommendation gates (ADR-024 §4.9; plan Task 23).

``recommend`` applies §4.9 to the re-platform options ``replatform.evaluate_replatform`` gives.
An option is **recommended** only if all of these hold:

- the application passed the gate (§4.3);
- no veto blocks it (no true veto, no unknown ``block`` veto: its status is ``listed``);
- P10 monthly saving against the T-present > 0;
- P50 payback ≤ ``MAX_PAYBACK_MONTHS`` (12) when a day rate is set;
- confidence ≥ medium.

**M31** (App Runner → Express Mode) is status-driven: exempt from the P10 and payback
conditions and shown even when it costs more, with the difference stated
(``report.copy.status_driven_text``); the gate, veto and confidence conditions still apply.

At most one recommendation per workload: the highest P50 saving per engineer-day (the effort's
likely value), ties by option id, variant and front door. Every other option keeps its status
with a plain reason key: ``costs_more``, ``couldnt_price:<why>``, ``blocked:<veto>``,
``couldnt_check:<what>``, ``not_enough_history``, ``gate_failed``, and three this task adds:
``low_confidence``, ``payback_too_long`` and ``lower_ranked`` (another option of the workload
is recommended). ``review_needed`` is ``review_on and status == "recommended"`` (X5).

``order`` puts the stay-and-tune moves first, by P50 saving per engineer-day, then the
re-platform options: recommended first, then by P50 saving (§4.9). The resilience moves M11 and
M12 go first once ADR-023 S5 builds them (none here).

Pure (S40); deterministic (S49): every sort has a total key.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace
from decimal import Decimal
from typing import Protocol

from cloudoptics.costmap.deploy.gate import GateResult
from cloudoptics.costmap.deploy.payback import MAX_PAYBACK_MONTHS
from cloudoptics.costmap.deploy.replatform import OptionEval
from cloudoptics.costmap.deploy.types import Range

__all__ = ["STATUS_DRIVEN_MOVES", "MoveEvalLike", "order", "per_day", "recommend"]

#: Moves driven by a service's status rather than price (§4.9).
STATUS_DRIVEN_MOVES = frozenset({"M31"})
_OK_CONFIDENCE = frozenset({"high", "medium"})


class MoveEvalLike(Protocol):
    """What ``order`` reads from Task 19's ``MoveEval`` (plan Task 19: ``move_id``, ``saving``
    and ``effort_days`` as (low, likely, high))."""

    @property
    def move_id(self) -> str: ...

    @property
    def saving(self) -> Range | None: ...

    @property
    def effort_days(self) -> tuple[float, float, float] | None: ...


def per_day(saving: Range | None, effort: tuple[float, float, float] | None) -> Decimal:
    """P50 saving a month per engineer-day (the effort's likely value). No saving, no effort
    data or an effort of 0 days sorts last (#177 review minor 4: fail closed, never the whole
    saving); ``_rank`` orders those among themselves by saving."""
    if saving is None or effort is None:
        return Decimal("-Infinity")
    days = Decimal(repr(float(effort[1])))
    return saving.p50 / days if days > 0 else Decimal("-Infinity")


def _rank(saving: Range | None, effort: tuple[float, float, float] | None) -> tuple[Decimal, ...]:
    """Sort key, smallest first: saving per engineer-day, then the saving itself."""
    p50 = saving.p50 if saving is not None else Decimal("-Infinity")
    return (-per_day(saving, effort), -p50)


def _why_not(e: OptionEval, gate: GateResult, day_rate_set: bool) -> str | None:
    """Why a ``listed`` option is not a candidate, or ``None`` when it is."""
    if gate.status != "pass":
        return "gate_failed"
    if e.confidence not in _OK_CONFIDENCE:
        return e.reason_key or "low_confidence"
    if e.move_id in STATUS_DRIVEN_MOVES:
        return None
    if e.saving is None or e.saving.p10 <= 0:
        return "costs_more"
    if day_rate_set:
        p50 = e.payback.p50 if e.payback is not None else None
        if p50 is None or p50 > MAX_PAYBACK_MONTHS:
            return "payback_too_long"
    return None


def _tie(e: OptionEval) -> tuple[str, str, str]:
    return (e.option_id, e.variant, e.front_door or "")


def recommend(
    evals: Sequence[OptionEval], gate: GateResult, day_rate_set: bool, review_on: bool
) -> list[OptionEval]:
    """§4.9's gates and at most one recommendation per workload (module docstring), in the
    order given."""
    out = list(evals)
    best: dict[str, int] = {}
    for i, e in enumerate(out):
        if e.status not in ("listed", "recommended"):
            out[i] = replace(e, review_needed=False)
            continue
        why = _why_not(e, gate, day_rate_set)
        if why is not None:
            out[i] = replace(e, status="listed", reason_key=why, review_needed=False)
            continue
        out[i] = replace(e, status="listed", reason_key=None, review_needed=False)
        held = best.get(e.workload_id)
        if held is None:
            best[e.workload_id] = i
            continue
        other = out[held]
        mine = (_rank(e.saving, e.effort_days), _tie(e))
        theirs = (_rank(other.saving, other.effort_days), _tie(other))
        if mine < theirs:
            best[e.workload_id] = i
    for i, e in enumerate(out):
        if e.status != "listed" or e.reason_key is not None:
            continue
        if best.get(e.workload_id) == i:
            dearer = e.saving is not None and e.saving.p50 < 0
            out[i] = replace(
                e,
                status="recommended",
                reason_key="status_driven" if dearer else None,
                review_needed=review_on,
            )
        else:
            out[i] = replace(e, reason_key="lower_ranked")
    return out


def order[M: MoveEvalLike](
    tune: Sequence[M], replat: Sequence[OptionEval]
) -> tuple[list[M], list[OptionEval]]:
    """Stay-and-tune moves by P50 saving per engineer-day (then move id), then the re-platform
    options: recommended first, then by P50 saving, then option id (§4.9). Savings are never
    summed: a re-platform saving is already measured against the tuned present."""
    tuned = sorted(tune, key=lambda m: (_rank(m.saving, m.effort_days), m.move_id))

    def replat_key(e: OptionEval) -> tuple[int, Decimal, str, str, str, str]:
        saving = e.saving.p50 if e.saving is not None else Decimal("-Infinity")
        return (e.status != "recommended", -saving, e.workload_id, *_tie(e))

    return tuned, sorted(replat, key=replat_key)
