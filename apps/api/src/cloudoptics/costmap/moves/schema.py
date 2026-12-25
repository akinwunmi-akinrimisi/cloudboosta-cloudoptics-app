"""Move schema (ADR-024 §5, §6.1; plan Task 12).

A move is a change we may recommend: an *architecture* move on the application's resources
(M1-M12, ADR-023 §6), a *tune* inside the present deployment model (M13-M23) or a *re-platform*
to another model (M24-M29, M31, M32, M35, M36). The catalogue holds what AWS says and what we
estimate; it never holds a number of dollars. ``saving`` is prose naming the §4/§5
formula (display only); money comes from the simulator and the rate card at run time.

Pillars are in the ADR-023 order: operational excellence, security, reliability, performance
efficiency, cost optimisation, sustainability. A score is -2..+2; ``"±"`` is allowed only for
M31's cost pillar (App Runner → Express Mode is driven by App Runner's status, not by price).
"""

from __future__ import annotations

from datetime import date
from typing import Literal

from pydantic import Field, model_validator

from cloudoptics.costmap.options.schema import (
    ConfidenceRule,
    LaxDecimal,
    Source,
    SourcedText,
    _Model,
)

PILLARS = (
    "operational_excellence",
    "security",
    "reliability",
    "performance_efficiency",
    "cost_optimisation",
    "sustainability",
)
Kind = Literal["architecture", "tune", "replatform"]
Safe = Literal["yes", "no", "forecast_only", "target_tracking_only"]
#: The only move and pillar where "±" is allowed (§6.1).
SPLIT_SCORE = ("M31", "cost_optimisation")
#: ADR-023 §6: the architecture moves are M1-M12.
ARCHITECTURE_IDS = range(1, 13)


class Pillar(_Model):
    pillar: Literal[
        "operational_excellence",
        "security",
        "reliability",
        "performance_efficiency",
        "cost_optimisation",
        "sustainability",
    ]
    score: int | Literal["±"]
    reason: str = Field(min_length=3)

    @model_validator(mode="after")
    def _range(self) -> Pillar:
        if isinstance(self.score, int) and not -2 <= self.score <= 2:
            raise ValueError(f"{self.pillar}: score {self.score} outside -2..+2")
        return self


class IacSnippet(_Model):
    format: Literal["cloudformation", "terraform"]
    template: str = Field(min_length=1)
    #: Architecture moves: the map node kinds this template is for, so an ElastiCache card shows
    #: the ElastiCache template (#233 review minor 5); empty: every card of the move.
    kinds: list[str] = Field(default_factory=list)


class Move(_Model):
    id: str = Field(pattern=r"^M\d{1,2}$")
    title: str
    kind: Kind
    detect: str
    #: Each entry is an answer the move needs (``answers.<name>``), a veto id (``V-…``) checked
    #: before the move is shown, or ``template:<version>`` (the customer's access template).
    requires: list[str] = Field(default_factory=list)
    conflicts_with: list[str] = Field(default_factory=list)
    target_options: list[str] = Field(default_factory=list)
    saving: str
    # strict=False on the tuples only: YAML gives lists (the items stay strict).
    pillars: tuple[Pillar, Pillar, Pillar, Pillar, Pillar, Pillar] = Field(strict=False)
    wa_bp: list[str] = Field(min_length=1)
    sources: list[Source] = Field(min_length=1)
    confidence_rules: list[ConfidenceRule] = Field(default_factory=list)
    steps: list[str] = Field(min_length=1)
    iac: list[IacSnippet] = Field(default_factory=list)
    rollback: str
    safe_without_answers: Safe
    effort_days: tuple[LaxDecimal, LaxDecimal, LaxDecimal] | None = Field(None, strict=False)
    dual_run_days: tuple[LaxDecimal, LaxDecimal] | None = Field(None, strict=False)
    claims: list[SourcedText] = Field(default_factory=list)
    #: Architecture moves only (ADR-023 §6 "Not repeated here"): the ``analysis/`` rules whose
    #: open recommendation *is* this move's detection and saving (no second formula).
    linked_rules: list[str] = Field(default_factory=list)
    #: Architecture moves only: the move changes how traffic leaves or crosses the network, so
    #: "personal" or "payment or health" data adds a Security note (ADR-023 §6 answer gates).
    changes_network: bool = False
    verified_at: date

    @model_validator(mode="after")
    def _rules(self) -> Move:
        names = tuple(p.pillar for p in self.pillars)
        if names != PILLARS:
            raise ValueError(f"{self.id}: pillars must be {PILLARS} in that order, got {names}")
        for p in self.pillars:
            if p.score == "±" and (self.id, p.pillar) != SPLIT_SCORE:
                raise ValueError(f"{self.id}: '±' is only allowed for M31 cost_optimisation")
        number = int(self.id[1:])
        if (self.kind == "architecture") != (number in ARCHITECTURE_IDS):
            raise ValueError(f"{self.id}: M1-M12 and only they are architecture moves")
        if self.kind != "architecture" and (self.linked_rules or self.changes_network):
            raise ValueError(f"{self.id}: linked_rules and changes_network are architecture only")
        asks = any(r.startswith("answers.") for r in self.requires)
        if self.kind == "architecture" and self.safe_without_answers == "no" and not asks:
            raise ValueError(f"{self.id}: a move not safe without answers names them")
        if self.kind == "replatform":
            if self.safe_without_answers != "no":
                raise ValueError(f"{self.id}: a re-platform move is never safe without answers")
            if not self.target_options:
                raise ValueError(f"{self.id}: a re-platform move names its target options")
        if self.effort_days is not None:
            lo, mode, hi = self.effort_days
            if not 0 <= lo <= mode <= hi:
                raise ValueError(f"{self.id}: effort_days must be min <= mode <= max")
        if (
            self.dual_run_days is not None
            and not 0 <= self.dual_run_days[0] <= self.dual_run_days[1]
        ):
            raise ValueError(f"{self.id}: dual_run_days must be min <= max")
        keys = [s.key for s in self.sources]
        if len(keys) != len(set(keys)):
            raise ValueError(f"{self.id}: duplicate source keys")
        for claim in self.claims:
            if claim.source not in keys:
                raise ValueError(f"{self.id}: claim cites unknown source {claim.source}")
        if self.id in self.conflicts_with:
            raise ValueError(f"{self.id}: a move cannot conflict with itself")
        return self
