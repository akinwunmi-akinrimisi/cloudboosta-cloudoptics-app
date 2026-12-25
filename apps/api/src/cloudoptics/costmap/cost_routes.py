"""Cost routes: costs per connection, per application, split overrides, split-data status.

ADR-023 sections 4, 5 and 9 (cost map stage 3 Task 8). Every route goes through
``require_role`` (S20: reads for viewers and up, overrides for members and up, the export check
for admins; a connect-invite session never gets here). Connections, groups and nodes are found
only in the path's workspace and in an AWS connection of it with the map on (or lost):
anything else is a 404 (S18/S29), with row-level security as the second layer.

The screens read the newest *costed* snapshot, so a newer snapshot that is still being built
or costed shows as ``pending`` over the last costed figures (Review Focus 7). Amounts are USD;
``fx`` is the period's spend-weighted rate for the viewer's currency (PRD v2 CUR AC3), or null with
``fxMissing`` when a day with spend has no rate (then the screens show USD, Review Focus 5).

An override (PUT) takes the connection's advisory lock, then the snapshot row lock (inside
``costs.apply_shares``), compares ``version``, stores it, re-splits the snapshot in the same
transaction and audits ids and shares only.

Every amount also comes as its reader sees it (``…Shown``: ``costmap.local``): each part of
the bill converted at the rates of its own days, summed and rounded once, and a table's rows
shared out so they add up to its total (review B1, B2). ``fx`` stays for the deployment
advice's ranges until they move to the same rule. Bodies forbid unknown fields (S19). Responses
carry node ids, kinds, names and short ids, never ARNs (S13); ``resourceId`` of a costed
resource we did not discover is the bill's own id, which the customer's bill already shows.
"""

from __future__ import annotations

import json
import uuid
from collections import defaultdict
from collections.abc import Sequence
from datetime import date, datetime
from decimal import ROUND_HALF_EVEN, Decimal, InvalidOperation
from typing import Annotated, Any, Literal

from fastapi import APIRouter, HTTPException, Request, status
from pydantic import ConfigDict, Field, StringConstraints, field_validator
from pydantic.alias_generators import to_camel
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from cloudoptics.audit import log as audit
from cloudoptics.connectors import aws
from cloudoptics.costmap import allocation, build, costs, local, split_data
from cloudoptics.costmap.group_routes import CONNECTION, MAPPED, ONE_GROUP, short_id
from cloudoptics.fx.shown import ShownMoney
from cloudoptics.identity.deps import (
    ROLE_RANK,
    AdminAccess,
    MemberAccess,
    Session,
    ViewerAccess,
)
from cloudoptics.platform.api import ApiModel, ApiProblem, user_actor
from cloudoptics.platform.settings import get_settings

router = APIRouter(prefix="/v1/tenants/{tenant_id}", tags=["map"])

MAX_LINES = 2000  # S23
TOP_NOT_DISCOVERED = 50
LARGE_FLOOR = Decimal(100)
LARGE_SHARE = Decimal("0.01")
CHECK_EVERY_MINUTES = 10
CENT = Decimal("0.01")
MICRO = Decimal("0.000001")
CONTAINER_KINDS = ("ecs_service", "eks_cluster")
SPLIT_TEMPLATE = "2.2.0"
NAT_TEMPLATE = "nat-cost-allocation.yaml"

CHANGED = "This split changed. Reload to see the latest."
NOT_COSTED = "This account's costs are not ready yet. Try again in a few minutes."
NOT_SHARED = "Only a resource used by more than one application can be split."
GROUPS_CHANGED = "The applications using this resource changed. Reload and split it again."
CHECK_OFF = "Split cost data checks are not offered yet."
COULD_NOT_SPLIT = "Container cost per service: could not split (split cost data is off)"
NAT_ESTIMATE = "{name}: traffic split is an estimate (no AWS cost allocation policy)"
FARGATE_UNKNOWN = "Fargate tasks in cluster {cluster} (service unknown)"

# A membership without a stored share counts 0, never 1 (fail safe: a node with several
# applications is never counted once per application before its shares are written).
NEWEST_GOOD = text(
    "SELECT DISTINCT ON (connection_id) connection_id, id, cost_version, costed_at "
    "FROM map_snapshot WHERE tenant_id = :t AND connection_id = ANY(:c) "
    "AND status IN ('succeeded', 'partial') ORDER BY connection_id, started_at DESC, id DESC"
)
COSTED = text(
    "SELECT id, lower(cost_period) AS start, upper(cost_period) - 1 AS through, "
    "cost_total_usd, cost_reconciled, cost_stats FROM map_snapshot WHERE id = :s"
)
# The viewer's own currency (PRD v2 CUR AC3); USD when there is no user (AC2).
GROUP_TOTALS = text(
    "SELECT m.group_id, g.signal = 'shared' AS shared, "
    "(g.status = 'rejected' OR g.merged_into IS NOT NULL) AS left_out, "
    "sum(c.cost_usd * coalesce(m.share, 0)) AS cost, "
    "sum(CASE WHEN m.allocation_rule IS NULL OR m.allocation_rule LIKE 'own:%' THEN 0 "
    "ELSE c.cost_usd * coalesce(m.share, 0) END) AS shared_in "
    "FROM map_cost c JOIN map_membership m ON m.snapshot_id = c.snapshot_id "
    "AND m.node_id = c.node_id JOIN map_group g ON g.id = m.group_id "
    "WHERE c.snapshot_id = :s AND c.bucket = 'node' "
    "GROUP BY m.group_id, g.signal, g.status, g.merged_into ORDER BY m.group_id"
)
NOT_IN_APPLICATION = text(
    "SELECT coalesce(sum(c.cost_usd), 0) FROM map_cost c WHERE c.snapshot_id = :s "
    "AND c.bucket = 'node' AND NOT EXISTS (SELECT 1 FROM map_membership m "
    "WHERE m.snapshot_id = c.snapshot_id AND m.node_id = c.node_id)"
)
DT_NOT_TIED = text(
    "SELECT account_id, region, sum(cost_usd) AS cost FROM map_cost WHERE snapshot_id = :s "
    "AND bucket = 'region_unattributed' GROUP BY account_id, region ORDER BY account_id, region"
)
NOT_TIED = text(
    "SELECT detail AS category, sum(cost_usd) AS cost FROM map_cost WHERE snapshot_id = :s "
    "AND bucket = 'no_resource' GROUP BY detail ORDER BY detail"
)
NOT_DISCOVERED_TOP = text(
    "SELECT account_id, region, service_code, resource_id, detail, sum(cost_usd) AS cost "
    "FROM map_cost WHERE snapshot_id = :s AND bucket = 'costed_not_discovered' "
    "GROUP BY account_id, region, service_code, resource_id, detail "
    "ORDER BY cost DESC, account_id, region, service_code, resource_id LIMIT :limit"
)
NOT_DISCOVERED_BY_SERVICE = text(
    "SELECT service_code, count(*) AS n, sum(cost) AS cost FROM (SELECT service_code, "
    "sum(cost_usd) AS cost FROM map_cost WHERE snapshot_id = :s "
    "AND bucket = 'costed_not_discovered' "
    "GROUP BY account_id, region, service_code, resource_id, detail) r "
    "GROUP BY service_code ORDER BY sum(cost) DESC, service_code"
)
GROUP_COST = text(
    "SELECT coalesce(sum(c.cost_usd * coalesce(m.share, 0)), 0) FROM map_cost c "
    "JOIN map_membership m ON m.snapshot_id = c.snapshot_id AND m.node_id = c.node_id "
    "WHERE c.snapshot_id = :s AND c.bucket = 'node' AND m.group_id = :g"
)
LINES = text(
    "SELECT m.node_id, m.role, m.share, m.allocation_rule, m.allocation_note, n.kind, n.name, "
    "n.native_id FROM map_membership m JOIN map_node n ON n.snapshot_id = m.snapshot_id "
    "AND n.node_id = m.node_id WHERE m.snapshot_id = :s AND m.group_id = :g "
    "ORDER BY (m.role <> 'member'), n.kind, m.node_id LIMIT :limit"
)
LINE_COSTS = text(
    "SELECT node_id, usage_type_group, sum(cost_usd) AS cost, "
    "bool_or(source = 'aws_split') AS aws_split FROM map_cost WHERE snapshot_id = :s "
    "AND bucket = 'node' AND node_id = ANY(:ids) GROUP BY node_id, usage_type_group "
    # Free-tier rows (cost 0, list cost > 0) are kept for the price check (#159); the screen
    # shows spend only, as before.
    "HAVING sum(cost_usd) <> 0"
)
CHILDREN = text(
    "SELECT e.dst AS parent, n.node_id, n.kind, n.name, n.native_id, "
    "coalesce((SELECT sum(c.cost_usd) FROM map_cost c WHERE c.snapshot_id = n.snapshot_id "
    "AND c.bucket = 'node' AND c.node_id = n.node_id), 0) AS cost "
    "FROM map_edge e JOIN map_node n ON n.snapshot_id = e.snapshot_id AND n.node_id = e.src "
    "WHERE e.snapshot_id = :s AND e.kind = 'attached' AND n.kind = 'ebs_volume' "
    "AND e.dst = ANY(:ids) ORDER BY e.dst, n.node_id"
)
NODE_ROWS = text(
    "SELECT m.group_id, m.node_id, m.role, m.confidence, g.signal = 'shared' AS shared "
    "FROM map_membership m JOIN map_group g ON g.id = m.group_id "
    "WHERE m.snapshot_id = :s AND m.node_id = :n"
)
NODE_SHARES = text(
    "SELECT m.group_id, m.share, m.allocation_rule, m.allocation_note, "
    "coalesce((SELECT sum(c.cost_usd) FROM map_cost c WHERE c.snapshot_id = m.snapshot_id "
    "AND c.bucket = 'node' AND c.node_id = m.node_id), 0) AS cost "
    "FROM map_membership m WHERE m.snapshot_id = :s AND m.node_id = :n ORDER BY m.group_id"
)
NODES_ROWS = text(
    "SELECT m.group_id, m.node_id, m.role, m.confidence, m.share, g.signal = 'shared' AS shared "
    "FROM map_membership m JOIN map_group g ON g.id = m.group_id "
    "WHERE m.snapshot_id = :s AND m.node_id = ANY(:ids) ORDER BY m.node_id, m.group_id"
)
OVERRIDE_VERSIONS = text(
    "SELECT node_id, version FROM map_split_override WHERE connection_id = :c "
    "AND node_id = ANY(:ids)"
)
OVERRIDE = text(
    "SELECT version FROM map_split_override WHERE connection_id = :c AND node_id = :n FOR UPDATE"
)
UPSERT_OVERRIDE = text(
    "INSERT INTO map_split_override (tenant_id, connection_id, node_id, shares, mode, updated_by) "
    "VALUES (:t, :c, :n, CAST(:shares AS jsonb), 'custom', :u) "
    "ON CONFLICT (connection_id, node_id) DO UPDATE SET shares = EXCLUDED.shares, "
    "mode = 'custom', version = map_split_override.version + 1, "
    "updated_by = EXCLUDED.updated_by, updated_at = now() RETURNING version"
)
# Back to the default rule: the row stays (mode 'rule') so its version keeps counting and a save
# made against an older version is still refused (review of #149).
RESET_OVERRIDE = text(
    "UPDATE map_split_override SET shares = '{}'::jsonb, mode = 'rule', version = version + 1, "
    "updated_by = :u, updated_at = now() WHERE connection_id = :c AND node_id = :n "
    "RETURNING version"
)
CHECKED_RECENTLY = text(
    "SELECT ceil(extract(epoch FROM split_checked_at + make_interval(mins => :m) - now())) "
    "FROM cloud_connection WHERE id = :c AND split_checked_at > now() - make_interval(mins => :m)"
)
STACK = text("SELECT stack_name, stack_version FROM cloud_connection WHERE id = :c")


# --- models -----------------------------------------------------------------------------------


class _Body(ApiModel):
    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True, extra="forbid")


ShareText = Annotated[str, StringConstraints(pattern=r"^(0(\.\d{1,5})?|1(\.0{1,5})?)$")]


class ShareIn(_Body):
    group_id: uuid.UUID
    share: ShareText


class SplitBody(_Body):
    version: int = Field(ge=0)
    mode: Literal["rule", "custom"]
    shares: list[ShareIn] | None = Field(None, max_length=50)

    @field_validator("shares")
    @classmethod
    def _unique(cls, value: list[ShareIn] | None) -> list[ShareIn] | None:
        if value is not None and len({s.group_id for s in value}) != len(value):
            raise ValueError("each application once")
        return value


class Period(ApiModel):
    start: date
    through: date
    days: int


class Fx(ApiModel):
    """The rate note of a period's amounts: ``rate`` is an average for words (``_fx``).
    ``basis`` is the one the days took; a period at the rate paid mixing months with and
    without one says "paid" with ``stand_in`` (the market rate for a month without one;
    review round 3)."""

    currency: str
    rate: Decimal
    estimated: bool
    basis: str | None
    stand_in: bool = False


class ApplicationCost(ApiModel):
    group_id: uuid.UUID
    cost_usd: Decimal
    shared_in_usd: Decimal
    cost_shown: ShownMoney
    shared_in_shown: ShownMoney


class SharedCost(ApiModel):
    group_id: uuid.UUID
    cost_usd: Decimal
    cost_shown: ShownMoney


class RegionCost(ApiModel):
    account_id: str
    region: str | None
    cost_usd: Decimal
    cost_shown: ShownMoney


class CategoryCost(ApiModel):
    category: str | None
    cost_usd: Decimal
    cost_shown: ShownMoney


class NotDiscovered(ApiModel):
    account_id: str | None
    region: str | None
    service: str | None
    resource_id: str | None
    label: str
    cost_usd: Decimal
    cost_shown: ShownMoney
    large: bool


class ServiceCost(ApiModel):
    service: str | None
    count: int
    cost_usd: Decimal
    cost_shown: ShownMoney


class CostedNotDiscovered(ApiModel):
    total_usd: Decimal
    total_shown: ShownMoney
    count: int
    top: list[NotDiscovered]
    by_service: list[ServiceCost]


class SplitState(ApiModel):
    state: Literal["off", "waiting", "on", "unknown"]
    containers_since: date | None
    networking_since: date | None


class JoinStats(ApiModel):
    by_rule: dict[str, int]
    by_service_unmatched: dict[str, int]
    data_transfer_with_id: int
    ambiguous: int
    clamped: int


class SummaryPart(ApiModel):
    """One row of "Where the money goes", shared out with the others so the rows shown add up
    to ``totalShown``. ``key``: applications, shared, not-in-application, data-transfer,
    not-tied-<category or other>, not-found."""

    key: str
    shown: ShownMoney


class ConnectionCosts(ApiModel):
    connection_id: uuid.UUID
    snapshot_id: uuid.UUID | None
    state: Literal["ready", "pending", "no_bills", "none"]
    period: Period | None = None
    total_usd: Decimal | None = None
    total_shown: ShownMoney | None = None
    summary: list[SummaryPart] = Field(default_factory=list)
    not_in_application_shown: ShownMoney | None = None
    reconciled: bool | None = None
    fx: Fx | None = None
    fx_missing: bool = False
    applications: list[ApplicationCost] = Field(default_factory=list)
    shared: list[SharedCost] = Field(default_factory=list)
    not_in_application_usd: Decimal | None = None
    data_transfer_not_tied: list[RegionCost] = Field(default_factory=list)
    not_tied: list[CategoryCost] = Field(default_factory=list)
    costed_not_discovered: CostedNotDiscovered | None = None
    split: SplitState
    join_stats: JoinStats | None = None


class Child(ApiModel):
    node_id: str
    kind: str
    name: str
    cost_usd: Decimal
    cost_shown: ShownMoney


class LineUser(ApiModel):
    group_id: uuid.UUID
    share: Decimal | None


class Line(ApiModel):
    node_id: str
    kind: str
    name: str
    short_id: str
    role: str
    share: Decimal | None
    rule: str | None
    note: str | None
    node_cost_usd: Decimal
    allocated_usd: Decimal
    node_cost_shown: ShownMoney
    allocated_shown: ShownMoney
    by_group: dict[str, Decimal]
    source: Literal["bill", "aws_split"]
    children: list[Child]
    # The split editor: the applications the resource is split between (allocation.users_of,
    # empty unless it can be split) and the override version to send back (0 when none).
    users: list[LineUser]
    override_version: int


class ApplicationCosts(ApiModel):
    group_id: uuid.UUID
    connection_id: uuid.UUID
    snapshot_id: uuid.UUID | None
    cost_usd: Decimal
    cost_shown: ShownMoney | None
    period: Period | None
    lines: list[Line]
    could_not_split: list[str]
    overrides_out_of_date: list[str]
    truncated: bool


class ShareOut(ApiModel):
    group_id: uuid.UUID
    share: Decimal | None
    rule: str | None
    note: str | None
    allocated_usd: Decimal


class SplitSaved(ApiModel):
    node_id: str
    version: int
    mode: Literal["rule", "custom"]
    shares: list[ShareOut]


class SplitData(ApiModel):
    connection_id: uuid.UUID
    offer: bool
    export: Literal["on", "off", "unknown"] | None
    checked_at: datetime | None
    state: Literal["off", "waiting", "on", "unknown"]
    containers_since: date | None
    networking_since: date | None
    # The optional NAT gateway template (founder O1): the customer runs it; we never do.
    nat_template_url: str
    # Admins only.
    stack_update_url: str | None = None
    stack_version: str | None = None
    needs_template: bool | None = None


# --- helpers ----------------------------------------------------------------------------------


def _usd(value: Any) -> Decimal:
    return Decimal(str(value or 0)).quantize(MICRO, rounding=ROUND_HALF_EVEN)


def _rule(stored: str | None) -> str | None:
    return stored.split(":", 1)[0] if stored else None


def _label(service: str | None, resource_id: str | None, detail: str | None) -> str:
    if detail == costs.SERVICE_UNKNOWN and resource_id:
        return FARGATE_UNKNOWN.format(cluster=short_id(resource_id))
    if resource_id:
        return short_id(resource_id)
    return service or "unknown"


async def _connections(session: AsyncSession, tenant_id: uuid.UUID) -> list[uuid.UUID]:
    return [r.id for r in await session.execute(MAPPED, {"t": tenant_id})]


async def _connection(
    session: AsyncSession, tenant_id: uuid.UUID, connection_id: uuid.UUID
) -> uuid.UUID:
    found = (
        await session.execute(CONNECTION, {"t": tenant_id, "c": connection_id})
    ).scalar_one_or_none()
    if found is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Connection not found")
    return connection_id


async def _costed(session: AsyncSession, connection_id: uuid.UUID) -> Any:
    snap = await costs.newest_costed_snapshot(session, connection_id)
    if snap is None:
        return None
    return (await session.execute(COSTED, {"s": snap})).one()


def _period(row: Any) -> Period | None:
    if row is None or row.start is None:
        return None
    p = costs.Period(row.start, row.through)
    return Period(start=p.start, through=p.through, days=p.days)


def _fx(ledger: local.Local) -> Fx | None:
    """The rate note (CUR AC6; review round 2, items 2 and 4): the ledger's own day rates at
    the reader's basis, averaged weighted by each day's spend before credits. Words only: every
    amount comes converted from the ledger. None when the amounts stay in USD (no rate)."""
    if ledger.currency == "USD":
        return Fx(currency="USD", rate=Decimal(1), estimated=False, basis="official")
    if ledger.missing or ledger.average is None:
        return None
    basis, stand_in = local.note_basis(ledger)
    return Fx(
        currency=ledger.currency,
        rate=ledger.average,
        estimated=ledger.estimated,
        basis=basis,
        stand_in=stand_in,
    )


def _join_stats(stats: Any) -> JoinStats | None:
    join = (stats or {}).get("join")
    if not isinstance(join, dict):
        return None
    try:
        return JoinStats(
            by_rule={str(k): int(v) for k, v in dict(join.get("by_rule", {})).items()},
            by_service_unmatched={
                str(k): int(v) for k, v in dict(join.get("by_service_unmatched", {})).items()
            },
            data_transfer_with_id=int(join.get("data_transfer_with_id", 0)),
            ambiguous=int(join.get("ambiguous", 0)),
            clamped=int(join.get("clamped", 0)),
        )
    except (TypeError, ValueError):
        return None


def _not_found_key(r: Any) -> tuple[str, str | None, str | None, str | None, str | None]:
    return (local.account(r.account_id), r.region, r.service_code, r.resource_id, r.detail)


async def _not_discovered(
    session: AsyncSession, snapshot_id: uuid.UUID, total: Decimal, ledger: local.Local
) -> CostedNotDiscovered:
    large = max(LARGE_FLOOR, LARGE_SHARE * abs(total))
    each = ledger.summed("costed_not_discovered", _not_found_key)
    services: dict[str | None, Decimal] = defaultdict(Decimal)
    for (_, _, service, _, _), value in each.items():
        services[service] += value
    by_service = [
        ServiceCost(
            service=r.service_code,
            count=int(r.n),
            cost_usd=_usd(r.cost),
            cost_shown=ledger.shown(services.get(r.service_code, Decimal(0))),
        )
        for r in await session.execute(NOT_DISCOVERED_BY_SERVICE, {"s": snapshot_id})
    ]
    top = [
        NotDiscovered(
            account_id=(str(r.account_id).strip() if r.account_id else None),
            region=r.region,
            service=r.service_code,
            resource_id=r.resource_id,
            label=_label(r.service_code, r.resource_id, r.detail),
            cost_usd=_usd(r.cost),
            cost_shown=ledger.shown(each.get(_not_found_key(r), Decimal(0))),
            large=Decimal(str(r.cost)) >= large,
        )
        for r in await session.execute(
            NOT_DISCOVERED_TOP, {"s": snapshot_id, "limit": TOP_NOT_DISCOVERED}
        )
    ]
    return CostedNotDiscovered(
        total_usd=_usd(sum((s.cost_usd for s in by_service), Decimal(0))),
        total_shown=ledger.shown(sum(each.values(), Decimal(0))),
        count=sum(s.count for s in by_service),
        top=top,
        by_service=by_service,
    )


async def ledger_for(
    session: AsyncSession, tenant_id: uuid.UUID, connection_id: uuid.UUID, row: Any
) -> local.Local:
    """The reader's amounts for a costed snapshot (``COSTED`` row)."""
    return await local.load(session, tenant_id, connection_id, row.id, row.start, row.through)


async def _split_state(session: AsyncSession, connection_id: uuid.UUID) -> split_data.SplitStatus:
    return await split_data.status(session, connection_id)


def without_bills(newest: Any, costed: Any) -> bool:
    """The newest good snapshot was costed and there were no bills for it (NEWEST_GOOD row,
    COSTED row)."""
    if newest is not None and newest.costed_at is None and newest.cost_version is not None:
        return costed is None or newest.id != costed.id
    return False


async def _connection_costs(
    session: AsyncSession, tenant_id: uuid.UUID, connection_id: uuid.UUID, newest: Any
) -> ConnectionCosts:
    split = await _split_state(session, connection_id)
    split_out = SplitState(
        state=split.state,
        containers_since=split.containers_since,
        networking_since=split.networking_since,
    )
    row = await _costed(session, connection_id)
    no_bills = without_bills(newest, row)
    if row is None:
        state: Literal["ready", "pending", "no_bills", "none"] = (
            "no_bills" if no_bills else ("pending" if newest is not None else "none")
        )
        return ConnectionCosts(
            connection_id=connection_id, snapshot_id=None, state=state, split=split_out
        )
    if no_bills:
        state = "no_bills"
    elif newest is not None and newest.id != row.id:
        state = "pending"
    else:
        state = "ready"
    snap = row.id
    total = Decimal(str(row.cost_total_usd or 0))
    ledger = await ledger_for(session, tenant_id, connection_id, row)
    fx = _fx(ledger)
    by_group = ledger.group_totals()
    applications: list[ApplicationCost] = []
    shared: list[SharedCost] = []
    left_out = Decimal(0)
    for g in await session.execute(GROUP_TOTALS, {"s": snap}):
        cost, shared_in = by_group.get(g.group_id, (Decimal(0), Decimal(0)))
        if g.left_out:
            left_out += Decimal(str(g.cost))
        elif g.shared:
            shared.append(
                SharedCost(
                    group_id=g.group_id, cost_usd=_usd(g.cost), cost_shown=ledger.shown(cost)
                )
            )
        else:
            applications.append(
                ApplicationCost(
                    group_id=g.group_id,
                    cost_usd=_usd(g.cost),
                    shared_in_usd=_usd(g.shared_in),
                    cost_shown=ledger.shown(cost),
                    shared_in_shown=ledger.shown(shared_in),
                )
            )
    unclaimed = Decimal(str((await session.execute(NOT_IN_APPLICATION, {"s": snap})).scalar()))
    transfer = ledger.summed(
        "region_unattributed", lambda r: (local.account(r.account_id), r.region)
    )
    categories = ledger.summed("no_resource", lambda r: r.detail)
    not_tied = [
        CategoryCost(
            category=r.category,
            cost_usd=_usd(r.cost),
            cost_shown=ledger.shown(categories.get(r.category, Decimal(0))),
        )
        for r in await session.execute(NOT_TIED, {"s": snap})
    ]
    not_found = await _not_discovered(session, snap, total, ledger)
    not_in_application = ledger.not_in_application()

    def ledger_cost(group_id: uuid.UUID) -> Decimal:
        return by_group.get(group_id, (Decimal(0), Decimal(0)))[0]

    # "Where the money goes", in reading order (the web's summaryLines), shared out.
    keyed: list[tuple[str, Decimal]] = [
        ("applications", sum((ledger_cost(a.group_id) for a in applications), Decimal(0))),
        ("shared", sum((ledger_cost(s.group_id) for s in shared), Decimal(0))),
        ("not-in-application", not_in_application),
        ("data-transfer", sum(transfer.values(), Decimal(0))),
        *(
            (f"not-tied-{c.category or 'other'}", categories.get(c.category, Decimal(0)))
            for c in not_tied
        ),
        (
            "not-found",
            sum(ledger.summed("costed_not_discovered", _not_found_key).values(), Decimal(0)),
        ),
    ]
    rows, total_shown = ledger.parts([v for _, v in keyed], ledger.total_amount)
    return ConnectionCosts(
        connection_id=connection_id,
        snapshot_id=snap,
        state=state,
        period=_period(row),
        total_usd=_usd(total),
        total_shown=total_shown,
        summary=[SummaryPart(key=k, shown=v) for (k, _), v in zip(keyed, rows, strict=True)],
        not_in_application_shown=ledger.shown(not_in_application),
        reconciled=row.cost_reconciled,
        fx=fx,
        fx_missing=ledger.missing,
        applications=applications,
        shared=shared,
        not_in_application_usd=_usd(unclaimed + left_out),
        data_transfer_not_tied=[
            RegionCost(
                account_id=str(r.account_id).strip(),
                region=r.region,
                cost_usd=_usd(r.cost),
                cost_shown=ledger.shown(
                    transfer.get((local.account(r.account_id), r.region), Decimal(0))
                ),
            )
            for r in await session.execute(DT_NOT_TIED, {"s": snap})
        ],
        not_tied=not_tied,
        costed_not_discovered=not_found,
        split=split_out,
        join_stats=_join_stats(row.cost_stats),
    )


async def _group(session: AsyncSession, tenant_id: uuid.UUID, group_id: uuid.UUID) -> Any:
    row = (await session.execute(ONE_GROUP, {"t": tenant_id, "g": group_id})).first()
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Group not found")
    return row


async def _split_users(
    session: AsyncSession, snapshot_id: uuid.UUID, connection_id: uuid.UUID, ids: list[str]
) -> tuple[dict[str, list[LineUser]], dict[str, int]]:
    """Per node: the applications a custom split must name (with today's shares), and the
    current override version. Nodes that can't be split get no users."""
    rows: dict[str, list[Any]] = defaultdict(list)
    for m in await session.execute(NODES_ROWS, {"s": snapshot_id, "ids": ids}):
        rows[m.node_id].append(m)
    users: dict[str, list[LineUser]] = {}
    for node_id, found in rows.items():
        members = [
            allocation.MembershipRow(str(m.group_id), node_id, m.role, m.confidence, bool(m.shared))
            for m in found
        ]
        if not allocation.splittable(members):
            continue
        share = {str(m.group_id): m.share for m in found}
        users[node_id] = [
            LineUser(
                group_id=uuid.UUID(g),
                share=Decimal(str(share[g])) if share.get(g) is not None else None,
            )
            for g in allocation.users_of(members)
        ]
    versions = {
        r.node_id: int(r.version)
        for r in await session.execute(OVERRIDE_VERSIONS, {"c": connection_id, "ids": ids})
    }
    return users, versions


async def line_costs(
    session: AsyncSession,
    snapshot_id: uuid.UUID,
    group_id: uuid.UUID,
    connection_id: uuid.UUID,
    ledger: local.Local,
) -> tuple[list[Line], bool]:
    """One costed snapshot's lines for one application (at most MAX_LINES), and whether more
    were left out. The application screen and the diagram read the same lines; ``ledger``
    gives them in the reader's currency."""
    rows = list(
        await session.execute(LINES, {"s": snapshot_id, "g": group_id, "limit": MAX_LINES + 1})
    )
    truncated = len(rows) > MAX_LINES
    rows = rows[:MAX_LINES]
    ids = [r.node_id for r in rows]
    by_group: dict[str, dict[str, Decimal]] = defaultdict(dict)
    from_split: set[str] = set()
    for c in await session.execute(LINE_COSTS, {"s": snapshot_id, "ids": ids}):
        by_group[c.node_id][c.usage_type_group] = _usd(c.cost)
        if c.aws_split:
            from_split.add(c.node_id)
    children: dict[str, list[Child]] = defaultdict(list)
    for c in await session.execute(CHILDREN, {"s": snapshot_id, "ids": ids}):
        children[c.parent].append(
            Child(
                node_id=c.node_id,
                kind=c.kind,
                name=c.name or short_id(c.native_id),
                cost_usd=_usd(c.cost),
                cost_shown=ledger.shown(ledger.node.get(c.node_id, Decimal(0))),
            )
        )
    users, versions = await _split_users(session, snapshot_id, connection_id, ids)
    lines = []
    for r in rows:
        groups = by_group.get(r.node_id, {})
        node_cost = sum(groups.values(), Decimal(0))
        share = Decimal(str(r.share)) if r.share is not None else None
        node_local = ledger.node.get(r.node_id, Decimal(0))
        lines.append(
            Line(
                node_id=r.node_id,
                kind=r.kind,
                name=r.name or short_id(r.native_id),
                short_id=short_id(r.native_id),
                role=r.role,
                share=share,
                rule=_rule(r.allocation_rule),
                note=r.allocation_note,
                node_cost_usd=_usd(node_cost),
                allocated_usd=_usd(node_cost * (share if share is not None else 0)),
                node_cost_shown=ledger.shown(node_local),
                allocated_shown=ledger.shown(node_local * (share if share is not None else 0)),
                by_group=groups,
                source="aws_split" if r.node_id in from_split else "bill",
                children=children.get(r.node_id, []),
                users=users.get(r.node_id, []),
                override_version=versions.get(r.node_id, 0),
            )
        )
    return lines, truncated


def nat_estimates(lines: Sequence[Line]) -> list[str]:
    """Names of NAT gateways whose traffic split is our estimate (no AWS split data)."""
    return [
        line.name for line in lines if line.kind == "nat_gateway" and line.source != "aws_split"
    ]


def _could_not_split(lines: list[Line], split_state: str) -> list[str]:
    out: list[str] = []
    if split_state != "on" and any(line.kind in CONTAINER_KINDS for line in lines):
        out.append(COULD_NOT_SPLIT)
    out += [NAT_ESTIMATE.format(name=name) for name in nat_estimates(lines)]
    return out


def _stale(stats: Any) -> list[str]:
    ids = (stats or {}).get("overrides_out_of_date") or []
    return sorted(str(i) for i in ids) if isinstance(ids, list) else []


def _parse_shares(body: SplitBody) -> dict[str, Decimal]:
    if not body.shares:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Give each application a share.")
    try:
        values = {str(s.group_id): Decimal(s.share) for s in body.shares}
    except InvalidOperation as exc:  # the pattern already refuses this
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Shares are numbers.") from exc
    if sum(values.values(), Decimal(0)) != allocation.ONE:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "The shares must add up to 1.")
    return values


# --- routes -----------------------------------------------------------------------------------


@router.get("/map/costs", response_model=list[ConnectionCosts])
async def list_costs(access: ViewerAccess, session: Session) -> list[ConnectionCosts]:
    connections = await _connections(session, access.tenant_id)
    newest = {
        r.connection_id: r
        for r in await session.execute(NEWEST_GOOD, {"t": access.tenant_id, "c": connections})
    }
    return [
        await _connection_costs(session, access.tenant_id, c, newest.get(c)) for c in connections
    ]


@router.get("/map/applications/{group_id}/costs", response_model=ApplicationCosts)
async def application_costs(
    group_id: uuid.UUID, access: ViewerAccess, session: Session
) -> ApplicationCosts:
    group = await _group(session, access.tenant_id, group_id)
    row = await _costed(session, group.connection_id)
    if row is None:
        return ApplicationCosts(
            group_id=group_id,
            connection_id=group.connection_id,
            snapshot_id=None,
            cost_usd=Decimal(0),
            cost_shown=None,
            period=None,
            lines=[],
            could_not_split=[],
            overrides_out_of_date=[],
            truncated=False,
        )
    ledger = await ledger_for(session, access.tenant_id, group.connection_id, row)
    lines, truncated = await line_costs(session, row.id, group_id, group.connection_id, ledger)
    split = await _split_state(session, group.connection_id)
    total = (await session.execute(GROUP_COST, {"s": row.id, "g": group_id})).scalar()
    member_ids = {line.node_id for line in lines}
    return ApplicationCosts(
        group_id=group_id,
        connection_id=group.connection_id,
        snapshot_id=row.id,
        cost_usd=_usd(total),
        cost_shown=ledger.shown(ledger.group_cost(group_id)),
        period=_period(row),
        lines=lines,
        could_not_split=_could_not_split(lines, split.state),
        overrides_out_of_date=[n for n in _stale(row.cost_stats) if n in member_ids],
        truncated=truncated,
    )


# ``:path``: node ids of ARN-native kinds hold slashes (an ALB's ``loadbalancer/app/...``).
@router.put("/map/splits/{connection_id}/{node_id:path}", response_model=SplitSaved)
async def put_split(
    connection_id: uuid.UUID,
    node_id: Annotated[str, StringConstraints(min_length=1, max_length=512)],
    body: SplitBody,
    request: Request,
    access: MemberAccess,
    session: Session,
) -> SplitSaved:
    t = access.tenant_id
    await _connection(session, t, connection_id)
    # S21: the connection lock first; apply_shares then takes the snapshot row lock.
    await build.lock_connection(session, connection_id)
    row = await _costed(session, connection_id)
    if row is None:
        raise HTTPException(status.HTTP_409_CONFLICT, NOT_COSTED)
    rows = [
        allocation.MembershipRow(str(m.group_id), m.node_id, m.role, m.confidence, bool(m.shared))
        for m in await session.execute(NODE_ROWS, {"s": row.id, "n": node_id})
    ]
    if not rows:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Resource not found")
    current = (
        await session.execute(OVERRIDE, {"c": connection_id, "n": node_id})
    ).scalar_one_or_none() or 0
    if body.version != current:
        raise HTTPException(status.HTTP_409_CONFLICT, CHANGED)
    users = allocation.users_of(rows)
    if body.mode == "custom":
        if not allocation.splittable(rows):
            raise HTTPException(status.HTTP_409_CONFLICT, NOT_SHARED)
        values = _parse_shares(body)
        if set(values) != set(users):
            raise HTTPException(status.HTTP_409_CONFLICT, GROUPS_CHANGED)
        stored = {k: str(v.quantize(allocation.UNIT)) for k, v in sorted(values.items())}
        version = (
            await session.execute(
                UPSERT_OVERRIDE,
                {
                    "t": t,
                    "c": connection_id,
                    "n": node_id,
                    "shares": json.dumps(stored, sort_keys=True),
                    "u": access.user.id,
                },
            )
        ).scalar_one()
    else:
        if body.shares is not None:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_ENTITY, "Shares are only for a custom split."
            )
        reset = await session.execute(
            RESET_OVERRIDE, {"c": connection_id, "n": node_id, "u": access.user.id}
        )
        stored, version = {}, reset.scalar_one_or_none() or 0
    await costs.apply_shares(session, t, row.id)
    out = [
        ShareOut(
            group_id=s.group_id,
            share=Decimal(str(s.share)) if s.share is not None else None,
            rule=_rule(s.allocation_rule),
            note=s.allocation_note,
            allocated_usd=_usd(
                Decimal(str(s.cost)) * (Decimal(str(s.share)) if s.share is not None else 0)
            ),
        )
        for s in await session.execute(NODE_SHARES, {"s": row.id, "n": node_id})
    ]
    await audit.record(
        session,
        tenant_id=t,
        actor=user_actor(request, access.user.id),
        action="map.split_changed",
        target_type="map_node",
        target_id=node_id,
        after={
            "connection": str(connection_id),
            "mode": body.mode,
            "groups": sorted(stored) if stored else users,
            "shares": stored,
        },
    )
    return SplitSaved(node_id=node_id, version=version, mode=body.mode, shares=out)


async def _split_data(session: AsyncSession, access: Any, connection_id: uuid.UUID) -> SplitData:
    settings = get_settings()
    s = await split_data.status(session, connection_id)
    out = SplitData(
        connection_id=connection_id,
        offer=settings.costmap_split_offer,
        export=s.export,
        checked_at=s.checked_at,
        state=s.state,
        containers_since=s.containers_since,
        networking_since=s.networking_since,
        nat_template_url=f"{settings.cfn_template_download_base}/{NAT_TEMPLATE}",
    )
    if ROLE_RANK[access.role] >= ROLE_RANK["admin"]:
        stack = (await session.execute(STACK, {"c": connection_id})).one()
        out.stack_update_url = aws.stack_update_url(settings.cfn_access_template_url)
        out.stack_version = stack.stack_version
        out.needs_template = stack.stack_name != aws.ACCESS_STACK_NAME or aws.version_tuple(
            stack.stack_version
        ) < aws.version_tuple(SPLIT_TEMPLATE)
    return out


@router.get("/map/split-data", response_model=list[SplitData], response_model_exclude_none=True)
async def get_split_data(access: ViewerAccess, session: Session) -> list[SplitData]:
    return [
        await _split_data(session, access, c) for c in await _connections(session, access.tenant_id)
    ]


@router.post(
    "/map/split-data/{connection_id}/check",
    response_model=SplitData,
    response_model_exclude_none=True,
)
async def check_split_data(
    connection_id: uuid.UUID, access: AdminAccess, session: Session
) -> SplitData:
    await _connection(session, access.tenant_id, connection_id)
    if not get_settings().costmap_split_offer:
        raise HTTPException(status.HTTP_404_NOT_FOUND, CHECK_OFF)
    wait = (
        await session.execute(CHECKED_RECENTLY, {"c": connection_id, "m": CHECK_EVERY_MINUTES})
    ).scalar_one_or_none()
    if wait is not None:
        retry = max(1, int(wait))
        raise ApiProblem(
            status.HTTP_429_TOO_MANY_REQUESTS,
            "rate_limited",
            f"This account was checked a moment ago. Try again in {retry} seconds.",
            headers={"Retry-After": str(retry)},
        )
    # The check gives this request's connection back while AWS answers (ADR-029 §8).
    await split_data.check_now(session, access.tenant_id, connection_id)
    return await _split_data(session, access, connection_id)
