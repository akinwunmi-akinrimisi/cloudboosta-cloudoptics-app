"""The architecture moves M1-M12 of one application (ADR-023 §6 and §9; 5b-MOVES PR A).

``GET /v1/tenants/{t}/map/applications/{g}/architecture-moves`` (viewers and up, through
``require_role``, so a connect-invite session never gets here; a group outside the path's
workspace is a 404, with row-level security as the second layer). While ``costmap_moves`` is off
for the workspace it answers 404 ``{"detail": "Not available for this workspace."}`` after the
membership check, as every S5b route does (``deploy_routes.DeployNotAvailableError``). S5b's
``GET …/moves`` lists the tune moves of a report; this one is separate so neither changes.

**Reads only** (AC8: no apply endpoint, no AWS call, no outside service, no AI): the group and its
answers; the connection's newest costed snapshot (``cost_routes._costed``), whose period scales
bill figures to a month; the application's memberships with a share above 0 (a share of 0 is a
"possible" use the allocation did not count: not the application's; #233 review B1); the
network of their VPCs
(subnets, route tables, NAT gateways, gateway endpoints); each node's bill by usage group
(``map_cost``); the answers of every application using those NAT gateways or M9's load
balancers (the system "Shared" group is none: it never answers; review I2); the open, primary
recommendations of the linked analysis rules (M2, M3, M6, M8, M10) in the application's accounts;
each function's x86 duration lines (``deploy_jobs.priced_lines``); and our cached Price List
(``price_source.load_rate_card``). The planner (``arch.plan``) is pure. References the cache
cannot answer are queued for ``costmap.arch_prices`` once the request commits (``arch_jobs``).

M9 (5b-MOVES PR A2) reads, for an application with two or more ALBs in one VPC, scheme and
IP address type, their listeners, rules and target groups (a Lambda function's too, by the ARN
an action names), whether the snapshot read those lists in the Region (its coverage), and each
ALB's hourly ``ConsumedLCUs`` and request metrics as stored (``map_metric_series``: the
profile's series, or ``costmap.arch_lcus``'s). The plan names the series a card shown waits for
(``ArchPlan.reads``; ``planned``, which the job uses too, so it reads those only). Each ALB
without them says why (``arch_jobs.lcu_state``: not accepted, the month's limit, no resource
role, past the job's first 200, being read now, waiting for tomorrow's budget, tried again
later, failed on every try so far, or failed on every try and tried again in a week); when no
job waits or runs, the read is queued once the request commits. A read that failed on every try
and waits a week is started again at once when the connection's accepted limit is raised or
its stack is updated since (that week's job is dropped first, Procrastinate's
``procrastinate_cancel_job_v1``). The route itself never calls CloudWatch.

Money is USD in ``…Usd`` and the reader's currency at today's rate in ``…Shown``, converted and
rounded here, never on the web (CUR AC7, as ``deploy_routes._shown``); a total shown is the sum
of the counted cards as shown, so the cards add up to it in every currency. Labels are names or
short ids, never ARNs. No move is deferred now (``deferred``, kept for the web's type). Past
``MAX_NODES`` members or network nodes the moves cover the first ones and ``notes`` says so, never
silently; past them the load balancers' parts are not counted, so M9 says it couldn't check.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any, Literal

from fastapi import APIRouter, Depends, Request
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from cloudoptics.costmap import (
    arch_jobs,
    build,
    cost_routes,
    deploy_jobs,
    group_routes,
    price_source,
)
from cloudoptics.costmap import deploy_views as dv
from cloudoptics.costmap.arch import detect, lcus
from cloudoptics.costmap.arch import plan as arch_plan
from cloudoptics.costmap.arch.model import (
    ArchInput,
    Basis,
    Card,
    Confidence,
    LambdaUse,
    Rec,
    Status,
)
from cloudoptics.costmap.deploy.gate import PricedLine
from cloudoptics.costmap.deploy_routes import DeployNotAvailableError
from cloudoptics.costmap.model import MapNodeRecord
from cloudoptics.costmap.moves.catalogue import load_moves, render_iac
from cloudoptics.costmap.moves.schema import Move
from cloudoptics.costmap.options.rates import RateCard, bare_usage_type
from cloudoptics.costmap.profile.series import Series
from cloudoptics.fx import view as fx_view
from cloudoptics.fx.shown import ShownMoney, decimal_text
from cloudoptics.identity.deps import Session, ViewerAccess
from cloudoptics.platform.api import ApiModel
from cloudoptics.platform.head import is_head
from cloudoptics.platform.settings import get_settings


async def require_moves(access: ViewerAccess) -> None:
    """404 unless the architecture moves are on for this workspace (after the membership
    check)."""
    if not get_settings().moves_enabled(access.tenant_id):
        raise DeployNotAvailableError


router = APIRouter(
    prefix="/v1/tenants/{tenant_id}", tags=["map"], dependencies=[Depends(require_moves)]
)

MAX_NODES = 5000
MEMBERS_CUT = "We couldn't see all members of this application: the moves cover the first {n}."
NETWORK_CUT = "We couldn't see all of the network around it: the moves cover the first {n} parts."
LB_PARTS_CUT = (
    "We couldn't see all of the load balancers' listeners, rules and target groups (over {n}), "
    "so their quotas weren't checked."
)
#: ``analysis.engine.OPEN``: a dismissed, snoozed or done recommendation is not a move.
OPEN = ["new", "assigned", "in_progress"]
NETWORK_KINDS = ["subnet", "route_table", "nat_gateway", "vpce_gateway"]
#: The parts of M9's load balancers (``collectors/compute.py``; each carries its VPC).
LB_PART_KINDS = ["listener", "listener_rule", "target_group"]
#: Lambda's x86 duration usage type as ``bare_usage_type`` gives it: no Region prefix, lower
#: case (``EUW2-Lambda-GB-Second``; arm64's ends ``-ARM``).
X86_DURATION = "lambda-gb-second"


def lambda_use(lines: Iterable[PricedLine]) -> dict[str, LambdaUse]:
    """Each function's x86 GB-seconds and their effective cost, summed from its bill lines
    (``cost_resource_daily``, by resource ID). A Savings Plan's SavingsPlanNegation line has no
    resource ID on AWS's bill (cur-sp.html), so it never reaches a function's sum
    (``test_m5_a_resource_less_savings_plan_negation_does_not_change_gb_seconds``)."""
    out: dict[str, LambdaUse] = {}
    for line in lines:
        if bare_usage_type(line.usage_type) != X86_DURATION or line.effective_cost_usd is None:
            continue
        was = out.get(line.node_id, LambdaUse(Decimal(0), Decimal(0)))
        out[line.node_id] = LambdaUse(
            was.x86_gb_seconds + line.usage_quantity, was.x86_cost_usd + line.effective_cost_usd
        )
    return out


MEMBERS = text(
    "SELECT m.share, n.node_id, n.kind, n.arn, n.native_id, n.account_id, n.region, n.az, "
    "n.vpc_id, n.subnet_id, n.name, n.tags, n.cfn_stack, n.attrs "
    "FROM map_membership m JOIN map_node n ON n.snapshot_id = m.snapshot_id "
    "AND n.node_id = m.node_id WHERE m.snapshot_id = :s AND m.group_id = :g "
    "AND m.share > 0 ORDER BY m.node_id LIMIT :limit"
)
SUBNETS = text(
    "SELECT DISTINCT vpc_id FROM map_node WHERE snapshot_id = :s AND kind = 'subnet' "
    "AND native_id = ANY(:natives) AND vpc_id IS NOT NULL"
)
NETWORK = text(
    "SELECT node_id, kind, arn, native_id, account_id, region, az, vpc_id, subnet_id, name, "
    "tags, cfn_stack, attrs FROM map_node WHERE snapshot_id = :s AND kind = ANY(:kinds) "
    "AND vpc_id = ANY(:vpcs) ORDER BY node_id LIMIT :limit"
)
COSTS = text(
    "SELECT node_id, usage_type_group, sum(cost_usd) AS cost FROM map_cost "
    "WHERE snapshot_id = :s AND bucket = 'node' AND node_id = ANY(:ids) "
    "GROUP BY node_id, usage_type_group ORDER BY node_id, usage_type_group"
)
# Every application (not rejected, not merged away) using one of the NAT gateways or M9's load
# balancers, with its answers (null when unanswered). The system "Shared" group (signal
# 'shared') is no application and never answers, so it is not one (#233 review I2).
USERS = text(
    "SELECT m.node_id, a.live, a.downtime FROM map_membership m "
    "JOIN map_group g ON g.id = m.group_id LEFT JOIN map_group_answer a ON a.group_id = g.id "
    "WHERE m.snapshot_id = :s AND m.node_id = ANY(:ids) AND g.status <> 'rejected' "
    "AND g.signal <> 'shared' AND g.merged_into IS NULL ORDER BY m.node_id, m.group_id"
)
# Which describe calls the snapshot read in each Region (M9's quota check).
COVERAGE = text("SELECT coverage FROM map_snapshot WHERE id = :s")
# Target groups an M9 load balancer's listener or rule forwards to that the VPC read didn't
# load: a Lambda function's has no VPC (PR #279 review N1: its targets count too).
TARGET_GROUPS = text(
    "SELECT node_id, kind, arn, native_id, account_id, region, az, vpc_id, subnet_id, name, "
    "tags, cfn_stack, attrs FROM map_node WHERE snapshot_id = :s AND kind = 'target_group' "
    "AND native_id = ANY(:arns) ORDER BY node_id LIMIT :limit"
)
RECS = text(
    "SELECT r.id, r.rule_id, r.provider_account_id AS account_id, r.region_id, r.resource_id, "
    "s.arn, r.savings_usd_month, r.cost_now_usd_month, r.cost_after_usd_month, r.confidence "
    "FROM recommendation r LEFT JOIN resource s ON s.id = r.resource_ref "
    "WHERE r.tenant_id = :t AND r.provider = 'aws' AND r.status = ANY(:open) "
    "AND r.primary_of IS NULL AND r.rule_id = ANY(:rules) "
    "AND r.provider_account_id = ANY(:accounts) ORDER BY r.id"
)


# --- the response -----------------------------------------------------------------------------


class ArchMoney(ApiModel):
    """A month (730 hours) of saving, or of the cost resilience adds. ``lowUsd`` and ``highUsd``
    differ when a share is not known (M1: none to all of the NAT gateway's processing).
    ``lowUsd`` null: up to ``highUsd``, the low end being under a cent (M9 where the added rule
    evaluations can cost nearly all of it)."""

    direction: Literal["saves", "costs_more"]
    low_usd: Decimal | None
    low_shown: ShownMoney | None = None
    high_usd: Decimal
    high_shown: ShownMoney | None = None
    basis: Basis


class ArchPrice(ApiModel):
    """One Price List rate the figure used, as AWS lists it (USD, never converted)."""

    name: str
    sku: str
    price_usd: Decimal
    unit: str
    version: str
    publication_date: str


class ArchSubject(ApiModel):
    node_id: str
    kind: str
    label: str


class ArchCard(ApiModel):
    move_id: str
    title: str
    status: Status
    reason: str | None
    subject: list[ArchSubject]
    money: ArchMoney | None
    #: Whether ``money`` is in the totals (a recommendation counts once).
    counted: bool
    confidence: Confidence
    notes: list[str]
    assumptions: list[str]
    #: How the figure is worked out (the catalogue's words).
    formula: str
    prices: list[ArchPrice]
    #: The analysis recommendation whose saving this is (M2, M3, M6, M8, M10).
    recommendation_id: str | None
    rule_id: str | None
    pillars: list[dv.PillarLine]
    wa_ids: list[dv.WaId]
    steps: list[str]
    iac: str | None
    rollback: str
    sources: list[dv.SourceLine]


class ArchTotals(ApiModel):
    saves_low_usd: Decimal
    saves_low_shown: ShownMoney | None = None
    saves_high_usd: Decimal
    saves_high_shown: ShownMoney | None = None
    costs_more_usd: Decimal
    costs_more_shown: ShownMoney | None = None


class ArchMovesView(ApiModel):
    group_id: uuid.UUID
    snapshot_id: uuid.UUID | None
    #: ``no_costs``: no costed snapshot yet, so no moves.
    state: Literal["ready", "no_costs"]
    #: The architecture moves' catalogue version (never S5b's moves version).
    arch_version: str
    order: list[str]
    deferred: list[str]
    period_days: int | None
    #: Prices we don't have yet are being fetched: read again later.
    prices_pending: bool
    #: What the moves could not cover (``MEMBERS_CUT``, ``NETWORK_CUT``, ``LB_PARTS_CUT``).
    notes: list[str]
    cards: list[ArchCard]
    totals: ArchTotals


# --- the inputs ----------------------------------------------------------------------------------


def _decimal(value: Any) -> Decimal | None:
    return None if value is None else Decimal(str(value))


async def _inputs(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    group: Any,
    costed: Any,
    now: datetime,
) -> tuple[ArchInput, list[str], list[MapNodeRecord], dict[str, Series]]:
    """The planner's input (no ``lcu_reasons`` yet), the notes, M9's ALBs and their series as
    stored."""
    s = costed.id
    cap = MAX_NODES
    notes: list[str] = []
    rows = list(await session.execute(MEMBERS, {"s": s, "g": group.id, "limit": cap + 1}))
    if len(rows) > cap:
        rows = rows[:cap]
        notes.append(MEMBERS_CUT.format(n=f"{cap:,}"))
    shares = {r.node_id: Decimal(str(r.share)) for r in rows}
    nodes = {r.node_id: build._record(r) for r in rows}
    vpcs = {x.vpc_id for x in nodes.values() if x.vpc_id}
    natives = {sid for x in nodes.values() for sid in detect.subnet_ids(x)}
    if natives:
        found = await session.execute(SUBNETS, {"s": s, "natives": sorted(natives)})
        vpcs.update(r.vpc_id for r in found)
    if vpcs:
        params = {"s": s, "kinds": NETWORK_KINDS, "vpcs": sorted(vpcs), "limit": cap + 1}
        network = list(await session.execute(NETWORK, params))
        if len(network) > cap:
            network = network[:cap]
            notes.append(NETWORK_CUT.format(n=f"{cap:,}"))
        for r in network:
            nodes.setdefault(r.node_id, build._record(r))
    albs = arch_jobs.m9_albs(nodes[i] for i in sorted(shares) if i in nodes)
    calls = await _lb_parts(session, s, albs, nodes, notes)
    ids = sorted(nodes)
    cost: dict[str, dict[str, Decimal]] = {}
    for r in await session.execute(COSTS, {"s": s, "ids": ids}):
        cost.setdefault(r.node_id, {})[r.usage_type_group] = Decimal(str(r.cost))
    nats = {i for i, x in nodes.items() if x.kind == "nat_gateway"}
    used = sorted(nats | {x.node_id for x in albs})
    users: dict[str, list[dict[str, str | None]]] = {}
    for r in await session.execute(USERS, {"s": s, "ids": used}) if used else []:
        users.setdefault(r.node_id, []).append({"live": r.live, "downtime": r.downtime})
    stored = await arch_jobs.stored_lcus(session, group.connection_id, albs)
    rules = sorted({rule for m in load_moves().moves.values() for rule in m.linked_rules})
    accounts = sorted({x.account_id for i, x in nodes.items() if i in shares})
    recs = tuple(
        Rec(
            id=str(r.id),
            rule_id=r.rule_id,
            account_id=str(r.account_id).strip(),
            region=r.region_id,
            resource_id=r.resource_id,
            arn=r.arn,
            saving_usd=Decimal(str(r.savings_usd_month)),
            cost_now_usd=_decimal(r.cost_now_usd_month),
            cost_after_usd=_decimal(r.cost_after_usd_month),
            confidence=r.confidence,
        )
        for r in await session.execute(
            RECS, {"t": tenant_id, "open": OPEN, "rules": rules, "accounts": accounts}
        )
    )
    functions = sorted(i for i, x in nodes.items() if x.kind == "lambda" and i in shares)
    lines = await deploy_jobs.priced_lines(
        session,
        tenant_id=tenant_id,
        connection_id=group.connection_id,
        snapshot_id=s,
        nodes=functions,
        start=costed.start,
        through=costed.through,
    )
    answers = {"live": group.live, "downtime": group.downtime, "sensitivity": group.sensitivity}
    inp = ArchInput(
        nodes=tuple(nodes[i] for i in ids),
        shares=shares,
        answers=answers,
        period_days=_days(costed.start, costed.through),
        cost=cost,
        users={k: tuple(v) for k, v in users.items()},
        recs=recs,
        lambda_use=lambda_use(lines),
        lcus=lcus.reads(albs, stored, now),
        requests=lcus.request_reads(albs, stored, now),
        calls=calls,
    )
    return inp, notes, albs, stored


@dataclass(frozen=True)
class Planned:
    """The application's plan, with what it was made from. The route and ``costmap.arch_lcus``
    both make it here, so the job reads exactly the series a card shown waits for."""

    inp: ArchInput
    notes: list[str]
    plan: arch_plan.ArchPlan
    card: RateCard
    misses: frozenset[tuple[str, str, str]]
    #: The application's M9 ALBs, by node id (the job reads the first ``MAX_ALBS``).
    albs: list[MapNodeRecord]
    stored: dict[str, Series]

    def wanted(self, now: datetime) -> list[tuple[MapNodeRecord, str]]:
        return arch_jobs.wanted(self.plan.reads, self.albs, self.stored, now)

    def again(self, reasons: dict[str, str]) -> arch_plan.ArchPlan:
        """The plan with why each ALB's series aren't there (the same cards and reads)."""
        if not reasons:
            return self.plan
        inp = replace(self.inp, lcu_reasons=reasons)
        return arch_plan.make_plan(inp, self.card, self.misses)


async def planned(
    session: AsyncSession, tenant_id: uuid.UUID, group: Any, costed: Any, now: datetime
) -> Planned:
    inp, notes, albs, stored = await _inputs(session, tenant_id, group, costed, now)
    regions = sorted({x.region for x in inp.nodes if x.region})
    card = await price_source.load_rate_card(session, regions, now.date())
    retry_after = now - timedelta(days=price_source.MISS_RETRY_DAYS)
    misses = frozenset(
        k
        for k, m in (await price_source.load_misses(session, regions)).items()
        if m.looked_at > retry_after
    )
    plan = arch_plan.make_plan(inp, card, misses)
    return Planned(inp, notes, plan, card, misses, albs, stored)


async def _lb_parts(
    session: AsyncSession,
    s: uuid.UUID,
    albs: list[MapNodeRecord],
    nodes: dict[str, MapNodeRecord],
    notes: list[str],
) -> dict[str, dict[str, str]]:
    """Add the listeners, rules and target groups in M9's VPCs to ``nodes``; returns how the
    snapshot read each of their describe calls by Region. Past ``MAX_NODES`` they are cut and
    no verdict is returned, so M9 says the quotas couldn't be checked (never a pass)."""
    if not albs:
        return {}
    vpcs = sorted({str(x.vpc_id) for x in albs})
    params = {"s": s, "kinds": LB_PART_KINDS, "vpcs": vpcs, "limit": MAX_NODES + 1}
    parts = list(await session.execute(NETWORK, params))
    if len(parts) > MAX_NODES:
        notes.append(LB_PARTS_CUT.format(n=f"{MAX_NODES:,}"))
        return {}
    for r in parts:
        nodes.setdefault(r.node_id, build._record(r))
    have = {x.arn or x.native_id for x in nodes.values() if x.kind == "target_group"}
    named = {
        str(arn)
        for x in nodes.values()
        if x.kind in ("listener", "listener_rule")
        for action in x.attrs.get("Actions") or []
        for arn in action.get("TargetGroupArns") or []
    } - have
    if named:
        params = {"s": s, "arns": sorted(named), "limit": MAX_NODES}
        for r in await session.execute(TARGET_GROUPS, params):
            nodes.setdefault(r.node_id, build._record(r))
    coverage = (await session.execute(COVERAGE, {"s": s})).scalar_one_or_none()
    read = coverage.get("calls") if isinstance(coverage, dict) else None
    if not isinstance(read, dict):
        return {}
    return {c: dict(read.get(c) or {}) for c in detect.ALB_CALLS}


def _days(start: date, through: date) -> int:
    return (through - start).days + 1


def _label(node: MapNodeRecord | None, node_id: str) -> str:
    if node is None:
        return group_routes.short_id(node_id)
    return node.name or group_routes.short_id(node.native_id)


def _iac(move: Move, kinds: tuple[str, ...]) -> str | None:
    """The templates for the card's subject (#233 review minor 5): those naming one of its kinds,
    and those naming none. Text only; nothing is applied (AC8)."""
    picked = [t for t in move.iac if not t.kinds or set(t.kinds) & set(kinds)]
    return "\n".join(render_iac(t.template, {}) for t in picked) or None


def _card(card: Card, nodes: dict[str, MapNodeRecord]) -> ArchCard:
    move = load_moves().moves[card.move_id]
    money = card.money
    return ArchCard(
        move_id=card.move_id,
        title=move.title,
        status=card.status,
        reason=card.reason,
        subject=[
            ArchSubject(
                node_id=i,
                kind=nodes[i].kind if i in nodes else "other",
                label=_label(nodes.get(i), i),
            )
            for i in card.subject
        ],
        money=None
        if money is None
        else ArchMoney(
            direction=money.direction, low_usd=money.low, high_usd=money.high, basis=money.basis
        ),
        counted=card.counted,
        confidence=card.confidence,
        notes=list(card.notes),
        assumptions=list(card.assumptions),
        formula=move.saving,
        prices=[
            ArchPrice(
                name=p.name,
                sku=p.sku,
                price_usd=p.usd,
                unit=p.unit,
                version=p.version,
                publication_date=p.publication_date,
            )
            for p in card.prices
        ],
        recommendation_id=card.recommendation_id,
        rule_id=card.rule_id,
        pillars=dv._pillars(move),
        wa_ids=dv._wa(move),
        steps=list(move.steps),
        iac=_iac(move, card.iac),
        rollback=move.rollback,
        sources=dv._sources(move.sources),
    )


@router.get("/map/applications/{group_id}/architecture-moves", response_model=ArchMovesView)
async def architecture_moves(
    group_id: uuid.UUID, request: Request, access: ViewerAccess, session: Session
) -> ArchMovesView:
    """The architecture moves of the application, in the conflict order, with what each saves
    or adds and why (advice only: nothing here changes AWS). A GET asks for the prices it is
    missing and for M9's capacity units; a HEAD does not (``platform/head.py``), and says the
    same."""
    t = access.tenant_id
    group = await group_routes._group(session, t, group_id)
    costed = await cost_routes._costed(session, group.connection_id)
    zero = Decimal("0.00")
    view = ArchMovesView(
        group_id=group_id,
        snapshot_id=None,
        state="no_costs",
        arch_version=load_moves().arch_version,
        order=list(arch_plan.ORDER),
        deferred=list(arch_plan.DEFERRED),
        period_days=None,
        prices_pending=False,
        notes=[],
        cards=[],
        totals=ArchTotals(saves_low_usd=zero, saves_high_usd=zero, costs_more_usd=zero),
    )
    if costed is not None and costed.start is not None:
        now = datetime.now(UTC)
        got = await planned(session, t, group, costed, now)
        lcu = await arch_jobs.lcu_state(
            session,
            t,
            group.connection_id,
            group.id,
            got.wanted(now),
            frozenset(x.node_id for x in got.albs[arch_jobs.MAX_ALBS :]),
            now,
        )
        inp, view.notes, plan = got.inp, got.notes, got.again(lcu.reasons)
        nodes = {x.node_id: x for x in inp.nodes}
        view.snapshot_id = costed.id
        view.state = "ready"
        view.period_days = inp.period_days
        view.prices_pending = bool(plan.missing)
        view.cards = [_card(c, nodes) for c in plan.cards]
        view.totals = ArchTotals(
            saves_low_usd=plan.saves_low,
            saves_high_usd=plan.saves_high,
            costs_more_usd=plan.costs_more,
        )
        if not is_head(request):
            arch_jobs.prices_after_commit(session, t, plan.missing)
            # Only series a card shown waits for (``got.wanted``): never a group M10 removed.
            if lcu.queue:
                if lcu.drop is not None:  # the week's wait, when the customer changed something
                    await session.execute(arch_jobs.DROP_JOB, {"id": lcu.drop})
                arch_jobs.lcus_after_commit(session, t, group.connection_id, group.id, lcu.at)
    shower = await fx_view.reader_shower(session, t, access.user.id, [], datetime.now(UTC).date())
    dv.show_ranges(view, shower)
    _add_up(view)
    return view


def _add_up(view: ArchMovesView) -> None:
    """Each total shown is the sum of the counted cards as shown, so the cards the reader sees
    add up to the total they see, in any currency (#233 review nit). A card "up to" its high end
    (``lowUsd`` null) adds nothing to the low total, as in ``plan.saves_low``."""
    t = view.totals
    for total, part, direction in (
        ("saves_low_shown", "low_shown", "saves"),
        ("saves_high_shown", "high_shown", "saves"),
        ("costs_more_shown", "high_shown", "costs_more"),
    ):
        shown: ShownMoney | None = getattr(t, total)
        parts = [
            getattr(c.money, part)
            for c in view.cards
            if c.counted
            and c.money is not None
            and c.money.direction == direction
            and (part != "low_shown" or c.money.low_usd is not None)
        ]
        if shown is None or not parts or any(x is None for x in parts):
            continue
        amount = sum((Decimal(x.amount) for x in parts), Decimal(0))
        setattr(t, total, shown.model_copy(update={"amount": decimal_text(amount)}))
