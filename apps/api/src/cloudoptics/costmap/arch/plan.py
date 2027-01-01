"""The architecture planner: the moves M1-M12 for one application (ADR-023 §6, §10.3).

For each move in the conflict order (resilience, removal, consolidation, schedule, type,
network: ``deploy.plan.CONFLICT_ORDER``) the planner applies the answer gates, runs the move's
detector on the graph the moves kept before produced, evaluates the move's ``detect`` predicate
(Kleene logic: an unread fact is UNKNOWN, and an UNKNOWN move is "couldn't check", never a
guess), and keeps a recommendation's change in the world for the moves after it.

**Answer gates** (ADR-023 §6; brief 5b-MOVES):

- a move that lowers reliability (M7, M9) is never shown for a live application that can be down
  for minutes or hours;
- a move that adds cost for resilience (M11, M12) is shown only for a live application, and
  asks for the answers while "live" is unanswered (unknown is not a no; #233 review minor 4);
- a move not safe without answers (M3, M4, M5, M7, M9, M11, M12) shows "needs your answers"
  until the questions it names are answered;
- a move that changes network paths carries a Security note when the data is personal or
  payment or health data.

M9 (consolidate ALBs, PR A2) is the one move that reads CloudWatch: each ALB's stored
``ConsumedLCUs``, and its request metrics where a merge adds paid rule evaluations
(``arch.lcus``), read by ``costmap.arch_lcus`` through ``cw_reader`` within the connection's
``map_cw_budget`` when the workload profile doesn't hold them already; ``ArchPlan.reads`` names
the series a card shown waits for, and the job reads those only.

Deterministic: the same input gives the same bytes (``plan_bytes``), whatever its order.
"""

from __future__ import annotations

import json
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, fields, is_dataclass
from decimal import Decimal
from functools import lru_cache
from typing import Any, Literal

from pydantic import BaseModel

from cloudoptics.costmap.arch import detect, prices
from cloudoptics.costmap.arch.model import ArchInput, Card, Confidence, Status
from cloudoptics.costmap.deploy.plan import CONFLICT_ORDER
from cloudoptics.costmap.moves.catalogue import load_moves
from cloudoptics.costmap.moves.schema import Move
from cloudoptics.costmap.options.expr import UNKNOWN, Expr, compile_expr, fact_specs
from cloudoptics.costmap.options.rates import RateCard
from cloudoptics.costmap.options.schema import PriceRef

__all__ = ["ORDER", "ArchPlan", "Card", "blocked", "gate", "make_plan", "plan_bytes"]

#: Moves of the conflict order not built yet: none since PR A2 built M9.
DEFERRED: tuple[str, ...] = ()
ORDER: tuple[str, ...] = tuple(m for m in CONFLICT_ORDER if m not in DEFERRED)
LOW_TOLERANCE = detect.LOW_TOLERANCE
SENSITIVE = ("personal", "payment_or_health")
SECURITY_NOTE = (
    "Security: this changes how traffic leaves or crosses the network, and the application "
    "holds personal or payment or health data. Check the new path with whoever approves "
    "security changes before you make it."
)
QUESTIONS = {"live": "whether it is live", "downtime": "how long it can be down"}
_RANK: Mapping[Confidence, int] = {"low": 0, "medium": 1, "high": 2}

Gate = Literal["keep", "drop", "needs_answers"]


@dataclass(frozen=True)
class ArchPlan:
    cards: tuple[Card, ...]
    #: Sums of the counted cards: saving low and high, and the cost resilience adds.
    saves_low: Decimal
    saves_high: Decimal
    costs_more: Decimal
    #: Price List references the cached card could not answer: the price job fetches them.
    missing: tuple[tuple[PriceRef, str], ...]
    order: tuple[str, ...]
    #: The architecture moves' own version (``MoveCatalogue.arch_version``), never S5b's.
    arch_version: str
    #: (ALB node id, ``lcus.SERIES`` kind) for each CloudWatch series a card shown waits for
    #: (M9, after the moves kept before): the route queues their read and the job reads only
    #: those, never one for an ALB no move still wants (PR #279 review n-r1-7).
    reads: tuple[tuple[str, str], ...] = ()


def _score(move: Move, pillar: str) -> int:
    for p in move.pillars:
        if p.pillar == pillar:
            return p.score if isinstance(p.score, int) else 0
    return 0


def _needed(move: Move) -> list[str]:
    return [r.split(".", 1)[1] for r in move.requires if r.startswith("answers.")]


def gate(move: Move, answers: Mapping[str, str | None]) -> Gate:
    live, down = answers.get("live"), answers.get("downtime")
    if _score(move, "reliability") < 0 and live == "live" and down in LOW_TOLERANCE:
        return "drop"
    if _score(move, "cost_optimisation") < 0 and live is not None and live != "live":
        return "drop"
    if move.safe_without_answers != "yes" and any(not answers.get(k) for k in _needed(move)):
        return "needs_answers"
    return "keep"


def blocked(move: Move, keys: frozenset[str], kept: Sequence[tuple[str, frozenset[str]]]) -> bool:
    """A move conflicting with one already shown on the same resources is not shown (§10.3:
    the earlier move in the conflict order wins)."""
    return any(other in move.conflicts_with and keys & theirs for other, theirs in kept)


@lru_cache
def _expr(src: str) -> Expr:
    return compile_expr(src, frozenset(fact_specs()))


def _kinds(ctx: detect.Ctx, subject: Sequence[str]) -> tuple[str, ...]:
    return tuple(sorted({ctx.by_id[i].kind for i in subject if i in ctx.by_id}))


def _unread(move: Move, facts: Mapping[str, object]) -> str:
    """Why an UNKNOWN detection couldn't be checked when its detector gave no reason: the facts
    it couldn't read, by name (#233 review minor 3)."""
    names = sorted(n for n in _expr(move.detect).names if facts.get(n) is None)
    return f"We couldn't read what this move needs: {', '.join(names)}."


def _confidence(move: Move, base: Confidence, facts: Mapping[str, object]) -> Confidence:
    out = base
    for rule in move.confidence_rules:
        cap: Confidence = rule.cap
        if _expr(rule.when).eval(facts) is True and _RANK[cap] < _RANK[out]:
            out = cap
    return out


def make_plan(
    inp: ArchInput, card: RateCard, misses: Collection[prices.Key] = frozenset()
) -> ArchPlan:
    catalogue = load_moves()
    ctx = detect.Ctx(inp, prices.Pricer(card, frozenset(misses)))
    asked = {f"answers.{k}": v for k, v in sorted(inp.answers.items()) if v is not None}
    sensitive = inp.answers.get("sensitivity") in SENSITIVE
    out: list[Card] = []
    shown: list[tuple[str, frozenset[str]]] = []
    counted_recs: set[str] = set()
    reads: set[tuple[str, str]] = set()
    for move_id in ORDER:
        move = catalogue.moves[move_id]
        verdict = gate(move, inp.answers)
        if verdict == "drop":
            continue
        found = detect.linked(ctx, move) if move.linked_rules else detect.FORMULAS[move_id](ctx)
        for cand in found:
            facts = {**asked, **{k: v for k, v in cand.facts.items() if v is not None}}
            hit = _expr(move.detect).eval(facts)
            if hit is False:
                continue
            money = cand.money
            if money is not None and money.direction == "saves" and money.high <= 0:
                continue  # nothing to save (a free tier, or transfer eats the saving)
            if blocked(move, cand.keys, shown):
                continue
            status: Status = "recommended"
            reason = None
            if verdict == "needs_answers":
                status, money = "needs_answers", None
                unasked = [QUESTIONS.get(k, k) for k in _needed(move) if not inp.answers.get(k)]
                reason = f"Needs your answers first: {', '.join(unasked)}."
            elif hit is UNKNOWN:
                status, money = "couldnt_check", None
                reason = cand.reason or _unread(move, facts)
            elif money is None and not cand.free:
                status, reason = "couldnt_check", cand.reason or detect.NO_BILL
            rec = cand.rec
            counted = (
                status == "recommended"
                and money is not None
                and (rec is None or rec.id not in counted_recs)
            )
            if rec is not None and counted:
                counted_recs.add(rec.id)
            notes = cand.notes + ((SECURITY_NOTE,) if move.changes_network and sensitive else ())
            out.append(
                Card(
                    move_id=move_id,
                    subject=tuple(sorted(cand.subject)),
                    status=status,
                    reason=reason,
                    money=money,
                    confidence=_confidence(move, cand.confidence, facts),
                    counted=counted,
                    notes=notes,
                    assumptions=cand.assumptions,
                    prices=cand.prices if money is not None else (),
                    recommendation_id=rec.id if rec else None,
                    rule_id=rec.rule_id if rec else None,
                    facts=dict(sorted(cand.facts.items())),
                    iac=cand.iac or _kinds(ctx, cand.subject),
                )
            )
            shown.append((move_id, cand.keys))
            reads.update(cand.reads)
            if rec is not None:
                ctx.world.used_recs.add(rec.id)
            # The change is what we recommend even when only its price is unknown; a move
            # whose detection is UNKNOWN or that waits for answers changes nothing.
            if hit is True and verdict == "keep" and cand.apply is not None:
                cand.apply(ctx.world)
    zero = Decimal("0.00")
    saves = [c.money for c in out if c.counted and c.money and c.money.direction == "saves"]
    more = [c.money for c in out if c.counted and c.money and c.money.direction == "costs_more"]
    missing = sorted(ctx.pricer.missing.items())
    return ArchPlan(
        cards=tuple(out),
        saves_low=sum((m.low or zero for m in saves), zero),
        saves_high=sum((m.high for m in saves), zero),
        costs_more=sum((m.high for m in more), zero),
        missing=tuple(v for _, v in missing),
        order=ORDER,
        arch_version=catalogue.arch_version,
        reads=tuple(sorted(reads)),
    )


def _plain(value: Any) -> Any:
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, BaseModel):
        return value.model_dump(mode="json")
    if is_dataclass(value) and not isinstance(value, type):
        return {f.name: _plain(getattr(value, f.name)) for f in fields(value)}
    if isinstance(value, Mapping):
        return {str(k): _plain(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [_plain(v) for v in value]
    if isinstance(value, set | frozenset):
        return sorted(_plain(v) for v in value)
    return value


def plan_bytes(plan: ArchPlan) -> bytes:
    """The plan as canonical JSON (sorted keys, no spaces, money as strings)."""
    data = _plain(plan)
    data["missing"] = [{"ref": ref, "region": region} for ref, region in data["missing"]]
    return json.dumps(data, sort_keys=True, separators=(",", ":")).encode()
