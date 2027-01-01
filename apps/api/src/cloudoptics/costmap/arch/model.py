"""The architecture planner's inputs and outputs (pure data; ADR-023 §6, §9)."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Literal

from cloudoptics.costmap.model import MapNodeRecord

Status = Literal["recommended", "needs_answers", "couldnt_check"]
Direction = Literal["saves", "costs_more"]
Basis = Literal["recommendation", "bill", "price_list", "bill_and_price_list"]
Confidence = Literal["low", "medium", "high"]


@dataclass(frozen=True)
class Rec:
    """An open, primary ``recommendation`` row of an analysis rule (``analysis/``)."""

    id: str
    rule_id: str
    account_id: str
    region: str | None
    resource_id: str
    arn: str | None
    saving_usd: Decimal
    cost_now_usd: Decimal | None
    cost_after_usd: Decimal | None
    confidence: str


@dataclass(frozen=True)
class LambdaUse:
    """A function's x86 duration on the bill over the cost period (usage type
    ``Lambda-GB-Second``; the Arm one is ``Lambda-GB-Second-ARM``)."""

    x86_gb_seconds: Decimal
    x86_cost_usd: Decimal


@dataclass(frozen=True)
class LcuRead:
    """An ALB's stored hourly ``ConsumedLCUs`` or ``RequestCount`` (Sum) over the last
    ``lcus.DAYS`` days (M9): the busiest hour, None when no hour has a point, and how many hours
    have one."""

    peak: Decimal | None
    hours: int


@dataclass(frozen=True)
class ArchInput:
    """One application on its costed snapshot.

    ``nodes``: its nodes and the network around them (subnets, route tables, NAT gateways and
    gateway endpoints of its VPCs). ``shares``: the application's share of each node it uses
    (``map_membership``); a node absent here is not the application's. ``cost``: each node's
    bill over the period by usage group (``map_cost``, the whole node). ``users``: for a NAT
    gateway or an ALB, the answers of every application using it. ``answers``: this
    application's (``live``, ``downtime``, ``sensitivity``; None when unanswered). ``lcus``: each
    ALB's ``ConsumedLCUs`` read (M9) and ``requests`` each of its request metrics
    (``lcus.REQUEST_METRICS``) by name; a series absent from either wasn't read, and
    ``lcu_reasons`` says why by node id (the route's, from the connection's CloudWatch state
    and the read's job). ``calls``: the snapshot's verdict of each
    describe call by Region (``coverage`` ``calls``: ``ok``, ``denied``, ...), so a list that
    wasn't read is never read as empty."""

    nodes: tuple[MapNodeRecord, ...]
    shares: Mapping[str, Decimal]
    answers: Mapping[str, str | None]
    period_days: int
    cost: Mapping[str, Mapping[str, Decimal]] = field(default_factory=dict)
    users: Mapping[str, tuple[Mapping[str, str | None], ...]] = field(default_factory=dict)
    recs: tuple[Rec, ...] = ()
    lambda_use: Mapping[str, LambdaUse] = field(default_factory=dict)
    lcus: Mapping[str, LcuRead] = field(default_factory=dict)
    requests: Mapping[str, Mapping[str, LcuRead]] = field(default_factory=dict)
    lcu_reasons: Mapping[str, str] = field(default_factory=dict)
    calls: Mapping[str, Mapping[str, str]] = field(default_factory=dict)


@dataclass(frozen=True)
class Money:
    """A month (730 hours) of saving or of added cost, in USD. ``low`` None: up to ``high``, the
    low end being under a cent (M9, PR #279 review n-r1-5)."""

    direction: Direction
    low: Decimal | None
    high: Decimal
    basis: Basis


@dataclass(frozen=True)
class PriceUsed:
    """One Price List rate a formula read, with its dates (ADR-023 §5)."""

    name: str
    sku: str
    usd: Decimal
    unit: str
    version: str
    publication_date: str


@dataclass(frozen=True)
class Card:
    move_id: str
    #: The node ids the move changes, sorted.
    subject: tuple[str, ...]
    status: Status
    #: Why there is no figure (``needs_answers``, ``couldnt_check``); None otherwise.
    reason: str | None
    money: Money | None
    confidence: Confidence
    #: Whether ``money`` adds to the application's totals.
    counted: bool
    notes: tuple[str, ...]
    assumptions: tuple[str, ...]
    prices: tuple[PriceUsed, ...]
    recommendation_id: str | None
    rule_id: str | None
    #: The ``arch.*`` facts the detection read.
    facts: Mapping[str, object]
    #: The node kinds whose IaC templates the card shows (``IacSnippet.kinds``).
    iac: tuple[str, ...] = ()
