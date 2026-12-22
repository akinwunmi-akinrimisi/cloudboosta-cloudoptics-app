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
"""

from __future__ import annotations

import uuid
from collections import defaultdict
from collections.abc import Sequence
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

import procrastinate
import structlog
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from cloudoptics.costmap import price_source
from cloudoptics.costmap.deploy.gate import PricedLine
from cloudoptics.costmap.options.catalogue import load_catalogue, stale_entries
from cloudoptics.costmap.options.rates import SPOT_SERVICE, CouldntPrice, Rate, RateCard
from cloudoptics.costmap.options.schema import PLACEHOLDERS, Option, PriceRef
from cloudoptics.notifications.email import Email, get_mailer
from cloudoptics.platform.db import get_sessionmaker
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
    "SELECT c.node_id, d.usage_type, sum(d.usage_quantity) AS quantity, "
    "sum(d.list_cost_usd) AS list, count(d.list_cost_usd) AS listed, count(*) AS n "
    "FROM cost_resource_daily d "
    "JOIN (SELECT DISTINCT node_id, resource_id, account_id FROM map_cost "
    "WHERE snapshot_id = :snapshot AND bucket = 'node' AND source = 'bill' "
    "AND resource_id IS NOT NULL AND node_id = ANY(:nodes)) c "
    "ON c.resource_id = d.resource_id AND c.account_id = d.provider_account_id "
    "WHERE d.tenant_id = :tenant AND d.connection_id = :connection "
    "AND d.usage_date BETWEEN :start AND :through "
    "GROUP BY c.node_id, d.usage_type ORDER BY c.node_id, d.usage_type"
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
    placeholder is ``$variant`` (Spot is not in the Price List)."""
    refs = []
    for term in option.cost:
        ref = term.price_ref
        if ref is None or ref.service == SPOT_SERVICE:
            continue
        placeholders = {v for v in ref.filters.values() if v in PLACEHOLDERS}
        if placeholders <= {"$variant"}:
            refs.append(ref)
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
    to = _admins()
    if not to:
        log.warning("costmap.catalogue.no_admins", subject=subject)
        return
    body = "\n".join(lines)
    html = "<ul>" + "".join(f"<li>{_escape(line)}</li>" for line in lines) + "</ul>"
    await get_mailer().send(Email(to=to, subject=subject, text=body, html=html, tag=EMAIL_TAG))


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
        result = await price_source.refresh_prices(db, refs, fetch=fetch, now=run_at)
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
