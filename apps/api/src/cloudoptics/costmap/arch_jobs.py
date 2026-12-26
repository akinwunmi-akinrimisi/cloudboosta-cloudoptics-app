"""The architecture moves' Price List fetch (5b-MOVES PR A; ADR-023 §6, §9).

The moves route never calls AWS. A move whose price is not in our Price List copy reads "couldn't
check" and the route queues ``costmap.arch_prices`` once its transaction commits, with the
references it could not answer (``plan.ArchPlan.missing``: Price List filters and Regions only,
never a customer's resource name or id). The job, like the daily ``pricing.missing_refs``:

- runs only while ``costmap_moves`` is on (prices are public: no workspace list applies);
- keeps at most ``MAX_REFS`` references of the services the moves read, in Regions named like
  AWS Regions, still not cached and not looked for in the last ``MISS_RETRY_DAYS`` days;
- fetches them from **our** account (``price_source.refresh_prices``: the broker session, never
  a customer role), with no transaction open (ADR-029 §8);
- remembers a reference AWS lists nothing for (``aws_price_miss``): the move then says AWS lists
  no price, and the reference is not asked for again for a week.

A failed fetch is logged with the exception's type only and queued again for later
(``BACKOFF``: 15 minutes, an hour, four hours, then left; #233 review minor 7). The retry holds
the payload's queueing lock while it waits, so reading the page meanwhile queues nothing: the
Price List is not asked again on every read.
"""

from __future__ import annotations

import hashlib
import json
import re
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta

import procrastinate
import structlog
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from cloudoptics.costmap import price_source
from cloudoptics.costmap.arch.prices import UNCACHED
from cloudoptics.costmap.jobs import _after_commit_run
from cloudoptics.costmap.options.rates import CouldntPrice, RateCard
from cloudoptics.costmap.options.schema import PriceRef
from cloudoptics.platform.db import get_sessionmaker
from cloudoptics.platform.settings import get_settings

log = structlog.get_logger()
blueprint = procrastinate.Blueprint()
QUEUE = "costmap"
TASK = "costmap:costmap.arch_prices"
LOCK = "costmap-arch-prices"
MAX_REFS = 40
#: How long a failed fetch waits before it is asked again; after the last, the next read queues.
BACKOFF = (timedelta(minutes=15), timedelta(hours=1), timedelta(hours=4))
#: The Price List services the moves read: NAT gateway (AmazonEC2), RDS, ElastiCache, data
#: transfer between zones and Lambda duration.
SERVICES = frozenset(
    {"AmazonEC2", "AmazonRDS", "AmazonElastiCache", "AWSDataTransfer", "AWSLambda"}
)
_REGION = re.compile(r"^[a-z]{2}(?:-[a-z]+)+-\d{1,2}$")

Refs = list[tuple[PriceRef, str]]


def encode(missing: Sequence[tuple[PriceRef, str]]) -> str:
    items = [{"ref": ref.model_dump(mode="json"), "region": region} for ref, region in missing]
    return json.dumps(items[:MAX_REFS], sort_keys=True, separators=(",", ":"))


def decode(payload: str) -> Refs:
    """The references a payload names that the job may fetch; anything else is dropped."""
    try:
        items = json.loads(payload)
    except ValueError:
        return []
    out: Refs = []
    for item in items[:MAX_REFS] if isinstance(items, list) else []:
        try:
            ref, region = PriceRef.model_validate(item["ref"]), str(item["region"])
        except (KeyError, TypeError, ValidationError):
            continue
        if ref.service in SERVICES and not ref.by_variant and _REGION.match(region):
            out.append((ref, region))
    return out


def _uncached(card: RateCard, ref: PriceRef, region: str) -> bool:
    got = card.resolve(ref, region, None)
    return isinstance(got, CouldntPrice) and got.reason in UNCACHED


async def defer_prices(payload: str, *, attempt: int = 0, at: datetime | None = None) -> None:
    """Queue the fetch once per payload (its queueing lock). A retry (``at``) waits as a
    ``mutex`` job, holding nothing while it waits for its time."""
    from cloudoptics.platform import jobs

    digest = hashlib.sha256(payload.encode()).hexdigest()[:16]
    app, lock = jobs.get_job_app(), f"{LOCK}:{digest}"
    if at is None:
        await jobs.defer_once(app, TASK, lock, LOCK, refs=payload, attempt=str(attempt))
        return
    await jobs.defer_once(
        app, TASK, lock, LOCK, schedule_at=at, lock_mode="mutex", refs=payload, attempt=str(attempt)
    )


def prices_after_commit(
    session: AsyncSession, tenant_id: uuid.UUID, missing: Sequence[tuple[PriceRef, str]]
) -> None:
    """Queue the fetch once ``session``'s transaction commits (queued jobs only, as
    ``jobs.report_after_commit``); nothing when nothing is missing or the moves are off."""
    settings = get_settings()
    if not missing or settings.jobs_mode != "queue" or not settings.moves_enabled(tenant_id):
        return
    payload = encode(missing)

    async def queue() -> None:
        try:
            await defer_prices(payload)
        except Exception as exc:  # nobody awaits this task: the type only (public CI logs)
            log.warning("costmap.arch_prices.not_queued", error=type(exc).__name__)

    _after_commit_run(session, queue)


async def arch_prices_run(
    payload: str,
    *,
    fetch: price_source.Fetch | None = None,
    now: datetime | None = None,
    attempt: int = 0,
) -> int:
    """Fetch the payload's references the cache still cannot answer. Returns how many were
    asked for (0 when the fetch failed: it is queued again, ``BACKOFF``)."""
    if not get_settings().costmap_moves:
        return 0
    refs = decode(payload)
    if not refs:
        return 0
    at = now or datetime.now(UTC)
    regions = sorted({region for _, region in refs})
    async with get_sessionmaker()() as db:
        async with db.begin():
            card = await price_source.load_rate_card(db, regions, at.date())
            misses = await price_source.load_misses(db, regions)
        retry_after = at - timedelta(days=price_source.MISS_RETRY_DAYS)
        wanted: dict[tuple[str, str, str], tuple[PriceRef, str]] = {}
        for ref, region in refs:
            key = price_source.ref_key(ref, region)
            miss = misses.get(key)
            if key in wanted or not _uncached(card, ref, region):
                continue
            if miss is not None and miss.looked_at > retry_after:
                continue  # looked for this week: AWS listed none
            wanted[key] = (ref, region)
        if not wanted:
            return 0
        failed = False
        try:
            result = await price_source.refresh_prices(
                db, list(wanted.values()), fetch=fetch, now=at
            )
        except Exception as exc:  # ours_session or the fetch: asked again later
            log.error(
                "costmap.arch_prices.fetch_failed",
                refs=len(wanted),
                attempt=attempt,
                error=type(exc).__name__,
            )
            failed = True
        else:
            async with db.begin():
                await price_source.record_misses(db, price_source.misses_of(result, wanted), at)
    if not failed:
        return len(wanted)
    if attempt < len(BACKOFF):  # queued with no session open
        try:
            await defer_prices(payload, attempt=attempt + 1, at=at + BACKOFF[attempt])
        except Exception as exc:
            log.warning("costmap.arch_prices.not_queued", error=type(exc).__name__)
    return 0


@blueprint.task(name="costmap.arch_prices", queue=QUEUE, retry=0)
async def arch_prices(refs: str, attempt: str = "0") -> int:
    return await arch_prices_run(refs, attempt=int(attempt) if attempt.isdigit() else 0)
