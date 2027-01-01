"""The workload profile job and the CloudWatch estimate (ADR-024 §2, §7, §10; plan Task 8).

``costmap.profile`` reads a connection's CloudWatch metrics for its confirmed applications'
workloads, stores the series and writes one profile per workload. It does nothing unless
deployment advice is on for the workspace (``deploy_enabled``), the map is on, the connection is
usable and an admin accepted the CloudWatch charge (``cw_accepted_at``, Q14).

- **Tiers, per workload** (review I1). A workload with an hourly series never stored (the
  first build, an application confirmed later, or a first build cut short): tier H in full and
  tier F. **Then daily**: tier D (the last 48 hours of every tier-H query), and tier F on the
  weekday ``slot_minute % 7``. The scheduler tick (``costmap/jobs.py``) queues it at 04:00 UTC
  plus the connection's slot.
- **Budget.** Every call is reserved first (``cw_reader``). When the month's limit refuses one,
  the month is paused (``paused_at``): no more tier D or F reads this month, and the last
  profiles stay readable. A refused daily budget only stops today's run.
- **Workloads.** At most 50 per connection, the costliest (FQ6); the rest are stored with
  ``over_limit`` and shown as "couldn't check: over the profiling limit".
- **Charge.** Each call's metrics are priced from the rate card (the
  ``cloudwatch_getmetricdata`` catalogue entry's price ref, per Region) and counted in the same
  statement that reserves them (review I2), so a call that fails, or a run that dies after it,
  is still in the month's spend; no rate is written in code (DC2). A Region without a rate
  leaves the charge unknown (``unpriced_metrics``), never zero.
- **Failure.** Profiles are written in one transaction at the end, so a run that fails leaves
  the previous profile readable (S16, S50); series already read stay stored.
- **Retention.** The last 3 unpinned profiles per workload, plus every one a report pinned.
- **Outdated profiles** (#173 review I4). A workload whose latest profile has a calibration
  without ``se_b_hac`` (written before Task 16) gets its profile written again from the stored
  series at the next run, with no CloudWatch read: even when today's run is done
  (``recalibrated``) or the month is paused. It is worked out as of the profile it replaces
  and stored 1 microsecond after it (round 3 I4). The report shows it meanwhile as
  ``profile_outdated``. A workload over the profiling limit or gone from the map is never
  written again and does not keep the day's run open; the report shows
  ``profile_outdated_over_limit``, which promises no refresh.

The estimate shown before the opt-in (``estimate``) is computed from the same plan for the
connection's current workloads. ``ListMetrics`` is a read, so it is not called before the
opt-in: the estimate counts CloudWatch agent memory and Container Insights wherever they could
exist, so it is an upper bound of what the reads will cost, never below it.
"""

from __future__ import annotations

import hashlib
import json
import logging
import uuid
from collections import defaultdict
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any, Literal

from botocore.exceptions import BotoCoreError, ClientError
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from cloudoptics.connectors.aws import AssumedSession, resource_role_arn, session_name
from cloudoptics.connectors.crypto import get_encryptor
from cloudoptics.connectors.service import get_connection, get_session_factory
from cloudoptics.costmap import build, costs, cw_reader, price_source
from cloudoptics.costmap.allocation import MembershipRow, Share
from cloudoptics.costmap.costjoin import NodeCost
from cloudoptics.costmap.deploy.workloads import Workload, apply_ceiling, derive
from cloudoptics.costmap.model import MapNodeRecord
from cloudoptics.costmap.options.catalogue import load_catalogue
from cloudoptics.costmap.options.rates import CouldntPrice, Rate, RateCard
from cloudoptics.costmap.options.schema import PriceRef
from cloudoptics.costmap.profile import plan
from cloudoptics.costmap.profile.calibrate import (
    Calibration,
    calibration_with_reason,
    weighted_cpu_with_reason,
)
from cloudoptics.costmap.profile.features import Features, Known, StaticFacts, compute, zone
from cloudoptics.costmap.profile.series import Series, SeriesKey
from cloudoptics.inventory.scanner import USABLE
from cloudoptics.platform.db import get_sessionmaker, scope
from cloudoptics.platform.settings import get_settings

log = logging.getLogger(__name__)

SESSION_JOB = "map-profile"
CW_OPTION = "cloudwatch_getmetricdata"
KEEP_PROFILES = 3
MIN_CAP = 1000
MICRO = Decimal("0.000001")
EVERYWHERE = frozenset({"*"})

Status = Literal[
    "skipped", "built", "refreshed", "paused", "deferred", "failed", "done_today", "recalibrated"
]

CONNECTION_STATE = text(
    "SELECT provider = 'aws' AND map_access = 'on' AS mapped, cw_accepted_at "
    "FROM cloud_connection WHERE id = :c"
)
CONFIRMED_MEMBERS = text(
    "SELECT m.group_id, m.node_id, m.role, m.confidence, g.signal = 'shared' AS shared, "
    "m.share, m.allocation_rule, m.allocation_note FROM map_membership m "
    "JOIN map_group g ON g.id = m.group_id "
    "WHERE m.snapshot_id = :s AND g.status = 'confirmed'"
)
NODE_COSTS = text(
    "SELECT node_id, usage_type_group, source, coalesce(resource_id, '') AS rid, "
    "sum(cost_usd) AS cost, "
    "CASE WHEN count(list_cost_usd) = count(*) THEN sum(list_cost_usd) END AS list "
    "FROM map_cost WHERE snapshot_id = :s AND bucket = 'node' "
    "GROUP BY node_id, usage_type_group, source, coalesce(resource_id, '')"
)
ACCESS = text(
    "SELECT provider_account_id, resource_access FROM cloud_account WHERE connection_id = :c"
)
LAST_PROFILE = text(
    "SELECT max(computed_at) AS at, count(*) AS n FROM map_profile WHERE connection_id = :c"
)
BUDGET = text(
    "SELECT cap_metrics, used_metrics, spent_usd, unpriced_metrics, paused_at "
    "FROM map_cw_budget WHERE connection_id = :c AND month = :m"
)
LATEST_CAP = text(
    "SELECT cap_metrics FROM map_cw_budget WHERE connection_id = :c ORDER BY month DESC LIMIT 1"
)
ENSURE_BUDGET = text(
    "INSERT INTO map_cw_budget (tenant_id, connection_id, month, cap_metrics) "
    "VALUES (:t, :c, :m, :cap) ON CONFLICT (tenant_id, connection_id, month) DO NOTHING"
)
# Each Auto Scaling group's stored settings (the snapshot's ``asg`` scaling row): whether it
# has a warm pool now (judges follow-up A).
ASG_SETTINGS = text(
    "SELECT node_id, config, coverage FROM map_scaling_config "
    "WHERE snapshot_id = :s AND source = 'asg' AND node_id = ANY(:n)"
)
# This month's plan left the back-test's group counts out for the read limit.
MARK_COUNTS_SKIPPED = text(
    "UPDATE map_cw_budget SET counts_skipped = true "
    "WHERE connection_id = :c AND month = :m AND NOT counts_skipped"
)
PAUSE = text(
    "UPDATE map_cw_budget SET paused_at = coalesce(paused_at, now()) "
    "WHERE connection_id = :c AND month = :m"
)
# Where a workload's hourly series end: one missing means its year was never read (I1); the
# earliest end is where tier D starts reading again (M1).
STORED_HOURLY = text(
    "SELECT metric_key, start_at + make_interval(secs => period_s * cardinality(values)) "
    "AS end_at FROM map_metric_series "
    "WHERE connection_id = :c AND period_s = 3600 AND metric_key = ANY(:keys)"
)
STORED_SERIES = text(
    "SELECT metric_key, period_s, start_at, values FROM map_metric_series "
    "WHERE connection_id = :c AND metric_key = ANY(:keys)"
)
LIVE_GROUPS = text(
    "SELECT id FROM map_group WHERE connection_id = :c AND status = 'confirmed' "
    "AND EXISTS (SELECT 1 FROM map_snapshot WHERE id = :s)"
)
DELETE_WORKLOADS = text("DELETE FROM map_workload WHERE snapshot_id = :s")
INSERT_WORKLOAD = text(
    "INSERT INTO map_workload (tenant_id, snapshot_id, workload_id, group_id, kind, "
    "primary_node, region, node_ids, front_door_ids, data_store_ids, month_cost_usd, "
    "month_list_usd, over_limit) VALUES (:t, :s, :w, :g, :kind, :primary, :region, :nodes, "
    ":doors, :stores, :cost, :list, :over)"
)
INSERT_PROFILE = text(
    "INSERT INTO map_profile (id, tenant_id, connection_id, workload_id, snapshot_id, "
    "computed_at, window_h, window_f, features, calibration, coverage, metrics_requested, "
    "cw_cost_usd, cw_price_version, facts_hash) VALUES (:id, :t, :c, :w, :s, :at, "
    "tstzrange(:hs, :he), tstzrange(:fs, :fe), CAST(:features AS jsonb), "
    "CAST(:calibration AS jsonb), CAST(:coverage AS jsonb), :metrics, :usd, :version, :hash)"
)
# The newest KEEP_PROFILES unpinned per workload stay, and every pinned one (a report uses it);
# a pin does not take one of the newest places (review M4).
TRIM_PROFILES = text(
    "DELETE FROM map_profile p USING (SELECT id, row_number() OVER (PARTITION BY workload_id "
    "ORDER BY computed_at DESC, id DESC) AS n FROM map_profile "
    "WHERE connection_id = :c AND NOT pinned) r "
    "WHERE p.id = r.id AND p.connection_id = :c AND r.n > :keep"
)
ANSWER_ZONES = text("SELECT group_id, busiest_tz FROM map_group_answer WHERE group_id = ANY(:g)")
#: What the snapshot's collection read, per call and Region (``plan.elb_read_regions``).
SNAPSHOT_COVERAGE = text("SELECT coverage FROM map_snapshot WHERE id = :s")
LATEST_CALIBRATIONS = text(
    "SELECT DISTINCT ON (workload_id) workload_id, calibration, computed_at FROM map_profile "
    "WHERE connection_id = :c ORDER BY workload_id, computed_at DESC, id DESC"
)
TIER_DATES = text(
    "SELECT DISTINCT ON (workload_id) workload_id, coverage FROM map_profile "
    "WHERE connection_id = :c ORDER BY workload_id, computed_at DESC, id DESC"
)


@dataclass(frozen=True)
class Plan:
    """The connection's workloads and the queries a run of ``tiers`` makes."""

    snapshot_id: uuid.UUID | None
    profiled: list[Workload]
    over: list[Workload]
    nodes: dict[str, MapNodeRecord]
    queries: list[plan.MetricQuery] = field(default_factory=list)


@dataclass(frozen=True)
class Estimate:
    first_build_metrics: int
    monthly_metrics: int
    cap_metrics: int
    rate_per_1000_usd: Decimal | None
    first_build_usd: Decimal | None
    month_usd: Decimal | None
    price_date: date | None
    couldnt_price: str | None


def outdated_workloads(rows: Iterable[Sequence[Any]]) -> frozenset[str]:
    """Workloads whose latest calibration predates ``se_b_hac`` (key absent; a null value is a
    current profile whose HAC error could not be computed). Rows are (workload_id, calibration)."""
    return frozenset(
        str(wid) for wid, cal in rows if isinstance(cal, Mapping) and "se_b_hac" not in cal
    )


def month_of(day: date) -> date:
    return day.replace(day=1)


def today() -> date:
    """The UTC date the routes count the month by (one place, so tests can fix it)."""
    return datetime.now(UTC).date()


async def load_workloads(
    session: AsyncSession, connection_id: uuid.UUID
) -> tuple[uuid.UUID | None, list[Workload], dict[str, MapNodeRecord]]:
    """The workloads of the connection's confirmed applications, from its newest costed
    snapshot, in the caller's scoped transaction."""
    snapshot = await costs.newest_costed_snapshot(session, connection_id)
    if snapshot is None:
        return None, [], {}
    nodes = [build._record(r) for r in await session.execute(build.SELECT_NODES, {"s": snapshot})]
    edges = await costs._edges(session, snapshot)
    members: list[MembershipRow] = []
    shares: list[Share] = []
    for m in await session.execute(CONFIRMED_MEMBERS, {"s": snapshot}):
        members.append(MembershipRow(str(m.group_id), m.node_id, m.role, m.confidence, m.shared))
        if m.share is not None:
            shares.append(
                Share(
                    str(m.group_id),
                    m.node_id,
                    Decimal(str(m.share)),
                    m.allocation_rule or "",
                    m.allocation_note or "",
                )
            )
    node_costs = [
        NodeCost(
            node_id=r.node_id,
            usage_group=r.usage_type_group,
            source=r.source,
            origin_resource_id=r.rid,
            cost_usd=Decimal(str(r.cost)),
            list_usd=None if r.list is None else Decimal(str(r.list)),
        )
        for r in await session.execute(NODE_COSTS, {"s": snapshot})
    ]
    workloads: list[Workload] = []
    for group in sorted({m.group_id for m in members}):
        workloads += derive(nodes, edges, members, shares, node_costs, uuid.UUID(group))
    return snapshot, workloads, {n.node_id: n for n in nodes}


def plan_queries(
    profiled: Sequence[Workload],
    nodes: Mapping[str, MapNodeRecord],
    *,
    now: datetime,
    tiers: frozenset[str],
    cwagent: frozenset[str] = EVERYWHERE,
    container_insights: frozenset[str] = EVERYWHERE,
    d_since: datetime | None = None,
    warm_pools: frozenset[str] | None = None,
    backtest_counts: bool = True,
    weekly_since: datetime | None = None,
) -> list[plan.MetricQuery]:
    """``EVERYWHERE`` counts the optional metrics for every instance, group and service (the
    estimate's upper bound); ``warm_pools`` and ``backtest_counts`` as ``plan.queries_for``."""
    if cwagent is EVERYWHERE:
        cwagent = frozenset(
            name
            for w in profiled
            for n in (w.primary_node, *w.compute_ids)
            if (node := nodes.get(n)) is not None
            for name in (node.native_id, node.name or "")
            if name
        )
    if container_insights is EVERYWHERE:
        container_insights = frozenset(
            f"{_tail(str(node.attrs.get('clusterArn') or ''))}/{node.name or _tail(node.native_id)}"
            for w in profiled
            if w.kind == "ecs_service" and (node := nodes.get(w.primary_node)) is not None
        )
    return plan.queries_for(
        profiled,
        nodes,
        now=now,
        tiers=tiers,
        cwagent=cwagent,
        container_insights=container_insights,
        predictive=frozenset(),
        d_since=d_since,
        warm_pools=warm_pools,
        backtest_counts=backtest_counts,
        weekly_since=weekly_since,
    )


def _tail(value: str) -> str:
    return value.rsplit("/", 1)[-1].rsplit(":", 1)[-1]


async def warm_pools(
    session: AsyncSession,
    snapshot: uuid.UUID | None,
    profiled: Sequence[Workload],
    nodes: Mapping[str, MapNodeRecord],
) -> frozenset[str]:
    """The profiled Auto Scaling groups (by name) whose stored settings show a warm pool, or
    whose settings weren't read: their pool capacity is read daily (judges follow-up A)."""
    groups = {
        w.primary_node: node.native_id
        for w in profiled
        if w.kind == "asg" and (node := nodes.get(w.primary_node)) is not None
    }
    if not groups or snapshot is None:
        return frozenset(groups.values())
    no_pool = {
        r.node_id
        for r in await session.execute(ASG_SETTINGS, {"s": snapshot, "n": sorted(groups)})
        if r.coverage == "ok" and not (r.config or {}).get("WarmPoolConfiguration")
    }
    return frozenset(name for node, name in groups.items() if node not in no_pool)


def monthly_of(qs: Sequence[plan.MetricQuery], warm: frozenset[str] | None) -> int:
    """The metrics a month of this first-build plan's reads requests (``plan.monthly_metrics``)."""
    count = plan.counts(qs, warm)
    return plan.monthly_metrics(count["H"], count["F"], count["W"])


def cw_ref() -> PriceRef:
    option = load_catalogue().options[CW_OPTION]
    [term] = [t for t in option.cost if t.price_ref is not None]
    assert term.price_ref is not None
    return term.price_ref


def price(
    card: RateCard, metrics_by_region: Mapping[str, int]
) -> tuple[Decimal | None, Rate | None, str | None]:
    """(USD, one of the rates, why not priced) for the metrics read in each Region."""
    ref = cw_ref()
    total = Decimal(0)
    rate: Rate | None = None
    for region, n in sorted(metrics_by_region.items()):
        if n == 0:
            continue
        got = card.resolve(ref, region, None)
        if isinstance(got, CouldntPrice):
            return None, None, got.detail
        rate = got if rate is None or got.publication_date > rate.publication_date else rate
        total += got.usd * n
    return total, rate, None


def _by_region(qs: Iterable[plan.MetricQuery]) -> dict[str, int]:
    out: dict[str, int] = defaultdict(int)
    for q in qs:
        out[q.region] += 1
    return dict(out)


async def estimate(
    session: AsyncSession, connection_id: uuid.UUID, *, now: datetime | None = None
) -> Estimate:
    """The opt-in figures from the connection's own plan (Q14), in the caller's transaction."""
    at = now or datetime.now(UTC)
    snapshot, workloads, nodes = await load_workloads(session, connection_id)
    profiled, _ = apply_ceiling(workloads)
    warm = await warm_pools(session, snapshot, profiled, nodes)
    first = plan_queries(profiled, nodes, now=at, tiers=frozenset({"H", "F"}), warm_pools=warm)
    count = plan.counts(first, warm)
    monthly = monthly_of(first, warm)
    cap = (await session.execute(BUDGET, {"c": connection_id, "m": month_of(at.date())})).first()
    cap_metrics = int(cap.cap_metrics) if cap is not None else max(plan.cap_for(monthly), MIN_CAP)
    regions = _by_region(first)
    card = await price_source.load_rate_card(session, sorted(regions) or ["us-east-1"], at.date())
    first_usd, rate, why = price(card, regions)
    if not regions:
        # Nothing to read yet: price one metric where the account's map lives, for the rate.
        home = sorted({n.region for n in nodes.values() if n.region}) or ["us-east-1"]
        card = await price_source.load_rate_card(session, home[:1], at.date())
        _, rate, why = price(card, {home[0]: 1})
        first_usd = Decimal(0) if why is None else None
    month_usd = None
    if first_usd is not None and count["H"] + count["F"]:
        month_usd = first_usd * Decimal(monthly) / Decimal(count["H"] + count["F"])
    elif first_usd is not None:
        month_usd = Decimal(0)
    return Estimate(
        first_build_metrics=count["H"] + count["F"],
        monthly_metrics=monthly,
        cap_metrics=cap_metrics,
        rate_per_1000_usd=None if rate is None or why else rate.usd * 1000,
        first_build_usd=first_usd,
        month_usd=month_usd,
        # A UTC day: the database hands ``publication_date`` over in its session's zone.
        price_date=None if rate is None or why else rate.publication_date.astimezone(UTC).date(),
        couldnt_price=why,
    )


FIRST_BUILD = frozenset({"H", "F"})


def _refresh_tiers(today: date, connection_id: uuid.UUID) -> frozenset[str]:
    """A profiled workload's daily tiers: D, and F on the connection's weekday."""
    tiers = {"D"}
    if today.weekday() == plan.slot_minute(connection_id) % 7:
        tiers.add("F")
    return frozenset(tiers)


def _hourly_keys(
    w: Workload,
    nodes: Mapping[str, MapNodeRecord],
    at: datetime,
    backtest_counts: bool = True,
    warm_pools: frozenset[str] | None = None,
) -> tuple[set[str], set[str]]:
    """The workload's hourly series that do not depend on optional metrics (agent, insights);
    without the back-test's group counts when they are left out (judges follow-up A), so a
    workload is not built again for series it doesn't read. Second: those of them refreshed
    weekly (``plan.refreshed_weekly``)."""
    qs = plan_queries(
        [w],
        nodes,
        now=at,
        tiers=frozenset({"H"}),
        cwagent=frozenset(),
        container_insights=frozenset(),
        backtest_counts=backtest_counts,
        warm_pools=warm_pools,
    )
    weekly = {q.metric_key for q in qs if plan.refreshed_weekly(q, warm_pools)}
    return {q.metric_key for q in qs}, weekly


async def _workload_tiers(
    db: AsyncSession,
    connection_id: uuid.UUID,
    profiled: Sequence[Workload],
    nodes: Mapping[str, MapNodeRecord],
    at: datetime,
    backtest_counts: bool = True,
    warm_pools: frozenset[str] | None = None,
) -> tuple[dict[str, frozenset[str]], dict[str, datetime], dict[str, datetime]]:
    """Review I1: the tiers per workload. One with an hourly series never stored (a new
    application, or a first build cut short) gets the first build (H and F); the others the
    daily refresh. Both go through the same budget and packer. Review M1: with them, where each
    refreshed workload's stored hourly series end (the earliest), for tier D to start from. The
    weekly-read series (a group's warm pool capacity without a pool now) have their own start,
    from where they end, so their weekly read leaves no hole (follow-up C) while the daily
    reads stay 48 hours."""
    both = {
        w.workload_id: _hourly_keys(w, nodes, at, backtest_counts, warm_pools) for w in profiled
    }
    keys = {wid: k for wid, (k, _) in both.items()}
    wanted = sorted(set().union(*keys.values())) if keys else []
    ends = {
        r.metric_key: r.end_at
        for r in await db.execute(STORED_HOURLY, {"c": connection_id, "keys": wanted})
    }
    refresh = _refresh_tiers(at.date(), connection_id)
    tiers: dict[str, frozenset[str]] = {}
    since: dict[str, datetime] = {}
    weekly_since: dict[str, datetime] = {}
    for wid, k in keys.items():
        if k <= ends.keys():
            tiers[wid] = refresh
            weekly = both[wid][1]
            if k - weekly:
                since[wid] = min(ends[key] for key in k - weekly)
            if weekly:
                weekly_since[wid] = min(ends[key] for key in weekly)
        else:
            tiers[wid] = FIRST_BUILD
    return tiers, since, weekly_since


async def _rates(
    db: AsyncSession, profiled: Sequence[Workload], at: datetime
) -> dict[str, Decimal]:
    """USD per GetMetricData metric in each Region the run may read (CloudFront's metrics are in
    us-east-1); a Region the rate card cannot price is left out, so its reads count as unpriced."""
    regions = sorted({w.region for w in profiled} | {plan.CLOUDFRONT_REGION})
    card = await price_source.load_rate_card(db, regions, at.date())
    ref = cw_ref()
    out: dict[str, Decimal] = {}
    for region in regions:
        got = card.resolve(ref, region, None)
        if not isinstance(got, CouldntPrice):
            out[region] = got.usd
    return out


async def elb_read(session: AsyncSession, snapshot: uuid.UUID) -> frozenset[str]:
    """The Regions whose load balancer layout the snapshot read in full (review round 1 N1):
    ``plan.elb_read_regions`` of its coverage, in the caller's scoped transaction."""
    coverage = (await session.execute(SNAPSHOT_COVERAGE, {"s": snapshot})).scalar_one_or_none()
    return plan.elb_read_regions(coverage if isinstance(coverage, Mapping) else None)


def map_facts(
    w: Workload,
    nodes: Mapping[str, MapNodeRecord],
    qs: Sequence[plan.MetricQuery],
    elb_read: Collection[str],
) -> Known:
    """What the map adds to the workload's stored series (``features.Known``): each planned
    series' own resource's creation time (DEMAND-RECREATE) and its load balancers that forward
    to one target group only, where the snapshot read their layout in full (``elb_read``,
    DEMAND-TG-SWAP). A snapshot from before either was kept gives nothing, and the series read
    as before."""
    return Known(born=plan.born_of(qs), sole=plan.sole_groups([w], nodes, read=elb_read))


def profile_of(
    w: Workload,
    series: Mapping[SeriesKey, Series],
    static: StaticFacts,
    *,
    now: datetime,
    tz: str,
    known: Known | None = None,
) -> tuple[Features, Calibration | None]:
    """A workload's stored profile: its features, with the capacity-weighted CPU and why the
    calibration is missing where the capacity count is the cause (CALIB-REASON), and the
    calibration."""
    features = compute(w, series, static, now=now, tz=tz, known=known)
    weighted, missing = weighted_cpu_with_reason(w, series, now=now, known=known)
    features = replace(features, cpu_capacity_weighted=weighted, cpu_weighted_missing=missing)
    if missing == "capacity_history" and w.kind == "asg":
        # The profile screen names the fix: group metrics collection (#172 round 2 I-3).
        couldnt = tuple(sorted({*features.couldnt_check, "capacity_history"}))
        features = replace(features, couldnt_check=couldnt)
    calibration, why = calibration_with_reason(w, series, static, now=now, known=known)
    return replace(features, calibration_missing=why), calibration


def _features_json(f: Features) -> dict[str, Any]:
    out = asdict(f)
    for name in ("history_days", "coverage_share", "couldnt_check", "tier_dates"):
        out.pop(name)
    return out


def _hash(*parts: Any) -> bytes:
    return hashlib.sha256(
        json.dumps(parts, sort_keys=True, default=str, separators=(",", ":")).encode()
    ).digest()


def _static(w: Workload, nodes: Mapping[str, MapNodeRecord]) -> StaticFacts:
    """What the snapshot already says about the workload; the rest is joined by later tasks."""
    lbs = [nodes[n] for n in w.front_door_ids if n in nodes]
    return StaticFacts(
        vcpu=None,
        memory_gib=None,
        platform=None,
        arch=None,
        gpu_family=None,
        nonroot_volumes=None,
        single_instance=w.single_instance if w.kind == "ec2_set" else None,
        in_asg=w.kind == "asg",
        ami_owner=None,
        idle_timeout_s=None,
        lb_scheme=None,
        nlb_present=any(n.kind == "nlb" for n in lbs),
        apigw_websocket_on_bill=False,
        region=w.region,
        eks_version=None,
        rds_proxy_attached=None,
    )


async def _stored(
    session: AsyncSession, connection_id: uuid.UUID, keys: Sequence[str]
) -> dict[SeriesKey, Series]:
    rows = await session.execute(STORED_SERIES, {"c": connection_id, "keys": sorted(set(keys))})
    return {
        (r.metric_key, r.period_s): Series(
            r.start_at, r.period_s, tuple(None if v is None else float(v) for v in r.values)
        )
        for r in rows
    }


async def _listed(
    aws: AssumedSession, regions: Mapping[str, set[str]]
) -> tuple[set[str], set[str]]:
    agent: set[str] = set()
    insights: set[str] = set()
    for region, kinds in sorted(regions.items()):
        if kinds & {"asg", "ec2_set"}:
            agent |= await cw_reader.list_metrics(aws, region, "CWAgent")
        if "ecs_service" in kinds:
            insights |= await cw_reader.list_metrics(aws, region, "ECS/ContainerInsights")
    return agent, insights


def _code(exc: Exception) -> str:
    if isinstance(exc, ClientError):
        return str(exc.response.get("Error", {}).get("Code", "ClientError"))
    return type(exc).__name__


async def profile_connection(
    tenant_id: uuid.UUID,
    connection_id: uuid.UUID,
    *,
    now: datetime | None = None,
) -> Status:
    """One run of the profile job for a connection (see the module docstring)."""
    if not get_settings().deploy_enabled(tenant_id):
        return "skipped"
    at = now or datetime.now(UTC)
    today = at.date()
    month = month_of(today)
    maker = get_sessionmaker()
    async with maker() as db:
        async with db.begin():
            await scope(db, tenant_id=tenant_id)
            conn = await get_connection(db, connection_id)
            state = (await db.execute(CONNECTION_STATE, {"c": connection_id})).one()
            if conn.status not in USABLE or not state.mapped or state.cw_accepted_at is None:
                return "skipped"
            last = (await db.execute(LAST_PROFILE, {"c": connection_id})).one()
            snapshot, workloads, nodes = await load_workloads(db, connection_id)
            if snapshot is None or not workloads:
                return "skipped"
            done = last.at is not None and last.at.astimezone(UTC).date() == today
            profiled, over = apply_ceiling(workloads)
            latest = list(await db.execute(LATEST_CALIBRATIONS, {"c": connection_id}))
            # Only workloads profiled now are ever written again: one over the profiling limit
            # or gone from the map keeps its outdated profile, and must not hold today's run
            # open (#173 review round 3 I4; the report says why, without promising a refresh).
            current = {w.workload_id for w in profiled}
            outdated = outdated_workloads((r.workload_id, r.calibration) for r in latest)
            outdated_as_of = {
                r.workload_id: r.computed_at
                for r in latest
                if r.workload_id in outdated and r.workload_id in current
            }
            if done and not outdated_as_of:
                return "done_today"
            warm = await warm_pools(db, snapshot, profiled, nodes)
            # The cap the plan needs, counted as the opt-in estimate counts it (its upper bound).
            needed = max(
                plan.cap_for(
                    monthly_of(
                        plan_queries(profiled, nodes, now=at, tiers=FIRST_BUILD, warm_pools=warm),
                        warm,
                    )
                ),
                MIN_CAP,
            )
            budget = (await db.execute(BUDGET, {"c": connection_id, "m": month})).first()
            if budget is None:
                cap = (await db.execute(LATEST_CAP, {"c": connection_id})).scalar_one_or_none()
                await db.execute(
                    ENSURE_BUDGET,
                    {
                        "t": tenant_id,
                        "c": connection_id,
                        "m": month,
                        "cap": needed if cap is None else cap,
                    },
                )
                budget = (await db.execute(BUDGET, {"c": connection_id, "m": month})).first()
            # Judges follow-up A: an accepted cap is the admin's accepted CloudWatch spend and is
            # never raised here. When the plan needs more (applications confirmed since, or
            # #180's group counts), the back-test's group counts are left out first: those
            # months are then not comparable (fail closed) and the profiles keep their reads.
            counts_on = budget is None or needed <= int(budget.cap_metrics)
            if budget is not None and not counts_on:
                await db.execute(MARK_COUNTS_SKIPPED, {"c": connection_id, "m": month})
                log.info(
                    "costmap profile: connection %s back-test group counts left out (the plan "
                    "needs a cap of %d, the accepted cap is %d)",
                    connection_id,
                    needed,
                    int(budget.cap_metrics),
                )
            tiers, since, weekly_since = await _workload_tiers(
                db, connection_id, profiled, nodes, at, counts_on, warm
            )
            access = {
                str(r.provider_account_id).strip(): bool(r.resource_access)
                for r in await db.execute(ACCESS, {"c": connection_id})
            }
            external_id = get_encryptor().decrypt(bytes(conn.external_id_enc), tenant_id)
            stack = conn.stack_name
            rates = await _rates(db, profiled, at)
        read_by_region: dict[str, int] = defaultdict(int)
        read_by_workload: dict[str, int] = defaultdict(int)
        first = all(t == FIRST_BUILD for t in tiers.values())
        status: Status = "built" if first else "refreshed"
        if done:
            status = "recalibrated"  # outdated profiles only, from the stored series (I4)
        elif budget is not None and budget.paused_at is not None:
            status = "paused"  # this month's limit is reached: no reads, the last profile stays
        else:
            status = await _read(
                db,
                Reading(
                    tenant_id,
                    connection_id,
                    external_id,
                    stack,
                    at,
                    tiers,
                    rates,
                    since,
                    warm_pools=warm,
                    backtest_counts=counts_on,
                    weekly_since=weekly_since,
                ),
                profiled,
                nodes,
                access,
                read_by_region,
                read_by_workload,
                status,
            )
        # The month's spend is recorded whatever happened; profiles only from a complete run,
        # so a paused, deferred or failed run leaves the previous profile readable. Outdated
        # profiles are written again from the stored series when nothing was read (I4).
        complete = status in ("built", "refreshed")
        stored_only = status in ("recalibrated", "paused") and bool(outdated_as_of)
        async with db.begin():
            await scope(db, tenant_id=tenant_id)
            await _write(
                db,
                Reading(
                    tenant_id,
                    connection_id,
                    external_id,
                    stack,
                    at,
                    tiers if complete else {},
                    rates,
                    since,
                ),
                snapshot,
                profiled,
                over,
                nodes,
                read_by_region,
                read_by_workload,
                write_profiles=complete or stored_only,
                as_of=None if complete else outdated_as_of,
            )
    log.info(
        "costmap profile: connection %s %s (%d metrics)",
        connection_id,
        status,
        sum(read_by_region.values()),
    )
    return status


@dataclass(frozen=True)
class Reading:
    tenant_id: uuid.UUID
    connection_id: uuid.UUID
    external_id: str
    stack: str | None
    at: datetime
    #: Workload id -> the tiers read for it this run (review I1).
    tiers: Mapping[str, frozenset[str]]
    #: USD per metric by Region, counted with each reservation (review I2).
    rates: Mapping[str, Decimal] = field(default_factory=dict)
    #: Workload id -> where its stored hourly series end; tier D starts there (review M1).
    since: Mapping[str, datetime] = field(default_factory=dict)
    #: Auto Scaling groups read daily for warm pool capacity (judges follow-up A).
    warm_pools: frozenset[str] | None = None
    #: The back-test's group counts are read (follow-up A: left out first over the cap).
    backtest_counts: bool = True
    #: Workload id -> where its weekly-read series end.
    weekly_since: Mapping[str, datetime] = field(default_factory=dict)


async def _read(
    db: AsyncSession,
    run: Reading,
    profiled: Sequence[Workload],
    nodes: Mapping[str, MapNodeRecord],
    access: Mapping[str, bool],
    read_by_region: dict[str, int],
    read_by_workload: dict[str, int],
    status: Status,
) -> Status:
    """Read and store every call of the plan, account by account. Returns the run's status."""
    tenant_id, connection_id, at = run.tenant_id, run.connection_id, run.at
    factory = get_session_factory()
    by_account: dict[str, list[Workload]] = defaultdict(list)
    for w in profiled:
        node = nodes.get(w.primary_node)
        if node is not None:
            by_account[node.account_id].append(w)
    for account_id, ws in sorted(by_account.items()):
        if not access.get(account_id, False):
            continue  # couldn't check: no resource role in this account
        try:
            aws = factory.assume(
                resource_role_arn(account_id, run.stack),
                run.external_id,
                session_name(tenant_id, SESSION_JOB),
            )
            regions: dict[str, set[str]] = defaultdict(set)
            for w in ws:
                regions[w.region].add(w.kind)
            agent, insights = await _listed(aws, regions)
        except (ClientError, BotoCoreError) as exc:
            log.warning(
                "costmap profile: connection %s account %s not read (%s)",
                connection_id,
                account_id,
                _code(exc),
            )
            continue
        qs, owner = _account_plan(ws, nodes, run, frozenset(agent), frozenset(insights))
        for call in plan.pack(qs):
            try:
                got = await cw_reader.run_calls(
                    db, aws, connection_id, [call], tenant_id=tenant_id, now=at, rates=run.rates
                )
            except cw_reader.BudgetExhausted as exc:
                async with db.begin():
                    await scope(db, tenant_id=tenant_id)
                    if exc.reason == "month":
                        await db.execute(PAUSE, {"c": connection_id, "m": month_of(at.date())})
                return "paused" if exc.reason == "month" else "deferred"
            except (ClientError, BotoCoreError, cw_reader.PlanError) as exc:
                log.warning(
                    "costmap profile: connection %s call failed (%s)", connection_id, _code(exc)
                )
                return "failed"
            read_by_region[call.region] += len(call.queries)
            for q in call.queries:
                for owner_id in owner.get((q.metric_key, q.tier), ()):
                    read_by_workload[owner_id] += 1
            async with db.begin():
                await scope(db, tenant_id=tenant_id)
                await cw_reader.store_series(db, connection_id, got, tenant_id=tenant_id, now=at)
    return status


def _account_plan(
    ws: Sequence[Workload],
    nodes: Mapping[str, MapNodeRecord],
    run: Reading,
    agent: frozenset[str],
    insights: frozenset[str],
) -> tuple[list[plan.MetricQuery], dict[tuple[str, str], list[str]]]:
    """The account's queries, each workload with its own tiers, and (metric_key, tier) -> the
    workloads whose plan holds that query (a shared load balancer's query belongs to each
    workload behind it; its metrics are counted once per workload). A query two workloads
    share is read once, over the wider window."""
    queries: dict[tuple[str, str], plan.MetricQuery] = {}
    owner: dict[tuple[str, str], list[str]] = defaultdict(list)
    for w in ws:
        for q in plan_queries(
            [w],
            nodes,
            now=run.at,
            tiers=run.tiers.get(w.workload_id, frozenset()),
            cwagent=agent,
            container_insights=insights,
            d_since=run.since.get(w.workload_id),
            warm_pools=run.warm_pools,
            backtest_counts=run.backtest_counts,
            weekly_since=run.weekly_since.get(w.workload_id),
        ):
            key = (q.metric_key, q.tier)
            held = queries.get(key)
            if held is None or q.start < held.start:
                queries[key] = q
            owner[key].append(w.workload_id)
    return sorted(queries.values()), owner


async def _write(
    db: AsyncSession,
    run: Reading,
    snapshot: uuid.UUID,
    profiled: Sequence[Workload],
    over: Sequence[Workload],
    nodes: Mapping[str, MapNodeRecord],
    read_by_region: Mapping[str, int],
    read_by_workload: Mapping[str, int],
    *,
    write_profiles: bool,
    as_of: Mapping[str, datetime] | None = None,
) -> None:
    """Writes the workloads and the month's spend, and with ``write_profiles`` the profiles:
    every profiled workload's as of ``run.at``, or with ``as_of`` only those workloads', each
    worked out from the stored series as of the profile it replaces and stored 1 microsecond
    after it (#173 review round 3 I4: never the wall clock, which would shift the windows)."""
    tenant_id, connection_id, at = run.tenant_id, run.connection_id, run.at
    # Review I3: the lock order every map writer keeps (connection lock first), then the
    # applications as they are now: one rejected, merged or deleted while the job read is left
    # out (its rows would break the foreign key, or describe an application that is gone).
    await build.lock_connection(db, connection_id)
    live = {r.id for r in await db.execute(LIVE_GROUPS, {"c": connection_id, "s": snapshot})}
    profiled = [w for w in profiled if w.group_id in live]
    over = [w for w in over if w.group_id in live]
    if not live:
        return  # the snapshot or every application is gone; the spend is already counted
    await db.execute(DELETE_WORKLOADS, {"s": snapshot})
    rows = [
        {
            "t": tenant_id,
            "s": snapshot,
            "w": w.workload_id,
            "g": w.group_id,
            "kind": w.kind,
            "primary": w.primary_node,
            "region": w.region,
            "nodes": list(w.node_ids),
            "doors": list(w.front_door_ids),
            "stores": list(w.data_store_ids),
            "cost": w.month_cost_usd,
            "list": w.month_list_usd,
            "over": over_,
        }
        for ws, over_ in ((profiled, False), (over, True))
        for w in ws
    ]
    if rows:
        await db.execute(INSERT_WORKLOAD, rows)
    regions = sorted({*read_by_region} | {w.region for w in profiled} | {"us-east-1"})
    card = await price_source.load_rate_card(db, regions, at.date())
    total_usd, rate, why = price(card, read_by_region)
    metrics = sum(read_by_region.values())
    if not write_profiles:
        return
    previous = {
        r.workload_id: dict(r.coverage.get("read_dates", {}))
        for r in await db.execute(TIER_DATES, {"c": connection_id})
    }
    per_metric = None if total_usd is None or not metrics else total_usd / metrics
    read_elb = await elb_read(db, snapshot)
    zones = {
        r.group_id: zone(r.busiest_tz)
        for r in await db.execute(ANSWER_ZONES, {"g": sorted({w.group_id for w in profiled})})
    }
    for w in profiled:
        if as_of is not None and w.workload_id not in as_of:
            continue
        now = at if as_of is None else as_of[w.workload_id]
        qs = plan_queries([w], nodes, now=now, tiers=frozenset({"H", "F"}))
        series = await _stored(db, connection_id, [q.metric_key for q in qs])
        static = _static(w, nodes)
        features, calibration = profile_of(
            w,
            series,
            static,
            now=now,
            tz=zones.get(w.group_id, "UTC"),
            known=map_facts(w, nodes, qs, read_elb),
        )
        read_dates = dict(previous.get(w.workload_id, {}))
        tiers = run.tiers.get(w.workload_id, frozenset())
        for tier in sorted(tiers):
            read_dates[tier] = at.date().isoformat()
        if "H" in tiers:
            read_dates["D"] = at.date().isoformat()  # a first build reads the last 48 hours too
        n = read_by_workload.get(w.workload_id, 0)
        coverage = {
            "share": features.coverage_share,
            "history_days": features.history_days,
            "couldnt_check": list(features.couldnt_check),
            "tier_dates": features.tier_dates,
            "read_dates": read_dates,
        }
        feats = _features_json(features)
        cal = None if calibration is None else asdict(calibration)
        hs, he = _window(series, 3600)
        fs, fe = _window(series, 60)
        await db.execute(
            INSERT_PROFILE,
            {
                "id": uuid.uuid4(),
                "t": tenant_id,
                "c": connection_id,
                "w": w.workload_id,
                "s": snapshot,
                "at": at if as_of is None else now + timedelta(microseconds=1),
                "hs": hs,
                "he": he,
                "fs": fs,
                "fe": fe,
                "features": json.dumps(feats, sort_keys=True),
                "calibration": None if cal is None else json.dumps(cal, sort_keys=True),
                "coverage": json.dumps(coverage, sort_keys=True),
                "metrics": n,
                "usd": None if per_metric is None else (per_metric * n).quantize(MICRO),
                "version": None if rate is None or why else rate.version,
                "hash": _hash(w.workload_id, feats, cal, static),
            },
        )
    await db.execute(TRIM_PROFILES, {"c": connection_id, "keep": KEEP_PROFILES})


def _window(series: Mapping[SeriesKey, Series], period: int) -> tuple[datetime | None, ...]:
    found = [s for (_, p), s in series.items() if p == period]
    if not found:
        return None, None
    return min(s.start for s in found), max(s.end for s in found)
