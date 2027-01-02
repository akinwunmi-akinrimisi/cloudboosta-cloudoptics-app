"""Cost map S5b jobs: price refresh, the weekly catalogue price check and the daily source
freshness check (ADR-024 §3.2, §3.6; plan Task 11, X7); the bill lines of the price check (plan
Task 14).

All three read public AWS data from **our** account (``price_source``) and touch no workspace
data. While S5b is off (``costmap_deploy``) every job returns at once and calls nothing.

- ``catalogue.verify_prices`` (Mondays 05:10 UTC): refreshes every catalogue price ref whose only
  placeholder is ``$variant`` in us-east-1 and in every Region already cached, resolves it for each
  of the option's variants, records one ``catalogue_price_check`` row per option and Region, and
  emails the platform admins the option ids that couldn't be priced. That email is the whole
  alert: nothing is filed anywhere else (X7).
- ``catalogue.freshness`` (daily 05:20 UTC): emails the admins the option ids whose sources were
  last verified more than 120 days ago (``stale_entries``).
- ``pricing.spot_history`` (daily 05:30 UTC): new Spot price points for the instance types already
  cached, per Region.
- ``costmap.report`` (after each profile and cost run, plan Task 15): one report per confirmed
  application. It reads workspace data, so it runs only where deployment advice is on for the
  workspace (``deploy_enabled``). It makes no AWS call (#172 review I3): a price the cache can't
  answer reads "couldn't price: price not cached yet" and its ref is recorded on the report
  (``missing_prices``). The team day rate is converted to USD at the report day's exchange rate
  (``fx.quote``) and recorded on the report (``day_rate``, plan Task 20).
- ``pricing.missing_refs`` (daily 05:40 UTC): fetches the refs recent reports recorded, from our
  account and at most ``MISSING_REFS_MAX`` a run, then queues those applications' reports again.

``deploy_facts`` reads one application's facts for "What we couldn't see" (ADR-024 section 11,
plan Task 41); ``deploy_couldnt_see.deploy_lines`` words them.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import time
import uuid
from collections import defaultdict
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, field, fields, replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from itertools import pairwise
from typing import Any, Literal
from zoneinfo import ZoneInfo

import numpy as np
import procrastinate
import structlog
from botocore.exceptions import BotoCoreError, ClientError
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from cloudoptics.connectors import aws
from cloudoptics.connectors.crypto import get_encryptor
from cloudoptics.connectors.service import get_session_factory
from cloudoptics.costmap import build, costs, cw_reader, instance_facts, price_source, profile_jobs
from cloudoptics.costmap.cw_reader import month_of
from cloudoptics.costmap.deploy import drift, roundtrip
from cloudoptics.costmap.deploy.breakeven import BREAKEVEN_BUDGET_S
from cloudoptics.costmap.deploy.commitments import held_from_rows
from cloudoptics.costmap.deploy.gate import (
    GateResult,
    PricedLine,
    WorkloadGate,
    bare_usage_type,
    billed_quantities,
    gate,
    judge_workload,
)
from cloudoptics.costmap.deploy.joined import (
    aurora_variant,
    bill_facts,
    bill_option,
    history_of,
    lb_reach,
    snapshot_facts,
)
from cloudoptics.costmap.deploy.judges import (
    OUR_WINDOW_DAYS,
    CoFacts,
    CoRecommendation,
    Priced,
    backtest,
    compare_co,
    judge_a,
    unchecked,
)
from cloudoptics.costmap.deploy.plan import Plan, canonical, make_plan
from cloudoptics.costmap.deploy.plan import facts_hash as plan_facts_hash
from cloudoptics.costmap.deploy.rank import NO_BOUNDARY, Boundary
from cloudoptics.costmap.deploy.replatform import OptionEval
from cloudoptics.costmap.deploy.simulate import (
    SIMULATOR_VERSION,
    Sample,
    instance_unit,
    needs_calibration,
    present_config,
    price,
    quantise,
    simulate,
)
from cloudoptics.costmap.deploy.traffic import traffic_range
from cloudoptics.costmap.deploy.tune import MoveEval, scaling_facts
from cloudoptics.costmap.deploy.types import (
    DEFAULT_ROUNDTRIP_CAPS,
    FACT_KIND,
    Answers,
    CouldntCheck,
    Coverage,
    DeployContext,
    Held,
    OptionConfig,
    Range,
)
from cloudoptics.costmap.deploy.workloads import Workload
from cloudoptics.costmap.deploy_couldnt_see import (
    ASG,
    ECS,
    LAMBDA,
    DeployFacts,
    deploy_lines,
    enrolment_state,
)
from cloudoptics.costmap.deploy_reviews import sync_report
from cloudoptics.costmap.model import MapNodeRecord, ScalingCoverage, ScalingRow, function_arn
from cloudoptics.costmap.moves.catalogue import MoveCatalogue, load_moves
from cloudoptics.costmap.options.catalogue import Catalogue, load_catalogue, stale_entries
from cloudoptics.costmap.options.rates import (
    SPOT_SERVICE,
    CouldntPrice,
    Rate,
    RateCard,
    concrete,
    rds_engine,
)
from cloudoptics.costmap.options.schema import PLACEHOLDERS, Option, PriceRef
from cloudoptics.costmap.profile.calibrate import Calibration, calibration_for
from cloudoptics.costmap.profile.features import (
    Features,
    Frame,
    Known,
    StaticFacts,
    cpu_parts,
    demand,
    demand_parts,
    first_hour,
    hourly,
    parsed,
    zone,
)
from cloudoptics.costmap.profile.lambda_memory import lambda_memory_gb
from cloudoptics.costmap.profile.series import Series, SeriesKey, parse_key
from cloudoptics.costmap.report.narrative import Narrative, write_narrative
from cloudoptics.costmap.report.pack import Pack
from cloudoptics.costmap.scaling import AAS_SOURCES, ASG_SOURCES, MIN_TEMPLATE
from cloudoptics.fx import service as fx
from cloudoptics.inventory.scanner import USABLE
from cloudoptics.notifications.email import Email, deliver
from cloudoptics.platform.db import get_sessionmaker, scheduler_scope, scope
from cloudoptics.platform.settings import get_settings

log = structlog.get_logger()
blueprint = procrastinate.Blueprint()
QUEUE = "costmap"
HOME_REGION = "us-east-1"
EMAIL_TAG = "costmap-catalogue"

INSERT_CHECK = text(
    "INSERT INTO catalogue_price_check (run_at, option_id, region, ok, reason)"
    " VALUES (:run_at, :option_id, :region, :ok, :reason)"
    " ON CONFLICT DO NOTHING"
)
SPOT_TYPES = text(
    "SELECT DISTINCT instance_type FROM aws_spot_price WHERE region = :region ORDER BY 1"
)
SPOT_REGIONS = text("SELECT DISTINCT region FROM aws_spot_price ORDER BY region")
# The price check's bill lines (plan Task 14, review I1): a workload's nodes' resource-day rows
# over the cost period, summed per node and usage type. ``map_cost`` keeps one row per usage
# group of a resource, so the node join goes through its distinct (node, resource, account)
# triples: joined directly, a resource with two usage groups would count every line twice.
# Container and networking splits (``source = 'aws_split'``) are not resource-day lines.
# A list cost is a whole sum only when every summed row had one (``listed = n``, X9).
PRICE_CHECK_SQL = text(
    "SELECT c.node_id, d.service_code, d.usage_type, sum(d.usage_quantity) AS quantity, "
    "sum(d.list_cost_usd) AS list, count(d.list_cost_usd) AS listed, count(*) AS n, "
    "sum(d.effective_cost_usd) AS effective, "
    "sum(coalesce(d.sp_effective_usd, 0) + coalesce(d.ri_effective_usd, 0)) AS covered, "
    "count(*) FILTER (WHERE d.sp_effective_usd IS NOT NULL AND d.ri_effective_usd IS NOT NULL) "
    "AS covered_n "
    "FROM cost_resource_daily d "
    "JOIN (SELECT DISTINCT node_id, resource_id, account_id FROM map_cost "
    "WHERE snapshot_id = :snapshot AND bucket = 'node' AND source = 'bill' "
    "AND resource_id IS NOT NULL AND node_id = ANY(:nodes)) c "
    "ON c.resource_id = d.resource_id AND c.account_id = d.provider_account_id "
    "WHERE d.tenant_id = :tenant AND d.connection_id = :connection "
    "AND d.usage_date BETWEEN :start AND :through "
    "GROUP BY c.node_id, d.service_code, d.usage_type "
    "ORDER BY c.node_id, d.usage_type, d.service_code"
)


async def priced_lines(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    connection_id: uuid.UUID,
    snapshot_id: uuid.UUID,
    nodes: Sequence[str],
    start: date,
    through: date,
) -> list[PricedLine]:
    """The bill lines of ``nodes`` over ``start``..``through`` (inclusive), in the caller's
    tenant-scoped transaction."""
    if not nodes:
        return []
    result = await db.execute(
        PRICE_CHECK_SQL,
        {
            "snapshot": snapshot_id,
            "nodes": sorted(set(nodes)),
            "tenant": tenant_id,
            "connection": connection_id,
            "start": start,
            "through": through,
        },
    )
    return [
        PricedLine(
            node_id=r.node_id,
            usage_type=r.usage_type,
            usage_quantity=Decimal(str(r.quantity)),
            list_cost_usd=None if r.listed != r.n else Decimal(str(r.list)),
            list_complete=r.listed == r.n,
            service_code=r.service_code,
            effective_cost_usd=None if r.effective is None else Decimal(str(r.effective)),
            # Rows loaded before X9 have neither column: not a whole sum (A1b, forward-only).
            covered_usd=None if r.covered_n != r.n else Decimal(str(r.covered)),
        )
        for r in result
    ]


def _deploy_on() -> bool:
    # The global S5b flag (S5b PR 1). These jobs read public prices only, so the per-workspace
    # list (``deploy_enabled``) does not apply to them.
    return get_settings().costmap_deploy


def _admins() -> list[str]:
    return sorted(get_settings().platform_admins)


def checkable_refs(option: Option) -> list[PriceRef]:
    """The option's price refs the weekly check can price with no workload: those whose only
    placeholders are ``$variant`` and ``$db_engine`` (Spot is not in the Price List). A ref
    with ``by_variant`` filters becomes one concrete ref per variant, so each variant's product
    is fetched and checked with its own exact filters; a ``$db_engine`` ref, one per engine it
    is listed for (``PriceRef.engines``, review #262 S4)."""
    refs = []
    for term in option.cost:
        ref = term.price_ref
        if ref is None or ref.service == SPOT_SERVICE:
            continue
        placeholders = {v for v in ref.filters.values() if v in PLACEHOLDERS}
        if not placeholders <= {"$variant", "$db_engine"}:
            continue
        engines: list[str | None] = list(ref.engines) if "$db_engine" in placeholders else [None]
        for engine in engines:
            each = ref
            if engine is not None:
                filters = {k: engine if v == "$db_engine" else v for k, v in ref.filters.items()}
                each = ref.model_copy(update={"filters": filters, "engines": []})
            if not each.by_variant:
                refs.append(each)
                continue
            for variant in sorted(each.by_variant):
                filled = concrete(each, variant, None)
                if isinstance(filled, PriceRef):
                    refs.append(filled)
    return refs


def _check_option(
    option: Option,
    region: str,
    card: RateCard,
    failed_groups: set[tuple[str, str]],
    empty: set[tuple[str, str, str]],
) -> list[str]:
    problems: list[str] = []
    for ref in checkable_refs(option):
        if (ref.service, region) in failed_groups:
            problems.append(f"{ref.service}: refresh_failed")
            continue
        if price_source.ref_key(ref, region) in empty:
            problems.append(f"{ref.service} {sorted(ref.filters.items())}: no_sku")
            continue
        uses_variant = "$variant" in ref.filters.values()
        variants: list[str | None] = list(option.variants) if uses_variant else []
        for variant in variants or [None]:
            got: Rate | Decimal | CouldntPrice = card.resolve(ref, region, variant)
            if isinstance(got, CouldntPrice) and got.reason == "tiered":
                # Priceable only through its tiers: check one unit at the start of the month.
                got = card.tiered(ref, region, Decimal(1), Decimal(0), variant)
            if isinstance(got, CouldntPrice):
                problems.append(f"{ref.service} {variant or ''}: {got.reason} ({got.detail})")
    return problems


async def _email(subject: str, lines: list[str]) -> None:
    """Email staff (``deliver``): never raises, so the job ends as usual when Postmark refuses
    it, and the log line has the error's type and Postmark's ``ErrorCode`` only. Postmark's
    message can name a staff address (its 406 answer does), and a job that failed would be
    logged with its traceback (ADR-038 section 8)."""
    to = _admins()
    if not to:
        log.warning("costmap.catalogue.no_admins", subject=subject)
        return
    body = "\n".join(lines)
    html = "<ul>" + "".join(f"<li>{_escape(line)}</li>" for line in lines) + "</ul>"
    email = Email(to=to, subject=subject, text=body, html=html, tag=EMAIL_TAG)
    await deliver(email, what="cost map catalogue", ref=EMAIL_TAG)


def _escape(value: str) -> str:
    return value.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


async def verify_prices_run(
    *, fetch: price_source.Fetch | None = None, now: datetime | None = None
) -> dict[str, int]:
    if not _deploy_on():
        return {"skipped": 1}
    run_at = now or datetime.now(UTC)
    catalogue = load_catalogue()
    options = [o for o in catalogue.options.values() if checkable_refs(o)]
    maker = get_sessionmaker()
    async with maker() as db:
        async with db.begin():
            regions = sorted({HOME_REGION, *await price_source.priced_regions(db)})
        refs = [(ref, region) for region in regions for o in options for ref in checkable_refs(o)]
        try:
            result = await price_source.refresh_prices(db, refs, fetch=fetch, now=run_at)
        except Exception as exc:  # ours_session or the fetch itself: next week's run checks again
            # The type only, as missing_refs_run and location.prices (review #227 round 2 S2):
            # a message or traceback can carry app output (public CI logs).
            log.error("costmap.catalogue.verify_prices.fetch_failed", error=type(exc).__name__)
            return {"checked": 0, "failed": 0, "fetch_failed": 1}
        failed_groups = {(s, r) for s, r, _ in result.failed}
        async with db.begin():
            card = await price_source.load_rate_card(db, regions, run_at.date())
        bad: dict[str, list[str]] = defaultdict(list)
        checked = 0
        async with db.begin():
            for region in regions:
                for option in sorted(options, key=lambda o: o.id):
                    problems = _check_option(option, region, card, failed_groups, result.empty)
                    checked += 1
                    if problems:
                        bad[option.id].append(f"{region}: " + "; ".join(problems))
                    await db.execute(
                        INSERT_CHECK,
                        {
                            "run_at": run_at,
                            "option_id": option.id,
                            "region": region,
                            "ok": not problems,
                            "reason": "; ".join(problems)[:2000],
                        },
                    )
    if bad:
        lines = [f"{oid}: {' | '.join(why)}" for oid, why in sorted(bad.items())]
        await _email(f"Cost map: {len(bad)} deployment options couldn't be priced", lines)
    log.info("costmap.catalogue.verify_prices", checked=checked, failed=len(bad))
    return {"checked": checked, "failed": len(bad)}


async def freshness_run(today: date | None = None) -> list[str]:
    if not _deploy_on():
        return []
    stale = stale_entries(load_catalogue(), today or datetime.now(UTC).date())
    if stale:
        await _email(
            f"Cost map: {len(stale)} deployment options need their sources re-checked",
            [f"{oid}: sources last verified more than 120 days ago" for oid in stale],
        )
    return stale


async def spot_history_run(*, client_for: Any = None, now: datetime | None = None) -> int:
    if not _deploy_on():
        return 0
    total = 0
    async with get_sessionmaker()() as db:
        async with db.begin():
            regions = [str(r) for r in (await db.execute(SPOT_REGIONS)).scalars().all()]
        for region in regions:
            async with db.begin():
                types = (await db.execute(SPOT_TYPES, {"region": region})).scalars().all()
            if not types:
                continue  # instance types arrive with the first report that needs them
            spot = await price_source.refresh_spot(
                db, [region], client_for=client_for, now=now, instance_types=list(types)
            )
            total += sum(spot.written.values())
    return total


@blueprint.periodic(cron="10 5 * * 1")
@blueprint.task(
    name="catalogue.verify_prices", queue=QUEUE, queueing_lock="catalogue.verify_prices"
)
async def verify_prices(timestamp: int) -> dict[str, int]:
    return await verify_prices_run()


@blueprint.periodic(cron="20 5 * * *")
@blueprint.task(name="catalogue.freshness", queue=QUEUE, queueing_lock="catalogue.freshness")
async def freshness(timestamp: int) -> int:
    return len(await freshness_run())


@blueprint.periodic(cron="30 5 * * *")
@blueprint.task(name="pricing.spot_history", queue=QUEUE, queueing_lock="pricing.spot_history")
async def spot_history(timestamp: int) -> int:
    return await spot_history_run()


# --- Missing prices (#172 review I3; round 2 I-2) -----------------------------------------
#
# The report never calls AWS. It records the refs the cache could not answer
# (``map_report.missing_prices``). Once a day this job reads them from the newest ready report of
# each application that asked within ``MISSING_REFS_DAYS`` days (``scheduler_read`` on
# ``map_report``, migration 0066). Against the current rate card it keeps the refs still not
# cached (``UNCACHED``) and not looked for in the last ``price_source.MISS_RETRY_DAYS`` days,
# oldest report first, and fetches at most ``MISSING_REFS_MAX`` of them from our account (S50:
# the bound starves the newest asks, never the oldest). A ref AWS lists no product for, or one
# refused as a partial new version, is remembered as "looked, none" (``aws_price_miss``) and the
# report reads "AWS lists no price for this". A report is queued again once none of its refs is
# "not cached" any more, the report's own rule: a ref that now resolves to tiered prices its own
# way. Prices are public, so the fetch needs no workspace to have deployment advice on; the
# re-queue does.

MISSING_REFS_MAX = 100
MISSING_REFS_DAYS = 7
MISSING_REPORTS = text(
    "SELECT DISTINCT ON (group_id) tenant_id, group_id, created_at, missing_prices "
    "FROM map_report WHERE status = 'ready' AND created_at > :since "
    "ORDER BY group_id, created_at DESC, id DESC"
)


def _uncached(card: RateCard, ref: PriceRef, region: str) -> bool:
    got = card.resolve(ref, region, None)
    return isinstance(got, CouldntPrice) and got.reason in UNCACHED


async def missing_refs_run(
    *, fetch: price_source.Fetch | None = None, now: datetime | None = None
) -> int:
    """Fetch the refs recent reports could not price, then queue those reports again. Returns
    the number of reports queued. A failure to reach our account (``ours_session``) or the
    Price List fails nothing: the refs are asked for again tomorrow."""
    if not _deploy_on():
        return 0
    at = now or datetime.now(UTC)
    async with get_sessionmaker()() as db:
        async with db.begin():
            await scheduler_scope(db)
            rows = (
                await db.execute(MISSING_REPORTS, {"since": at - timedelta(days=MISSING_REFS_DAYS)})
            ).all()
        by_group: list[tuple[uuid.UUID, uuid.UUID, list[tuple[PriceRef, str]]]] = []
        for r in sorted(rows, key=lambda r: (r.created_at, str(r.group_id))):
            refs = [got for v in (r.missing_prices or []) if (got := ref_from_json(v)) is not None]
            if refs:
                by_group.append((r.tenant_id, r.group_id, refs))
        if not by_group:
            return 0
        regions = sorted(
            {region for _, _, refs in by_group for _, region in refs}
            | {price_source.PRICING_REGION}
        )
        async with db.begin():
            card = await price_source.load_rate_card(db, regions, at.date())
            misses = await price_source.load_misses(db, regions)
        retry_after = at - timedelta(days=price_source.MISS_RETRY_DAYS)
        wanted: dict[tuple[str, str, str], tuple[PriceRef, str]] = {}
        for _, _, refs in by_group:  # oldest report first
            for ref, region in refs:
                key = price_source.ref_key(ref, region)
                miss = misses.get(key)
                if key in wanted or not _uncached(card, ref, region):
                    continue
                if miss is not None and miss.looked_at > retry_after:
                    continue  # looked for this week: AWS listed none
                if len(wanted) < MISSING_REFS_MAX:
                    wanted[key] = (ref, region)
        if wanted:
            try:
                result = await price_source.refresh_prices(
                    db, list(wanted.values()), fetch=fetch, now=at
                )
            except Exception as exc:  # ours_session or the fetch itself: try again tomorrow
                # The type only: a message or traceback can carry app output (public CI logs).
                log.error(
                    "costmap.missing_refs.fetch_failed",
                    refs=len(wanted),
                    error=type(exc).__name__,
                )
                return 0
            looked_none = price_source.misses_of(result, wanted)
            async with db.begin():
                await price_source.record_misses(db, looked_none, at)
                card = await price_source.load_rate_card(db, regions, at.date())
    queued = 0
    for tenant_id, group_id, refs in by_group:
        if not get_settings().deploy_enabled(tenant_id):
            continue
        if any(_uncached(card, ref, region) for ref, region in refs):
            continue
        await _defer_report(tenant_id, group_id)
        queued += 1
    log.info("costmap.missing_refs", refs=len(wanted), queued=queued)
    return queued


@blueprint.periodic(cron="40 5 * * *")
@blueprint.task(name="pricing.missing_refs", queue=QUEUE, queueing_lock="pricing.missing_refs")
async def missing_prices(timestamp: int) -> int:
    return await missing_refs_run()


# --- The report job (plan Task 15, ADR-024 §4.1-§4.3, ADR-023 §8 and §10.5) ----------------
#
# ``costmap.report`` prices each workload's present from its configured settings and gates the
# application (§4.3); Tasks 16-26 add the options, moves and narrative to the same row. It is a
# no-op unless deployment advice is on for the workspace. The work is time-boxed at
# ``REPORT_TIMEOUT_S`` (S50): a run that passes it, or fails, leaves its row ``failed`` with a
# note, and the previous ready report stays readable.

REPORT_TASK = "costmap:costmap.report"
REPORT_TIMEOUT_S = 120
REPORT_KEEP = 6
TIMEOUT_NOTE = "This report took too long to work out; we'll try again."
FAILED_NOTE = "This report couldn't be worked out; we'll try again."
DAY_H = 24
HOUR_S = 3600

GROUP_ROW = text("SELECT connection_id FROM map_group WHERE id = :g AND status = 'confirmed'")
SNAPSHOT_PERIOD = text(
    "SELECT lower(cost_period) AS start, upper(cost_period) - 1 AS through, cost_version "
    "FROM map_snapshot WHERE id = :s"
)
REPORT_WORKLOADS = text(
    "SELECT workload_id, kind, primary_node, region, node_ids, front_door_ids, data_store_ids, "
    "month_cost_usd, month_list_usd FROM map_workload "
    "WHERE snapshot_id = :s AND group_id = :g AND NOT over_limit ORDER BY workload_id"
)
# The application's workloads over the profiling limit: never profiled again, they appear in
# the plan with ``profile_outdated_over_limit`` and nothing else (fix round 1, 7).
OVER_LIMIT_WORKLOADS = text(
    "SELECT workload_id FROM map_workload "
    "WHERE snapshot_id = :s AND group_id = :g AND over_limit ORDER BY workload_id"
)
# The application's billed list cost: every workload of it, profiled or not (a sum is whole
# only when every workload has a list cost, X9).
GROUP_LIST_COST = text(
    "SELECT CASE WHEN count(month_list_usd) = count(*) THEN sum(month_list_usd) END AS list "
    "FROM map_workload WHERE snapshot_id = :s AND group_id = :g"
)
LATEST_PROFILES = text(
    "SELECT DISTINCT ON (workload_id) id, workload_id, computed_at, features, calibration, "
    "lower(window_h) AS hs, upper(window_h) AS he FROM map_profile "
    "WHERE connection_id = :c AND workload_id = ANY(:w) "
    "ORDER BY workload_id, computed_at DESC, id DESC"
)
SCALING_ROWS = text(
    "SELECT node_id, source, config, coverage, reason FROM map_scaling_config "
    "WHERE snapshot_id = :s AND node_id = ANY(:n)"
)
GROUP_ANSWERS = text(
    "SELECT live, downtime, sensitivity, busiest, busiest_tz, replaceable, first_request_delay "
    "FROM map_group_answer WHERE group_id = :g"
)
# The team day rate (plan Task 20, X11); both NULL when none is set (no default, Q11).
TENANT_DAY_RATE = text("SELECT engineer_day_cost, engineer_day_currency FROM tenant WHERE id = :t")
HELD_COMMITMENTS = text(
    "SELECT commitment_id, kind, plan_type, hourly_commitment_usd, ends_at, region_id, details, "
    "description, upfront_usd, term_months FROM commitment "
    "WHERE connection_id = :c AND ends_at > :now AND hourly_commitment_usd IS NOT NULL "
    "ORDER BY kind, commitment_id"
)
# The load balancers' target groups, then the target groups' targets (``node.alb_sole_user``).
LB_TARGETS = text(
    "SELECT src, dst FROM map_edge WHERE snapshot_id = :s AND kind = 'targets' "
    "AND src = ANY(:src) ORDER BY src, dst"
)
# Each target group's own target list (DescribeTargetHealth, kept by the collector): what the
# graph should have made an edge for. Absent when the health read failed.
GROUP_TARGET_LISTS = text(
    "SELECT node_id, attrs -> 'Targets' AS targets FROM map_node "
    "WHERE snapshot_id = :s AND node_id = ANY(:n) ORDER BY node_id"
)
# Whether the daily profile job runs for the connection (``profile_jobs.profile_run``): the
# reason an outdated profile shows (#173 review I4).
CONNECTION_PROFILED = text(
    "SELECT status, provider = 'aws' AND map_access = 'on' AS mapped, cw_accepted_at "
    "FROM cloud_connection WHERE id = :c"
)
MARK_STALE_RUNNING = text(
    "UPDATE map_report SET status = 'failed', wording_note = :note "
    "WHERE group_id = :g AND status = 'running' AND created_at < :before"
)
INSERT_REPORT = text(
    "INSERT INTO map_report (id, tenant_id, group_id, snapshot_id, status, created_at, "
    "created_by) VALUES (:id, :t, :g, :s, 'running', :at, :by)"
)
FINISH_REPORT = text(
    "UPDATE map_report SET status = 'ready', catalogue_version = :catalogue, "
    "options_version = :options, vetoes_version = :vetoes, moves_version = :moves, "
    "price_list = CAST(:price_list AS jsonb), metrics_window = tstzrange(:ws, :we), "
    "answers = CAST(:answers AS jsonb), profile_ids = CAST(:profiles AS uuid[]), "
    "facts_hash = :hash, gate = CAST(:gate AS jsonb), plan = CAST(:plan AS jsonb), "
    "missing_prices = CAST(:missing AS jsonb), day_rate = CAST(:day_rate AS jsonb), "
    "wording_note = :note WHERE id = :id AND status = 'running'"
)
FAIL_REPORT = text(
    "UPDATE map_report SET status = 'failed', wording_note = :note "
    "WHERE id = :id AND status = 'running'"
)
INSERT_OPTION_EVAL = text(
    "INSERT INTO map_option_eval (tenant_id, report_id, workload_id, option_id, variant, status, "
    "list_month_usd, effective_month_usd, saving_p10, saving_p50, saving_p90, one_off, payback, "
    "break_even, vetoes, confidence, review_needed, reason_key) VALUES (:t, :r, :w, :option, "
    ":variant, :status, :list, :effective, :p10, :p50, :p90, CAST(:one_off AS jsonb), "
    "CAST(:payback AS jsonb), CAST(:break_even AS jsonb), CAST(:vetoes AS jsonb), :confidence, "
    ":review, :reason)"
)
INSERT_MOVE_EVAL = text(
    "INSERT INTO map_move_eval (tenant_id, report_id, workload_id, move_id, status, saving_p10, "
    "saving_p50, saving_p90, one_off, payback, confidence, reason_key, evidence, config_after) "
    "VALUES (:t, :r, :w, :move, :status, :p10, :p50, :p90, CAST(:one_off AS jsonb), "
    "CAST(:payback AS jsonb), :confidence, :reason, CAST(:evidence AS jsonb), "
    "CAST(:config_after AS jsonb))"
)
PIN_PROFILES = text("UPDATE map_profile SET pinned = true WHERE id = ANY(:ids)")
# The newest REPORT_KEEP per application stay, and the newest ready one (a run of failures
# never leaves the application without a readable report); a running one is never trimmed,
# nor one a live review (pending or approved) points to, so an approval outlives retention
# (0071). A build request outlives its report (its report_id is set to NULL).
TRIM_REPORTS = text(
    "DELETE FROM map_report r USING (SELECT id, row_number() OVER (ORDER BY created_at DESC, "
    "id DESC) AS n FROM map_report WHERE group_id = :g) k WHERE r.id = k.id AND k.n > :keep "
    "AND r.status <> 'running' AND r.id IS DISTINCT FROM (SELECT id FROM map_report "
    "WHERE group_id = :g AND status = 'ready' ORDER BY created_at DESC, id DESC LIMIT 1) "
    "AND NOT EXISTS (SELECT 1 FROM map_review v WHERE v.report_id = r.id "
    "AND v.status IN ('pending', 'approved'))"
)
CONFIRMED_GROUPS = text(
    "SELECT id FROM map_group WHERE connection_id = :c AND status = 'confirmed' ORDER BY id"
)
# The report boundary (plan Task 37, PR 11 fix round 1: ``rank.Boundary``): the previous ready
# report's plan and the daily drift check's state of the application's workloads.
# The report boundary's previous report (X16, S8): the latest ready one whose gate passed; a
# report whose gate failed recommends nothing and advises on nothing, so it carries nothing.
PREVIOUS_PLAN = text(
    "SELECT plan FROM map_report WHERE group_id = :g AND status = 'ready' "
    "AND plan->'gate'->>'status' = 'pass' "
    "ORDER BY created_at DESC, id DESC LIMIT 1"
)
BOUNDARY_ROWS = text(
    "SELECT workload_id, option_id, state, days_in_state, last_margin, since, shown, "
    "withdraw_days, updated_at, margins FROM map_drift_state WHERE connection_id = :c "
    "AND workload_id = ANY(:w) ORDER BY workload_id, option_id"
)
# The report's wording (plan Task 26): template text is stored with the report, then Claude's
# validated text replaces it when the wording step is on for the workspace.
TENANT_NARRATIVE = text("SELECT narrative_enabled FROM tenant WHERE id = :t")
SET_NARRATIVE = text(
    "UPDATE map_report SET narrative = CAST(:narrative AS jsonb), "
    "narrative_source = CAST(:source AS jsonb), model_id = :model, wording_note = :note "
    "WHERE id = :id AND status = 'ready'"
)
_COVERAGE_RANK = {"ok": 0, "template_too_old": 1, "not_called": 2, "denied": 3}


@dataclass(frozen=True)
class OptionEvalRow:
    workload_id: str
    option_id: str
    variant: str
    status: str
    list_month_usd: Decimal | None = None
    effective_month_usd: Decimal | None = None
    saving: Range | None = None
    one_off: Mapping[str, Any] | None = None
    payback: Mapping[str, Any] | None = None
    break_even: Mapping[str, Any] | None = None
    vetoes: Sequence[Any] | None = None
    confidence: str | None = None
    review_needed: bool = False
    reason_key: str | None = None


@dataclass(frozen=True)
class MoveEvalRow:
    workload_id: str
    move_id: str
    status: str
    saving: Range | None = None
    one_off: Mapping[str, Any] | None = None
    payback: Mapping[str, Any] | None = None
    confidence: str | None = None
    reason_key: str | None = None
    evidence: Mapping[str, Any] | None = None
    config_after: Mapping[str, Any] | None = None


@dataclass(frozen=True)
class ReportRows:
    """The values of one ``map_report`` row and its option and move rows (money quantised once,
    S44). ``report_id`` is the running row the job inserted first."""

    report_id: uuid.UUID
    tenant_id: uuid.UUID
    group_id: uuid.UUID
    catalogue_version: str
    options_version: str
    vetoes_version: str
    moves_version: str
    price_list: Mapping[str, Any]
    metrics_window: tuple[datetime | None, datetime | None]
    answers: Mapping[str, Any]
    profile_ids: tuple[uuid.UUID, ...]
    facts_hash: bytes
    gate: Mapping[str, Any]
    plan: Mapping[str, Any]
    wording_note: str | None = None
    missing_prices: Sequence[Mapping[str, Any]] = ()
    #: The day rate the report used (``DayRate.as_json``), or None when none is set.
    day_rate: Mapping[str, Any] | None = None
    #: The connection whose group lock ``save_report`` takes first (I4).
    connection_id: uuid.UUID | None = None
    options: tuple[OptionEvalRow, ...] = ()
    moves: tuple[MoveEvalRow, ...] = ()


@dataclass
class Assembled:
    """What ``build_contexts`` read and worked out for one application."""

    connection_id: uuid.UUID
    snapshot_id: uuid.UUID
    contexts: list[DeployContext] = field(default_factory=list)
    workload_gates: list[WorkloadGate] = field(default_factory=list)
    gate: GateResult = field(
        default_factory=lambda: GateResult("not_judged", None, Decimal(0), "nothing_modelled")
    )
    present_rows: list[OptionEvalRow] = field(default_factory=list)
    profile_ids: list[uuid.UUID] = field(default_factory=list)
    window: tuple[datetime | None, datetime | None] = (None, None)
    answers: dict[str, Any] = field(default_factory=dict)
    price_versions: dict[str, Any] = field(default_factory=dict)
    #: Concrete refs the presents need that the cache can't answer (``ref_json``), for the daily
    #: price job (#172 review I3).
    missing_prices: list[dict[str, Any]] = field(default_factory=list)
    #: SHA-256 of each workload's demand over the bill period, as the simulator read it (M7).
    demand_digest: str = ""


@dataclass(frozen=True)
class DayRate:
    """The team day rate as a report used it (plan Task 20): the amount in the workspace's
    currency, the report day's exchange rate (local units per USD, ``fx.quote``) and the USD
    value. ``rate`` and ``usd`` are None when no rate could be read for the day; the decisions
    then have no day rate (no one-off cost, no payback; Q11) and ``reason`` says why
    (``report/copy.py`` ``DAY_RATE_REASON``; #176 review: never dropped silently)."""

    amount: Decimal
    currency: str
    rate: Decimal | None
    rate_date: date | None
    estimated: bool
    usd: Decimal | None
    reason: str | None = None

    def as_json(self) -> dict[str, Any]:
        return {
            "amount": str(self.amount),
            "currency": self.currency,
            "rate": None if self.rate is None else format(self.rate, "f"),
            "rate_date": None if self.rate_date is None else self.rate_date.isoformat(),
            "estimated": self.estimated,
            "usd": None if self.usd is None else str(self.usd),
            "reason": self.reason,
        }


def day_rate_of(
    amount: Decimal,
    currency: str,
    rate: Decimal | None,
    rate_date: date | None,
    estimated: bool,
) -> DayRate:
    """Pure: the day rate in USD at ``rate`` (local units per USD), quantised once (S44)."""
    usd = None if rate is None else quantise(amount / rate)
    # No usable rate for the day (a manual rate too old to carry forward, or none at all).
    reason = "fx_rate_missing" if rate is None else None
    return DayRate(amount, currency, rate, rate_date, estimated, usd, reason)


async def read_day_rate(db: AsyncSession, tenant_id: uuid.UUID, day: date) -> DayRate | None:
    """The workspace's day rate converted at ``day``'s rate, or None when none is set."""
    row = (await db.execute(TENANT_DAY_RATE, {"t": tenant_id})).first()
    if row is None or row.engineer_day_cost is None or row.engineer_day_currency is None:
        return None
    currency = str(row.engineer_day_currency).strip()
    q = await fx.quote(db, currency, day)
    return day_rate_of(
        Decimal(str(row.engineer_day_cost)),
        currency,
        None if q is None else Decimal(str(q.rate)).normalize(),
        None if q is None else q.rate_date,
        False if q is None else q.estimated,
    )


class ReportNotReadyError(Exception):
    """No confirmed application, or no costed snapshot or cost period to report on."""


@dataclass(frozen=True)
class _Read:
    """Every tenant row the report reads, from one scoped transaction."""

    connection_id: uuid.UUID
    snapshot_id: uuid.UUID
    period: tuple[date, date]
    workloads: list[Workload]
    app_list: Decimal | None
    profiles: dict[str, Any]
    nodes: dict[str, MapNodeRecord]
    scaling: list[ScalingRow]
    answer: Any
    held: tuple[Held, ...]
    lines: dict[str, list[PricedLine]]
    series: dict[str, Series | None]
    regions: list[str]
    #: The snapshot's ``costs.COST_VERSION`` when costed (facts hash, M7).
    cost_version: str | None = None
    #: This month's CloudWatch read limit is reached for the connection (#174 review I3).
    paused: bool = False
    #: The team day rate at the report day's exchange rate (plan Task 20), or None.
    day_rate: DayRate | None = None
    #: Per load balancer node, the nodes its target groups target (plan Task 25).
    targets: Mapping[str, frozenset[str] | None] = field(default_factory=dict)
    #: The profile job runs for the connection (an outdated profile's reason, #173 I4).
    running: bool = True
    #: "What we couldn't see" facts for the application (Task 41), when read.
    deploy: DeployFacts | None = None
    #: The application's workloads stored over the profiling limit (fix round 1, 7).
    over_limit: tuple[str, ...] = ()
    #: The Regions whose load balancer layout the snapshot read in full
    #: (``profile_jobs.elb_read``; DEMAND-TG-SWAP review round 1 N1).
    elb_read: frozenset[str] = frozenset()
    #: What the report carries over from the previous ready report and the daily drift check
    #: (plan Task 37, ``rank.Boundary``).
    boundary: Boundary = NO_BOUNDARY


def _decimal(value: Any) -> Decimal | None:
    return None if value is None else Decimal(str(value))


def _workload(row: Any, group_id: uuid.UUID) -> Workload:
    return Workload(
        workload_id=row.workload_id,
        group_id=group_id,
        kind=row.kind,
        primary_node=row.primary_node,
        node_ids=tuple(row.node_ids or ()),
        front_door_ids=tuple(row.front_door_ids or ()),
        data_store_ids=tuple(row.data_store_ids or ()),
        region=row.region,
        month_cost_usd=Decimal(str(row.month_cost_usd)),
        month_list_usd=_decimal(row.month_list_usd),
    )


def features_of(raw: Mapping[str, Any] | None) -> Features:
    """A stored profile's features (``profile_jobs._features_json``) read back."""
    known = {f.name for f in fields(Features)}
    data = {k: v for k, v in (raw or {}).items() if k in known}
    for name in ("diurnal", "weekly"):
        if isinstance(data.get(name), list):
            data[name] = tuple(data[name])
    return Features(**data)


def calibration_of(raw: Mapping[str, Any] | None) -> Calibration | None:
    if not raw:
        return None
    try:
        return Calibration(
            a=float(raw["a"]),
            b=float(raw["b"]),
            r2=None if raw.get("r2") is None else float(raw["r2"]),
            se_b=float(raw["se_b"]),
            n=int(raw["n"]),
            # Profiles stored before Task 16 have no HAC error; the draws refuse them (they
            # never fall back to se_b) until the next daily profile writes one.
            se_b_hac=None if raw.get("se_b_hac") is None else float(raw["se_b_hac"]),
        )
    except (KeyError, TypeError, ValueError):
        return None


def _instance_type(w: Workload, nodes: Mapping[str, MapNodeRecord]) -> str | None:
    """The most common instance type among the workload's instances (ties: alphabetical)."""
    counts: dict[str, int] = defaultdict(int)
    for node_id in w.compute_ids:
        node = nodes.get(node_id)
        if node is not None and node.kind == "ec2_instance":
            itype = node.attrs.get("InstanceType")
            if isinstance(itype, str) and itype:
                counts[itype] += 1
    if not counts:
        return None
    return sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[0][0]


def _nonroot_volumes(w: Workload, nodes: Mapping[str, MapNodeRecord]) -> int | None:
    """The most disks other than the root disk on any of the workload's scanned instances (an
    Auto Scaling group: the largest over its members). One instance with a data disk is enough
    for a positive count; otherwise any instance whose disks weren't read, or no instance at all,
    leaves it unknown (#174 review B1)."""
    counts: list[int | None] = []
    for node_id in w.compute_ids:
        node = nodes.get(node_id)
        if node is not None and node.kind == "ec2_instance":
            value = node.attrs.get("NonRootVolumes")
            counts.append(value if isinstance(value, int) and not isinstance(value, bool) else None)
    known = [c for c in counts if c is not None]
    if known and max(known) > 0:
        return max(known)
    if not counts or len(known) < len(counts):
        return None
    return 0


def _agreed(w: Workload, nodes: Mapping[str, MapNodeRecord], fact: Callable[[Any], Any]) -> Any:
    """One instance fact every scanned instance of the workload agrees on; unknown (``None``)
    when there is no instance, any instance's is unknown, or two differ: fail closed."""
    values = [
        fact(node.attrs)
        for node_id in w.compute_ids
        if (node := nodes.get(node_id)) is not None and node.kind == "ec2_instance"
    ]
    if not values or len(set(values)) != 1:
        return None  # none, or two that differ (an unknown one differs from any known one)
    return values[0]  # every one the same, unknown included


def static_facts(
    w: Workload, nodes: Mapping[str, MapNodeRecord], card: RateCard
) -> tuple[StaticFacts, str | None]:
    """The profile job's static facts plus the instance size from the snapshot's instance type
    and the cached Price List attributes (vCPUs, memory), the instances' architecture, and
    their platform and GPU family (``instance_facts``; every instance must agree)."""
    base = replace(
        profile_jobs._static(w, nodes),
        nonroot_volumes=_nonroot_volumes(w, nodes),
        platform=_agreed(w, nodes, instance_facts.platform),
        gpu_family=_agreed(w, nodes, lambda a: instance_facts.gpu_family(a.get("InstanceType"))),
    )
    itype = _instance_type(w, nodes)
    if itype is None:
        return base, None
    unit = instance_unit(card, w.region, itype)
    archs = {
        str(nodes[n].attrs.get("Architecture"))
        for n in w.compute_ids
        if n in nodes and nodes[n].attrs.get("Architecture")
    }
    arch = archs.pop() if len(archs) == 1 else None
    return (
        replace(
            base,
            vcpu=unit.vcpu if unit else None,
            memory_gib=unit.memory_gib if unit else None,
            arch=arch,
        ),
        itype,
    )


def _coverage(rows: Sequence[ScalingRow], w: Workload) -> Coverage:
    """The worst coverage of the primary node's scaling reads (none at all: ``not_called``)."""
    mine = [r.coverage for r in rows if r.node_id == w.primary_node]
    if not mine:
        return "not_called"
    return max(mine, key=lambda c: _COVERAGE_RANK[c])


def _hours(start: date, through: date) -> tuple[datetime, int]:
    begin = datetime.combine(start, datetime.min.time(), UTC)
    return begin, ((through - start).days + 1) * DAY_H


def demand_over(
    series: Series | None, begin: datetime, hours: int
) -> tuple[float | None, ...] | None:
    """The hourly demand over the bill period, or ``None`` when the stored series does not cover
    the whole period: missing history must not read as no traffic. The simulator reads a gap
    inside the series as 0 (CloudWatch omits an hour with no data points, §2.2), so hours
    before the series starts or after it ends are "not enough data", never 0 (#172 review
    M4)."""
    if series is None or series.period_s != HOUR_S or series.start > begin:
        return None
    offset = int((begin - series.start).total_seconds() // HOUR_S)
    values = series.values[offset : offset + hours]
    if len(values) < hours:
        return None
    return tuple(values)


def _weekdays(begin: datetime, hours: int, tz: str) -> tuple[bool, ...]:
    where = ZoneInfo(tz)
    return tuple((begin + timedelta(hours=h)).astimezone(where).weekday() < 5 for h in range(hours))


def lambda_memory(lines: Sequence[PricedLine], features: Features) -> float | None:
    """ADR-024 §2.6, wired here (deferred from PR 3): billed GB-seconds over the bill period
    divided by the period's summed Duration, which is the profile's mean Duration times its
    requests (Σ Duration = mean Duration x invocations). Provisioned GB-seconds are not
    duration and are left out."""
    gb_s = sum(
        (
            x.usage_quantity
            for x in lines
            if bare_usage_type(x.usage_type).startswith("lambda-gb-second")
        ),
        Decimal(0),
    )
    if gb_s <= 0 or features.latency_avg_s is None or not features.req_month:
        return None
    return lambda_memory_gb(gb_s, features.latency_avg_s * 1000 * features.req_month)


def _held(rows: Sequence[Any]) -> tuple[Held, ...]:
    """The held commitments (Task 17's ``held_from_rows``: one mapping for every caller)."""
    return held_from_rows(rows)


UNCACHED = frozenset({"no_sku", "region_missing"})


def missing_refs(
    configs: Sequence[tuple[OptionConfig, Option, str]], card: RateCard
) -> list[tuple[PriceRef, str]]:
    """The concrete Price List refs the presents need that the cache cannot answer (an instance
    type no report asked for before). The report records them; the daily price job fetches
    them (#172 review I3)."""
    out: dict[tuple[str, str, str], tuple[PriceRef, str]] = {}
    for cfg, option, region in configs:
        for term in option.cost:
            ref = term.price_ref
            if ref is None or ref.service == SPOT_SERVICE:
                continue
            filled = concrete(ref, cfg.variant, cfg.context)
            if isinstance(filled, CouldntPrice):
                continue
            got = card.resolve(filled, region, None)
            if isinstance(got, CouldntPrice) and got.reason in UNCACHED:
                out[price_source.ref_key(filled, region)] = (filled, region)
    return [out[k] for k in sorted(out)]


#: M23's option: its refs are a tune move's, not a present's (``aurora_refs``).
AURORA_OPTION = "aurora_provisioned"


def aurora_refs(
    workloads: Sequence[tuple[str, Mapping[str, object]]],
    cat: Catalogue,
    card: RateCard,
    misses: Mapping[tuple[str, str, str], str] | None = None,
) -> list[tuple[PriceRef, str]]:
    """M23's Price List refs for each Aurora cluster of one class, by (Region, joined facts):
    its class under both storage configurations and the storage and I/O rows, those the cache
    cannot answer and the daily price job has not looked for in vain (``misses``). The report
    records them with the presents' (``missing_prices``), so the daily run fetches them and
    records them as asked (review #262 S4): no present names a database's refs."""
    option = cat.options.get(AURORA_OPTION)
    if option is None:
        return []
    refs = [term.price_ref for term in option.cost if term.price_ref is not None]
    out: dict[tuple[str, str, str], tuple[PriceRef, str]] = {}
    for region, facts in workloads:
        db_class = facts.get("node.db_class")
        if facts.get("workload.kind") != "aurora" or not isinstance(db_class, str) or not db_class:
            continue
        engine = facts.get("node.db_engine")
        for storage in ("standard", "io_optimized"):
            variant = aurora_variant(engine, storage)
            for ref in refs if variant is not None else ():
                filled = concrete(ref, variant, {"$db_class": db_class})
                if isinstance(filled, CouldntPrice):
                    continue
                key = price_source.ref_key(filled, region)
                got = card.resolve(filled, region, None)
                uncached = isinstance(got, CouldntPrice) and got.reason in UNCACHED
                if uncached and key not in (misses or {}):
                    out[key] = (filled, region)
    return [out[k] for k in sorted(out)]


def ref_json(ref: PriceRef, region: str) -> dict[str, Any]:
    return {
        "service": ref.service,
        "region": region,
        "filters": dict(sorted(ref.filters.items())),
        "unit_convert": ref.unit_convert,
    }


def ref_from_json(value: Mapping[str, Any]) -> tuple[PriceRef, str] | None:
    try:
        ref = PriceRef(
            service=str(value["service"]),
            filters={str(k): str(v) for k, v in dict(value["filters"]).items()},
            unit_convert=value.get("unit_convert", "none"),
        )
        return ref, str(value["region"])
    except (KeyError, TypeError, ValueError):
        return None


def _hash(*parts: Any) -> bytes:
    return hashlib.sha256(
        json.dumps(parts, sort_keys=True, default=str, separators=(",", ":")).encode()
    ).digest()


async def _read_application(
    db: AsyncSession, tenant_id: uuid.UUID, group_id: uuid.UUID, now: datetime
) -> _Read:
    group = (await db.execute(GROUP_ROW, {"g": group_id})).first()
    if group is None:
        raise ReportNotReadyError("not a confirmed application")
    connection_id = group.connection_id
    snapshot = await costs.newest_costed_snapshot(db, connection_id)
    if snapshot is None:
        raise ReportNotReadyError("no costed snapshot")
    period = (await db.execute(SNAPSHOT_PERIOD, {"s": snapshot})).first()
    if period is None or period.start is None:
        raise ReportNotReadyError("no cost period")
    workloads = [
        _workload(r, group_id)
        for r in await db.execute(REPORT_WORKLOADS, {"s": snapshot, "g": group_id})
    ]
    over_limit = tuple(
        r.workload_id
        for r in await db.execute(OVER_LIMIT_WORKLOADS, {"s": snapshot, "g": group_id})
    )
    app_list = (await db.execute(GROUP_LIST_COST, {"s": snapshot, "g": group_id})).scalar()
    ids = [w.workload_id for w in workloads]
    profiles = {
        r.workload_id: r for r in await db.execute(LATEST_PROFILES, {"c": connection_id, "w": ids})
    }
    node_ids = sorted({n for w in workloads for n in (*w.node_ids, *w.front_door_ids)})
    nodes = {
        n.node_id: n
        for n in (build._record(r) for r in await db.execute(build.SELECT_NODES, {"s": snapshot}))
    }
    scaling_rows = [
        ScalingRow(r.node_id, r.source, dict(r.config or {}), r.coverage, r.reason)
        for r in await db.execute(SCALING_ROWS, {"s": snapshot, "n": node_ids})
    ]
    answer = (await db.execute(GROUP_ANSWERS, {"g": group_id})).first()
    held = _held((await db.execute(HELD_COMMITMENTS, {"c": connection_id, "now": now})).all())
    day_rate = await read_day_rate(db, tenant_id, now.date())
    targets = await _lb_targets(db, snapshot, workloads, nodes)
    conn = (await db.execute(CONNECTION_PROFILED, {"c": connection_id})).first()
    running = (
        conn is not None
        and conn.status in USABLE
        and bool(conn.mapped)
        and conn.cw_accepted_at is not None
    )
    facts = await deploy_facts(db, group_id, connection_id, snapshot_id=snapshot, now=now)
    previous = (await db.execute(PREVIOUS_PLAN, {"g": group_id})).scalar_one_or_none()
    states = [
        (
            str(r.workload_id),
            str(r.option_id),
            drift.DriftState(
                r.state,
                int(r.days_in_state),
                Decimal(str(r.last_margin)),
                r.since,
                bool(r.shown),
                int(r.withdraw_days),
                updated=r.updated_at.astimezone(UTC).date(),
                margins=tuple(Decimal(str(m)) for m in r.margins),
            ),
        )
        for r in await db.execute(BOUNDARY_ROWS, {"c": connection_id, "w": ids})
    ]
    lines: dict[str, list[PricedLine]] = {}
    series: dict[str, Series | None] = {}
    read_elb = await profile_jobs.elb_read(db, snapshot)
    for w in workloads:
        lines[w.workload_id] = await priced_lines(
            db,
            tenant_id=tenant_id,
            connection_id=connection_id,
            snapshot_id=snapshot,
            nodes=w.node_ids,
            start=period.start,
            through=period.through,
        )
        qs = profile_jobs.plan_queries([w], nodes, now=now, tiers=frozenset({"H"}))
        stored = await profile_jobs._stored(db, connection_id, [q.metric_key for q in qs])
        known = profile_jobs.map_facts(w, nodes, qs, read_elb)
        series[w.workload_id] = demand(w, stored, now=now, known=known)
    return _Read(
        connection_id=connection_id,
        snapshot_id=snapshot,
        period=(period.start, period.through),
        workloads=workloads,
        app_list=_decimal(app_list),
        profiles=profiles,
        nodes=nodes,
        scaling=scaling_rows,
        answer=answer,
        held=held,
        lines=lines,
        series=series,
        regions=sorted({w.region for w in workloads} | {price_source.PRICING_REGION}),
        cost_version=period.cost_version,
        paused=bool(
            (
                await db.execute(MONTH_PAUSED, {"c": connection_id, "m": month_of(now.date())})
            ).scalar()
        ),
        day_rate=day_rate,
        targets=targets,
        running=running,
        deploy=facts,
        over_limit=over_limit,
        elb_read=read_elb,
        # The report's UTC day (N1), as the drift check's: a crossed item's window counts only
        # while it was stepped at most MAX_GAP_DAYS before it.
        boundary=drift.boundary(
            previous, states, today=(now if now.tzinfo is None else now.astimezone(UTC)).date()
        ),
    )


async def _lb_targets(
    db: AsyncSession,
    snapshot: uuid.UUID,
    workloads: Sequence[Workload],
    nodes: Mapping[str, MapNodeRecord],
) -> dict[str, frozenset[str] | None]:
    """Per Application Load Balancer in front of a workload, every node its target groups
    target (``map_edge`` ``targets``: load balancer to target group to target), or None when
    a group's listed targets didn't all become edges (``joined.lb_reach``)."""
    albs = sorted(
        {n for w in workloads for n in w.front_door_ids if n in nodes and nodes[n].kind == "alb"}
    )
    if not albs:
        return {}
    groups: dict[str, set[str]] = {alb: set() for alb in albs}
    for r in await db.execute(LB_TARGETS, {"s": snapshot, "src": albs}):
        groups[r.src].add(r.dst)
    tgs = sorted({tg for found in groups.values() for tg in found})
    reached: dict[str, set[str]] = defaultdict(set)
    listed: dict[str, object] = {}
    if tgs:
        for r in await db.execute(LB_TARGETS, {"s": snapshot, "src": tgs}):
            reached[r.src].add(r.dst)
        for r in await db.execute(GROUP_TARGET_LISTS, {"s": snapshot, "n": tgs}):
            listed[r.node_id] = r.targets
    return lb_reach(groups, reached, listed)


def _answers(row: Any) -> Answers:
    if row is None:
        return Answers()
    return Answers(
        live=row.live,
        downtime=row.downtime,
        sensitivity=row.sensitivity,
        busiest=row.busiest,
        busiest_tz=row.busiest_tz,
        replaceable=row.replaceable,
        first_request_delay=row.first_request_delay,
    )


def _present_quantities(
    present: OptionConfig | CouldntCheck,
    demand_h: Sequence[float | None],
    calib: Calibration | None,
    start_how: int,
) -> Mapping[str, float] | CouldntCheck:
    if isinstance(present, CouldntCheck):
        return present
    if needs_calibration(present) and calib is None:
        return CouldntCheck("calibration", "not enough history to fit CPU per request")
    if present.option_id == "lambda_event" and present.mem_gb is None:
        return CouldntCheck("lambda_memory", "we couldn't work out the function's memory")
    sample = Sample(
        b=calib.b if calib is not None else 0.0,
        mem_gb=present.mem_gb or 0.0,
        cache_hit=0.0,
        lmi_conc_per_vcpu=1.0,
        eps=0.0,
        k=1.0,
    )
    try:
        return simulate(present, demand_h, calib, sample, start_how=start_how)
    except ValueError:
        return CouldntCheck("not_modelled", "this configuration isn't modelled yet")


def present_row(
    w: Workload,
    present: OptionConfig | CouldntCheck,
    option: Option | None,
    q: Mapping[str, float] | CouldntCheck,
    card: RateCard,
    misses: Mapping[tuple[str, str, str], str] | None = None,
) -> OptionEvalRow:
    """The present's stored list month: every simulated driver priced, else why not. The
    effective month arrives with held commitments (Task 17)."""
    if isinstance(present, CouldntCheck):
        return OptionEvalRow(
            w.workload_id, "present", "", "couldnt_check", reason_key=present.reason_key
        )
    if option is None or isinstance(q, CouldntCheck):
        reason = q.reason_key if isinstance(q, CouldntCheck) else "not_modelled"
        return OptionEvalRow(
            w.workload_id, present.option_id, present.variant, "couldnt_check", reason_key=reason
        )
    got = price(
        q,
        option,
        present.variant,
        w.region,
        card,
        context=present.context,
        platform=present.platform,
    )
    if isinstance(got, CouldntPrice):
        # Not in the cache: the daily price job fetches it (#172 review I3), unless it looked
        # and AWS listed none (round 2 I-2): every missing ref of this present "looked, none".
        reason = got.reason
        if got.reason in UNCACHED:
            reason = _uncached_reason(present, option, w.region, card, misses or {})
        return OptionEvalRow(
            w.workload_id,
            present.option_id,
            present.variant,
            "couldnt_price",
            reason_key=reason,
        )
    return OptionEvalRow(
        w.workload_id, present.option_id, present.variant, "listed", list_month_usd=quantise(got)
    )


#: Why a present's missing price is missing, for the reason key (#172 review round 2 I-2).
MISS_REASONS = {"no_product": "price_not_listed", "partial_version": "price_version_partial"}


def _uncached_reason(
    present: OptionConfig,
    option: Option,
    region: str,
    card: RateCard,
    misses: Mapping[tuple[str, str, str], str],
) -> str:
    keys = [price_source.ref_key(*r) for r in missing_refs([(present, option, region)], card)]
    if keys and all(k in misses for k in keys):
        found = {misses[k] for k in keys}
        return MISS_REASONS["no_product" if "no_product" in found else "partial_version"]
    return "price_not_cached"


#: ECS ``launchType`` (DescribeServices) in facts.yaml's words. EXTERNAL and a missing value (a
#: capacity-provider service has none) are unknown: never read as Fargate (#174 review I5).
_LAUNCH_TYPES = {"FARGATE": "fargate", "EC2": "ec2", "MANAGED_INSTANCES": "managed_instances"}

#: The Fargate capacity providers (ECS API Reference, CapacityProviderStrategyItem: "To use a
#: AWS Fargate capacity provider, specify either the FARGATE or FARGATE_SPOT capacity
#: providers"). Any other name is the customer's own: EC2 or Managed Instances, not told apart.
_FARGATE_PROVIDERS = frozenset({"FARGATE", "FARGATE_SPOT"})


def _launch_type(attrs: Mapping[str, Any]) -> str | None:
    """An ECS service's launch type: its launchType, or else ``fargate`` when every capacity
    provider that places tasks (weight or base above 0) is a Fargate one; unknown otherwise."""
    launch = attrs.get("launchType")
    if launch:
        return _LAUNCH_TYPES.get(str(launch).upper())
    placing = {
        str(i.get("capacityProvider"))
        for i in attrs.get("capacityProviderStrategy") or []
        if (i.get("weight") or 0) > 0 or (i.get("base") or 0) > 0
    }
    return "fargate" if placing and placing <= _FARGATE_PROVIDERS else None


#: REST API endpoint types (GetRestApis ``endpointConfiguration.types``), strictest first: an
#: edge-optimized API's 29 s timeout can't be raised, a Regional or private one's can (X20).
_ENDPOINT_TYPES = ("edge", "regional", "private")


#: Front doors whose CloudWatch metrics carry response times (an NLB's don't).
_LATENCY_DOORS = frozenset({"alb", "apigw_rest", "apigw_http"})


def _endpoint_type(w: Workload, nodes: Mapping[str, MapNodeRecord]) -> str | None:
    """The strictest endpoint type of the app's REST APIs. With none, a REST option means a
    new API whose type the customer chooses: ``regional`` (#174 review round 2, 6). One API
    whose types we couldn't read leaves it unknown: it may be edge-optimized."""
    seen: set[str] = set()
    rest = 0
    for node_id in w.front_door_ids:
        node = nodes.get(node_id)
        if node is None or node.kind != "apigw_rest":
            continue
        rest += 1
        types = {
            str(t).lower()
            for t in (node.attrs.get("endpointConfiguration") or {}).get("types") or []
        }
        if not types & set(_ENDPOINT_TYPES):
            return None
        seen |= types
    if rest == 0:
        return "regional"
    return next((t for t in _ENDPOINT_TYPES if t in seen), None)


def workload_facts(
    w: Workload, primary_attrs: Mapping[str, Any], nodes: Mapping[str, MapNodeRecord]
) -> dict[str, object]:
    """The ``workload.*`` and ``node.*`` facts the snapshot gives beyond ``DeployContext``'s
    fields: an ECS service's launch type, and the app's REST API endpoint type (X20)."""
    doors = {nodes[n].kind for n in w.front_door_ids if n in nodes}
    out: dict[str, object] = {
        "node.apigw_endpoint_type": _endpoint_type(w, nodes),
        # ALB TargetResponseTime, API Gateway IntegrationLatency, Lambda Duration (§2.4).
        "node.latency_recorded": w.kind == "lambda_fn" or bool(doors & _LATENCY_DOORS),
    }
    if w.kind == "ecs_service":
        out["workload.launch_type"] = _launch_type(primary_attrs)
        # Whether the snapshot holds either setting: one taken before the collector kept the
        # strategy holds neither, and a refresh reads it (#174 review round 2).
        out["workload.launch_settings_read"] = bool(
            primary_attrs.get("launchType") or primary_attrs.get("capacityProviderStrategy")
        )
    return out


def _needs_engine(option: Option) -> bool:
    return any(
        term.price_ref is not None and "$db_engine" in term.price_ref.filters.values()
        for term in option.cost
    )


def _bill(
    w: Workload,
    present: OptionConfig | CouldntCheck,
    static: StaticFacts,
    joined: Mapping[str, object],
    wf: Mapping[str, object],
    lines: Sequence[PricedLine],
    card: RateCard,
    cat: Catalogue,
    days: int,
) -> dict[str, Decimal | bool]:
    """The workload's ``bill.*`` facts (``joined.bill_facts``): its lines named by the present's
    option, else by the option of its kind, a 730-hour month."""
    context: Mapping[str, str]
    if isinstance(present, OptionConfig) and present.option_id in cat.options:
        option_id: str | None = present.option_id
        context = present.context
    else:
        kind = joined.get("workload.kind") or FACT_KIND.get(w.kind)
        option_id = bill_option(kind, wf.get("workload.launch_type"))
        # The operating system pins EC2's SKU; unknown, two SKUs match and nothing is counted.
        os_name = {"linux": "Linux", "windows": "Windows"}.get(str(static.platform))
        context = {"$operating_system": os_name} if os_name else {}
    # The engine pins an RDS instance's SKU the same way (ADR-024 §3.3). An option whose refs
    # need it is never counted without it: an Aurora engine, a licensed one or none read leaves
    # the bill uncounted, never another engine's rows (review #262 S2).
    option = cat.options.get(option_id) if option_id is not None else None
    if option is not None and "$db_engine" not in context and _needs_engine(option):
        engine = rds_engine(joined.get("node.db_engine"))
        if isinstance(engine, CouldntPrice):
            return bill_facts(lines, engine, days)
        context = {**context, "$db_engine": engine}
    billed = (
        billed_quantities(lines, cat.options[option_id], w.region, card, context=context)
        if option_id is not None and option_id in cat.options
        else None
    )
    return bill_facts(lines, billed, days)


def work_out(
    read: _Read,
    card: RateCard,
    cat: Catalogue,
    moves: MoveCatalogue,
    *,
    misses: Mapping[tuple[str, str, str], str] | None = None,
    caps: Mapping[tuple[str, str], Cap] | None = None,
) -> Assembled:
    """Pure: the contexts, each workload's gate and the application's gate. ``misses``: the
    refs the daily price job looked for and could not cache (``price_source.load_misses``);
    ``caps``: judge (a2)'s round-trip caps (``roundtrip_caps``; default medium for each)."""
    begin, hours = _hours(*read.period)
    days = hours // DAY_H
    start_how = begin.weekday() * DAY_H + begin.hour
    answers = _answers(read.answer)
    tz = zone(answers.busiest_tz)
    out = Assembled(read.connection_id, read.snapshot_id)
    out.answers = {k: v for k, v in asdict(answers).items() if v is not None}
    windows: list[tuple[datetime, datetime]] = []
    for w in read.workloads:
        prof = read.profiles.get(w.workload_id)
        features = features_of(prof.features if prof else None)
        static, itype = static_facts(w, read.nodes, card)
        calib = calibration_of(prof.calibration if prof else None)
        lines = read.lines[w.workload_id]
        demand_h = demand_over(read.series.get(w.workload_id), begin, hours)
        primary = read.nodes.get(w.primary_node)
        attrs = dict(primary.attrs) if primary is not None else {}
        if itype and "InstanceType" not in attrs:
            attrs["InstanceType"] = itype
        coverage = _coverage(read.scaling, w)
        joined = snapshot_facts(w, read.nodes, read.scaling, read.targets)
        if itype and joined.get("node.instance_type") is None:
            joined["node.instance_type"] = itype
        present = present_config(
            w,
            read.scaling,
            coverage,
            static,
            features,
            answers,
            cat,
            primary_attrs=attrs,
            lambda_mem_gb=lambda_memory(lines, features) if w.kind == "lambda_fn" else None,
            door_kinds={read.nodes[n].kind for n in w.front_door_ids if n in read.nodes},
        )
        option = cat.options.get(present.option_id) if isinstance(present, OptionConfig) else None
        if prof is not None:
            out.profile_ids.append(prof.id)
            if prof.hs is not None and prof.he is not None:
                windows.append((prof.hs, prof.he))
        q: Mapping[str, float] | CouldntCheck
        if demand_h is None:
            q = CouldntCheck("history", "not enough history to check against the bill")
            wg = WorkloadGate(w.workload_id, None, None, "couldnt_check", q.reason_key, q.detail)
        else:
            wg = judge_workload(
                w.workload_id,
                present,
                lines,
                option,
                calib,
                demand_h,
                w.region,
                card,
                start_how=start_how,
            )
            q = _present_quantities(present, demand_h, calib, start_how)
        out.workload_gates.append(wg)
        out.present_rows.append(present_row(w, present, option, q, card, misses))
        wf = workload_facts(w, attrs, read.nodes)
        scaled = scaling_facts([r for r in read.scaling if r.node_id == w.primary_node], w.kind)
        bill = _bill(w, present, static, joined, wf, lines, card, cat, days)
        series = read.series.get(w.workload_id)
        end = begin + timedelta(hours=hours)  # the end of the newest complete bill day
        history = (
            history_of(series.values, series.start, end, tz)
            if series is not None and series.period_s == HOUR_S
            else None
        )
        out.contexts.append(
            DeployContext(
                workload=w,
                features=features,
                static=static,
                calib=calib,
                present=present,
                scaling_coverage=coverage,
                answers=answers,
                rates=card,
                catalogue=cat,
                moves=moves,
                held=read.held,
                region=w.region,
                day_rate_usd=read.day_rate.usd if read.day_rate else None,
                demand_h=demand_h or (),
                weekday_h=_weekdays(begin, hours, tz) if demand_h else (),
                bill=bill,
                roundtrip_caps=dict(caps) if caps is not None else dict(DEFAULT_ROUNDTRIP_CAPS),
                extra_facts={
                    **wf,
                    **scaled,
                    **joined,
                    "profile.read_paused": read.paused,
                },
                start_how=start_how,
                history=history,
                # PRD 3d-4: from the same series, ending where the draws' month ends.
                traffic_range=traffic_range(series, end, tz, history),
            )
        )
    out.gate = gate(read.app_list, out.workload_gates)
    out.demand_digest = hashlib.sha256(
        json.dumps(
            [[c.workload.workload_id, list(c.demand_h)] for c in out.contexts],
            separators=(",", ":"),
        ).encode()
    ).hexdigest()
    if windows:
        out.window = (min(s for s, _ in windows), max(e for _, e in windows))
    out.price_versions = card.versions()
    configs = [
        (c.present, cat.options[c.present.option_id], c.region)
        for c in out.contexts
        if isinstance(c.present, OptionConfig) and c.present.option_id in cat.options
    ]
    facts = [(c.region, c.extra_facts) for c in out.contexts]
    wanted = {
        price_source.ref_key(ref, region): (ref, region)
        for ref, region in (*missing_refs(configs, card), *aurora_refs(facts, cat, card, misses))
    }
    out.missing_prices = [ref_json(*wanted[k]) for k in sorted(wanted)]
    return out


async def _assemble(
    db: AsyncSession, tenant_id: uuid.UUID, group_id: uuid.UUID, *, now: datetime
) -> tuple[_Read, Assembled]:
    """The tenant rows and the rate card in one scoped transaction, then the pure work. No AWS
    call (#172 review I3): a missing price is recorded, never fetched here."""
    cat = load_catalogue()
    moves = load_moves()
    async with db.begin():
        await scope(db, tenant_id=tenant_id)
        read = await _read_application(db, tenant_id, group_id, now)
        card = await price_source.load_rate_card(db, read.regions, now.date())
        looked = await price_source.load_misses(db, read.regions)
    caps = await roundtrip_caps()  # its own session: never inside the tenant's (I1)
    misses = {key: miss.reason for key, miss in looked.items()}
    return read, work_out(read, card, cat, moves, misses=misses, caps=caps)


async def assemble(
    db: AsyncSession, tenant_id: uuid.UUID, group_id: uuid.UUID, *, now: datetime
) -> tuple[_Read, Assembled]:
    """``_assemble`` for callers outside the report job: judge (a2)'s script
    (``apps/api/scripts/roundtrip_judge.py``) profiles deployment A exactly as a report does.
    ``tests/test_roundtrip.py`` runs the script through it (#179 review I4)."""
    return await _assemble(db, tenant_id, group_id, now=now)


def weekday_flags(begin: datetime, hours: int, tz: str) -> tuple[bool, ...]:
    """Each hour's weekday flag in ``tz`` from ``begin`` (``_weekdays``; judge (a2)'s script)."""
    return _weekdays(begin, hours, tz)


async def build_contexts(
    db: AsyncSession, group_id: uuid.UUID, *, now: datetime, tenant_id: uuid.UUID
) -> tuple[list[DeployContext], GateResult]:
    """The application's decision contexts and gate from its newest built and costed snapshot
    (plan Task 15). ``db`` must not be in a transaction: the rows are read in one scoped
    transaction."""
    _, got = await _assemble(db, tenant_id, group_id, now=now)
    return got.contexts, got.gate


def _range_params(r: Range | None) -> dict[str, Decimal | None]:
    if r is None:
        return {"p10": None, "p50": None, "p90": None}
    return {"p10": quantise(r.p10), "p50": quantise(r.p50), "p90": quantise(r.p90)}


def _json(value: Any) -> str | None:
    return None if value is None else json.dumps(value, sort_keys=True, default=str)


def _money(value: Decimal | None) -> Decimal | None:
    return None if value is None else quantise(value)


async def save_report(db: AsyncSession, report: ReportRows) -> uuid.UUID:
    """Fill the running report row and write its option and move rows, in the caller's scoped
    transaction; pin the profiles it used and trim the application's older reports. The
    connection's group lock comes first (#172 review I4), the same order as a regroup, so the
    two never deadlock."""
    if report.connection_id is not None:
        await build.lock_connection(db, report.connection_id)
    done = await db.execute(
        FINISH_REPORT,
        {
            "id": report.report_id,
            "catalogue": report.catalogue_version,
            "options": report.options_version,
            "vetoes": report.vetoes_version,
            "moves": report.moves_version,
            "price_list": _json(report.price_list),
            "ws": report.metrics_window[0],
            "we": report.metrics_window[1],
            "answers": _json(report.answers),
            "profiles": [str(p) for p in report.profile_ids],
            "hash": report.facts_hash,
            "gate": _json(report.gate),
            "plan": _json(report.plan),
            "note": report.wording_note,
            "missing": json.dumps(list(report.missing_prices), sort_keys=True),
            "day_rate": _json(report.day_rate),
        },
    )
    if getattr(done, "rowcount", 0) != 1:
        raise ReportNotReadyError("the report row is no longer running")
    for o in report.options:
        await db.execute(
            INSERT_OPTION_EVAL,
            {
                "t": report.tenant_id,
                "r": report.report_id,
                "w": o.workload_id,
                "option": o.option_id,
                "variant": o.variant,
                "status": o.status,
                "list": _money(o.list_month_usd),
                "effective": _money(o.effective_month_usd),
                **_range_params(o.saving),
                "one_off": _json(o.one_off),
                "payback": _json(o.payback),
                "break_even": _json(o.break_even),
                "vetoes": _json(o.vetoes),
                "confidence": o.confidence,
                "review": o.review_needed,
                "reason": o.reason_key,
            },
        )
    for m in report.moves:
        await db.execute(
            INSERT_MOVE_EVAL,
            {
                "t": report.tenant_id,
                "r": report.report_id,
                "w": m.workload_id,
                "move": m.move_id,
                "status": m.status,
                **_range_params(m.saving),
                "one_off": _json(m.one_off),
                "payback": _json(m.payback),
                "confidence": m.confidence,
                "reason": m.reason_key,
                "evidence": _json(m.evidence),
                "config_after": _json(m.config_after),
            },
        )
    if report.profile_ids:
        await db.execute(PIN_PROFILES, {"ids": list(report.profile_ids)})
    await db.execute(TRIM_REPORTS, {"g": report.group_id, "keep": REPORT_KEEP})
    return report.report_id


def _text(value: Decimal | None) -> str | None:
    return None if value is None else str(value)


def gate_json(got: Assembled) -> dict[str, Any]:
    g = got.gate
    return {
        "status": g.status,
        "eps": _text(g.eps),
        "coverage": str(g.coverage),
        "reason_key": g.reason_key,
        "workloads": [
            {
                "workload_id": w.workload_id,
                "status": w.status,
                "reason_key": w.reason_key,
                "detail": w.detail,
                "simulated_list_usd": _text(_money(w.simulated_list_usd)),
                "billed_list_usd": _text(_money(w.billed_list_usd)),
            }
            for w in got.workload_gates
        ],
    }


def _json_of(value: Any) -> Any:
    return None if value is None else canonical(value)


def option_row(e: OptionEval) -> OptionEvalRow:
    """A plan option as its ``map_option_eval`` row (the move, door and effort stay in the plan)."""
    return OptionEvalRow(
        e.workload_id,
        e.option_id,
        e.variant,
        e.status,
        list_month_usd=e.list_month_usd,
        effective_month_usd=e.effective_month_usd,
        saving=e.saving,
        one_off=_json_of(e.one_off),
        payback=_json_of(e.payback),
        break_even=_json_of(e.break_even),
        vetoes=canonical(e.vetoes),
        confidence=e.confidence,
        review_needed=e.review_needed,
        reason_key=e.reason_key,
    )


def move_row(m: MoveEval) -> MoveEvalRow:
    """A plan tune move as its ``map_move_eval`` row; ``evidence`` carries what the screen shows
    beside the saving (the evidence lines, what to check first, effort, stranded commitment)."""
    return MoveEvalRow(
        m.workload_id,
        m.move_id,
        m.status,
        saving=m.saving,
        one_off=_json_of(m.one_off),
        payback=_json_of(m.payback),
        confidence=m.confidence,
        reason_key=m.reason_key,
        evidence=canonical(
            {
                "lines": m.evidence,
                "before_you_move": m.before_you_move,
                "effort_days": m.effort_days,
                "stranded_usd": m.stranded_usd,
            }
        ),
        config_after=_json_of(m.config_after),
    )


def plan_rows(
    plan: Plan, present: Sequence[OptionEvalRow]
) -> tuple[tuple[OptionEvalRow, ...], tuple[MoveEvalRow, ...]]:
    """The present rows, then each workload's options in the plan's order, then its moves. Two
    moves may reach one option (its key is the table's key): the first in the plan's order is
    kept, and a present row is never replaced."""
    options = list(present)
    seen = {(o.workload_id, o.option_id, o.variant) for o in options}
    moves: list[MoveEvalRow] = []
    for wp in plan.workloads:
        for e in wp.options:
            key = (e.workload_id, e.option_id, e.variant)
            if key not in seen:
                seen.add(key)
                options.append(option_row(e))
        moves.extend(move_row(m) for m in wp.tune)
    return tuple(options), tuple(moves)


def report_rows(
    read: _Read,
    got: Assembled,
    report_id: uuid.UUID,
    tenant_id: uuid.UUID,
    group_id: uuid.UUID,
    plan: Plan | None = None,
) -> ReportRows:
    cat = load_catalogue()
    moves = load_moves()
    catalogue_version = f"{cat.options_version}+{cat.vetoes_version}+{moves.moves_version}"
    profiles = sorted((w, str(r.id), str(r.computed_at)) for w, r in read.profiles.items())
    held = sorted((h.commitment_id, str(h.hourly_usd), str(h.ends_at)) for h in read.held)
    day_rate = read.day_rate.as_json() if read.day_rate else None
    # Every context's facts, bill and history too (plan Task 25, A8): what the planner read.
    contexts = plan_facts_hash(
        got.contexts,
        {"catalogue": catalogue_version, "simulator": SIMULATOR_VERSION},
        got.price_versions,
        read.day_rate.usd if read.day_rate else None,
        read.held,
    ).hex()
    options, moves_rows = (
        plan_rows(plan, got.present_rows) if plan is not None else (tuple(got.present_rows), ())
    )
    return ReportRows(
        report_id=report_id,
        tenant_id=tenant_id,
        group_id=group_id,
        catalogue_version=catalogue_version,
        options_version=cat.options_version,
        vetoes_version=cat.vetoes_version,
        moves_version=moves.moves_version,
        price_list=got.price_versions,
        metrics_window=got.window,
        answers=got.answers,
        profile_ids=tuple(got.profile_ids),
        # The facts a re-run must see unchanged to give the same plan (S49): profiles, catalogue
        # versions, Price List versions, answers, the snapshot with its cost version and period,
        # the demand the simulator read, held commitments, the simulator's version and numpy's
        # (#172 review M7). numpy's tag does not pin results across CPUs: float sums may differ in
        # the last bits between instruction sets, so equal hashes promise equal inputs, not
        # bit-equal outputs on other hardware. The day rate with its exchange rate (Task 20).
        facts_hash=_hash(
            profiles,
            catalogue_version,
            got.price_versions,
            got.answers,
            str(read.snapshot_id),
            read.cost_version,
            [str(read.period[0]), str(read.period[1])],
            got.demand_digest,
            held,
            SIMULATOR_VERSION,
            np.__version__,
            day_rate,
            contexts,
            # The report boundary changes the plan; an empty one leaves the hash as it was.
            *([read.boundary.as_json()] if not read.boundary.is_empty() else []),
        ),
        gate=gate_json(got),
        plan=canonical(plan) if plan is not None else {},
        options=options,
        moves=moves_rows,
        missing_prices=tuple(got.missing_prices),
        day_rate=day_rate,
    )


def plan_for(read: _Read, got: Assembled, deadline: float, stop_at: float | None = None) -> Plan:
    """The application's plan (``plan.make_plan``) from what the job read and worked out: the
    profile job's state for an outdated profile's reason, the workloads over the profiling
    limit, the "What we couldn't see" keys (an option listed or better sets
    ``any_replatform_listed``), and why there's no day rate. ``stop_at`` is the job's timeout
    on ``time.monotonic``: the planner thread stops there (``plan.PlanTimeoutError``)."""
    if read.day_rate is None:
        day_rate_reason: str | None = "not_set"
    else:
        day_rate_reason = read.day_rate.reason
    plan = make_plan(
        got.contexts,
        got.gate,
        review_on=get_settings().costmap_deploy_review,
        deadline=deadline,
        running=read.running,
        over_limit=read.over_limit,
        stop_at=stop_at,
        day_rate_reason=day_rate_reason,
        # The present is the bill period's cost: a 730-hour month by its days (fix round 1, 1).
        period_days=(read.period[1] - read.period[0]).days + 1,
        boundary=read.boundary,
    )
    if read.deploy is None:
        return plan
    listed = any(e.status in ("recommended", "listed") for w in plan.workloads for e in w.options)
    keys = tuple(
        line.key for line in deploy_lines(replace(read.deploy, any_replatform_listed=listed))
    )
    return replace(plan, couldnt_see=keys)


async def report_run(
    tenant_id: uuid.UUID,
    group_id: uuid.UUID,
    requested_by: uuid.UUID | None = None,
    *,
    now: datetime | None = None,
    timeout_s: float = REPORT_TIMEOUT_S,
) -> str:
    """One report for one application: ``skipped`` (deployment advice off, or nothing to report
    on), ``ready``, ``timeout`` or ``failed``."""
    if not get_settings().deploy_enabled(tenant_id):
        return "skipped"
    # The break-even deadline is the report's (Task 25): its start plus the budget, on the
    # monotonic clock, shared by every workload.
    started = time.monotonic()
    deadline = started + BREAKEVEN_BUDGET_S
    # The planner runs in a thread, which ``asyncio.timeout`` can't stop: it checks this
    # itself (fix round 1, 6).
    stop_at = started + timeout_s
    at = now or datetime.now(UTC)
    report_id = uuid.uuid4()
    async with get_sessionmaker()() as db:
        async with db.begin():
            await scope(db, tenant_id=tenant_id)
            group = (await db.execute(GROUP_ROW, {"g": group_id})).first()
            if group is None:
                return "skipped"
            # The group lock first, as builds, regroups and snapshot retention take it (#172
            # review I4): retention can't delete the snapshot this row points to meanwhile.
            await build.lock_connection(db, group.connection_id)
            # A regroup that held the lock may have removed the application meanwhile: read it
            # again under the lock and skip quietly (#172 review round 2).
            if (await db.execute(GROUP_ROW, {"g": group_id})).first() is None:
                return "skipped"
            snapshot = await costs.newest_costed_snapshot(db, group.connection_id)
            if snapshot is None:
                return "skipped"
            await db.execute(
                MARK_STALE_RUNNING,
                {
                    "g": group_id,
                    "before": at - timedelta(seconds=2 * timeout_s),
                    "note": FAILED_NOTE,
                },
            )
            await db.execute(
                INSERT_REPORT,
                {
                    "id": report_id,
                    "t": tenant_id,
                    "g": group_id,
                    "s": snapshot,
                    "at": at,
                    "by": requested_by,
                },
            )
        status, note = "ready", None
        try:
            async with asyncio.timeout(timeout_s):
                read, got = await _assemble(db, tenant_id, group_id, now=at)
                plan = await asyncio.to_thread(plan_for, read, got, deadline, stop_at)
                rows = report_rows(read, got, report_id, tenant_id, group_id, plan)
                rows = replace(rows, connection_id=group.connection_id)
                names = real_names(read.workloads, read.nodes)
                forbidden = forbidden_names(read.workloads, read.nodes)
                async with db.begin():
                    await scope(db, tenant_id=tenant_id)
                    await save_report(db, rows)
                    synced = await sync_report(
                        db,
                        tenant_id=tenant_id,
                        group_id=group_id,
                        report_id=report_id,
                        facts_hash=rows.facts_hash,
                        plan=plan,
                        contexts=got.contexts,
                        workloads=read.workloads,
                        nodes=read.nodes,
                        review_on=get_settings().costmap_deploy_review,
                        at=at,
                    )
                    pack = synced.pack
                    plain = await write_narrative(
                        pack, settings=get_settings(), tenant_enabled=False, names=names
                    )
                    await _store_narrative(db, report_id, plain)
        except TimeoutError:
            status, note = "timeout", TIMEOUT_NOTE
        except Exception as exc:
            # The exception's type and the ids only (#185 review M10): its message and
            # traceback can carry app output, and CI logs are public.
            log.error(
                "costmap.report.failed",
                group_id=str(group_id),
                report_id=str(report_id),
                error=type(exc).__name__,
            )
            status, note = "failed", FAILED_NOTE
        if note is not None:
            if db.in_transaction():
                await db.rollback()
            async with db.begin():
                await scope(db, tenant_id=tenant_id)
                await build.lock_connection(db, group.connection_id)
                await db.execute(FAIL_REPORT, {"id": report_id, "note": note})
                await db.execute(TRIM_REPORTS, {"g": group_id, "keep": REPORT_KEEP})
        else:
            await narrate(db, tenant_id, report_id, pack, names, forbidden)
    log.info("costmap.report", group_id=str(group_id), status=status)
    return status


def real_names(workloads: Sequence[Workload], nodes: Mapping[str, MapNodeRecord]) -> dict[str, str]:
    """Each workload's and node's real name by its id (the label legend's ids): a node's name,
    else its native id; a workload's is its primary node's. ``labels.restore`` puts them back
    into validated wording when the workspace allows real names."""
    out: dict[str, str] = {}
    for node_id, n in nodes.items():
        out[node_id] = n.name or n.native_id
    for w in workloads:
        primary = nodes.get(w.primary_node)
        if primary is not None:
            out[w.workload_id] = primary.name or primary.native_id
    return out


def forbidden_names(
    workloads: Sequence[Workload], nodes: Mapping[str, MapNodeRecord]
) -> frozenset[str]:
    """What the model's text may never contain (``report.validate``): the application's real
    names, native ids, ARNs, node ids, account ids, Name tags and workload ids."""
    out: set[str] = set()
    for node_id, n in nodes.items():
        out |= {node_id, n.native_id, n.account_id}
        out |= {v for v in (n.name, n.arn, n.tags.get("Name")) if v}
    for w in workloads:
        out |= {w.workload_id, w.primary_node}
    return frozenset(x for x in out if x)


async def _store_narrative(db: AsyncSession, report_id: uuid.UUID, n: Narrative) -> None:
    await db.execute(
        SET_NARRATIVE,
        {
            "id": report_id,
            "narrative": json.dumps(n.sections, sort_keys=True),
            "source": json.dumps(n.source, sort_keys=True),
            "model": n.model_id,
            "note": n.note,
        },
    )


async def narrate(
    db: AsyncSession,
    tenant_id: uuid.UUID,
    report_id: uuid.UUID,
    pack: Pack,
    names: Mapping[str, str],
    forbidden: frozenset[str],
) -> None:
    """Claude's wording for a ready report (plan Task 26), outside the report's transaction and
    time box: the request has its own timeout (``narrative_timeout_s``). Off for the workspace,
    or without a key, nothing is sent and the template text stays. Any failure keeps the
    template text and logs the error's class only."""
    settings = get_settings()
    if not settings.narrative_enabled or settings.anthropic_api_key is None:
        return
    try:
        async with db.begin():
            await scope(db, tenant_id=tenant_id)
            enabled = bool((await db.execute(TENANT_NARRATIVE, {"t": tenant_id})).scalar())
        if not enabled:
            return
        n = await write_narrative(
            pack, settings=settings, tenant_enabled=True, names=names, forbidden=forbidden
        )
        async with db.begin():
            await scope(db, tenant_id=tenant_id)
            await _store_narrative(db, report_id, n)
        log.info(
            "costmap.report.narrative",
            report_id=str(report_id),
            model=n.model_id,
            llm=sum(v == "llm" for v in n.source.values()),
            template=sum(v == "template" for v in n.source.values()),
        )
    except Exception as exc:
        if db.in_transaction():
            await db.rollback()
        log.error(
            "costmap.report.narrative_failed", report_id=str(report_id), error=type(exc).__name__
        )


async def defer_reports(tenant_id: uuid.UUID, connection_id: uuid.UUID) -> int:
    """Queue a report for each confirmed application of the connection (after its profile)."""
    if not get_settings().deploy_enabled(tenant_id):
        return 0
    async with get_sessionmaker()() as db, db.begin():
        await scope(db, tenant_id=tenant_id)
        groups = [r.id for r in await db.execute(CONFIRMED_GROUPS, {"c": connection_id})]
    if not groups:
        return 0
    for group in groups:
        await _defer_report(tenant_id, group)
    return len(groups)


async def defer_report(tenant_id: uuid.UUID, group_id: uuid.UUID) -> None:
    """Queue one application's report (questions 5 and 6 changed; ``jobs.report_after_commit``)."""
    await _defer_report(tenant_id, group_id)


async def _defer_report(tenant_id: uuid.UUID, group_id: uuid.UUID) -> None:
    from cloudoptics.platform import jobs

    await jobs.defer_once(
        jobs.get_job_app(),
        REPORT_TASK,
        f"costmap-report:{group_id}",
        tenant_id=str(tenant_id),
        group_id=str(group_id),
    )


@blueprint.task(name="costmap.report", queue=QUEUE, retry=0)
async def report(tenant_id: str, group_id: str, requested_by: str | None = None) -> str:
    return await report_run(
        uuid.UUID(tenant_id),
        uuid.UUID(group_id),
        uuid.UUID(requested_by) if requested_by else None,
    )


@blueprint.task(name="costmap.drift", queue=QUEUE, retry=0)
async def drift_check(tenant_id: str, connection_id: str) -> str:
    """The daily drift check (``drift_jobs``; plan Task 37). Not retried: the next day's run
    reads again, and a day without a reading leaves every state as it is."""
    from cloudoptics.costmap import drift_jobs

    got = await drift_jobs.drift_run(uuid.UUID(tenant_id), uuid.UUID(connection_id))
    return got.status


# --- What we couldn't see for deployment advice (ADR-024 section 11, plan Task 41) -------------

# map_judge_run is on main since PR 5 (migration 0066, #172). Judge (c) (Task 38) writes the
# Compute Optimizer rows; until one has run for a connection ``co_enrolled`` is None. No report
# lists a re-platform option before PR 9.
JUDGE_RUN_TABLE = True

APP_NODES = text(
    "SELECT DISTINCT n.node_id, n.kind, n.attrs ->> 'launchType' AS launch_type "
    "FROM map_membership m JOIN map_node n ON n.snapshot_id = m.snapshot_id "
    "AND n.node_id = m.node_id WHERE m.snapshot_id = :s AND m.group_id = :g ORDER BY n.node_id"
)
APP_SCALING = text(
    "SELECT node_id, source, coverage, reason FROM map_scaling_config "
    "WHERE snapshot_id = :s AND node_id = ANY(:ids) ORDER BY node_id, source"
)
# The template version the connection's stack last reported (only the single access stack
# reports one; the older stacks are below 2.3.0, as ``scaling.scale_snapshot`` treats them).
STACK = text("SELECT stack_name, stack_version FROM cloud_connection WHERE id = :c")
MONTH_PAUSED = text(
    "SELECT paused_at IS NOT NULL AS paused FROM map_cw_budget "
    "WHERE connection_id = :c AND month = :m"
)
# The application's workloads in the snapshot the screen draws (PR 9b review finding 9), not a
# newer one a run is still writing.
APP_WORKLOADS = text(
    "SELECT workload_id, kind, over_limit FROM map_workload WHERE group_id = :g "
    "AND snapshot_id = :s ORDER BY workload_id"
)
# Each workload's newest profile: did it find no CloudWatch agent memory metric?
NO_MEMORY = text(
    "SELECT DISTINCT ON (workload_id) workload_id, "
    "COALESCE((coverage -> 'couldnt_check') @> CAST('[\"memory\"]' AS jsonb), false) AS gap "
    "FROM map_profile WHERE connection_id = :c AND workload_id = ANY(:w) "
    "ORDER BY workload_id, computed_at DESC, id DESC"
)
# The connection's newest Compute Optimizer run (judge (c), Task 38): its ``results.enrolment``
# map, only when it is a JSON object (no cast, so a malformed row reads as unknown, never a 500).
CO_ENROLMENT = text(
    "SELECT CASE WHEN jsonb_typeof(results) = 'object' "
    "AND jsonb_typeof(results -> 'enrolment') = 'object' THEN results -> 'enrolment' END "
    "AS enrolment FROM map_judge_run WHERE connection_id = :c AND kind = 'compute_optimizer' "
    "ORDER BY run_at DESC, id DESC LIMIT 1"
)

_WORST: dict[str, int] = {"ok": 0, "template_too_old": 1, "not_called": 2, "denied": 3}
SERVER_WORKLOADS = ("asg", "ec2_set")


def on_ec2(launch_types: Iterable[str | None]) -> bool:
    """Whether any ECS service is known to run on EC2. A missing launchType is unknown, not EC2:
    a service with a capacity provider strategy has none, and may run on Fargate."""
    return any(t == "EC2" for t in launch_types)


def _worst(a: ScalingCoverage | None, b: ScalingCoverage) -> ScalingCoverage:
    return b if a is None or _WORST[b] > _WORST[a] else a


async def co_enrolled(db: AsyncSession, connection_id: uuid.UUID) -> bool | None:
    """Whether the newest Compute Optimizer run found every account of the connection enrolled
    (``enrolment_state``); None before any run."""
    if not JUDGE_RUN_TABLE:
        return None
    found = (await db.execute(CO_ENROLMENT, {"c": connection_id})).first()
    return None if found is None else enrolment_state(found.enrolment)


# Judge (a2)'s round-trip rows in the platform workspace (PR 12b-2), read through the
# scheduler_roundtrip_read policy (0069), never in a tenant session. ``roundtrip.translation_caps``
# turns them into caps: it sorts newest first itself, reads only ``schema`` "roundtrip-1" and on
# an equal ``run_at`` prefers the failed row; the ``id`` order here settles what is left
# (#179 verify N6). Nothing in ``results`` is cast in SQL.
ROUNDTRIP_ROWS = text(
    "SELECT run_at, results FROM map_judge_run "
    "WHERE kind = 'roundtrip' AND tenant_id = :platform_tenant "
    "ORDER BY run_at DESC, id DESC"
)

Cap = Literal["medium", "low"] | None


async def roundtrip_caps() -> dict[tuple[str, str], Cap]:
    """Judge (a2)'s caps for every workspace's report (``roundtrip.translation_caps``), read in
    their own short session under the scheduler scope from the platform workspace
    (``Settings.roundtrip_workspace``) only; unset, every cap is ``medium``."""
    platform = get_settings().roundtrip_workspace
    if not JUDGE_RUN_TABLE or platform is None:
        return dict(DEFAULT_ROUNDTRIP_CAPS)
    async with get_sessionmaker()() as db, db.begin():
        await scheduler_scope(db)
        found = await db.execute(ROUNDTRIP_ROWS, {"platform_tenant": platform})
        rows = [(row.run_at, row.results) for row in found]
    return roundtrip.translation_caps(rows)


def _reads(
    nodes: Iterable[str],
    sources: Iterable[str],
    rows: dict[tuple[str, str], tuple[ScalingCoverage, str | None]],
) -> tuple[bool, bool, dict[str, ScalingCoverage]]:
    """(all read, an access update would help, worst coverage per source over the reads an
    update would help). A read with no row (the scaling job has not run) counts as not called."""
    all_ok, by_update = True, False
    worst: dict[str, ScalingCoverage] = {}
    for node in nodes:
        for source in sources:
            coverage, reason = rows.get((node, source), ("not_called", None))
            if coverage != "ok":
                all_ok = False
            if reason is None:
                by_update = by_update or coverage != "ok"
                worst[source] = _worst(worst.get(source), coverage)
    return all_ok, by_update, worst


async def deploy_facts(
    db: AsyncSession,
    group_id: uuid.UUID,
    connection_id: uuid.UUID,
    *,
    snapshot_id: uuid.UUID | None,
    now: datetime | None = None,
) -> DeployFacts:
    """One application's facts for "What we couldn't see" (ADR-024 section 11).

    ``snapshot_id`` is the snapshot the screen draws (its members and scaling reads; None: no
    snapshot yet). Reads ``map_scaling_config`` coverage, this month's ``map_cw_budget``, the
    application's ``map_workload`` rows over the profiling ceiling, its server workloads' newest
    ``map_profile`` and the newest ``map_judge_run`` for Compute Optimizer. RLS scopes every
    read to the caller's workspace.
    """
    nodes: list[Any] = []
    rows: dict[tuple[str, str], tuple[ScalingCoverage, str | None]] = {}
    if snapshot_id is not None:
        nodes = list(await db.execute(APP_NODES, {"s": snapshot_id, "g": group_id}))
        scaled = [n.node_id for n in nodes if n.kind in (ASG, ECS, LAMBDA)]
        if scaled:
            found = await db.execute(APP_SCALING, {"s": snapshot_id, "ids": scaled})
            rows = {(r.node_id, r.source): (r.coverage, r.reason) for r in found}
    kinds = frozenset(n.kind for n in nodes)
    asgs = [n.node_id for n in nodes if n.kind == ASG]
    # Old-ARN services without a cluster can't be matched (``ecs_short_arn``): said apart.
    old_arn = {node for (node, _), (_, reason) in rows.items() if reason == "ecs_short_arn"}
    ecs = [n.node_id for n in nodes if n.kind == ECS and n.node_id not in old_arn]
    lambdas = [n.node_id for n in nodes if n.kind == LAMBDA]

    _, _, asg_worst = _reads(asgs, ASG_SOURCES, rows)
    _, _, ecs_worst = _reads(ecs, (*AAS_SOURCES, "aas_forecast"), rows)
    scaling: dict[str, ScalingCoverage] = dict(asg_worst)
    for source, coverage in ecs_worst.items():
        scaling[source] = _worst(scaling.get(source), coverage)
    ecs_read, _, _ = _reads(ecs, ("aas_scheduled", "aas_forecast"), rows)
    lmi_read, _, _ = _reads(lambdas, ("lambda_scaling",), rows)
    startup_known, _, _ = _reads(asgs, ("asg_activities",), rows)

    stack = (await db.execute(STACK, {"c": connection_id})).first()
    version = stack.stack_version if stack and stack.stack_name == aws.ACCESS_STACK_NAME else None
    template_current = aws.version_tuple(version) >= aws.version_tuple(MIN_TEMPLATE)
    month = month_of((now or datetime.now(UTC)).date())
    paused = (await db.execute(MONTH_PAUSED, {"c": connection_id, "m": month})).scalar()
    workloads: list[Any] = []
    if snapshot_id is not None:
        workloads = list(await db.execute(APP_WORKLOADS, {"g": group_id, "s": snapshot_id}))
    servers = [w.workload_id for w in workloads if w.kind in SERVER_WORKLOADS and not w.over_limit]
    no_memory, profiled = False, 0
    if servers:
        profiles = list(await db.execute(NO_MEMORY, {"c": connection_id, "w": servers}))
        no_memory = any(r.gap for r in profiles)
        profiled = len(profiles)
    # Not checked until every profiled server workload has a profile (none: not checked yet).
    memory_checked = bool(servers) and profiled == len(servers)
    ecs_on_ec2 = on_ec2(n.launch_type for n in nodes if n.kind == ECS)
    answer = (await db.execute(GROUP_ANSWERS, {"g": group_id})).first()
    return DeployFacts(
        kinds=kinds,
        scaling=scaling,
        paused_this_month=bool(paused),
        over_limit=sum(1 for w in workloads if w.over_limit),
        ecs_scheduled_read=ecs_read,
        lmi_functions=len(lambdas),
        lmi_scaling_read=lmi_read,
        startup_known=startup_known,
        eks_present="eks_cluster" in kinds,
        memory_metrics=memory_checked and not no_memory,
        any_replatform_listed=False,  # no report lists options before PR 5 and PR 9
        co_enrolled=await co_enrolled(db, connection_id),
        template_current=template_current,
        ecs_old_arn=len(old_arn),
        ecs_on_ec2=ecs_on_ec2,
        memory_checked=memory_checked,
        replaceable_answered=answer is not None and answer.replaceable is not None,
    )


# --- The monthly judges (a), (b) and (c) and C1 effort (ADR-024 §8; plan Task 38) ----------
#
# ``costmap.judge(connection)`` runs only with ``costmap_deploy_judges`` on and deployment
# advice on for the workspace. It writes one ``map_judge_run`` row per kind, under the
# workspace's own tenant (the staff page reads them through 0066's ``analytics_read``):
#
# - ``present`` (judge (a)): the counts over the connection's confirmed applications, each read
#   from its newest ready report's gate; and the C1 effort reports (``effort``: each move marked
#   done with the team's actual engineer-days, beside the catalogue's estimate). The staff page
#   can't read ``map_move_done`` across workspaces (no ``analytics_read`` there, and this task
#   adds no migration), so the job copies them here.
# - ``backtest`` (judge (b)): one entry per workload; ``gates`` is false (reported only).
# - ``compute_optimizer`` (judge (c)): ``enrolment``, one entry per account of the connection, a
#   GetEnrollmentStatus ``status`` or ``unknown`` (the shape pinned by the PR 9b review, read by
#   ``co_enrolled``), and the comparison counts.
#
# Lock order (S49): the connection's group lock first, then the rows, as builds, regroups and the
# report job take it. AWS calls happen outside any transaction. Rows of the three kinds older than
# 400 days go at each run of the connection and, for every workspace, at each monthly tick
# (``trim_judges``: also connections no longer judged); ``roundtrip`` rows are Task 39's (the
# retention ADR-024 §9 gives ``map_judge_run``; #180 review M2).
#
# Each row commits on its own (#180 review I1): ``present`` first, then ``backtest``, then
# ``compute_optimizer``, so a slow or failing (b) or (c) never loses (a). One job-wide deadline
# (``JUDGE_DEADLINE_S``) is checked before each application and each account and Region.

JUDGE_TASK = "costmap:costmap.judge"
JUDGE_KEEP = timedelta(days=400)
SESSION_JUDGE = "map-judge"
#: Each account and Region's Compute Optimizer reads are boxed (S50).
CO_TIMEOUT_S = 120
#: One deadline for the whole job (#180 review I1), well inside its 20-minute task timeout
#: (``platform.jobs.TASK_TIMEOUTS``). It is checked before each application's back-test and each
#: account and Region of Compute Optimizer; what is left past it is recorded as ``timeout``.
#: ``asyncio.timeout`` can't stop the simulator (synchronous CPU work), a clock check can.
JUDGE_DEADLINE_S = 15 * 60
#: The back-test stops this long before the deadline, so (c) still gets its turn.
CO_RESERVE_S = 4 * 60


def _clock() -> float:
    """The job deadline's clock (seconds, monotonic)."""
    return time.monotonic()


#: The P10-P90 band of the back-test: b̂ ± z·se (z of the 10th and 90th percentiles).
Z_90 = 1.2816

JUDGE_CONNECTIONS = text(
    "SELECT tenant_id, id FROM cloud_connection WHERE provider = 'aws' "
    "AND status = ANY(:ok) AND map_access = 'on'"
)
JUDGE_CONNECTION = text(
    "SELECT stack_name, external_id_enc FROM cloud_connection WHERE id = :c AND provider = 'aws'"
)
# Each confirmed application with its newest ready report (none: NULL).
APP_GATES = text(
    "SELECT g.id, r.id AS report_id, r.snapshot_id, r.gate FROM map_group g LEFT JOIN LATERAL "
    "(SELECT id, snapshot_id, gate FROM map_report WHERE group_id = g.id AND status = 'ready' "
    "ORDER BY created_at DESC, id DESC LIMIT 1) r ON true "
    "WHERE g.connection_id = :c AND g.status = 'confirmed' ORDER BY g.id"
)
DONE_EFFORT = text(
    "SELECT d.move_id, d.actual_engineer_days FROM map_move_done d JOIN map_group g "
    "ON g.id = d.group_id WHERE g.connection_id = :c AND d.actual_engineer_days IS NOT NULL "
    "ORDER BY d.move_id, d.done_at, d.workload_id"
)
# The resources Compute Optimizer can speak about: a workload's primary node, and every
# instance of an instance set.
CO_TARGETS = text(
    "SELECT w.workload_id, n.arn, n.account_id, n.region FROM map_workload w JOIN map_node n "
    "ON n.snapshot_id = w.snapshot_id AND (n.node_id = w.primary_node "
    "OR (w.kind = 'ec2_set' AND n.node_id = ANY(w.node_ids))) "
    "WHERE w.snapshot_id = :s AND w.group_id = :g AND NOT w.over_limit "
    "AND w.kind IN ('asg', 'ec2_set', 'ecs_service', 'lambda_fn') AND n.arn IS NOT NULL "
    "ORDER BY w.workload_id, n.node_id"
)
# What the report recommends for each workload (moves and other options).
REPORT_RECOMMENDED = text(
    "SELECT workload_id, move_id, '' AS option_id, saving_p10, saving_p50, saving_p90 "
    "FROM map_move_eval WHERE report_id = :r AND status = 'recommended' "
    "AND saving_p50 IS NOT NULL UNION ALL "
    "SELECT workload_id, NULL, option_id, saving_p10, saving_p50, saving_p90 "
    "FROM map_option_eval WHERE report_id = :r AND status = 'recommended' "
    "AND saving_p50 IS NOT NULL ORDER BY 1, 5 DESC, 2, 3"
)
INSERT_JUDGE = text(
    "INSERT INTO map_judge_run (id, tenant_id, connection_id, kind, run_at, options_version, "
    "results) VALUES (:id, :t, :c, :kind, :at, :v, CAST(:results AS jsonb))"
)
# #180 re-review 2: replacement, not absence. For each instance node, the latest first billed
# day since the year's start among the resources the snapshot maps to it (the PRICE_CHECK_SQL
# join): an instance first billed during or after a month was launched or replaced then.
# Round 4 N1: no upper limit, as a mapped resource has bill rows in the snapshot's period; one
# first billed after the year (the judge ran late and it replaced another since) is a
# replacement, and NULL (no row since the year's start, for any of the node's resources) is
# one too, never "stopped".
FIRST_BILLED = text(
    "SELECT c.node_id, CASE WHEN count(f.first) = count(*) THEN max(f.first) END AS first "
    "FROM (SELECT DISTINCT node_id, resource_id, "
    "account_id FROM map_cost WHERE snapshot_id = :snapshot AND bucket = 'node' "
    "AND source = 'bill' AND resource_id IS NOT NULL AND node_id = ANY(:nodes)) c "
    "LEFT JOIN LATERAL (SELECT min(d.usage_date) AS first FROM cost_resource_daily d "
    "WHERE d.resource_id = c.resource_id AND d.provider_account_id = c.account_id "
    "AND d.tenant_id = :tenant AND d.connection_id = :connection "
    "AND d.usage_date >= :start) f ON true "
    "GROUP BY c.node_id ORDER BY c.node_id"
)
#: Node kinds whose resources come and go under a workload (an Auto Scaling group's or an
#: instance set's instances): replaced, not just stopped.
REPLACED = frozenset({"ec2_instance"})
# #180 re-review 1 (decided 22 Dec 2026, ADR-024 §8): an allow-list. The billed side reads
# months 10-12 through today's snapshot's (node, resource id) mapping, so a month is compared
# only when every node the snapshot maps bill lines to is of a kind whose bill id is stable
# and passes its kind's check. The AWS CUR data dictionary names "an Amazon EC2 compute
# instance" as a ``line_item_resource_id`` (https://docs.aws.amazon.com/cur/latest/userguide/
# table-dictionary-cur2-line-item.html, read 22 Dec 2026). A Lambda function's lines carry its
# ARN, qualified or not (costjoin rule 1), so its check is that no line of the month is under
# an id of the function the snapshot doesn't map. RDS is left out (blue/green swaps the
# instance); ECS services are billed under task ARNs (costjoin rule 4) that change with every
# deployment and scale-out.
STABLE_IDS = frozenset({"ec2_instance", "lambda"})
#: Mapped kinds whose lines the gate never compares (gate.py: "EBS volumes of any type, IOPS
#: and throughput ... never counts"): they can't change the billed side.
UNGATED_KINDS = frozenset({"ebs_volume"})
#: Why a mapped kind off the allow-list makes a month not comparable (copy.BACKTEST_MONTH_REASON).
UNSTABLE_REASON: Mapping[str, str] = {"ecs_service": "ecs_tasks"}
UNMAPPED_IDS = "ids_not_checked"
# #180 round 4 N4: an Auto Scaling group's billed instances, from its stored hourly Maximum
# of the one-minute group metrics. The EC2 Auto Scaling user guide (CloudWatch metrics for
# Amazon EC2 Auto Scaling, https://docs.aws.amazon.com/autoscaling/ec2/userguide/
# ec2-auto-scaling-metrics.html, read 22 Dec 2026): GroupInServiceInstances "does not include
# instances that are pending or terminating"; GroupTotalInstances "identifies the number of
# instances that are in service, pending, and terminating"; GroupStandbyInstances counts those
# "in a Standby state ... still running but are not actively in service";
# GroupAndWarmPoolTotalCapacity "includes instances that are running, stopped, pending,
# terminating, or in service", reported for groups "that have a warm pool". All are "Reported
# if metrics collection is enabled" (a read of the group, no new permission).
# Judges follow-up C: each hour takes the warm pool's capacity when its series has a point
# (whatever the group's settings say now: a pool removed since still counts), the larger of
# it and the group's own counts; an hour the warm pool series doesn't cover was never read,
# so the month is not comparable. The capacity is in capacity units (the user guide: "The
# total capacity of the Auto Scaling group and warm pool combined"), so a weighted
# mixed-instances group's month with a point of it is not comparable either.
GROUP_TOTAL = ("GroupTotalInstances", "GroupStandbyInstances")
WARM_POOL_CAPACITY = "GroupAndWarmPoolTotalCapacity"
# The nodes of a workload the snapshot maps bill lines to, with their kinds.
MAPPED_NODES = text(
    "SELECT DISTINCT c.node_id, n.kind FROM map_cost c JOIN map_node n "
    "ON n.snapshot_id = c.snapshot_id AND n.node_id = c.node_id WHERE c.snapshot_id = :snapshot "
    "AND c.bucket = 'node' AND c.source = 'bill' AND c.resource_id IS NOT NULL "
    "AND c.node_id = ANY(:nodes) ORDER BY c.node_id"
)
# Round 4 N8: the workload's instances and functions the snapshot maps no bill line to, whose
# own id (or a qualified function ARN) has lines in the month: billed outside the lines read.
# Judges follow-up B: split by kind so each probe is an index read. An instance's lines are
# under its id exactly (cost_resource_daily_resource_idx, 0024). A function's are under its
# ARN or ``<arn>:<qualifier>``: equality, plus the byte-wise range ``<arn>:`` .. ``<arn>;``
# (``;`` follows ``:``) on cost_resource_daily_resource_pattern_idx (0070). Plain ``>=``/``<``
# would compare in the database's collation, where that range is not the prefix.
# The bounds are computed in a MATERIALIZED CTE, outside the RLS-protected scan: PostgreSQL
# 16.16 (CVE-2026-116327) treats a leaky function such as ``||`` applied to a Param as leaky,
# so ``resource_id ~>=~ (f.rid || ':')`` could only be a Filter under row-level security,
# reading every line of the account. A bare Param stays an index condition.
BILLED_UNMAPPED_EC2 = text(
    "SELECT f.node_id FROM unnest(CAST(:nodes AS text[]), CAST(:ids AS text[]), "
    "CAST(:accounts AS text[])) AS f(node_id, rid, account) WHERE EXISTS (SELECT 1 "
    "FROM cost_resource_daily d WHERE d.tenant_id = :tenant "
    "AND d.provider_account_id = f.account AND d.resource_id = f.rid "
    "AND d.usage_date BETWEEN :start AND :through AND d.connection_id = :connection) "
    "ORDER BY f.node_id"
)
BILLED_UNMAPPED_LAMBDA = text(
    "WITH f AS MATERIALIZED (SELECT node_id, rid, account, rid || ':' AS lo, rid || ';' AS hi "
    "FROM unnest(CAST(:nodes AS text[]), CAST(:ids AS text[]), CAST(:accounts AS text[])) "
    "AS u(node_id, rid, account)) SELECT f.node_id FROM f CROSS JOIN LATERAL ("
    "(SELECT 1 FROM cost_resource_daily d WHERE d.tenant_id = :tenant "
    "AND d.provider_account_id = f.account AND d.resource_id = f.rid "
    "AND d.usage_date BETWEEN :start AND :through AND d.connection_id = :connection LIMIT 1) "
    "UNION ALL (SELECT 1 FROM cost_resource_daily d WHERE d.tenant_id = :tenant "
    "AND d.provider_account_id = f.account AND d.resource_id ~>=~ f.lo "
    "AND d.resource_id ~<~ f.hi "
    "AND d.usage_date BETWEEN :start AND :through AND d.connection_id = :connection LIMIT 1) "
    "LIMIT 1) AS hit ORDER BY f.node_id"
)
# The functions billed in a month under an id (the ARN or a qualified ARN, costjoin rule 1)
# that the snapshot maps to no node: those lines are not in the month's priced lines. Each
# function is probed in its own account (follow-up B), by equality and the byte-wise range.
LAMBDA_UNMAPPED = text(
    "WITH f AS MATERIALIZED (SELECT node_id, arn, account, arn || ':' AS lo, arn || ';' AS hi "
    "FROM unnest(CAST(:nodes AS text[]), CAST(:arns AS text[]), CAST(:accounts AS text[])) "
    "AS u(node_id, arn, account)) SELECT DISTINCT f.node_id FROM f CROSS JOIN LATERAL ("
    "SELECT d.resource_id, d.provider_account_id FROM cost_resource_daily d "
    "WHERE d.tenant_id = :tenant AND d.provider_account_id = f.account "
    "AND d.resource_id = f.arn "
    "AND d.usage_date BETWEEN :start AND :through AND d.connection_id = :connection "
    "UNION ALL SELECT d.resource_id, d.provider_account_id FROM cost_resource_daily d "
    "WHERE d.tenant_id = :tenant AND d.provider_account_id = f.account "
    "AND d.resource_id ~>=~ f.lo AND d.resource_id ~<~ f.hi "
    "AND d.usage_date BETWEEN :start AND :through AND d.connection_id = :connection) AS l "
    "WHERE NOT EXISTS (SELECT 1 FROM map_cost c WHERE c.snapshot_id = :snapshot "
    "AND c.bucket = 'node' AND c.source = 'bill' AND c.resource_id = l.resource_id "
    "AND c.account_id = l.provider_account_id) ORDER BY f.node_id"
)
# The months whose profile plan left the back-test's group counts out for the
# read limit (profile_jobs.MARK_COUNTS_SKIPPED).
COUNTS_SKIPPED = text(
    "SELECT month FROM map_cw_budget WHERE connection_id = :c AND counts_skipped ORDER BY month"
)
#: A month without a bill line for the gated drivers is not billed, not "couldn't price".
NOT_BILLED = frozenset({"no_bill_lines", "no_priced_lines"})
# The application is still confirmed and its report's snapshot still there (review M1).
GROUP_LIVE = text(
    "SELECT 1 FROM map_group g JOIN map_snapshot s ON s.id = :s AND s.connection_id = "
    "g.connection_id WHERE g.id = :g AND g.status = 'confirmed'"
)
# #180 review M2: only the kinds this job writes; ``roundtrip`` rows are Task 39's.
TRIM_JUDGE = text(
    "DELETE FROM map_judge_run WHERE connection_id = :c AND run_at < :before "
    "AND kind IN ('present', 'backtest', 'compute_optimizer')"
)
# The workspace's rows of every connection, judged or not any more (the monthly tick).
TRIM_JUDGE_TENANT = text(
    "DELETE FROM map_judge_run WHERE tenant_id = :t AND run_at < :before "
    "AND kind IN ('present', 'backtest', 'compute_optimizer')"
)
JUDGE_TENANTS = text("SELECT DISTINCT tenant_id FROM cloud_connection ORDER BY tenant_id")

_ENROLMENT_RANK = {"Active": 0, "Pending": 1, "Inactive": 2, "Failed": 3, "unknown": 4}
NOT_OPTED_IN = frozenset({"Inactive", "Pending", "Failed"})


@dataclass(frozen=True)
class Recommended:
    """A report row recommending a change (``judges.OptionEvalLike``; a move has ``move_id``)."""

    move_id: str | None
    option_id: str
    saving: Range | None
    status: str = "recommended"


@dataclass(frozen=True)
class CoTarget:
    workload_id: str
    arn: str
    account_id: str
    region: str
    ours: Recommended | None
    facts: CoFacts
    #: The workload's other recommended items (round 4 N3), after ``ours``.
    also: tuple[Recommended, ...] = ()


@dataclass(frozen=True)
class SeriesFacts:
    """Judge (c)'s facts from a workload's stored hourly series (#180 review I3)."""

    #: The highest hourly mean CPU (%) over our 28 days, by ``InstanceId`` ("" for a series of
    #: the whole workload: an Auto Scaling group's or an ECS service's).
    cpu_max: dict[str, float]
    #: Mean demand of the last 14 days over the mean of our 28 (None: too little demand data).
    window_change: float | None


#: Each half of the window must have at least this share of its hours to compare means.
WINDOW_MIN_SHARE = 0.5


def series_facts(
    stored: Mapping[SeriesKey, Series], now: datetime, known: Known | None = None
) -> SeriesFacts:
    """Our side of the ``sampling`` and ``lookback`` checks, over the 28 days before ``now``'s
    hour (``judges.OUR_WINDOW_DAYS``; Compute Optimizer's default window is the last 14).
    ``known``: what the map adds to the series (``features.Known``)."""
    end = datetime.fromtimestamp(int(now.timestamp()) // HOUR_S * HOUR_S, UTC)
    lo = end - timedelta(days=OUR_WINDOW_DAYS)
    frame = Frame(lo, end, lo, ZoneInfo("UTC"))
    items = parsed(stored, HOUR_S, known)
    cpu: dict[str, float] = {}
    for p in cpu_parts(items):
        values = [v for v in hourly([p], frame, how=max) if v is not None]
        if values:
            key = p.key.dimensions.get("InstanceId", "")
            cpu[key] = max(cpu.get(key, values[0]), max(values))
    change = None
    parts = demand_parts(items)
    if parts:
        # YEAR-DEMAND: a door newer than our 28 days is unknown before it is known to exist.
        r = hourly(parts, frame)
        half = len(r) // 2
        whole = [v for v in r if v is not None]
        recent = [v for v in r[half:] if v is not None]
        enough = len(whole) >= WINDOW_MIN_SHARE * len(r) and len(recent) >= WINDOW_MIN_SHARE * (
            len(r) - half
        )
        if enough and sum(whole) > 0:
            change = (sum(recent) / len(recent)) / (sum(whole) / len(whole))
    return SeriesFacts(cpu, change)


def with_facts(targets: Sequence[CoTarget], facts: Mapping[str, SeriesFacts]) -> list[CoTarget]:
    """The targets with our hourly CPU maximum (the instance's own series, else the
    workload's) and window change filled in; a workload without facts keeps None (unchecked)."""
    out = []
    for t in targets:
        got = facts.get(t.workload_id)
        if got is None:
            out.append(t)
            continue
        instance = t.arn.rsplit("instance/", 1)[1] if ":instance/" in t.arn else None
        cpu = got.cpu_max.get(instance) if instance else None
        if cpu is None:
            cpu = got.cpu_max.get("")
        out.append(
            replace(t, facts=replace(t.facts, hourly_cpu_max=cpu, window_change=got.window_change))
        )
    return out


def gate_of(raw: Any) -> GateResult:
    """A stored gate (``gate_json``); anything else is not judged (no report, or malformed)."""
    none = GateResult("not_judged", None, Decimal(0), "no_report")
    if not isinstance(raw, Mapping) or raw.get("status") not in ("pass", "fail", "not_judged"):
        return none
    try:
        eps = None if raw.get("eps") is None else Decimal(str(raw["eps"]))
        coverage = Decimal(str(raw.get("coverage") or 0))
    except (ArithmeticError, ValueError):
        return none
    return GateResult(raw["status"], eps, coverage, raw.get("reason_key"))


def effort_reports(rows: Iterable[Any], moves: MoveCatalogue) -> list[dict[str, Any]]:
    out = []
    for r in rows:
        move = moves.moves.get(r.move_id)
        estimate = None
        if move is not None and move.effort_days is not None:
            estimate = [str(x) for x in move.effort_days]
        out.append(
            {
                "move_id": r.move_id,
                "actual_days": str(Decimal(r.actual_engineer_days).quantize(Decimal("0.01"))),
                "estimate": estimate,
            }
        )
    return out


def year_months(now: datetime) -> tuple[datetime, tuple[int, ...]]:
    """The 12 whole UTC months before ``now``'s month: their start and hours each."""
    first = datetime(now.year, now.month, 1, tzinfo=UTC)
    starts = []
    y, m = first.year, first.month
    for _ in range(12 + 1):
        starts.append(datetime(y, m, 1, tzinfo=UTC))
        y, m = (y, m - 1) if m > 1 else (y - 1, 12)
    starts.reverse()
    hours = tuple(int((b - a).total_seconds() // HOUR_S) for a, b in pairwise(starts))
    return starts[0], hours


def year_demand(
    stored: Mapping[Any, Series], start: datetime, hours: int, known: Known | None = None
) -> list[float | None] | None:
    """The hourly demand over ``hours`` from ``start``, or None when it doesn't reach back to
    ``start`` on a real point, or the stored series don't reach on to the end (missing history
    is never zero traffic).

    A stored series starts at its read's start, a year back, whether or not the door existed
    then (no creation time is kept): the check is where the demand's resource is known to
    exist (``features.first_hour``, the rule the report's series uses: the first point of any
    stored series of the same load balancer, target group or queue), not the series' start. So
    a load balancer first reported 5 months into the year is "not enough history", not 5
    months of no requests (YEAR-DEMAND), while a door whose target group's healthy hosts were
    read from the year's start is read as quiet until its first request (review round 1 S2).
    A door with no point and nothing else of it stored in the whole year is "not enough
    history" too (N1): nothing shows it was there. An older and a newer target group start at
    the older; quiet hours inside the series stay zero. With ``known`` (``features.Known``), a
    load balancer the map shows serves only the door's target group reads for the group before
    the group's first point (DEMAND-TG-SWAP), and a queue, service or API created during the
    year is not enough history (DEMAND-RECREATE)."""
    parts = demand_parts(parsed(stored, HOUR_S, known))
    first = first_hour(parts)
    end = start + timedelta(hours=hours)
    if first is None or first > start or max(p.series.end for p in parts) < end:
        return None
    return list(hourly(parts, Frame(start, end, start, ZoneInfo("UTC"))))


def _band(calib: Calibration | None) -> tuple[Calibration | None, ...]:
    if calib is None:
        return (None,)
    se = calib.se_b_hac if calib.se_b_hac is not None else calib.se_b
    return (
        replace(calib, b=max(calib.b - Z_90 * se, 0.0)),
        calib,
        replace(calib, b=calib.b + Z_90 * se),
    )


@dataclass(frozen=True)
class _BacktestInput:
    """What one workload's back-test reads under the group lock (review M1): nothing after it."""

    ctx: DeployContext
    stored: dict[SeriesKey, Series]
    #: The bill lines of months 7-12, by month number.
    lines: dict[int, list[PricedLine]]
    #: The nodes the snapshot maps bill lines to, with their kinds (#180 re-review 1).
    mapped: dict[str, str] = field(default_factory=dict)
    #: Months 10-12: the functions billed that month under an id the snapshot doesn't map.
    unmapped: dict[int, frozenset[str]] = field(default_factory=dict)
    #: Each mapped instance's first billed day since the year's start (re-review 2). None: no
    #: bill since then although the snapshot maps it, so it arrived after (round 4 N1).
    first_billed: dict[str, date | None] = field(default_factory=dict)
    #: The last day the bill is complete (``costs.cost_period``; re-review 3). None: unknown.
    complete_through: date | None = None
    #: The last day of the report snapshot's cost period: the map the lines are read through
    #: knows nothing after it (round 4 N2). None: unknown.
    map_through: date | None = None
    #: The Auto Scaling group's settings show a warm pool now; None: they weren't read (round 4
    #: N4, follow-up C).
    warm_pool: bool | None = False
    #: The Auto Scaling group's instance types carry weights other than 1 (capacity units are
    #: not instances); None: its settings weren't read (follow-up C).
    weighted: bool | None = False
    #: Month starts whose profile plan left the group counts out for the read limit (fix
    #: round 1).
    counts_skipped: frozenset[date] = frozenset()
    #: Mapped functions the map has no ARN for: they can't be checked (round 4 N7).
    no_arn: frozenset[str] = frozenset()
    #: Months 10-12: the workload's instances and functions with no mapped bill line whose own
    #: id was billed that month (round 4 N8).
    unmapped_billed: dict[int, frozenset[str]] = field(default_factory=dict)
    #: What the map adds to ``stored`` (``features.Known``: creation times, a load balancer
    #: serving one target group); empty reads the series as before.
    known: Known = field(default_factory=Known)


def month_bounds(start: datetime, months: Sequence[int]) -> list[datetime]:
    """The 13 month starts of the back-test year (the last is the end of month 12)."""
    bounds = [start]
    for h in months:
        bounds.append(bounds[-1] + timedelta(hours=h))
    return bounds


def _modelled(ctx: DeployContext) -> bool:
    present = ctx.present
    return isinstance(present, OptionConfig) and present.option_id in ctx.catalogue.options


async def _backtest_read(
    db: AsyncSession,
    tenant_id: uuid.UUID,
    read: _Read,
    ctx: DeployContext,
    bounds: Sequence[datetime],
    now: datetime,
) -> _BacktestInput:
    """The workload's stored series and its bill lines of months 7-12, in the caller's scoped
    transaction (which holds the group lock)."""
    w = ctx.workload
    qs = profile_jobs.plan_queries([w], read.nodes, now=now, tiers=frozenset({"H"}))
    # Every workload's series are read: judge (c)'s facts come from them too (#180 review I3).
    stored = await profile_jobs._stored(db, read.connection_id, [q.metric_key for q in qs])
    known = profile_jobs.map_facts(w, read.nodes, qs, read.elb_read)
    if not _modelled(ctx):
        return _BacktestInput(ctx, stored, {}, known=known)
    mapped = {
        r.node_id: r.kind
        for r in await db.execute(
            MAPPED_NODES, {"snapshot": read.snapshot_id, "nodes": list(w.node_ids)}
        )
    }
    functions, no_arn = _functions(mapped, read.nodes)
    # Round 4 N8: the workload's own instances and functions the snapshot maps nothing to.
    outside = {
        n: (rid, node.account_id)
        for n in w.node_ids
        if n not in mapped
        and (node := read.nodes.get(n)) is not None
        and node.kind in STABLE_IDS
        and (rid := _function_arn(node) if node.kind == "lambda" else node.native_id)
    }
    unmapped_billed: dict[int, frozenset[str]] = {}
    lines: dict[int, list[PricedLine]] = {}
    unmapped: dict[int, frozenset[str]] = {}
    first_billed: dict[str, date | None] = {}
    replaceable = [n for n, kind in mapped.items() if kind in REPLACED]
    if replaceable:
        got = await db.execute(
            FIRST_BILLED,
            {
                "snapshot": read.snapshot_id,
                "nodes": replaceable,
                "tenant": tenant_id,
                "connection": read.connection_id,
                "start": bounds[0].date(),
            },
        )
        first_billed = {r.node_id: r.first for r in got}
    for m in range(7, 13):
        span = {"start": bounds[m - 1].date(), "through": (bounds[m] - timedelta(days=1)).date()}
        lines[m] = await priced_lines(
            db,
            tenant_id=tenant_id,
            connection_id=read.connection_id,
            snapshot_id=read.snapshot_id,
            nodes=w.node_ids,
            **span,
        )
        if outside and m >= 10:
            billed: set[str] = set()
            for sql, kind in (
                (BILLED_UNMAPPED_EC2, "ec2_instance"),
                (BILLED_UNMAPPED_LAMBDA, "lambda"),
            ):
                of_kind = {n: v for n, v in outside.items() if read.nodes[n].kind == kind}
                if not of_kind:
                    continue
                got = await db.execute(
                    sql,
                    {
                        "nodes": list(of_kind),
                        "ids": [rid for rid, _ in of_kind.values()],
                        "accounts": [str(a).strip() for _, a in of_kind.values()],
                        "tenant": tenant_id,
                        "connection": read.connection_id,
                        **span,
                    },
                )
                billed |= {r.node_id for r in got}
            unmapped_billed[m] = frozenset(billed)
        if functions and m >= 10:
            got = await db.execute(
                LAMBDA_UNMAPPED,
                {
                    "nodes": list(functions),
                    "arns": list(functions.values()),
                    "accounts": [str(read.nodes[n].account_id).strip() for n in functions],
                    "snapshot": read.snapshot_id,
                    "tenant": tenant_id,
                    "connection": read.connection_id,
                    **span,
                },
            )
            unmapped[m] = frozenset(r.node_id for r in got)
    # #180 re-review 3: the newest bill day is still filling; the report's cost period ends
    # the day before it.
    period = await costs.cost_period(db, read.connection_id)
    return _BacktestInput(
        ctx,
        stored,
        lines,
        mapped,
        unmapped,
        first_billed,
        complete_through=None if period is None else period.through,
        map_through=read.period[1],
        warm_pool=_warm_pool(read, w),
        weighted=_weighted(read, w),
        counts_skipped=frozenset(
            r.month for r in await db.execute(COUNTS_SKIPPED, {"c": read.connection_id})
        ),
        no_arn=no_arn,
        unmapped_billed=unmapped_billed,
        known=known,
    )


def _functions(
    mapped: Mapping[str, str], nodes: Mapping[str, MapNodeRecord]
) -> tuple[dict[str, str], frozenset[str]]:
    """The mapped functions' unqualified ARNs, and the mapped functions without one (round 4
    N7: those can't be checked, so their months are not compared)."""
    found: dict[str, str] = {}
    missing: set[str] = set()
    for n, kind in mapped.items():
        if kind != "lambda":
            continue
        arn = _function_arn(nodes.get(n))
        if arn is None:
            missing.add(n)
        else:
            found[n] = arn
    return found, frozenset(missing)


def _function_arn(node: MapNodeRecord | None) -> str | None:
    """A Lambda node's unqualified function ARN, or None when the map has none."""
    if node is None:
        return None
    for arn in (node.arn, node.native_id):
        if arn and arn.startswith("arn:") and ":function:" in arn:
            return function_arn(arn)
    return None


def _group_instances_max(
    stored: Mapping[SeriesKey, Series],
    start: datetime,
    end: datetime,
    weighted: bool | None,
    warm_pool: bool | None = False,
) -> float | None:
    """The most instances the Auto Scaling group had in any hour of ``start``..``end`` (round 4
    N4, follow-up C), or None when that can't be known: per hour the warm pool's capacity when
    it has a point (with the group's own counts, the larger), else GroupTotalInstances plus
    GroupStandbyInstances; an hour with neither, or outside the stored warm pool series (never
    read), is unknown, and so is a weighted (or unread) group with any warm pool point. A group
    whose settings show a pool now (or weren't read) with no warm pool point in the span is
    unknown too: its pool may be there with that metric not collected (metrics collection can
    be enabled metric by metric)."""
    warm = _hourly_points(stored, WARM_POOL_CAPACITY, start, end)
    if warm is None:
        return None
    if warm_pool is not False and all(v is None for v in warm):
        return None
    if weighted is not False and any(v is not None for v in warm):
        return None
    counts = [_hourly_points(stored, metric, start, end) for metric in GROUP_TOTAL]
    top: float | None = None
    for h, pool in enumerate(warm):
        own = [c[h] if c is not None else None for c in counts]
        group = None if any(v is None for v in own) else sum(v for v in own if v is not None)
        if pool is None and group is None:
            return None
        hour = max(v for v in (pool, group) if v is not None)
        top = hour if top is None else max(top, hour)
    return top


def _counts_unread(inp: _BacktestInput, start: datetime, end: datetime) -> bool:
    """A group count was never read for some hour of ``start``..``end`` (its stored series
    doesn't cover it) in a month whose profile plan left the counts out for the read limit.
    A count read but not published (group metrics off) covers its hours: not this."""
    if start.date() not in inp.counts_skipped:
        return False
    return any(
        _hourly_points(inp.stored, metric, start, end) is None
        for metric in (*GROUP_TOTAL, WARM_POOL_CAPACITY)
    )


def _hourly_points(
    stored: Mapping[SeriesKey, Series], metric: str, start: datetime, end: datetime
) -> list[float | None] | None:
    """``metric``'s stored hourly ``Maximum`` over ``start``..``end`` (None where CloudWatch had
    no point), or None when its series doesn't cover every hour (they weren't read)."""
    for (key, period), series in stored.items():
        if period != HOUR_S:
            continue
        parsed_key = parse_key(key)
        if parsed_key.metric != metric or parsed_key.stat != "Maximum":
            continue
        lo = int((start - series.start).total_seconds() // HOUR_S)
        hi = int((end - series.start).total_seconds() // HOUR_S)
        if lo < 0 or hi > len(series.values) or hi <= lo:
            return None
        return [None if v is None else float(v) for v in series.values[lo:hi]]
    return None


def _warm_pool(read: _Read, w: Workload) -> bool | None:
    """The group's settings show a warm pool now (its ``asg`` scaling row's
    ``WarmPoolConfiguration``); None when that row wasn't read."""
    for r in read.scaling:
        if r.node_id == w.primary_node and r.source == "asg" and r.coverage == "ok":
            return bool((r.config or {}).get("WarmPoolConfiguration"))
    return None


def _weighted(read: _Read, w: Workload) -> bool | None:
    """The group's instance types carry a ``WeightedCapacity`` other than 1 (its ``asg`` scaling
    row's ``MixedInstancesPolicy``); None when that row wasn't read."""
    for r in read.scaling:
        if r.node_id != w.primary_node or r.source != "asg" or r.coverage != "ok":
            continue
        policy = (r.config or {}).get("MixedInstancesPolicy") or {}
        overrides = (policy.get("LaunchTemplate") or {}).get("Overrides") or []
        return any(
            o.get("WeightedCapacity") not in (None, "1", 1)
            for o in overrides
            if isinstance(o, dict)
        )
    return None


def _month_not_comparable(inp: _BacktestInput, m: int, bounds: Sequence[datetime]) -> str | None:
    """Why month ``m``'s bill can't be compared with the model (#180 re-review 1), or None.

    Every node the snapshot maps bill lines to must be on the allow-list (``STABLE_IDS``) or
    never gated (``UNGATED_KINDS``); a function must have no line under an id the snapshot
    doesn't map; an Auto Scaling group's instances in any state (``GROUP_TOTAL``, and the
    warm pool's capacity where it has a point; round 4 N4, follow-up C) must never pass the
    instances mapped
    (one that scaled in before the snapshot is invisible); and no instance may have
    been first billed during or after the month, or not since the year began (launched or
    replaced then; re-review 2, round 4 N1). An
    instance billed on only some days (a stop/start schedule) is the same instance.

    First of all, the month's bill must be complete (re-review 3): its last day on or before
    the last complete bill day (``costs.cost_period``: the newest day is still filling). The
    job runs on the 1st at 06:00, so month 12 is usually left out and the error is scored on
    months 10 and 11. Then the map must be as new as the month: the snapshot's cost period
    ends on or after its last day (round 4 N2)."""
    last_day = (bounds[m] - timedelta(days=1)).date()
    if inp.complete_through is None:
        return "no_complete_bill"  # round 4 N9: no bill at all, not a month still filling
    if last_day > inp.complete_through:
        return "bill_incomplete"
    # Round 4 N2: a snapshot older than the month can't see a replacement made after its cost
    # period (the newest costed snapshot has no age limit).
    if inp.map_through is None or inp.map_through < last_day:
        return "map_older"
    for kind in (k for _, k in sorted(inp.mapped.items())):
        if kind not in STABLE_IDS and kind not in UNGATED_KINDS:
            return UNSTABLE_REASON.get(kind, UNMAPPED_IDS)
    if inp.unmapped_billed.get(m):
        # Round 4 N8: billed outside the lines read, while the present model prices the
        # whole workload (its capacity, not its mapped lines).
        return "lines_not_mapped"
    if inp.no_arn & inp.mapped.keys():
        return UNMAPPED_IDS  # round 4 N7: a function we can't check
    if inp.unmapped.get(m, frozenset()) & inp.mapped.keys():
        return "function_ids_changed"
    if inp.ctx.workload.kind == "asg":
        seen = sum(1 for k in inp.mapped.values() if k == "ec2_instance")
        top = _group_instances_max(
            inp.stored, bounds[m - 1], bounds[m], inp.weighted, inp.warm_pool
        )
        if top is None and _counts_unread(inp, bounds[m - 1], bounds[m]):
            return "counts_over_limit"  # not read because of the read limit
        if top is None or top > seen:
            return "instances_unseen"
    month_start = bounds[m - 1].date()
    arrived = any(first is None or first >= month_start for first in inp.first_billed.values())
    return "instances_changed" if arrived else None


def _backtest_compute(
    inp: _BacktestInput, start: datetime, months: Sequence[int]
) -> dict[str, Any]:
    """One workload's back-test from what was read (pure CPU work, no database)."""
    ctx = inp.ctx
    w, present = ctx.workload, ctx.present
    head: dict[str, Any] = {"workload_id": w.workload_id}
    if not _modelled(ctx):
        return {**head, "status": "not_modelled"}
    assert isinstance(present, OptionConfig)  # _modelled
    option = ctx.catalogue.options[present.option_id]
    series_h = year_demand(inp.stored, start, sum(months), inp.known)
    if series_h is None:
        return {**head, "status": "not_enough_history"}
    bounds = month_bounds(start, months)
    # The model is the present as the report would have seen it at the end of month 9: its
    # calibration fitted from the stored series up to that hour only.
    calib = (
        calibration_for(w, inp.stored, ctx.static, now=bounds[9], known=inp.known)
        if needs_calibration(present)
        else None
    )
    lines = inp.lines

    def judged(m: int, demand_h: Sequence[float | None], c: Calibration | None) -> WorkloadGate:
        at = bounds[m - 1]
        return judge_workload(
            w.workload_id,
            present,
            lines[m],
            option,
            c,
            demand_h,
            w.region,
            ctx.rates,
            start_how=at.weekday() * DAY_H + at.hour,
        )

    def model(m: int, demand_h: list[float | None]) -> Priced | None:
        # #180 review M4: the middle must price; an edge that can't leaves the month unbanded.
        values: list[Decimal | None] = []
        for c in _band(calib):
            g = judged(m, demand_h, c)
            sim = g.simulated_list_usd if g.status == "modeled" else None
            values.append(None if sim is None else quantise(sim))
        mid = values[len(values) // 2]
        if mid is None:
            return None
        edges = [v for i, v in enumerate(values) if i != len(values) // 2]
        if len(edges) != 2 or edges[0] is None or edges[1] is None:
            return Priced(mid, None)
        lo, hi = sorted((edges[0], edges[1]))
        return Priced(mid, None if lo == hi else (min(lo, mid), max(hi, mid)))

    billed: list[Decimal | None] = []
    comparable: list[bool] = []
    month_status: dict[str, str] = {}
    month_reasons: dict[str, str] = {}
    for m in range(10, 13):
        # #180 review I2 and re-review 1: the lines are mapped to nodes through today's
        # snapshot, so a month whose bill the snapshot can't fully see is not compared.
        why = _month_not_comparable(inp, m, bounds)
        comparable.append(why is None)
        if why is not None:
            billed.append(None)
            month_status[str(m)] = "not_comparable"
            month_reasons[str(m)] = why
            continue
        lo, hi = sum(months[: m - 1]), sum(months[:m])
        g = judged(m, series_h[lo:hi], calib)
        if g.status == "modeled" and g.billed_list_usd is not None:
            billed.append(quantise(g.billed_list_usd))
            month_status[str(m)] = "compared"
        elif g.reason_key in NOT_BILLED:
            billed.append(None)
            month_status[str(m)] = "not_billed"
        else:
            # #180 review I4: the month and its reason, for text that says what clears it.
            month_status[str(m)] = "couldnt_price"
            return {
                **head,
                "status": "couldnt_price",
                "month": m,
                "reason_key": g.reason_key,
                "months": month_status,
                "month_reasons": month_reasons,
            }
    # The report's chosen option is priced once the plan holds one (Task 25); until then the
    # option side is not reported.
    got = backtest(
        series_h,
        month_hours=months,
        fit=lambda _: (model, None),
        billed=billed,
        comparable=comparable,
    )
    out: dict[str, Any] = {
        **head,
        "status": got.status,
        "months": month_status,
        "month_reasons": month_reasons,
        "present_error": _text(got.present_error),
        "option_drift": _text(got.option_drift),
        "still_holds": got.still_holds,
        "band_coverage": _text(got.band_coverage),
        "months_billed": got.months_billed,
        "months_in_band": got.months_in_band,
        "months_banded": got.months_banded,
    }
    if got.status == "not_comparable":
        # The first month's reason, for text that says why (copy.BACKTEST_MONTH_REASON).
        out["reason_key"] = month_reasons[min(month_reasons)]
    return out


async def _backtest_group(
    db: AsyncSession,
    tenant_id: uuid.UUID,
    group_id: uuid.UUID,
    now: datetime,
    *,
    deadline: float | None = None,
    out: list[dict[str, Any]] | None = None,
    facts: dict[str, SeriesFacts] | None = None,
) -> list[dict[str, Any]]:
    """Review M1: the report's rows are read first (no lock), then, under the connection's group
    lock, the application and its snapshot are checked again and the series and bill lines are
    read in one short transaction; the lock goes with it, and the CPU work runs after.

    Every entry carries ``group_id`` (and ``workload_id``, #180 review M5). Results go into
    ``out`` as they are computed, so a deadline or a failure keeps what was done; workloads left
    at the deadline are ``timeout``. ``facts`` gets each workload's ``series_facts`` (judge (c))."""
    done: list[dict[str, Any]] = [] if out is None else out
    head = {"group_id": str(group_id)}
    try:
        read, got = await _assemble(db, tenant_id, group_id, now=now)
    except ReportNotReadyError:
        done.append({**head, "status": "not_ready"})
        return done
    start, months = year_months(now)
    bounds = month_bounds(start, months)
    async with db.begin():
        await scope(db, tenant_id=tenant_id)
        await build.lock_connection(db, read.connection_id)
        live = await db.execute(GROUP_LIVE, {"g": group_id, "s": read.snapshot_id})
        if live.first() is None:
            done.append({**head, "status": "not_ready"})
            return done
        inputs = [
            await _backtest_read(db, tenant_id, read, ctx, bounds, now) for ctx in got.contexts
        ]
    for i in inputs:
        if facts is not None:
            facts[i.ctx.workload.workload_id] = series_facts(i.stored, now, i.known)
    for i in inputs:
        if deadline is not None and _clock() >= deadline:
            wid = i.ctx.workload.workload_id
            done.append({**head, "workload_id": wid, "status": "timeout"})
            continue
        done.append({**head, **_backtest_compute(i, start, months)})
    return done


def recommended_by_workload(rows: Iterable[Any]) -> dict[str, list[Recommended]]:
    """Every recommended row of each workload, in the query's order (the largest likely saving
    first; #180 round 4 N3: judge (c) weighs them all, not only the top one)."""
    out: dict[str, list[Recommended]] = defaultdict(list)
    for r in rows:
        try:
            saving = Range(Decimal(r.saving_p10), Decimal(r.saving_p50), Decimal(r.saving_p90))
        except (TypeError, ValueError, ArithmeticError):
            saving = None
        out[r.workload_id].append(Recommended(r.move_id, r.option_id or "", saving))
    return dict(out)


async def _co_targets(
    db: AsyncSession, connection_id: uuid.UUID, apps: Sequence[Any]
) -> list[CoTarget]:
    out: list[CoTarget] = []
    for app in apps:
        if app.report_id is None:
            continue
        ours = recommended_by_workload(await db.execute(REPORT_RECOMMENDED, {"r": app.report_id}))
        rows = list(await db.execute(CO_TARGETS, {"s": app.snapshot_id, "g": app.id}))
        if not rows:
            continue
        memory = {
            r.workload_id: not r.gap
            for r in await db.execute(
                NO_MEMORY, {"c": connection_id, "w": sorted({r.workload_id for r in rows})}
            )
        }
        out.extend(co_targets_of(rows, ours, memory))
    return out


def co_targets_of(
    rows: Iterable[Any], ours: Mapping[str, Sequence[Recommended]], memory: Mapping[str, bool]
) -> list[CoTarget]:
    """One target per resource row: the workload's top recommended item, and the others in
    ``also`` (#180 round 4 N3)."""
    out: list[CoTarget] = []
    for r in rows:
        items = list(ours.get(r.workload_id, ()))
        out.append(
            CoTarget(
                workload_id=r.workload_id,
                arn=r.arn,
                account_id=str(r.account_id).strip(),
                region=r.region or HOME_REGION,
                ours=items[0] if items else None,
                facts=CoFacts(memory_read=memory.get(r.workload_id)),
                also=tuple(items[1:]),
            )
        )
    return out


def _raised_at(exc: BaseException) -> str:
    """The frame that raised ``exc``: its file name (no path) and line, never the message."""
    tb = exc.__traceback__
    if tb is None:
        return "unknown"
    while tb.tb_next is not None:
        tb = tb.tb_next
    return f"{os.path.basename(tb.tb_frame.f_code.co_filename)}:{tb.tb_lineno}"


def _co_internal_error(exc: BaseException) -> str:
    """Round 4 N6: an exception that is neither an AWS error nor a timeout is a bug of ours.
    Logged at error level with its class name and the raising frame (a message can carry
    response text, and the logs reach a public CI); returns the reason key."""
    log.error("costmap.judge.co_failed", error=type(exc).__name__, where=_raised_at(exc))
    return "internal_error"


async def _compute_optimizer(
    tenant_id: uuid.UUID,
    stack: str | None,
    external_id: str | None,
    accounts: Mapping[str, bool],
    targets: Sequence[CoTarget],
    *,
    deadline: float | None = None,
) -> dict[str, Any]:
    factory = get_session_factory()
    by_account: dict[str, dict[str, list[str]]] = defaultdict(lambda: defaultdict(list))
    for t in targets:
        if cw_reader.co_kind(t.arn) in cw_reader.CO_READABLE:
            by_account[t.account_id][t.region].append(t.arn)
    enrolment: dict[str, str] = {}
    #: #180 review I4: why each ``unknown`` account (and each Region that failed while another
    #: answered) could not be read, the keys of ``report.copy.CO_ACCOUNT_REASON``.
    unknown_reason: dict[str, str] = {}
    regions_unread: dict[str, dict[str, str]] = defaultdict(dict)
    recs: dict[str, CoRecommendation] = {}
    unread: set[str] = set()
    timed_out: set[str] = set()
    #: Round 4 N6: resources a bug of ours stopped us reading (not Compute Optimizer's answer).
    internal: set[str] = set()

    def late() -> bool:
        return deadline is not None and _clock() >= deadline

    for account in sorted(accounts):
        if not accounts[account] or external_id is None:
            enrolment[account] = "unknown"  # no resource role in this account
            unknown_reason[account] = "no_resource_access"
            continue
        if late():
            enrolment[account] = "unknown"
            unknown_reason[account] = "timeout"
            timed_out |= {arn for arns in by_account.get(account, {}).values() for arn in arns}
            continue
        try:
            session = factory.assume(
                aws.resource_role_arn(account, stack),
                external_id,
                aws.session_name(tenant_id, SESSION_JUDGE),
            )
        except (ClientError, BotoCoreError) as exc:
            log.warning("costmap.judge.assume_failed", code=cw_reader._code(exc))
            enrolment[account] = "unknown"
            unknown_reason[account] = "assume_failed"
            unread |= {arn for arns in by_account.get(account, {}).values() for arn in arns}
            continue
        except Exception as exc:  # #180 re-review 5: one account never costs the row
            enrolment[account] = "unknown"
            unknown_reason[account] = _co_internal_error(exc)
            internal |= {arn for arns in by_account.get(account, {}).values() for arn in arns}
            continue
        regions = by_account.get(account) or {HOME_REGION: []}
        answered: list[str] = []
        failed: dict[str, str] = {}
        for region, arns in sorted(regions.items()):
            if late():
                failed[region] = "timeout"
                timed_out |= set(arns)
                continue
            try:
                async with asyncio.timeout(CO_TIMEOUT_S):
                    got = await cw_reader.co_recommendations(session, region, arns)
            except TimeoutError:
                failed[region] = "timeout"
                timed_out |= set(arns)
                continue
            except Exception as exc:  # #180 re-review 5: one Region never costs the row
                failed[region] = _co_internal_error(exc)
                internal |= set(arns)
                continue
            if got.enrolment == "unknown":
                failed[region] = got.failure or "read_failed"
                unread |= set(arns)
                continue
            answered.append(got.enrolment)
            recs.update({r.arn: r for r in got.recommendations})
            unread |= set(got.unread)
        # Enrolment is the account's: the Regions that answered say it, a Region that failed
        # is listed apart. None answered: unknown, with the first failure's reason.
        if answered:
            enrolment[account] = max(answered, key=lambda e: _ENROLMENT_RANK[e])
            if failed:
                regions_unread[account] = failed
        else:
            enrolment[account] = "unknown"
            unknown_reason[account] = failed[min(failed)]
    compared = agree = 0
    by_reason: dict[str, int] = defaultdict(int)
    not_checkable: dict[str, int] = defaultdict(int)
    unread_by: dict[str, int] = defaultdict(int)
    workloads: set[str] = set()
    for t in targets:
        # #180 review M3: everything not compared is counted, once, with why.
        if not accounts.get(t.account_id) or external_id is None:
            unread_by["no_access"] += 1  # no resource role there (or not a connection account)
            continue
        if cw_reader.co_kind(t.arn) not in cw_reader.CO_READABLE:
            unread_by["kind_not_read"] += 1  # Auto Scaling, Lambda (ADR-024 §8) or not covered
            continue
        if enrolment.get(t.account_id) in NOT_OPTED_IN:
            continue  # counted by account (skipped_not_opted_in)
        if t.arn in timed_out:
            unread_by["timeout"] += 1
            continue
        if t.arn in internal:
            unread_by["internal_error"] += 1
            continue
        if t.arn in unread or enrolment.get(t.account_id) != "Active":
            unread_by["read_failed"] += 1
            continue
        compared += 1
        workloads.add(t.workload_id)
        rec = recs.get(t.arn)
        reason = compare_co(t.ours, rec, t.facts, also=t.also)
        if reason is None:
            agree += 1
        else:
            by_reason[reason] += 1
            # #180 review I3: a check that couldn't run is counted apart, never folded in.
            if rec is not None and reason in ("objective", "no_claim", "unexplained"):
                for check in unchecked(rec, t.facts):
                    not_checkable[check] += 1
    return {
        "schema": "co-1",
        "enrolment": enrolment,
        "compared": compared,
        "agree": agree,
        "by_reason": dict(sorted(by_reason.items())),
        "not_checkable": dict(sorted(not_checkable.items())),
        "skipped_not_opted_in": sum(1 for s in enrolment.values() if s in NOT_OPTED_IN),
        # Counted per resource: each instance of an instance set is one (Compute Optimizer
        # answers per instance); the workloads they belong to are counted apart.
        "compared_workloads": len(workloads),
        "unread": sum(unread_by.values()),
        "unread_by_reason": dict(sorted(unread_by.items())),
        "unknown_reason": dict(sorted(unknown_reason.items())),
        "regions_unread": {a: dict(sorted(r.items())) for a, r in sorted(regions_unread.items())},
    }


async def _save_judge(
    db: AsyncSession,
    tenant_id: uuid.UUID,
    connection_id: uuid.UUID,
    kind: str,
    results: Mapping[str, Any],
    at: datetime,
    cat: Catalogue,
) -> None:
    """One judge row in its own committed transaction; with ``present``, the trim."""
    async with db.begin():
        await scope(db, tenant_id=tenant_id)
        await db.execute(
            INSERT_JUDGE,
            {
                "id": uuid.uuid4(),
                "t": tenant_id,
                "c": connection_id,
                "kind": kind,
                "at": at,
                "v": cat.options_version,
                "results": json.dumps(results, sort_keys=True),
            },
        )
        if kind == "present":
            await db.execute(TRIM_JUDGE, {"c": connection_id, "before": at - JUDGE_KEEP})


async def _backtests(
    db: AsyncSession,
    tenant_id: uuid.UUID,
    apps: Sequence[Any],
    at: datetime,
    deadline: float,
    facts: dict[str, SeriesFacts] | None = None,
) -> list[dict[str, Any]]:
    """Each application's back-test until the deadline (#180 review I1). One application that
    fails is ``failed``, never the run: no exception text is stored or logged (the CI logs are
    public), and the applications already done are kept."""
    out: list[dict[str, Any]] = []
    for app in apps:
        head = {"group_id": str(app.id)}
        if app.report_id is None:
            out.append({**head, "status": "not_ready"})
            continue
        if _clock() >= deadline:
            out.append({**head, "status": "timeout"})
            continue
        try:
            await _backtest_group(
                db, tenant_id, app.id, at, deadline=deadline, out=out, facts=facts
            )
        except Exception as exc:  # one application never costs the others
            if db.in_transaction():
                await db.rollback()
            # The class name only: messages can carry app output and the logs reach a public
            # CI (#180 re-review 5).
            log.warning("costmap.judge.backtest_failed", error=type(exc).__name__)
            out.append({**head, "status": "failed"})
    return out


async def judge_run(
    tenant_id: uuid.UUID, connection_id: uuid.UUID, *, now: datetime | None = None
) -> str:
    """One connection's judges: ``skipped`` (off, or not an AWS connection) or ``judged``."""
    settings = get_settings()
    if not settings.costmap_deploy_judges or not settings.deploy_enabled(tenant_id):
        return "skipped"
    at = now or datetime.now(UTC)
    deadline = _clock() + JUDGE_DEADLINE_S
    moves = load_moves()
    cat = load_catalogue()
    async with get_sessionmaker()() as db:
        async with db.begin():
            await scope(db, tenant_id=tenant_id)
            await build.lock_connection(db, connection_id)
            conn = (await db.execute(JUDGE_CONNECTION, {"c": connection_id})).first()
            if conn is None:
                return "skipped"
            apps = list(await db.execute(APP_GATES, {"c": connection_id}))
            effort = effort_reports(await db.execute(DONE_EFFORT, {"c": connection_id}), moves)
            targets = await _co_targets(db, connection_id, apps)
            accounts = {
                str(r.provider_account_id).strip(): bool(r.resource_access)
                for r in await db.execute(profile_jobs.ACCESS, {"c": connection_id})
            }
        external_id = (
            get_encryptor().decrypt(bytes(conn.external_id_enc), tenant_id)
            if conn.external_id_enc is not None
            else None
        )
        a = judge_a([gate_of(app.gate) for app in apps])
        present = {
            "schema": "judge-a-1",
            "confirmed": a.confirmed,
            "judged": a.judged,
            "within": a.within,
            "status": a.status,
            "effort": effort,
        }
        # Judge (a) first, in its own transaction: nothing (b) or (c) does can lose it.
        await _save_judge(db, tenant_id, connection_id, "present", present, at, cat)
        facts: dict[str, SeriesFacts] = {}
        backtests = await _backtests(db, tenant_id, apps, at, deadline - CO_RESERVE_S, facts)
        backtest_row = {"schema": "backtest-1", "gates": False, "workloads": backtests}
        await _save_judge(db, tenant_id, connection_id, "backtest", backtest_row, at, cat)
        co = await _compute_optimizer(
            tenant_id,
            conn.stack_name,
            external_id,
            accounts,
            with_facts(targets, facts),
            deadline=deadline,
        )
        await _save_judge(db, tenant_id, connection_id, "compute_optimizer", co, at, cat)
    log.info("costmap.judge", connection_id=str(connection_id), status=a.status)
    return "judged"


@blueprint.task(name="costmap.judge", queue=QUEUE, retry=0)
async def judge(tenant_id: str, connection_id: str) -> str:
    return await judge_run(uuid.UUID(tenant_id), uuid.UUID(connection_id))


async def trim_judges(now: datetime) -> int:
    """#180 review M2: rows of the monthly judge older than 400 days go in every workspace with
    a connection, including connections no longer judged (map access off, judges off for the
    workspace, or the connection gone), one scoped transaction per workspace. A workspace whose
    trim fails is logged (class name only) and the others are still trimmed (re-review 5).
    Returns the workspaces trimmed."""
    done = 0
    async with get_sessionmaker()() as db:
        async with db.begin():
            await scheduler_scope(db)
            tenants = [r.tenant_id for r in await db.execute(JUDGE_TENANTS)]
        for tenant_id in tenants:
            try:
                async with db.begin():
                    await scope(db, tenant_id=tenant_id)
                    await db.execute(
                        TRIM_JUDGE_TENANT, {"t": tenant_id, "before": now - JUDGE_KEEP}
                    )
                done += 1
            except Exception as exc:  # one workspace never costs the others
                if db.in_transaction():
                    await db.rollback()
                log.warning("costmap.judge.trim_failed", error=type(exc).__name__)
    return done


@blueprint.periodic(cron="0 6 1 * *")
@blueprint.task(name="costmap.judge_month", queue=QUEUE, queueing_lock="costmap.judge_month")
async def judge_month(timestamp: int) -> int:
    """Monthly, the 1st at 06:00 UTC: queue the judges of every connection where they run, then
    trim old judge rows everywhere. The trim runs last and its failure is only logged, so it
    never stops the judges (#180 re-review 5)."""
    settings = get_settings()
    due: list[Any] = []
    if settings.costmap_deploy_judges:
        async with get_sessionmaker()() as db, db.begin():
            await scheduler_scope(db)
            rows = (await db.execute(JUDGE_CONNECTIONS, {"ok": list(USABLE)})).all()
        due = [(t, c) for t, c in rows if settings.deploy_enabled(t)]
    if due:
        from cloudoptics.platform import jobs

        for tenant_id, connection_id in due:
            await jobs.defer_once(
                jobs.get_job_app(),
                JUDGE_TASK,
                f"costmap-judge:{connection_id}",
                tenant_id=str(tenant_id),
                connection_id=str(connection_id),
            )
    try:
        await trim_judges(datetime.fromtimestamp(timestamp, UTC))
    except Exception as exc:  # the trim never costs the judges
        log.warning("costmap.judge.trim_failed", error=type(exc).__name__)
    return len(due)
