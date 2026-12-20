"""What each resource and application cost (ADR-023 sections 4, 5 and 8; cost map stage 3).

``compute_costs`` works on the snapshot a regroup works on (``build.regroup_target``), under
the connection lock and then the snapshot row lock (S21). Over the cost period (the last 30
complete days of bills) it:

1. reads the period's resource bill lines (``cost_resource_daily``, Usage only) and AWS split
   lines (``cost_split_daily``) and joins them to the snapshot's nodes (``costjoin.join``);
2. writes ``map_cost``: one row per node, usage group, source and origin, plus the parts that
   are not a node: data transfer with no resource id per (account, Region)
   (``region_unattributed``), costs not tied to a resource per (account, charge category)
   (``no_resource``), and bill lines for resources the map does not hold
   (``costed_not_discovered``);
3. splits shared resources between applications (``apply_shares``, rules ``a1``);
4. checks that applications, shared, not in an application and the three other parts add up
   to the account total for the period (the Overview's: every charge category) within 1% or
   $0.01, and stores the answer either way (S25): a total that does not add up is shown, never
   hidden.

Node and ``costed_not_discovered`` rows also carry the bill lines' list cost and the cost a
Savings Plan and an RI covered (ADR-024 A1, X9). Each is null unless every bill row summed has
it: a day loaded before migration 0060 makes the period's figure "couldn't check" (review I2).
The other parts are not bill lines and carry none of them.

USD is stored, as ``Decimal`` from the database on (S26). Reads the database only: no AWS call
here (the ALB request counts are read by ``alb_metrics``, through a job).
"""

from __future__ import annotations

import json
import uuid
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import ROUND_HALF_EVEN, Decimal
from typing import Any, Literal

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from cloudoptics.costmap import alb_metrics, allocation, build
from cloudoptics.costmap.costjoin import BillLine, JoinResult, SplitLine, join
from cloudoptics.costmap.graph import Edge
from cloudoptics.costmap.usage_groups import is_data_transfer, usage_group
from cloudoptics.fx.service import quote
from cloudoptics.platform.db import get_sessionmaker, scope

#: Bumped whenever the join, the usage groups (``u1``) or the split rules (``a1``) change: the
#: hourly sweep then re-costs every visible snapshot.
COST_VERSION = "c2"  # c2: list, SP and RI cost on map_cost (ADR-024 A1, X9)
PERIOD_DAYS = 30
CostResult = Literal["costed", "no_bills", "no_map", "gone"]
USD = Decimal("0.000001")
SHARE = Decimal("0.00001")
DETAIL_MAX = 64
SERVICE_MAX = 64
RESOURCE_MAX = 2048
SERVICE_UNKNOWN = "ecs_service_unknown"
BATCH = 500

BOUNDS = text(
    "SELECT min(usage_date) AS first, max(usage_date) AS last FROM cost_daily "
    "WHERE connection_id = :c AND provider = 'aws'"
)
USAGE_TYPES = text(
    "SELECT DISTINCT usage_type FROM cost_resource_daily WHERE connection_id = :c "
    "AND provider = 'aws' AND usage_date BETWEEN :start AND :through"
)
# One line per resource, usage group and tag set: the join needs no finer grain, and a
# resource billed under many usage types is read once per group (S30).
BILL_LINES = text(
    "SELECT r.provider_account_id AS account_id, r.region_id, r.service_code, g.grp, "
    "r.resource_id, r.tag_set_hash, sum(r.effective_cost_usd) AS cost, "
    "CASE WHEN count(r.list_cost_usd) = count(*) THEN sum(r.list_cost_usd) END AS list, "
    "CASE WHEN count(r.sp_effective_usd) = count(*) THEN sum(r.sp_effective_usd) END AS sp, "
    "CASE WHEN count(r.ri_effective_usd) = count(*) THEN sum(r.ri_effective_usd) END AS ri "
    "FROM cost_resource_daily r JOIN unnest(CAST(:types AS text[]), CAST(:groups AS text[])) "
    "AS g(usage_type, grp) ON g.usage_type = r.usage_type WHERE r.connection_id = :c "
    "AND r.provider = 'aws' AND r.usage_date BETWEEN :start AND :through "
    "GROUP BY r.provider_account_id, r.region_id, r.service_code, g.grp, r.resource_id, "
    "r.tag_set_hash"
)
SPLIT_LINES = text(
    "SELECT kind, provider_account_id AS account_id, region_id, parent_resource_id, "
    "coalesce(resource_id, '') AS resource_id, coalesce(usage_type, '') AS usage_type, "
    "tag_set_hash, sum(CASE WHEN kind = 'container' THEN split_cost_usd + unused_cost_usd "
    "ELSE split_cost_usd END) AS cost, min(usage_date) AS first_day FROM cost_split_daily "
    "WHERE connection_id = :c AND usage_date BETWEEN :start AND :through "
    "AND kind IN ('container', 'networking') GROUP BY kind, provider_account_id, region_id, "
    "parent_resource_id, resource_id, usage_type, tag_set_hash"
)
NETWORKING_LINES = text(
    "SELECT kind, provider_account_id AS account_id, region_id, parent_resource_id, "
    "coalesce(resource_id, '') AS resource_id, coalesce(usage_type, '') AS usage_type, "
    "tag_set_hash, sum(split_cost_usd) AS cost, min(usage_date) AS first_day "
    "FROM cost_split_daily WHERE connection_id = :c AND usage_date BETWEEN :start AND :through "
    "AND kind = 'networking' GROUP BY kind, provider_account_id, region_id, parent_resource_id, "
    "resource_id, usage_type, tag_set_hash"
)
TAG_SETS = text("SELECT hash, tags FROM tag_set WHERE hash = ANY(:h)")
# Usage per (account, Region, usage type): data transfer is picked out in Python with the same
# usage-group table the join uses.
USAGE_BY_TYPE = text(
    "SELECT provider_account_id AS account_id, region_id, usage_type, "
    "sum(effective_cost_usd) AS cost FROM cost_daily WHERE connection_id = :c "
    "AND provider = 'aws' AND usage_date BETWEEN :start AND :through "
    "AND charge_category = 'Usage' GROUP BY provider_account_id, region_id, usage_type"
)
BY_CATEGORY = text(
    "SELECT provider_account_id AS account_id, charge_category, sum(effective_cost_usd) AS cost "
    "FROM cost_daily WHERE connection_id = :c AND provider = 'aws' "
    "AND usage_date BETWEEN :start AND :through GROUP BY provider_account_id, charge_category"
)
RESOURCE_BY_ACCOUNT = text(
    "SELECT provider_account_id AS account_id, sum(effective_cost_usd) AS cost "
    "FROM cost_resource_daily WHERE connection_id = :c AND provider = 'aws' "
    "AND usage_date BETWEEN :start AND :through GROUP BY provider_account_id"
)
DELETE_COSTS = text("DELETE FROM map_cost WHERE snapshot_id = :s")
INSERT_COSTS = text(
    "INSERT INTO map_cost (tenant_id, snapshot_id, bucket, node_id, resource_id, account_id, "
    "region, service_code, detail, usage_type_group, source, first_split_day, cost_usd, "
    "list_cost_usd, sp_effective_usd, ri_effective_usd) "
    "SELECT :t, :s, * FROM unnest(CAST(:bucket AS text[]), CAST(:node AS text[]), "
    "CAST(:resource AS text[]), CAST(:account AS text[]), CAST(:region AS text[]), "
    "CAST(:service AS text[]), CAST(:detail AS text[]), CAST(:group AS text[]), "
    "CAST(:source AS text[]), CAST(:first AS date[]), CAST(:cost AS numeric[]), "
    "CAST(:list AS numeric[]), CAST(:sp AS numeric[]), CAST(:ri AS numeric[]))"
)
COST_COLUMNS = (
    "bucket",
    "node",
    "resource",
    "account",
    "region",
    "service",
    "detail",
    "group",
    "source",
    "first",
    "cost",
    "list",
    "sp",
    "ri",
)
MARK_COSTED = text(
    "UPDATE map_snapshot SET cost_version = :v, costed_at = now(), "
    "cost_period = daterange(:start, :through, '[]'), cost_total_usd = :total, "
    "cost_stats = CAST(:stats AS jsonb) WHERE id = :s"
)
MARK_NO_BILLS = text(
    "UPDATE map_snapshot SET cost_version = :v, costed_at = NULL, cost_period = NULL, "
    "cost_total_usd = NULL, cost_reconciled = NULL WHERE id = :s"
)
MARK_RECONCILED = text(
    "UPDATE map_snapshot SET cost_reconciled = :ok, cost_stats = cost_stats || "
    "CAST(:stats AS jsonb) WHERE id = :s"
)
SNAPSHOT_PERIOD = text(
    "SELECT connection_id, lower(cost_period) AS start, upper(cost_period) - 1 AS through "
    "FROM map_snapshot WHERE id = :s"
)
HAS_COSTS = text("SELECT EXISTS (SELECT 1 FROM map_cost WHERE snapshot_id = :s)")
MEMBERSHIPS = text(
    "SELECT m.group_id, m.node_id, m.role, m.confidence, g.signal = 'shared' AS shared "
    "FROM map_membership m JOIN map_group g ON g.id = m.group_id WHERE m.snapshot_id = :s"
)
MEMBERSHIP_SHARES = text(
    "SELECT m.node_id, m.share, g.signal = 'shared' AS shared FROM map_membership m "
    "JOIN map_group g ON g.id = m.group_id WHERE m.snapshot_id = :s"
)
NODE_COSTS = text(
    "SELECT node_id, usage_type_group, sum(cost_usd) AS cost FROM map_cost "
    "WHERE snapshot_id = :s AND bucket = 'node' GROUP BY node_id, usage_type_group"
)
OVERRIDES = text(
    "SELECT node_id, shares, version FROM map_split_override "
    "WHERE connection_id = :c AND mode = 'custom'"
)
# One statement for every row of the snapshot (thousands at the S30 scale).
SET_SHARES = text(
    "UPDATE map_membership m SET share = v.share, allocation_rule = v.rule, "
    "allocation_note = v.note FROM unnest(CAST(:g AS uuid[]), CAST(:n AS text[]), "
    "CAST(:share AS numeric[]), CAST(:rule AS text[]), CAST(:note AS text[])) "
    "AS v(group_id, node_id, share, rule, note) WHERE m.snapshot_id = :s "
    "AND m.group_id = v.group_id AND m.node_id = v.node_id"
)
SET_STALE_OVERRIDES = text(
    "UPDATE map_snapshot SET cost_stats = jsonb_set(cost_stats, '{overrides_out_of_date}', "
    "CAST(:ids AS jsonb)) WHERE id = :s"
)
BUCKET_TOTALS = text(
    "SELECT bucket, sum(cost_usd) AS cost FROM map_cost WHERE snapshot_id = :s "
    "AND bucket <> 'node' GROUP BY bucket"
)
NEWEST_COSTED = text(
    "SELECT id FROM map_snapshot WHERE connection_id = :c AND status IN ('succeeded', 'partial') "
    "AND costed_at IS NOT NULL ORDER BY started_at DESC, id DESC LIMIT 1"
)


@dataclass(frozen=True)
class Period:
    start: date
    through: date

    @property
    def days(self) -> int:
        return (self.through - self.start).days + 1

    @property
    def bounds(self) -> tuple[date, date]:
        return self.start, self.through


async def cost_period(session: AsyncSession, connection_id: uuid.UUID) -> Period | None:
    """The last 30 complete days of bills: the newest day is still filling, so the period ends
    the day before it, and starts no earlier than the first day with bills. None: no complete
    day yet."""
    row = (await session.execute(BOUNDS, {"c": connection_id})).first()
    if row is None or row.last is None:
        return None
    through = row.last - timedelta(days=1)
    start = max(through - timedelta(days=PERIOD_DAYS - 1), row.first)
    return Period(start, through) if start <= through else None


def reconcile(buckets: Mapping[str, Decimal], total: Decimal) -> bool:
    """The parts add up to the total within 1% of it, or $0.01 (S25)."""
    gap = abs(sum(buckets.values(), Decimal(0)) - total)
    return gap <= max(Decimal("0.01") * abs(total), Decimal("0.01"))


def _dec(value: Any) -> Decimal:
    return value if isinstance(value, Decimal) else Decimal(str(value or 0))


async def _tags(session: AsyncSession, hashes: set[bytes]) -> dict[bytes, dict[str, str]]:
    if not hashes:
        return {}
    rows = await session.execute(TAG_SETS, {"h": sorted(hashes)})
    return {bytes(r.hash): dict(r.tags or {}) for r in rows}


async def _bill_lines(
    session: AsyncSession, connection_id: uuid.UUID, period: Period
) -> list[BillLine]:
    params = {"c": connection_id, "start": period.start, "through": period.through}
    types = sorted(t for (t,) in (await session.execute(USAGE_TYPES, params)).tuples())
    params.update(types=types, groups=[usage_group(t) for t in types])
    rows = (await session.execute(BILL_LINES, params)).tuples().all()
    tags = await _tags(session, {bytes(r[5]) for r in rows if r[5]})
    none: dict[str, str] = {}
    return [
        BillLine(
            account.strip(),
            region,
            service,
            "",
            rid,
            cost,
            tags.get(bytes(h), none) if h else none,
            group,
            list_usd,
            sp,
            ri,
        )
        for account, region, service, group, rid, h, cost, list_usd, sp, ri in rows
    ]


async def _split_lines(
    session: AsyncSession, connection_id: uuid.UUID, period: Period, statement: Any = SPLIT_LINES
) -> list[SplitLine]:
    params = {"c": connection_id, "start": period.start, "through": period.through}
    rows = (await session.execute(statement, params)).all()
    tags = await _tags(session, {bytes(r.tag_set_hash) for r in rows if r.tag_set_hash})
    return [
        SplitLine(
            kind=r.kind,
            account_id=str(r.account_id).strip(),
            region=r.region_id,
            parent_resource_id=r.parent_resource_id,
            resource_id=r.resource_id,
            usage_type=r.usage_type,
            cost_usd=_dec(r.cost),
            first_day=r.first_day,
            tags=tags.get(bytes(r.tag_set_hash), {}) if r.tag_set_hash else {},
        )
        for r in rows
    ]


@dataclass
class _Rows:
    rows: list[dict[str, Any]]
    stats: dict[str, Any]


def _cost_rows(
    tenant_id: uuid.UUID,
    snapshot_id: uuid.UUID,
    nodes: Mapping[str, Any],
    joined: JoinResult,
    lines: Sequence[BillLine],
    usage: Sequence[Any],
    categories: Sequence[Any],
    resources: Sequence[Any],
) -> _Rows:
    def row(**values: Any) -> dict[str, Any]:
        base: dict[str, Any] = {
            "t": tenant_id,
            "s": snapshot_id,
            "node": None,
            "resource": None,
            "account": None,
            "region": None,
            "service": None,
            "detail": None,
            "source": "bill",
            "first": None,
            "list": None,
            "sp": None,
            "ri": None,
        }
        base.update(values)
        return base

    out: list[dict[str, Any]] = []
    for c in joined.node_costs:
        node = nodes[c.node_id]
        out.append(
            row(
                bucket="node",
                node=c.node_id,
                resource=c.origin_resource_id[:RESOURCE_MAX] or None,
                account=node.account_id,
                region=node.region,
                detail=c.detail,
                group=c.usage_group,
                source=c.source,
                first=c.first_split_day,
                cost=c.cost_usd,
                list=c.list_usd,
                sp=c.sp_usd,
                ri=c.ri_usd,
            )
        )
    for u in joined.unmatched:
        out.append(
            row(
                bucket="costed_not_discovered",
                resource=u.resource_id[:RESOURCE_MAX] or None,
                account=u.account_id,
                region=u.region,
                service=u.service_code[:SERVICE_MAX],
                detail=SERVICE_UNKNOWN if u.label else None,
                group="other",
                cost=u.cost_usd,
                list=u.list_usd,
                sp=u.sp_usd,
                ri=u.ri_usd,
            )
        )
    # Data transfer the bill gives no resource id for, per (account, Region).
    dt_billed: dict[tuple[str, str | None], Decimal] = defaultdict(Decimal)
    for u in usage:
        if is_data_transfer(u.usage_type):
            dt_billed[(str(u.account_id).strip(), u.region_id)] += _dec(u.cost)
    dt_lines: dict[tuple[str, str | None], Decimal] = defaultdict(Decimal)
    for line in lines:
        if line.group == "data_transfer":
            dt_lines[(line.account_id, line.region)] += line.cost_usd
    unattributed: dict[str, Decimal] = defaultdict(Decimal)
    dt_negative = 0
    for (acct, region), cost in sorted(
        dt_billed.items(), key=lambda kv: (kv[0][0], kv[0][1] or "")
    ):
        rest = cost - dt_lines.get((acct, region), Decimal(0))
        if rest < 0:
            dt_negative += 1
            continue
        if rest:
            unattributed[acct] += rest
            out.append(
                row(
                    bucket="region_unattributed",
                    account=acct,
                    region=region,
                    group="data_transfer",
                    cost=rest,
                )
            )
    # Costs not tied to a resource, per (account, charge category).
    by_resource = {str(r.account_id).strip(): _dec(r.cost) for r in resources}
    no_resource_negative = 0
    for c in sorted(categories, key=lambda c: (str(c.account_id), c.charge_category)):
        acct = str(c.account_id).strip()
        rest = _dec(c.cost)
        if c.charge_category == "Usage":
            rest -= by_resource.get(acct, Decimal(0)) + unattributed.get(acct, Decimal(0))
            if rest < 0:
                # Resource lines the daily totals do not hold: an inconsistent load. Kept out,
                # so the reconciliation shows it instead of netting it away.
                no_resource_negative += 1
                continue
        if rest:
            out.append(
                row(
                    bucket="no_resource",
                    account=acct,
                    detail=c.charge_category[:DETAIL_MAX],
                    group="other",
                    cost=rest,
                )
            )
    out.sort(
        key=lambda r: (
            r["bucket"],
            r["node"] or "",
            r["resource"] or "",
            r["account"] or "",
            r["region"] or "",
            r["service"] or "",
            r["detail"] or "",
            r["group"],
            r["source"],
            r["first"] or date.min,
            r["cost"],
        )
    )
    stats = {
        "join": {
            "by_rule": dict(joined.stats.by_rule),
            "by_service_unmatched": dict(joined.stats.by_service_unmatched),
            "data_transfer_with_id": joined.stats.data_transfer_with_id,
            "ambiguous": joined.stats.ambiguous,
            "clamped": joined.stats.clamped,
        },
        "dt_negative": dt_negative,
        "no_resource_negative": no_resource_negative,
    }
    return _Rows(out, stats)


async def _nodes(session: AsyncSession, snapshot_id: uuid.UUID) -> list[Any]:
    rows = (await session.execute(build.SELECT_NODES, {"s": snapshot_id})).all()
    return [build._record(r) for r in rows]


async def _edges(session: AsyncSession, snapshot_id: uuid.UUID) -> tuple[Edge, ...]:
    return tuple(
        Edge(r.src, r.dst, r.kind, r.provenance, r.evidence, r.confidence)
        for r in (await session.execute(build.SELECT_EDGES, {"s": snapshot_id})).all()
    )


async def compute_costs(
    tenant_id: uuid.UUID, connection_id: uuid.UUID, *, read_requests: bool = True
) -> CostResult:
    """Cost the connection's visible snapshot. With ``read_requests``, an ALB target group
    without request counts for the period queues one read (``costmap.alb_requests``), which
    costs again once it has them; that run passes ``read_requests=False``, so a read that
    fails is retried by the next cost run, never in a loop."""
    async with get_sessionmaker()() as session, session.begin():
        await scope(session, tenant_id=tenant_id)
        await build.lock_connection(session, connection_id)
        target, state = await build.regroup_target(session, connection_id)
        if target is None or state != "ready":
            return "no_map"
        snap = await build._lock_snapshot(session, target)
        if snap is None:
            return "gone"
        period = await cost_period(session, connection_id)
        if period is None:
            await session.execute(DELETE_COSTS, {"s": target})
            await session.execute(MARK_NO_BILLS, {"s": target, "v": COST_VERSION})
            return "no_bills"
        nodes = await _nodes(session, target)
        lines = await _bill_lines(session, connection_id, period)
        splits = await _split_lines(session, connection_id, period)
        joined = join(nodes, lines, splits)
        params = {"c": connection_id, "start": period.start, "through": period.through}
        usage = (await session.execute(USAGE_BY_TYPE, params)).all()
        categories = (await session.execute(BY_CATEGORY, params)).all()
        resources = (await session.execute(RESOURCE_BY_ACCOUNT, params)).all()
        built = _cost_rows(
            tenant_id,
            target,
            {n.node_id: n for n in nodes},
            joined,
            lines,
            usage,
            categories,
            resources,
        )
        total = sum((_dec(c.cost) for c in categories), Decimal(0))
        await session.execute(DELETE_COSTS, {"s": target})
        for start in range(0, len(built.rows), BATCH * 10):
            chunk = built.rows[start : start + BATCH * 10]
            columns = {k: [r[k] for r in chunk] for k in COST_COLUMNS}
            await session.execute(INSERT_COSTS, {"t": tenant_id, "s": target, **columns})
        await session.execute(
            MARK_COSTED,
            {
                "s": target,
                "v": COST_VERSION,
                "start": period.start,
                "through": period.through,
                "total": total,
                "stats": json.dumps(built.stats, sort_keys=True),
            },
        )
        await apply_shares(session, tenant_id, target, nodes=nodes, networking=joined.networking)
        await _reconcile(session, target, total)
        wants_requests = read_requests and await _missing_requests(
            session, connection_id, target, period
        )
    if wants_requests:
        from cloudoptics.costmap import jobs

        await jobs.start_alb_requests(tenant_id, connection_id)
    return "costed"


async def _missing_requests(
    session: AsyncSession, connection_id: uuid.UUID, snapshot_id: uuid.UUID, period: Period
) -> bool:
    counts = await alb_metrics.request_counts(session, connection_id, snapshot_id, period.bounds)
    return any(status != "ok" for status in counts.statuses.values())


async def _reconcile(session: AsyncSession, snapshot_id: uuid.UUID, total: Decimal) -> None:
    per_node: dict[str, Decimal] = defaultdict(Decimal)
    for r in await session.execute(NODE_COSTS, {"s": snapshot_id}):
        per_node[r.node_id] += _dec(r.cost)
    rows: dict[str, list[tuple[Decimal, bool]]] = defaultdict(list)
    for m in await session.execute(MEMBERSHIP_SHARES, {"s": snapshot_id}):
        rows[m.node_id].append((_dec(m.share), bool(m.shared)))
    parts: dict[str, Decimal] = defaultdict(Decimal)
    for node, cost in per_node.items():
        if node not in rows:
            parts["not_in_application"] += cost
            continue
        for share, shared in rows[node]:
            parts["shared" if shared else "applications"] += cost * share
    for r in await session.execute(BUCKET_TOTALS, {"s": snapshot_id}):
        parts[r.bucket] += _dec(r.cost)
    names = (
        "applications",
        "shared",
        "not_in_application",
        "region_unattributed",
        "no_resource",
        "costed_not_discovered",
    )
    buckets = {k: parts[k].quantize(USD, rounding=ROUND_HALF_EVEN) for k in names}
    ok = reconcile(buckets, total)
    stats = {"buckets": {**{k: str(v) for k, v in buckets.items()}, "total": str(total)}}
    await session.execute(
        MARK_RECONCILED, {"s": snapshot_id, "ok": ok, "stats": json.dumps(stats, sort_keys=True)}
    )


async def apply_shares(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    snapshot_id: uuid.UUID,
    *,
    nodes: Sequence[Any] | None = None,
    networking: Mapping[str, Sequence[SplitLine]] | None = None,
) -> None:
    """Split every node's cost between the applications using it (``allocation.shares``) and
    store each membership's share, rule and note. A no-op before the snapshot is costed.

    ``regroup`` calls it, so a customer's decision re-splits in the same transaction (Review
    Focus 3). Takes the connection lock, then the snapshot row lock (held already by callers)."""
    snap = await build._lock_snapshot(session, snapshot_id)
    if snap is None or not (await session.execute(HAS_COSTS, {"s": snapshot_id})).scalar():
        return
    row = (await session.execute(SNAPSHOT_PERIOD, {"s": snapshot_id})).one()
    if row.start is None:
        return
    connection_id = row.connection_id
    period = Period(row.start, row.through)
    if nodes is None:
        nodes = await _nodes(session, snapshot_id)
    if networking is None:
        lines = await _split_lines(session, connection_id, period, NETWORKING_LINES)
        networking = join(nodes, [], lines).networking if lines else {}
    edges = await _edges(session, snapshot_id)
    memberships = [
        allocation.MembershipRow(str(m.group_id), m.node_id, m.role, m.confidence, bool(m.shared))
        for m in await session.execute(MEMBERSHIPS, {"s": snapshot_id})
    ]
    costs_by_node: dict[str, dict[str, Decimal]] = defaultdict(dict)
    for r in await session.execute(NODE_COSTS, {"s": snapshot_id}):
        costs_by_node[r.node_id][r.usage_type_group] = _dec(r.cost)
    overrides = {}
    for o in await session.execute(OVERRIDES, {"c": connection_id}):
        try:
            values = {str(k): Decimal(str(v)) for k, v in dict(o.shares or {}).items()}
        except (ArithmeticError, ValueError):
            continue  # an override that no longer parses is ignored, never fatal
        overrides[o.node_id] = allocation.Override(values, o.version)
    requests = await alb_metrics.request_counts(session, connection_id, snapshot_id, period.bounds)
    result, stale = allocation.shares(
        nodes,
        edges,
        memberships,
        costs_by_node,
        requests,
        networking,
        overrides,
        period.bounds,
    )
    await session.execute(
        SET_SHARES,
        {
            "s": snapshot_id,
            "g": [uuid.UUID(s.group_id) for s in result],
            "n": [s.node_id for s in result],
            "share": [s.share for s in result],
            "rule": [s.rule for s in result],
            "note": [s.note for s in result],
        },
    )
    await session.execute(SET_STALE_OVERRIDES, {"s": snapshot_id, "ids": json.dumps(list(stale))})


async def newest_costed_snapshot(
    session: AsyncSession, connection_id: uuid.UUID
) -> uuid.UUID | None:
    """The newest good snapshot with costs: the list keeps reading it while a newer snapshot
    is built and costed (Review Focus 7)."""
    found = (await session.execute(NEWEST_COSTED, {"c": connection_id})).scalar()
    return found if isinstance(found, uuid.UUID) else None


@dataclass(frozen=True)
class PeriodRate:
    """The rate for a period's USD amounts: each day at its own rate (``fx.convert_days``),
    weighted by that day's spend."""

    currency: str
    rate: Decimal
    estimated: bool
    basis: str


async def period_rate(
    session: AsyncSession, currency: str, by_day: Mapping[date, Decimal]
) -> PeriodRate | None:
    """None when a day with spend (|USD| >= 0.005) has no usable rate: show USD then."""
    if currency == "USD":
        return PeriodRate("USD", Decimal(1), False, "official")
    weighted = Decimal(0)
    spend = Decimal(0)
    rates: list[Decimal] = []
    estimated = False
    bases: set[str] = set()
    for day in sorted(by_day):
        amount = by_day[day]
        q = await quote(session, currency, day)
        if q is None:
            if abs(amount) >= Decimal("0.005"):
                return None
            continue
        rate = Decimal(str(q.rate))
        rates.append(rate)
        estimated = estimated or q.estimated
        bases.add(q.basis)
        weighted += amount * rate
        spend += amount
    if not rates:
        return None
    if abs(spend) < Decimal("0.005"):
        average = sum(rates, Decimal(0)) / len(rates)
    else:
        average = weighted / spend
    basis = bases.pop() if len(bases) == 1 else "official"
    return PeriodRate(currency, average.quantize(Decimal("0.000001")), estimated, basis)
