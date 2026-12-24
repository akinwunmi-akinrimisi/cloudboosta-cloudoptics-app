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

**The report boundary** (ADR-024 §7 as amended by PR 11's fix round 1; ``Boundary``): what the
client sees moves only when the daily drift check says so, for re-platform options (tune moves
are unchanged). ``recommend`` first ranks today's numbers as above, then, per workload:

- **The incumbent stays.** The option recommended in the latest ready report whose gate passed
  (``Boundary.held``; S8: a report whose gate failed recommends nothing), or else one the drift
  check still has as ``shown`` (``Boundary.shown``), stays recommended until the drift check
  withdraws it (or a crossed rival replaces it, below), while it is a candidate in every way
  but the day's numbers (listed, the gate passed, confidence medium or better). The numbers
  update; on a day whose rank would have demoted it (``costs_more``, ``payback_too_long``,
  ``lower_ranked``) it carries ``TRAFFIC_RECHECKING``, a plain note. An option today's rank
  recommended instead is ``listed`` with ``KEEPS_CURRENT``. Of two candidates for incumbent
  the one today's rank recommends wins, else the best by the rank's own key.
- **A crossed rival replaces it** (X16 1(d), S9): when the option today's rank recommends
  instead is ``crossed`` (``Boundary.crossed``: seven passing days in a row, the hysteresis)
  and the incumbent's own state isn't, the rival replaces it; the incumbent keeps today's
  reason (``lower_ranked``, say). When both crossed, the rival replaces it only when its last
  margin (``Boundary.crossed_margin``, the drift state's ``last_margin``; both measured
  against the same T-present, so the gap is extra saving) beats the incumbent's by at least
  ``SWAP_GAP`` (ENTER, 0.10), or when it crossed later (``Boundary.crossed_on``) with a last
  margin no lower than the incumbent's. Swapping back then needs the two margins' gap to
  swing by 0.20 or more after a swap on the gap, by 0.10 or more after a swap on a later
  crossing, or the old incumbent to cross again: a rank that alternates between two steady
  options doesn't flap. Without the two margins the incumbent stays; without the two crossing
  days only the gap can replace it.
- **No incumbent**: today's recommendation stands only on the workload's first ready report
  (``Boundary.seen`` doesn't hold it), when its drift state is ``crossed``
  (``Boundary.crossed``), or for the status-driven M31 (its reason is AWS's, not the traffic);
  otherwise it is ``listed`` with ``SAVING_NOT_STEADY`` (the drift check follows it).
- **Withdrawn** (``Boundary.withdrawn``: 14 days in a row at or below zero while shown): no
  candidate; it stays in the plan as ``listed`` with ``TRAFFIC_CHANGED`` (before any other
  reason: it is the durable one). M31 is never withdrawn by traffic. Its review rows stay live
  (the option is still in the plan) and a build request on it is marked changed
  (``deploy_reviews.sync_report``); when the drift check reinstates it (it crosses again) it can
  be recommended again under the same key, approval included.

A gate that didn't pass recommends nothing, incumbent or not (S43). ``decision_key`` leaves the
reason out, so an incumbent keeps its key, its approval and its ids; ``plan.needs_regate`` still
reopens an approval whose P10 changed sign (ARC-AC7).

``order`` puts the stay-and-tune moves first, by P50 saving per engineer-day, then the
re-platform options: recommended first, then by P50 saving (§4.9). The resilience moves M11 and
M12 go first once ADR-023 S5 builds them (none here).

Pure (S40); deterministic (S49): every sort has a total key.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import date
from decimal import Decimal
from typing import Protocol

from cloudoptics.costmap.deploy.gate import GateResult
from cloudoptics.costmap.deploy.payback import MAX_PAYBACK_MONTHS
from cloudoptics.costmap.deploy.replatform import OptionEval
from cloudoptics.costmap.deploy.types import Range

__all__ = [
    "KEEPS_CURRENT",
    "NO_BOUNDARY",
    "SAVING_NOT_STEADY",
    "STATUS_DRIVEN_MOVES",
    "SWAP_GAP",
    "TRAFFIC_CHANGED",
    "TRAFFIC_RECHECKING",
    "Boundary",
    "MoveEvalLike",
    "order",
    "per_day",
    "recommend",
]

#: Moves driven by a service's status rather than price (§4.9).
STATUS_DRIVEN_MOVES = frozenset({"M31"})
_OK_CONFIDENCE = frozenset({"high", "medium"})
#: The reason key of an option the daily drift check withdrew (module docstring).
TRAFFIC_CHANGED = "traffic_changed"
#: The note on a held recommendation today's rank would have demoted (module docstring).
TRAFFIC_RECHECKING = "traffic_rechecking"
#: Why an option today's rank recommends waits for the drift check (module docstring).
SAVING_NOT_STEADY = "saving_not_steady"
#: Why an option today's rank recommends gives way to the incumbent (module docstring).
KEEPS_CURRENT = "keeps_current"
#: How far a crossed rival's last margin must beat a crossed incumbent's to replace it: the
#: drift check's ENTER (``drift.ENTER``, which imports this module; a test pins them equal).
SWAP_GAP = Decimal("0.10")
#: Today's demotions an incumbent rides out: the day's numbers, nothing else.
_DAYS_NUMBERS = frozenset({"costs_more", "payback_too_long", "lower_ranked"})

type Item = tuple[str, str, str]


@dataclass(frozen=True)
class Boundary:
    """What a report carries over (module docstring), as (workload, option, variant) items.
    Empty, every workload's report is its first and today's rank stands."""

    #: Recommended in the latest ready report whose gate passed.
    held: frozenset[Item] = frozenset()
    #: ``shown`` in the drift state (recommended since its last crossing, not withdrawn).
    shown: frozenset[Item] = frozenset()
    #: The drift state is ``crossed`` (and not withdrawn).
    crossed: frozenset[Item] = frozenset()
    #: Withdrawn by the drift check.
    withdrawn: frozenset[Item] = frozenset()
    #: Workloads a ready report has advised on before, or the drift check follows.
    seen: frozenset[str] = frozenset()
    #: The day each crossed item crossed (its drift state's ``since``).
    crossed_on: Mapping[Item, date] = field(default_factory=dict, hash=False)
    #: Each crossed item's last margin (its drift state's ``last_margin``).
    crossed_margin: Mapping[Item, Decimal] = field(default_factory=dict, hash=False)

    def is_empty(self) -> bool:
        return not (self.held or self.shown or self.crossed or self.withdrawn or self.seen)

    def as_json(self) -> dict[str, list[list[str]] | list[str]]:
        """Sorted lists (the report's facts hash)."""
        return {
            "held": sorted(list(x) for x in self.held),
            "shown": sorted(list(x) for x in self.shown),
            "crossed": sorted(list(x) for x in self.crossed),
            "withdrawn": sorted(list(x) for x in self.withdrawn),
            "seen": sorted(self.seen),
            "crossed_on": sorted([*k, d.isoformat()] for k, d in self.crossed_on.items()),
            "crossed_margin": sorted([*k, str(m)] for k, m in self.crossed_margin.items()),
        }


#: No boundary: every workload's report is its first (the default).
NO_BOUNDARY = Boundary()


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
    evals: Sequence[OptionEval],
    gate: GateResult,
    day_rate_set: bool,
    review_on: bool,
    *,
    boundary: Boundary = NO_BOUNDARY,
) -> list[OptionEval]:
    """§4.9's gates and at most one recommendation per workload, then the report boundary
    (module docstring), in the order given."""
    return _at_boundary(
        _today(evals, gate, day_rate_set, review_on, boundary.withdrawn),
        review_on,
        boundary,
    )


def _today(
    evals: Sequence[OptionEval],
    gate: GateResult,
    day_rate_set: bool,
    review_on: bool,
    withdrawn: Collection[Item],
) -> list[OptionEval]:
    """Today's rank: §4.9's gates and at most one recommendation per workload."""
    out = list(evals)
    best: dict[str, int] = {}
    for i, e in enumerate(out):
        if e.status not in ("listed", "recommended"):
            out[i] = replace(e, review_needed=False)
            continue
        # Withdrawn comes first: it is the durable reason (14 days), any other is the day's.
        why = (
            TRAFFIC_CHANGED
            if (e.workload_id, e.option_id, e.variant) in withdrawn
            and e.move_id not in STATUS_DRIVEN_MOVES
            else _why_not(e, gate, day_rate_set)
        )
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


def _candidate(e: OptionEval) -> bool:
    """Still a candidate in every way but the day's numbers (module docstring). A gate that
    didn't pass gives every option ``gate_failed`` first, so it is never one."""
    return e.status == "recommended" or e.reason_key in _DAYS_NUMBERS


def _incumbents(today: list[OptionEval], b: Boundary) -> dict[str, int]:
    """Per workload, the index of the option that stays recommended, if any."""

    def key(e: OptionEval) -> tuple[object, ...]:
        return (e.status != "recommended", _rank(e.saving, e.effort_days), _tie(e))

    out: dict[str, int] = {}
    for pool in (b.held, b.shown):  # the previous report's first, then the drift state's
        found: dict[str, int] = {}
        for i, e in enumerate(today):
            if e.workload_id in out or not _candidate(e):
                continue
            if (e.workload_id, e.option_id, e.variant) not in pool:
                continue
            j = found.get(e.workload_id)
            if j is None or key(e) < key(today[j]):
                found[e.workload_id] = i
        out.update(found)
    for i, e in enumerate(today):
        j = out.get(e.workload_id)
        if j is not None and i != j and e.status == "recommended" and _overtakes(e, today[j], b):
            del out[e.workload_id]
    return out


def _overtakes(rival: OptionEval, incumbent: OptionEval, b: Boundary) -> bool:
    """Today's recommendation replaces the incumbent (module docstring)."""
    r = (rival.workload_id, rival.option_id, rival.variant)
    i = (incumbent.workload_id, incumbent.option_id, incumbent.variant)
    if r not in b.crossed:
        return False
    if i not in b.crossed:
        return True
    r_m, i_m = b.crossed_margin.get(r), b.crossed_margin.get(i)
    if r_m is None or i_m is None:
        return False
    if r_m - i_m >= SWAP_GAP:
        return True
    r_on, i_on = b.crossed_on.get(r), b.crossed_on.get(i)
    return r_on is not None and i_on is not None and r_on > i_on and r_m >= i_m


def _at_boundary(today: list[OptionEval], review_on: bool, b: Boundary) -> list[OptionEval]:
    """The report boundary over today's rank (module docstring)."""
    out = list(today)
    keep = _incumbents(today, b)
    for i, e in enumerate(out):
        j = keep.get(e.workload_id)
        if j is not None:
            if i == j and e.status != "recommended":
                out[i] = replace(
                    e, status="recommended", reason_key=TRAFFIC_RECHECKING, review_needed=review_on
                )
            elif i != j and e.status == "recommended":
                out[i] = replace(e, status="listed", reason_key=KEEPS_CURRENT, review_needed=False)
            continue
        if e.status != "recommended" or e.move_id in STATUS_DRIVEN_MOVES:
            continue
        if e.workload_id in b.seen and (e.workload_id, e.option_id, e.variant) not in b.crossed:
            out[i] = replace(e, status="listed", reason_key=SAVING_NOT_STEADY, review_needed=False)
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
