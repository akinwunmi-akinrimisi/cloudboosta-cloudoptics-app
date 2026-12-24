"""The application diagram's data (ADR-023 sections 7, 9 and 11; cost map stage 4 Task 4).

``GET /v1/tenants/{t}/map/applications/{g}/diagram`` (viewers and up; ``require_role``, so a
connect-invite session never gets here; a group outside the path's workspace is a 404, with
row-level security as the second layer).

- **Topology** is the newest built snapshot, the same one the review screen reads
  (``group_routes._base_snapshot``), placed by ``diagram.draw``.
- **Costs** are attached only when that snapshot is the connection's newest costed one, with the
  cost routes' own SQL and rounding (``cost_routes.line_costs``, ``GROUP_COST``). Otherwise
  ``costState`` says why (``pending``, ``no_bills``, ``none``) and every money field is null:
  costs from one snapshot are never drawn on another's resources (ambiguity A1).
- ``totalUsd`` is the application's total (``GROUP_COST``, rounded once, as the costs route's
  ``costUsd``); each drawn node's ``allocatedUsd`` is the costs route's line. ``notDrawnUsd`` is
  the left-out members' own money: their lines, plus one sum for members past ``MAX_MEMBERS``.
  ``roundingUsd`` is what per-line rounding leaves: total - drawn - not drawn, at most half a
  micro-dollar per rounding (the total, each line, each line's usage-type groups). It is shown,
  never folded into ``notDrawnUsd``, so that is 0 when nothing is left out.
- Every amount also comes as its reader sees it (``…Shown``, ``costmap.local``): each cost at
  the rates of its own days, rounded once. The drawn resources, the members not drawn and the
  rounding part are shared out to whole minor units with the total (the #149 rule), and each
  box's figure is the sum of the shared-out resources inside it, so the figures shown add up.
- ``notTiedUsd`` is data transfer not tied to a resource (``region_unattributed``; ADR-023 A5).
  Credits, tax, support and other charges with no resource are in ``notTiedBreakdown``, by the
  costs route's categories (``cost_routes.NOT_TIED``). Neither is added to the total.
- **Reads** only the application's neighbourhood: its members, what is one edge from them, the
  subnets and VPCs those sit in, and the edges touching all of these. That is everything
  ``diagram.draw`` looks at (target groups and their interfaces, route tables, Auto Scaling
  groups, cluster instances); the drawing equals one over the whole snapshot (tested).
  Kinds and possible uses for the list come from every member, not only those drawn.
- Labels are names or short ids, never ARNs. ``icons`` follows ``costmap_aws_icons`` (Q6).

Reads only: no AWS call, no write, no outside service (S38).
"""

from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any, Literal

from fastapi import APIRouter
from pydantic import Field
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from cloudoptics.costmap import build, cost_routes, couldnt_see, diagram, group_routes, local
from cloudoptics.costmap.cost_routes import Fx, Line, Period
from cloudoptics.costmap.diagram import BoxKind
from cloudoptics.costmap.graph import Edge
from cloudoptics.costmap.routes import CouldntSee
from cloudoptics.fx.shown import ShownMoney
from cloudoptics.identity.deps import Session, ViewerAccess
from cloudoptics.platform.api import ApiModel
from cloudoptics.platform.settings import get_settings

router = APIRouter(prefix="/v1/tenants/{tenant_id}", tags=["map"])

# One cap with the costs route's lines (S23), so every drawn or left-out member has its line.
MAX_MEMBERS = cost_routes.MAX_LINES
MAX_EDGES = 5000
ICON_SET = "2026-07-31"

SNAPSHOT = text("SELECT finished_at, coverage FROM map_snapshot WHERE id = :s")
GROUP_NODES = text(
    "SELECT m.node_id, m.role, m.confidence, n.kind, n.name, n.native_id "
    "FROM map_membership m JOIN map_node n ON n.snapshot_id = m.snapshot_id "
    "AND n.node_id = m.node_id WHERE m.snapshot_id = :s AND m.group_id = :g "
    "ORDER BY (m.role <> 'member'), n.kind, m.node_id LIMIT :limit"
)
GROUP_SIZE = text("SELECT count(*) FROM map_membership WHERE snapshot_id = :s AND group_id = :g")
# Groups (not rejected) each node is in: more than one means shared.
NODE_GROUPS = text(
    "SELECT m.node_id, count(DISTINCT m.group_id) AS n FROM map_membership m "
    "JOIN map_group g ON g.id = m.group_id WHERE m.snapshot_id = :s AND m.node_id = ANY(:ids) "
    "AND g.status <> 'rejected' GROUP BY m.node_id"
)
GROUP_KINDS = text(
    "SELECT n.kind, count(*) FILTER (WHERE m.confidence = 'low') AS low FROM map_membership m "
    "JOIN map_node n ON n.snapshot_id = m.snapshot_id AND n.node_id = m.node_id "
    "WHERE m.snapshot_id = :s AND m.group_id = :g GROUP BY n.kind ORDER BY n.kind"
)
EDGES_AROUND = text(
    "SELECT src, dst, kind, provenance, evidence, confidence FROM map_edge "
    "WHERE snapshot_id = :s AND (src = ANY(:ids) OR dst = ANY(:ids)) ORDER BY src, dst, kind"
)
NODES_BY_ID = text(
    "SELECT node_id, kind, arn, native_id, account_id, region, az, vpc_id, subnet_id, name, "
    "tags, cfn_stack, attrs, subnet_type FROM map_node WHERE snapshot_id = :s "
    "AND node_id = ANY(:ids) ORDER BY node_id"
)
# Subnets and VPCs by AWS id (the nodes name them by id, not by node_id).
PLACES = text(
    "SELECT node_id, kind, arn, native_id, account_id, region, az, vpc_id, subnet_id, name, "
    "tags, cfn_stack, attrs, subnet_type FROM map_node WHERE snapshot_id = :s "
    "AND kind IN ('subnet', 'vpc') AND native_id = ANY(:natives) ORDER BY node_id"
)
DATA_TRANSFER_NOT_TIED = text(
    "SELECT coalesce(sum(cost_usd), 0) FROM map_cost WHERE snapshot_id = :s "
    "AND bucket = 'region_unattributed'"
)
# The application's money on members past the first :skip (in the GROUP_NODES order).
PAST_CAP_COST = text(
    "SELECT coalesce(sum(c.cost_usd * coalesce(p.share, 0)), 0) FROM (SELECT m.node_id, m.share "
    "FROM map_membership m JOIN map_node n ON n.snapshot_id = m.snapshot_id "
    "AND n.node_id = m.node_id WHERE m.snapshot_id = :s AND m.group_id = :g "
    "ORDER BY (m.role <> 'member'), n.kind, m.node_id OFFSET :skip) p JOIN map_cost c "
    "ON c.snapshot_id = :s AND c.node_id = p.node_id AND c.bucket = 'node'"
)

CostState = Literal["ready", "pending", "no_bills", "none"]


class DiagramBoxOut(ApiModel):
    box_id: str
    kind: BoxKind
    label: str
    parent: str | None
    subnet_type: Literal["public", "private", "isolated"] | None


class DiagramNodeOut(ApiModel):
    node_id: str
    kind: str
    label: str
    short_id: str
    box_id: str
    role: Literal["member", "shared_use"]
    shared: bool  # used by more than one application: dashed outline and "shared"
    possible: bool  # confidence 'low': "possible", no money
    spans_azs: int
    asg: str | None
    standby_az: str | None
    node_cost_usd: Decimal | None  # None before costing
    allocated_usd: Decimal | None  # None before costing, or when possible
    node_cost_shown: ShownMoney | None = None  # context ("of y"), rounded on its own
    allocated_shown: ShownMoney | None = None  # shared out with the diagram's total
    share: Decimal | None
    rule: str | None
    note: str | None
    source: Literal["bill", "aws_split"] | None


class DiagramEdgeOut(ApiModel):
    src: str
    dst: str
    kind: str
    provenance: Literal["config", "derived", "inferred", "customer", "bill"]
    confidence: Literal["high", "medium", "low"] | None
    via: list[str]


class Diagram(ApiModel):
    group_id: uuid.UUID
    connection_id: uuid.UUID
    snapshot_id: uuid.UUID | None
    name: str
    status: group_routes.Status
    diagram_version: str
    snapshot_at: datetime | None
    cost_state: CostState
    period: Period | None
    fx: Fx | None
    fx_missing: bool
    total_usd: Decimal | None  # GROUP_COST: every line of the application
    not_drawn_usd: Decimal | None  # the left-out members' own lines (and past the cap)
    rounding_usd: Decimal | None  # total - drawn - not drawn: per-line rounding only
    not_tied_usd: Decimal | None  # data transfer, connection-level, never in the total (A5)
    not_tied_breakdown: list[cost_routes.CategoryCost]  # the other no-resource charges
    # The same in the reader's currency (``costmap.local``): shared out, so they add up.
    total_shown: ShownMoney | None = None
    not_drawn_shown: ShownMoney | None = None
    rounding_shown: ShownMoney | None = None
    not_tied_shown: ShownMoney | None = None
    shared_shown: ShownMoney | None = None
    box_shown: dict[str, ShownMoney] = Field(default_factory=dict)
    icons: Literal["aws", "neutral"]
    icon_set: str
    boxes: list[DiagramBoxOut]
    nodes: list[DiagramNodeOut]
    edges: list[DiagramEdgeOut]
    truncated: bool
    couldnt_see: list[CouldntSee]


async def _cost_state(
    session: AsyncSession, tenant_id: uuid.UUID, connection_id: uuid.UUID, drawn: uuid.UUID | None
) -> tuple[CostState, Any]:
    """``ready`` with the costed row only when the drawn snapshot is the costed one."""
    newest = (
        await session.execute(cost_routes.NEWEST_GOOD, {"t": tenant_id, "c": [connection_id]})
    ).first()
    row = await cost_routes._costed(session, connection_id)
    if drawn is not None and row is not None and row.id == drawn:
        return "ready", row
    if cost_routes.without_bills(newest, row):
        return "no_bills", None
    return ("pending" if newest is not None else "none"), None


def _place_ids(rows: list[Any]) -> set[str]:
    """The subnet and VPC ids the loaded nodes sit in (an ECS service's subnets included)."""
    out: set[str] = set()
    for r in rows:
        out.update(x for x in (r.subnet_id, r.vpc_id) if x)
        attrs = r.attrs if isinstance(r.attrs, dict) else {}
        config = (attrs.get("networkConfiguration") or {}).get("awsvpcConfiguration") or {}
        out.update(str(x) for x in config.get("subnets") or [])
    return out


async def _neighbourhood(
    session: AsyncSession, snapshot_id: uuid.UUID, ids: list[str]
) -> tuple[list[Any], list[Edge]]:
    """The node rows and edges ``diagram.draw`` needs for these members (see the module
    docstring)."""
    near = set(ids)
    for e in await session.execute(EDGES_AROUND, {"s": snapshot_id, "ids": ids}):
        near.update((e.src, e.dst))
    rows = list(await session.execute(NODES_BY_ID, {"s": snapshot_id, "ids": sorted(near)}))
    natives = sorted(_place_ids(rows))
    known = {r.node_id for r in rows}
    rows += [
        r
        for r in await session.execute(PLACES, {"s": snapshot_id, "natives": natives})
        if r.node_id not in known
    ]
    loaded = sorted({r.node_id for r in rows})
    edges = [
        Edge(e.src, e.dst, e.kind, e.provenance, e.evidence, e.confidence)
        for e in await session.execute(EDGES_AROUND, {"s": snapshot_id, "ids": loaded})
    ]
    return rows, edges


async def _shared(session: AsyncSession, snapshot_id: uuid.UUID, ids: list[str]) -> set[str]:
    rows = await session.execute(NODE_GROUPS, {"s": snapshot_id, "ids": ids})
    return {r.node_id for r in rows if int(r.n) > 1}


def _node(placed: diagram.Placed, m: Any, shared: set[str], line: Line | None) -> DiagramNodeOut:
    possible = m.confidence == "low"
    return DiagramNodeOut(
        node_id=m.node_id,
        kind=m.kind,
        label=m.name or group_routes.short_id(m.native_id),
        short_id=group_routes.short_id(m.native_id),
        box_id=placed.box_id,
        role=m.role,
        shared=m.role == "shared_use" or m.node_id in shared,
        possible=possible,
        spans_azs=placed.spans_azs,
        asg=placed.asg,
        standby_az=placed.standby_az,
        node_cost_usd=line.node_cost_usd if line else None,
        allocated_usd=None if line is None or possible else line.allocated_usd,
        share=line.share if line else None,
        rule=line.rule if line else None,
        note=line.note if line else None,
        source=line.source if line else None,
    )


def _share_out(
    out: Diagram, ledger: local.Local, lines: list[Line], left_out: set[str], group_id: uuid.UUID
) -> None:
    """The diagram's amounts in the reader's currency: the drawn resources, the members not
    drawn (those left out, and the lines past the cap) and what is left over, shared out to
    whole minor units with the application's total; boxes and "shared" sum the shared-out
    figures."""
    total = ledger.group_cost(group_id)

    def allocated(line: Line) -> Decimal:
        return ledger.node.get(line.node_id, Decimal(0)) * (line.share or Decimal(0))

    by_line = {line.node_id: line for line in lines}
    counted = [n for n in out.nodes if n.allocated_usd is not None and n.node_id in by_line]
    drawn = [allocated(by_line[n.node_id]) for n in counted]
    on_lines = sum((allocated(line) for line in lines), Decimal(0))
    not_drawn = sum((allocated(line) for line in lines if line.node_id in left_out), Decimal(0))
    not_drawn += total - on_lines  # members past the cap
    rounding = total - sum(drawn, Decimal(0)) - not_drawn
    parts, whole = ledger.parts([*drawn, not_drawn, rounding], total)
    out.total_shown = whole
    out.not_drawn_shown = parts[len(counted)]
    out.rounding_shown = parts[len(counted) + 1]
    shown = {n.node_id: parts[i] for i, n in enumerate(counted)}
    parent = {b.box_id: b.parent for b in out.boxes}
    boxes: dict[str, Decimal] = {}
    shared = Decimal(0)
    for n in out.nodes:
        line = by_line.get(n.node_id)
        if line is not None:
            n.node_cost_shown = ledger.shown(ledger.node.get(n.node_id, Decimal(0)))
        if n.node_id not in shown:
            continue
        n.allocated_shown = shown[n.node_id]
        amount = Decimal(shown[n.node_id].amount)
        if n.shared:
            shared += amount
        at: str | None = n.box_id
        while at:
            boxes[at] = boxes.get(at, Decimal(0)) + amount
            at = parent.get(at)
    out.box_shown = {b: ledger.shown(v) for b, v in boxes.items()}
    out.shared_shown = ledger.shown(shared)


@router.get("/map/applications/{group_id}/diagram", response_model=Diagram)
async def application_diagram(
    group_id: uuid.UUID, access: ViewerAccess, session: Session
) -> Diagram:
    t = access.tenant_id
    group = await group_routes._group(session, t, group_id)
    connection_id = group.connection_id
    snapshot_id = await group_routes._base_snapshot(session, t, connection_id)
    state, costed = await _cost_state(session, t, connection_id, snapshot_id)
    icons: Literal["aws", "neutral"] = "aws" if get_settings().costmap_aws_icons else "neutral"
    out = Diagram(
        group_id=group_id,
        connection_id=connection_id,
        snapshot_id=snapshot_id,
        name=group.name,
        status=group.status,
        diagram_version=diagram.DIAGRAM_VERSION,
        snapshot_at=None,
        cost_state=state,
        period=None,
        fx=None,
        fx_missing=False,
        total_usd=None,
        not_drawn_usd=None,
        rounding_usd=None,
        not_tied_usd=None,
        not_tied_breakdown=[],
        icons=icons,
        icon_set=ICON_SET,
        boxes=[],
        nodes=[],
        edges=[],
        truncated=False,
        couldnt_see=[],
    )
    coverage: Any = {}
    members: list[Any] = []
    drawing: diagram.Drawing | None = None
    beyond = 0
    kinds: set[str] = set()
    possible = 0
    if snapshot_id is not None:
        snap = (await session.execute(SNAPSHOT, {"s": snapshot_id})).one()
        out.snapshot_at = snap.finished_at
        coverage = snap.coverage if isinstance(snap.coverage, dict) else {}
        params = {"s": snapshot_id, "g": group_id, "limit": MAX_MEMBERS + 1}
        members = list(await session.execute(GROUP_NODES, params))
        if len(members) > MAX_MEMBERS:
            out.truncated = True
            size = (await session.execute(GROUP_SIZE, {"s": snapshot_id, "g": group_id})).scalar()
            beyond = int(size or 0) - MAX_MEMBERS
            members = members[:MAX_MEMBERS]
        rows, edges = await _neighbourhood(session, snapshot_id, [m.node_id for m in members])
        nodes = [build._record(r) for r in rows]
        types = {r.node_id: r.subnet_type for r in rows if r.kind == "subnet"}
        for k in await session.execute(GROUP_KINDS, {"s": snapshot_id, "g": group_id}):
            kinds.add(k.kind)
            possible += int(k.low)
        drawing = diagram.draw(
            nodes, types, edges, [m.node_id for m in members], snapshot_id=str(snapshot_id)
        )
    lines: list[Line] = []
    ledger: local.Local | None = None
    if state == "ready" and snapshot_id is not None:
        ledger = await cost_routes.ledger_for(session, t, connection_id, costed)
        lines, _ = await cost_routes.line_costs(
            session, snapshot_id, group_id, connection_id, ledger
        )
        total = cost_routes._usd(
            (
                await session.execute(cost_routes.GROUP_COST, {"s": snapshot_id, "g": group_id})
            ).scalar()
        )
        out.total_usd = total
        out.period = cost_routes._period(costed)
        fx, _ = await cost_routes._fx(session, t, connection_id, costed)
        out.fx, out.fx_missing = (None if ledger.missing else fx), ledger.missing
        out.not_tied_usd = cost_routes._usd(
            (await session.execute(DATA_TRANSFER_NOT_TIED, {"s": snapshot_id})).scalar()
        )
        out.not_tied_shown = ledger.shown(
            sum(ledger.summed("region_unattributed", lambda r: 0).values(), Decimal(0))
        )
        categories = ledger.summed("no_resource", lambda r: r.detail)
        out.not_tied_breakdown = [
            cost_routes.CategoryCost(
                category=r.category,
                cost_usd=cost_routes._usd(r.cost),
                cost_shown=ledger.shown(categories.get(r.category, Decimal(0))),
            )
            for r in await session.execute(cost_routes.NOT_TIED, {"s": snapshot_id})
        ]
    by_line = {line.node_id: line for line in lines}
    if drawing is not None and snapshot_id is not None:
        by_member = {m.node_id: m for m in members}
        shared = await _shared(session, snapshot_id, [p.node_id for p in drawing.placed])
        out.boxes = [
            DiagramBoxOut(
                box_id=b.box_id,
                kind=b.kind,
                label=b.label,
                parent=b.parent,
                subnet_type=b.subnet_type,
            )
            for b in drawing.boxes
        ]
        out.nodes = [
            _node(p, by_member[p.node_id], shared, by_line.get(p.node_id)) for p in drawing.placed
        ]
        out.edges = [
            DiagramEdgeOut(
                src=e.src,
                dst=e.dst,
                kind=e.kind,
                provenance=e.provenance,
                confidence=e.confidence,
                via=list(e.via),
            )
            for e in drawing.edges[:MAX_EDGES]
        ]
        out.truncated = out.truncated or len(drawing.edges) > MAX_EDGES
    if out.total_usd is not None and snapshot_id is not None:
        left_out = set(drawing.not_drawn) if drawing is not None else set()
        not_drawn = sum(
            (line.allocated_usd for line in lines if line.node_id in left_out), Decimal(0)
        )
        if beyond > 0:
            params = {"s": snapshot_id, "g": group_id, "skip": MAX_MEMBERS}
            not_drawn += Decimal(str((await session.execute(PAST_CAP_COST, params)).scalar()))
        drawn = sum((n.allocated_usd or Decimal(0) for n in out.nodes), Decimal(0))
        out.not_drawn_usd = cost_routes._usd(not_drawn)
        out.rounding_usd = out.total_usd - drawn - out.not_drawn_usd
        if ledger is not None:
            _share_out(out, ledger, lines, left_out, group_id)
    facts = None
    if state == "ready" and snapshot_id is not None:
        facts = await couldnt_see.cost_facts(
            session, snapshot_id, connection_id, group_id, tenant_id=t, ledger=ledger
        )
    out.couldnt_see = couldnt_see.for_application(
        coverage,
        kinds=kinds,
        subnets_unknown=any(b.kind == "subnet" and b.subnet_type is None for b in out.boxes),
        possible_uses=possible,
        not_drawn=(len(drawing.not_drawn) if drawing is not None else 0) + beyond,
        costs=facts,
        deploy=await group_routes.deploy_facts_for(
            session, t, group_id, connection_id, snapshot_id
        ),
    )
    return out
