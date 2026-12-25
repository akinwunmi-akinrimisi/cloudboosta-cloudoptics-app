"""Public AWS prices read from **our** account and cached (ADR-024 §3.2, plan Task 11; FQ9 = a, X3).

**Identity.** Every call here uses the broker's own session (``SessionFactory.broker_session``):
never a customer role, so a customer's account sees no Price List calls and pays nothing. The
broker policy allows exactly ``costmap.permissions.OURS_OPERATIONS`` (``infra/aws/bootstrap.py``
``PriceListReads``).

**Price List.** ``GetProducts`` ("Returns a list of all products that match the filter criteria.",
https://docs.aws.amazon.com/aws-cost-management/latest/APIReference/API_pricing_GetProducts.html,
read 20 Dec 2026): ``MaxResults`` 1-100, ``FormatVersion`` ``aws_v1``, paged with ``NextToken``;
the endpoint is in us-east-1. Filters are ``TERM_MATCH`` for ``attr: value`` and ``CONTAINS`` for
``attr__contains: value`` (Filter types ``TERM_MATCH | EQUALS | CONTAINS | ANY_OF | NONE_OF``,
https://docs.aws.amazon.com/aws-cost-management/latest/APIReference/API_pricing_Filter.html,
read 20 Dec 2026), plus the Region: ``regionCode``, or ``fromRegionCode`` for AWSDataTransfer,
whose rows carry no ``regionCode`` (they name the Region the data leaves and the one it reaches;
public bulk file for eu-west-2, version 20261216201215, read 25 Dec 2026). Placeholder filters (``$variant`` …) are left out of the
call, so one fetch caches every variant and the rate card picks one. ``usagetype__bare`` is
sent as ``CONTAINS`` and checked exactly by the rate card.

**Pacing.** "Some Price List Query API and Price List Bulk API operations are throttled by using a
token bucket scheme to maintain service availability." GetProducts: bucket 10, refill 5 a second,
per account and Region (https://docs.aws.amazon.com/awsaccountbilling/latest/aboutv2/billing-limits.html,
read 20 Dec 2026). ``TokenBucket`` keeps us under it.

**All or nothing.** ``refresh_prices`` fetches every ref of one (service, Region) before writing
any of it, then writes the group in one transaction. A fetch in a new Price List version is
written only if it covers every SKU of the current version that this fetch's own refs match (else
"partial_version"). Limit: a narrow refresh under a newer version that covers its own refs does
switch the group's current version, so the group's other usage types read as not priced until
they are fetched again (S5b's daily missing-refs run requeues them). A failed call, or
a fetch that mixes Price List versions, writes nothing: the last good version stays and keeps its
own dates, so the rate card never mixes versions (§3.2). A row seen again only moves ``fetched_at``.

**Two writers of one group** (review #227 round 2 S2: two writers of one (service, Region) with
overlapping SKUs deadlocked in 7 of 8 rounds). Each group's transaction first takes a
transaction-level advisory lock on (service, Region) (``LOCK_GROUP``: "automatically released at
the end of the transaction", PostgreSQL 16 §13.3.5), so S5b's writers and the region planner's
take turns per group, and inserts in (sku, term, version) order, as ``RECORD_LISTED`` does ("The
best defense against deadlocks is generally to avoid them by being certain that all applications
using a database acquire locks on multiple objects in a consistent order", §13.3.4;
explicit-locking.html, read 25 Dec 2026).

**Fetched in full** (``aws_price_listed``, migration 0088; review #227 item 2). Each written ref
that returned products is recorded with the version it was written under: the rows of a ref are
all its products only under that version (``load_listed``). Callers fetch different refs into
one cache (S5b's EC2 hours for Linux only, the region planner's by usage type alone), so a
caller that needs every product of a ref reads its rows only when that record names the version
the card reads.

**Spot.** ``DescribeSpotPriceHistory`` ("Describes the Spot price history. ... you can view the
price history for up to the past 90 days",
https://docs.aws.amazon.com/AWSEC2/latest/APIReference/API_DescribeSpotPriceHistory.html, read
20 Dec 2026), keyed by ``AvailabilityZoneId`` (API_SpotPrice.html). A point without an AZ ID is
skipped, never mapped from the AZ name (names differ between accounts). Each successful Region
fetch records its time in ``aws_spot_fetch``; the rate card calls Spot stale 35 days after it.
A Region that answers with an error (``AuthFailure``: "The provided credentials could not be
validated", or ``OptInRequired``, as for a Region our account has not enabled;
https://docs.aws.amazon.com/AWSEC2/latest/APIReference/errors-overview.html, read 21 Dec 2026)
stores nothing and is reported in ``SpotRefresh.failed``.

SQL here is literal (no string building); this module and ``costmap/deploy_jobs.py`` are the only
writers of the price tables (``test_only_worker_modules_write_price_tables``).
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from collections import defaultdict
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any

import structlog
from botocore.exceptions import BotoCoreError, ClientError
from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession

from cloudoptics.costmap.options.rates import (
    SPOT_SERVICE,
    RateCard,
    RateRow,
    SpotPoint,
    matches,
    rows_from_price_list,
)
from cloudoptics.costmap.options.schema import PLACEHOLDERS, PriceRef

#: The Price List Query API endpoint Region.
PRICING_REGION = "us-east-1"
GET_PRODUCTS_RATE = 5.0
GET_PRODUCTS_BURST = 10
PAGE_SIZE = 100
#: How far back the first Spot fetch for a Region reads: the 30-day window plus the point in force
#: at its start.
SPOT_FIRST_DAYS = 35
SPOT_PAGE_SIZE = 1000
SPOT_PRODUCT = "Linux/UNIX"
#: Spot points older than this are not loaded into a rate card.
SPOT_LOAD_DAYS = 90
#: Page caps (review #168 M7): a ref that needs more pages than this, or a NextToken that never
#: ends, fails its group or Region with PageCapError instead of looping. 200 pages of 100
#: products, and 500 pages of 1,000 Spot points, are far beyond any catalogue ref or Region.
MAX_PAGES = 200
SPOT_MAX_PAGES = 500

Fetch = Callable[[PriceRef, str], Awaitable[list[str]]]

log = structlog.get_logger(__name__)


class PageCapError(RuntimeError):
    """More pages than ``MAX_PAGES`` / ``SPOT_MAX_PAGES``."""


class TokenBucket:
    """A client-side token bucket: ``burst`` calls at once, then ``rate`` a second."""

    def __init__(
        self,
        rate: float = GET_PRODUCTS_RATE,
        burst: int = GET_PRODUCTS_BURST,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self.rate = rate
        self.burst = burst
        self._clock = clock
        self._sleep = sleep
        self._tokens = float(burst)
        self._at = clock()

    def _refill(self) -> None:
        now = self._clock()
        self._tokens = min(float(self.burst), self._tokens + (now - self._at) * self.rate)
        self._at = now

    async def take(self) -> None:
        self._refill()
        if self._tokens < 1:
            await self._sleep((1 - self._tokens) / self.rate)
            self._refill()
        self._tokens -= 1


def fetched_filters(ref: PriceRef) -> dict[str, str]:
    """The filters a fetch of ``ref`` applies (``api_filters`` without the Region): what a
    cached row must match to be one this fetch would return."""
    return {k: v for k, v in ref.filters.items() if v not in PLACEHOLDERS}


def ours_session() -> Any:
    """The broker's own boto3 session (our account; FQ9 = a). Never a customer role."""
    from cloudoptics.connectors.service import get_session_factory

    return get_session_factory().broker_session()


#: The attribute that names a product's Region, where it is not ``regionCode`` (module doc).
REGION_FIELD = {"AWSDataTransfer": "fromRegionCode"}


def api_filters(ref: PriceRef, region: str) -> list[dict[str, str]]:
    """The ``GetProducts`` filters of a ref in a Region; placeholder filters are left out.

    ``usagetype__bare`` is sent as ``CONTAINS`` (the API has no "ends with"); the rate card then
    keeps only the exact usage type. A ref still holding ``by_variant`` filters is refused
    (``ValueError``): its common filters alone could fetch the whole service. Only concrete refs
    are fetched (``rates.concrete``; the weekly job fetches each variant's own; #181 M2)."""
    if ref.by_variant:
        raise ValueError(f"{ref.service}: fill by_variant before fetching (rates.concrete)")
    filters: list[dict[str, str]] = []
    for key, value in sorted(ref.filters.items()):
        if value in PLACEHOLDERS:
            continue
        if key.endswith("__contains") or key.endswith("__bare"):
            field = key.removesuffix("__contains").removesuffix("__bare")
            filters.append({"Type": "CONTAINS", "Field": field, "Value": value})
        else:
            filters.append({"Type": "TERM_MATCH", "Field": key, "Value": value})
    field = REGION_FIELD.get(ref.service, "regionCode")
    if field not in ref.filters:
        filters.append({"Type": "TERM_MATCH", "Field": field, "Value": region})
    return filters


async def get_products(client: Any, ref: PriceRef, region: str, bucket: TokenBucket) -> list[str]:
    """Every ``PriceList`` string for a ref in a Region, page by page (paced by ``bucket``)."""
    docs: list[str] = []
    token: str | None = None
    pages = 0
    while True:
        params: dict[str, Any] = {
            "ServiceCode": ref.service,
            "Filters": api_filters(ref, region),
            "FormatVersion": "aws_v1",
            "MaxResults": PAGE_SIZE,
        }
        if token:
            params["NextToken"] = token
        await bucket.take()
        page = await asyncio.to_thread(client.get_products, **params)
        pages += 1
        docs += [str(d) for d in page.get("PriceList", [])]
        token = page.get("NextToken")
        if not token:
            return docs
        if pages >= MAX_PAGES:
            log.warning("costmap.prices.page_cap", service=ref.service, region=region)
            raise PageCapError(f"GetProducts {ref.service} {region}: more than {MAX_PAGES} pages")


def default_fetch() -> Fetch:
    """``get_products`` with our session and one shared bucket."""
    client = ours_session().client("pricing", region_name=PRICING_REGION)
    bucket = TokenBucket()

    async def fetch(ref: PriceRef, region: str) -> list[str]:
        return await get_products(client, ref, region, bucket)

    return fetch


def ref_key(ref: PriceRef, region: str) -> tuple[str, str, str]:
    if ref.by_variant:  # never a fetched ref (those are concrete); kept apart all the same
        both = {"filters": ref.filters, "by_variant": ref.by_variant}
        return (ref.service, region, json.dumps(both, sort_keys=True))
    return (ref.service, region, json.dumps(ref.filters, sort_keys=True))


@dataclass
class RefreshResult:
    ok: list[tuple[str, str]] = field(default_factory=list)
    #: (service, Region, error code): nothing written for the group.
    failed: list[tuple[str, str, str]] = field(default_factory=list)
    #: Refs whose fetch succeeded but found no product (``ref_key``).
    empty: set[tuple[str, str, str]] = field(default_factory=set)


INSERT_RATE = text(
    "INSERT INTO aws_price_rate (service, region, sku, term, unit, usd, attrs, version,"
    " publication_date, effective_date, fetched_at)"
    " VALUES (:service, :region, :sku, :term, :unit, :usd, :attrs, :version,"
    " :publication_date, :effective_date, :fetched_at)"
    " ON CONFLICT (service, region, sku, term, version)"
    " DO UPDATE SET fetched_at = EXCLUDED.fetched_at"
).bindparams(bindparam("attrs", type_=JSONB))


#: One (service, Region) group's writers take turns (S2): ``group_lock_key``.
LOCK_GROUP = text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))")


def group_lock_key(service: str, region: str) -> str:
    return f"aws_price:{service}:{region}"


RECORD_LISTED = text(
    "INSERT INTO aws_price_listed (service, region, filters_key, version, fetched_at)"
    " VALUES (:service, :region, :filters_key, :version, :fetched_at)"
    " ON CONFLICT (service, region, filters_key)"
    " DO UPDATE SET version = EXCLUDED.version, fetched_at = EXCLUDED.fetched_at"
)
LISTED = text(
    "SELECT service, region, filters_key, version FROM aws_price_listed"
    " WHERE region = ANY(:regions)"
)


CURRENT_SKUS = text(
    "WITH cur AS ("
    " SELECT version FROM aws_price_rate WHERE service = :service AND region = :region"
    " ORDER BY fetched_at DESC, publication_date DESC, version DESC LIMIT 1)"
    " SELECT DISTINCT r.sku, r.version, r.attrs FROM aws_price_rate r JOIN cur USING (version)"
    " WHERE r.service = :service AND r.region = :region"
)


def _error_code(exc: Exception) -> str:
    if isinstance(exc, ClientError):
        return str(exc.response.get("Error", {}).get("Code", "ClientError"))
    return type(exc).__name__


async def refresh_prices(
    db: AsyncSession,
    refs: Iterable[tuple[PriceRef, str]],
    *,
    fetch: Fetch | None = None,
    now: datetime | None = None,
) -> RefreshResult:
    """Fetch and cache the refs, all or nothing per (service, Region). ``db`` must not be in a
    transaction: each group commits on its own."""
    fetch = fetch or default_fetch()
    fetched_at = now or datetime.now(UTC)
    groups: dict[tuple[str, str], dict[tuple[str, str, str], PriceRef]] = defaultdict(dict)
    for ref, region in refs:
        if ref.service == SPOT_SERVICE:
            continue  # not in the Price List (refresh_spot)
        groups[(ref.service, region)][ref_key(ref, region)] = ref
    result = RefreshResult()
    for (service, region), members in sorted(groups.items()):
        rows: dict[tuple[str, str, str], RateRow] = {}
        empty: set[tuple[str, str, str]] = set()
        listed: set[tuple[str, str, str]] = set()
        try:
            for key, ref in sorted(members.items()):
                docs = await fetch(ref, region)
                if not docs:
                    empty.add(key)
                else:
                    listed.add(key)
                for row in rows_from_price_list(service, region, docs, fetched_at):
                    rows[(row.sku, row.term, row.version)] = row
        except (
            ClientError,
            BotoCoreError,
            ValueError,
            KeyError,
            InvalidOperation,
            PageCapError,
        ) as exc:
            # One bad answer (a throttle, a malformed document, a price that is not a number)
            # fails this (service, Region) only; the run goes on.
            result.failed.append((service, region, _error_code(exc)))
            continue
        if len({r.version for r in rows.values()}) > 1:
            result.failed.append((service, region, "mixed_versions"))
            continue
        new_version = next(iter({r.version for r in rows.values()}), None)
        async with db.begin():
            # First: another writer of this group finishes (or starts) before this one reads.
            await db.execute(LOCK_GROUP, {"k": group_lock_key(service, region)})
            current = (await db.execute(CURRENT_SKUS, {"service": service, "region": region})).all()
            # The card reads one version per (service, Region): a new version becomes current
            # only if this fetch covered every SKU of the current one that these refs match
            # (review #168 M5, #181 review I1: a SKU cached under an older or narrower ref, or
            # fetched for one report, never blocks the new version for good).
            if new_version is not None and current and current[0].version != new_version:
                fetched_skus = {r.sku for r in rows.values()}
                wanted = [fetched_filters(ref) for ref in members.values()]
                asked = {c.sku for c in current if any(matches(dict(c.attrs), f) for f in wanted)}
                if asked - fetched_skus:
                    result.failed.append((service, region, "partial_version"))
                    continue
            # In key order (sku, term, version), whatever order the fetch returned them in.
            for _, row in sorted(rows.items()):
                await db.execute(
                    INSERT_RATE,
                    {
                        "service": row.service,
                        "region": row.region,
                        "sku": row.sku,
                        "term": row.term,
                        "unit": row.unit,
                        "usd": row.usd,
                        "attrs": dict(row.attrs),
                        "version": row.version,
                        "publication_date": row.publication_date,
                        "effective_date": row.effective_date,
                        "fetched_at": row.fetched_at,
                    },
                )
            # Same transaction: a ref counts as fetched in full only if its rows are stored.
            for _, _, filters_key in sorted(listed if new_version is not None else ()):
                await db.execute(
                    RECORD_LISTED,
                    {
                        "service": service,
                        "region": region,
                        "filters_key": filters_key,
                        "version": new_version,
                        "fetched_at": fetched_at,
                    },
                )
        result.ok.append((service, region))
        result.empty |= empty
    return result


INSERT_SPOT = text(
    "INSERT INTO aws_spot_price (region, az_id, instance_type, product_description, at, usd)"
    " VALUES (:region, :az_id, :instance_type, :product_description, :at, :usd)"
    " ON CONFLICT DO NOTHING"
)
LAST_SPOT = text("SELECT max(at) FROM aws_spot_price WHERE region = :region")
MARK_SPOT_FETCH = text(
    "INSERT INTO aws_spot_fetch (region, fetched_at) VALUES (:region, :fetched_at)"
    " ON CONFLICT (region) DO UPDATE SET fetched_at = EXCLUDED.fetched_at"
)


@dataclass
class SpotRefresh:
    #: Region -> Spot points stored.
    written: dict[str, int] = field(default_factory=dict)
    #: Region -> error code. Nothing stored and no fetch recorded, so the rate card answers
    #: "region_missing" or "stale" for it (couldn't price).
    failed: dict[str, str] = field(default_factory=dict)


async def _spot_points(client: Any, region: str, params: dict[str, Any]) -> list[dict[str, Any]]:
    points: list[dict[str, Any]] = []
    pages = 0
    while True:
        page = await asyncio.to_thread(client.describe_spot_price_history, **params)
        pages += 1
        for p in page.get("SpotPriceHistory", []):
            if not p.get("AvailabilityZoneId"):
                continue  # never mapped from the AZ name
            points.append(
                {
                    "region": region,
                    "az_id": p["AvailabilityZoneId"],
                    "instance_type": p["InstanceType"],
                    "product_description": p["ProductDescription"],
                    "at": p["Timestamp"],
                    "usd": Decimal(str(p["SpotPrice"])),
                }
            )
        token = page.get("NextToken")
        if not token:
            return points
        if pages >= SPOT_MAX_PAGES:
            log.warning("costmap.spot.page_cap", region=region)
            raise PageCapError(f"DescribeSpotPriceHistory {region}: over {SPOT_MAX_PAGES} pages")
        params = {**params, "NextToken": token}


async def refresh_spot(
    db: AsyncSession,
    regions: Sequence[str],
    *,
    client_for: Callable[[str], Any] | None = None,
    now: datetime | None = None,
    instance_types: Sequence[str] | None = None,
) -> SpotRefresh:
    """Read new Spot price changes per Region and cache them. ``instance_types`` narrows the
    call (``None``: every type). A Region that fails (not enabled for our account, an auth
    error, a throttle, the page cap) stores nothing and is listed in ``failed``; the other
    Regions go on."""
    end = now or datetime.now(UTC)
    if client_for is None:
        session = ours_session()

        def client_for(region: str) -> Any:
            return session.client("ec2", region_name=region)

    result = SpotRefresh()
    for region in regions:
        client = client_for(region)
        async with db.begin():
            last = (await db.execute(LAST_SPOT, {"region": region})).scalar_one_or_none()
        start = last or end - timedelta(days=SPOT_FIRST_DAYS)
        params: dict[str, Any] = {
            "StartTime": start,
            "EndTime": end,
            "ProductDescriptions": [SPOT_PRODUCT],
            "MaxResults": SPOT_PAGE_SIZE,
        }
        if instance_types:
            params["InstanceTypes"] = sorted(instance_types)
        try:
            points = await _spot_points(client, region, params)
        except (
            ClientError,
            BotoCoreError,
            KeyError,
            InvalidOperation,
            PageCapError,
        ) as exc:
            code = _error_code(exc)
            log.warning("costmap.spot.region_failed", region=region, error=code)
            result.failed[region] = code
            continue
        count = 0
        async with db.begin():
            for point in points:
                count += (await db.execute(INSERT_SPOT, point)).rowcount or 0  # type: ignore[attr-defined]
            # Same transaction: the fetch counts as done only if its points are stored.
            await db.execute(MARK_SPOT_FETCH, {"region": region, "fetched_at": end})
        result.written[region] = count
    return result


# --- Refs AWS lists no price for (#172 review round 2 I-2) -----------------------------------

#: A ref looked for and not cached is asked for again at most this often.
MISS_RETRY_DAYS = 7
PRICE_MISSES = text(
    "SELECT service, region, filters_key, reason, looked_at FROM aws_price_miss"
    " WHERE region = ANY(:regions)"
)
RECORD_MISS = text(
    "INSERT INTO aws_price_miss (service, region, filters_key, reason, looked_at)"
    " VALUES (:service, :region, :filters_key, :reason, :looked_at)"
    " ON CONFLICT (service, region, filters_key)"
    " DO UPDATE SET reason = EXCLUDED.reason, looked_at = EXCLUDED.looked_at"
)


@dataclass(frozen=True)
class Miss:
    """A ref looked for and not cached: ``no_product`` (AWS listed none) or ``partial_version``
    (the fetch would have switched to a new version that misses cached SKUs)."""

    reason: str
    looked_at: datetime


async def load_misses(db: AsyncSession, regions: Sequence[str]) -> dict[tuple[str, str, str], Miss]:
    """``ref_key`` -> the last "looked, none" of each ref in ``regions``. In the caller's
    transaction."""
    rows = (await db.execute(PRICE_MISSES, {"regions": list(regions)})).all()
    return {(r.service, r.region, r.filters_key): Miss(r.reason, r.looked_at) for r in rows}


async def load_listed(db: AsyncSession, regions: Sequence[str]) -> dict[tuple[str, str, str], str]:
    """``ref_key`` -> the Price List version each ref in ``regions`` was last fetched in full
    under (``aws_price_listed``). In the caller's transaction."""
    rows = (await db.execute(LISTED, {"regions": list(regions)})).all()
    return {(r.service, r.region, r.filters_key): str(r.version) for r in rows}


def misses_of(
    result: RefreshResult, asked: Iterable[tuple[str, str, str]]
) -> dict[tuple[str, str, str], str]:
    """The asked refs a refresh could not cache, and why: no product, or the whole (service,
    Region) refused as a partial new version."""
    asked = list(asked)
    out = {key: "no_product" for key in result.empty}
    partial = {(s, r) for s, r, code in result.failed if code == "partial_version"}
    out.update({key: "partial_version" for key in asked if (key[0], key[1]) in partial})
    return out


async def record_misses(
    db: AsyncSession, misses: Mapping[tuple[str, str, str], str], looked_at: datetime
) -> None:
    """Remember each miss with its date. In the caller's transaction."""
    for (service, region, filters_key), reason in sorted(misses.items()):
        await db.execute(
            RECORD_MISS,
            {
                "service": service,
                "region": region,
                "filters_key": filters_key,
                "reason": reason,
                "looked_at": looked_at,
            },
        )


# --- The region planner's asks, and their cooldown (review #227 round 2 S1) -------------------

#: The region planner asks the Price List for a ref at most once in this window, whatever came of
#: it. The Price List quotas are per second (GetProducts: a bucket of 10, refilled at 5 a second,
#: per account and Region; billing-limits.html, read 25 Dec 2026) and name no retry interval: an
#: hour is ours. A reader then can never keep our account's Price List budget, which S5b shares,
#: busy, and a throttle or a failed deploy clears within the hour.
ATTEMPT_COOLDOWN = timedelta(hours=1)
#: ``aws_price_attempt.outcome``'s CHECK: an AWS error code or an exception's type name.
_NOT_OUTCOME = re.compile(r"[^A-Za-z0-9_.]")
RECORD_ATTEMPT = text(
    "INSERT INTO aws_price_attempt (service, region, filters_key, attempted_at, outcome)"
    " VALUES (:service, :region, :filters_key, :attempted_at, :outcome)"
    " ON CONFLICT (service, region, filters_key)"
    " DO UPDATE SET attempted_at = EXCLUDED.attempted_at, outcome = EXCLUDED.outcome"
)
RECENT_ATTEMPTS = text(
    "SELECT service, region, filters_key FROM aws_price_attempt"
    " WHERE region = ANY(:regions) AND attempted_at > :since AND outcome <> 'ok'"
)


async def recent_attempts(
    db: AsyncSession, regions: Sequence[str], now: datetime
) -> set[tuple[str, str, str]]:
    """The refs in ``regions`` whose last ask, within ``ATTEMPT_COOLDOWN`` of ``now``, failed
    (``ref_key``; an ask that went through is cached, or a miss, and never asked again anyway).
    In the caller's transaction."""
    params = {"regions": list(regions), "since": now - ATTEMPT_COOLDOWN}
    return {(r.service, r.region, r.filters_key) for r in await db.execute(RECENT_ATTEMPTS, params)}


def outcomes_of(
    result: RefreshResult, asked: Iterable[tuple[str, str, str]]
) -> dict[tuple[str, str, str], str]:
    """How each asked ref's fetch went: its (service, Region)'s failure (an AWS error code such
    as ``ThrottlingException``, ``partial_version``, ``mixed_versions``, ``PageCapError``),
    ``no_product``, or ``ok``."""
    failed = {(s, r): code for s, r, code in result.failed}
    out = {}
    for key in asked:
        done = "no_product" if key in result.empty else "ok"
        out[key] = failed.get((key[0], key[1]), done)
    return out


async def record_attempts(
    db: AsyncSession, outcomes: Mapping[tuple[str, str, str], str], at: datetime
) -> None:
    """Remember each ref's last ask, with its outcome, in key order. In the caller's
    transaction."""
    for (service, region, filters_key), outcome in sorted(outcomes.items()):
        await db.execute(
            RECORD_ATTEMPT,
            {
                "service": service,
                "region": region,
                "filters_key": filters_key,
                "attempted_at": at,
                "outcome": _NOT_OUTCOME.sub("_", outcome)[:64] or "error",
            },
        )


CURRENT_RATES = text(
    "WITH cur AS ("
    " SELECT DISTINCT ON (service, region) service, region, version FROM aws_price_rate"
    " WHERE region = ANY(:regions)"
    " ORDER BY service, region, fetched_at DESC, publication_date DESC, version DESC)"
    " SELECT r.service, r.region, r.sku, r.term, r.unit, r.usd, r.attrs, r.version,"
    " r.publication_date, r.effective_date, r.fetched_at"
    " FROM aws_price_rate r JOIN cur USING (service, region, version)"
)
RECENT_SPOT = text(
    "SELECT region, az_id, instance_type, product_description, at, usd FROM aws_spot_price"
    " WHERE region = ANY(:regions) AND at >= :since"
)
SPOT_FETCHED = text("SELECT region, fetched_at FROM aws_spot_fetch WHERE region = ANY(:regions)")
PRICED_REGIONS = text("SELECT DISTINCT region FROM aws_price_rate ORDER BY region")


async def load_rate_card(db: AsyncSession, regions: Sequence[str], today: date) -> RateCard:
    """The current version of every cached (service, Region) in ``regions``, and recent Spot
    points. Read in the caller's transaction."""
    rows = [
        RateRow(
            service=r.service,
            region=r.region,
            sku=r.sku,
            term=r.term,
            unit=r.unit,
            usd=Decimal(r.usd),
            attrs={str(k): str(v) for k, v in (r.attrs or {}).items()},
            version=r.version,
            publication_date=r.publication_date,
            effective_date=r.effective_date,
            fetched_at=r.fetched_at,
        )
        for r in (await db.execute(CURRENT_RATES, {"regions": list(regions)})).all()
    ]
    since = datetime.combine(today, datetime.min.time(), UTC) - timedelta(days=SPOT_LOAD_DAYS)
    spot = [
        SpotPoint(
            region=p.region,
            az_id=p.az_id,
            instance_type=p.instance_type,
            product_description=p.product_description,
            at=p.at,
            usd=Decimal(p.usd),
        )
        for p in (await db.execute(RECENT_SPOT, {"regions": list(regions), "since": since})).all()
    ]
    fetched = {
        str(r.region): r.fetched_at
        for r in (await db.execute(SPOT_FETCHED, {"regions": list(regions)})).all()
    }
    return RateCard(rows=rows, spot=spot, today=today, spot_fetched=fetched)


async def priced_regions(db: AsyncSession) -> list[str]:
    return [str(r) for r in (await db.execute(PRICED_REGIONS)).scalars().all()]
