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
public bulk file for eu-west-2, version 20261216201215, read 25 Dec 2026). Placeholder filters
(``$variant`` …) are left out of the call, so one fetch caches every variant and the rate card
picks one. ``usagetype__bare`` is sent as ``CONTAINS`` and checked exactly by the rate card.

**Pacing** (PRICE-QUOTA, review #262 RN3 and #280, 1 Jan 2027). "Some Price List Query API and
Price List Bulk API operations are throttled by using a token bucket scheme to maintain service
availability. These quotas are per AWS account on a per Region basis." GetProducts: bucket 10,
refill 5 a second (https://docs.aws.amazon.com/awsaccountbilling/latest/aboutv2/billing-limits.html,
read 1 Jan 2027). Every call goes to us-east-1, so every process that calls it (the API, each
worker, a deploy's old and new worker side by side) shares one bucket: ``SharedBucket``, one
row of ``aws_price_quota`` (migration 0095), paced a tenth under AWS's (9, refilled at 4.5 a
second, ``PACED_BURST``, ``PACED_RATE``) so calls that leave on time but reach AWS bunched
still fit. Each call first books the next start time the bucket allows, in one atomic
statement (the generic cell rate algorithm: the row holds when the bucket is next empty at the
sustained rate, ``next_at``), on a connection held for that statement and its commit only
(a few milliseconds against a GetProducts round trip of a tenth of a second or more), waiting
at most ``QUOTA_LOCK_TIMEOUT_S`` for the row's lock, then sleeps with no connection held and
calls. The wait is worked out on the database's clock alone (one clock for every process).
Bookings are served in the order they are made, so N jobs that keep calling share the 4.5 a
second in turn: a switch that widens 400 refs while N - 1 other price jobs keep calling takes
about 89 x N s (400 x N / 4.5; at least 87 s alone, at the pace of one round trip a call if
that is slower). A worker runs 2 jobs at once (``worker_concurrency``), so N is 2 (about 178 s)
and 4 while a deploy runs two workers (about 356 s: past ``costmap.arch_prices``' 5 minutes,
which then writes nothing for that group; the old version stays, and the next price job that
fetches the group switches it). botocore retries a throttle itself (standard mode, its
default: 3 attempts; the boto3 retries guide, read 1 Jan 2027); one that outlasts the retries
fails its (service, Region) for the run as before, and is logged with its ``error_summary``
(``costmap.prices.fetch_failed``, ``costmap.prices.widen_failed``). A booking that fails (the
database unreachable, the table missing, the row held past the lock timeout) paces the job
with its own ``TokenBucket`` for ``QUOTA_RETRY_S``, then the row is tried again; the job logs
``costmap.prices.quota_unshared`` once each time it starts pacing alone. That bucket holds one
call (4.5 a second, no burst), so jobs that fall back together send one call each at once, not
9 each.

**All or nothing.** ``refresh_prices`` fetches every ref of one (service, Region) before writing
any of it, then writes the group in one transaction. A fetch in a new Price List version is
written only if it covers every SKU of the current version that this fetch's own refs match (else
"partial_version"). A failed call, or a fetch that mixes Price List versions, writes nothing: the
last good version stays and keeps its own dates, so the rate card never mixes versions (§3.2). A
row seen again only moves ``fetched_at``.

**One version for every caller of a group** (PRICE-GROUP, 26 Dec 2026; reviews #227 and #233).
The card reads one version per (service, Region), and S5b, the architecture moves and the region
planner each fetch their own refs into it. So a fetch that would switch the group to a new
version first covers every ref fetched in full under the current one (``aws_price_listed``):
the write's transaction finds those this call has not fetched, ends, fetches them under no
transaction or lock (ADR-029 §8), and starts again; it never fetches under ``LOCK_GROUP``. At most
``MAX_WIDEN_ROUNDS`` such rounds; when they run out (our own writers kept recording refs), the
switch is refused as "group_busy" (no miss: the refs are asked for again at the next run, review
#239 N2). If a widened fetch fails in a way that passes (a throttle, AWS unreachable:
``ClientError``, ``BotoCoreError``) or returns another version, the switch is refused too: the
error code or "mixed_versions". A refused switch writes nothing, and the old version stays
current for every caller. A widened ref is fetched with its own filters, so what it returns is
all AWS lists for it under the new version: one AWS no longer lists comes back empty
(``RefreshResult.empty``) and does not hold the group, which would keep every caller's prices
on the old version until they go stale. Nor does a widened ref whose fetch fails the same way
every time (a malformed document, a price that is not a number, the page cap: review #239 S2):
it is logged and reported (``RefreshResult.unfetched``), it keeps its record under the old
version, so later switches do not fetch it again, and its callers read it as couldn't price
until their own fetch of it succeeds. Each listed ref is rebuilt from its ``filters_key``
(``listed_ref``); no migration. Rows cached before 0088 recorded no ref and are not covered
(S5b's daily missing-refs run fetches them again).

**Bounded widening** (PRICES-2, #239 follow-up n2). A listed ref is covered only while a caller
asks for it: each ref a caller fetches records ``asked_at`` (migration 0098); a widened fetch
moves its version, never its ``asked_at``. A ref no caller asked for in ``LISTED_ASKED_DAYS`` is
not fetched again by a switch, so refs nobody reads stop costing Price List calls. One write
widens at most ``MAX_WIDEN_REFS`` refs, the most recently asked first; the others are left out
of the switch (logged, ``RefreshResult.deferred``) and do not hold it. Either way such a ref
keeps its rows under the old version and reads as couldn't price until its own caller asks for
it again (S5b's daily missing-refs run, the planner's next read). A widened ref that could not
be read (``RefreshResult.unfetched``, n3) is also recorded in ``aws_price_attempt`` with its
error code, so the planner's cooldown and the page see it.

**Reading the current version** (n1, measured 31 Dec 2026 on 410,400 rows: four Regions, 30
services, 12 versions, 334 MB). Each (service, Region) group's current version is found on the
index ``aws_price_rate_version_idx`` (region, service, publication_date DESC, version DESC,
fetched_at DESC; 0098): ``CURRENT_SKUS`` reads one index entry, and ``CURRENT_RATES`` walks the
services of each Region on it (a recursive query, as 0093), then reads each group's current
rows. The old index (region, service, fetched_at DESC) could not order by publication date, so
both read every row of every version: 85 ms and 4.2 s before, 19 ms and 283 ms after. Old
versions are kept: pruning them needs a DELETE grant the app role has never had (0064) and was
slower (713 ms on the pruned table).

**Which version is current** (review #239 S1). The card reads, per (service, Region), the newest
version AWS published: the latest ``publicationDate`` ("The date and time in UTC format when a
service price list file was published"), then the greatest ``version`` ("Each time a new file
is published, it contains a new version number"; reading-service-price-list-file-for-services,
read 31 Dec 2026). AWS writes the version as the publication time in digits (the docs'
examples, ``20150409022205`` for ``2015-04-09T02:22:05Z``, and every file read), so the two
agree and versions compare as strings; the version breaks a tie if AWS ever publishes the same
``publicationDate`` under a new version string. Never the run that started last: ``fetched_at``
is a run's start, and a long run reaches a group late. A fetch older than the current version by
either key writes nothing ("stale_version", no miss: the next fetch gets the newer one), and a
listed record never moves back (``RECORD_LISTED``), so the card and the listed records always
name the same version. Trade-off: if AWS ever moved ``current`` ("the latest version of the
price list files", bulk API docs) back to an older version, the group keeps the newer one and
reports "stale_version" until AWS publishes again; the rows then go stale (couldn't price),
never mixed.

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
from collections.abc import Awaitable, Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any, Protocol

import structlog
from botocore.exceptions import BotoCoreError, ClientError
from pydantic import ValidationError
from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from cloudoptics.costmap.options.rates import (
    SPOT_SERVICE,
    RateCard,
    RateRow,
    SpotPoint,
    matches,
    rows_from_price_list,
)
from cloudoptics.costmap.options.schema import PLACEHOLDERS, PriceRef
from cloudoptics.platform.db import get_engine
from cloudoptics.platform.logs import error_summary

#: The Price List Query API endpoint Region.
PRICING_REGION = "us-east-1"
#: AWS's GetProducts quota: "Token bucket size" 10, "Refill rate per second" 5 (AWS Billing and
#: Cost Management quotas, read 1 Jan 2027).
GET_PRODUCTS_RATE = 5.0
GET_PRODUCTS_BURST = 10
#: What the app paces itself to: a tenth under AWS's bucket (review #280 N1), so calls that
#: leave on time but reach AWS bunched (one slower TLS handshake, one slower page) still fit.
PACED_RATE = GET_PRODUCTS_RATE * 0.9
PACED_BURST = GET_PRODUCTS_BURST - 1
#: How long a booking waits for the quota row's lock before it gives up and paces alone
#: (review #280 S2; PostgreSQL 16 ``lock_timeout``). A booking holds the row for one statement
#: and its commit, a few milliseconds: a row held this long is a stall, not a queue.
QUOTA_LOCK_TIMEOUT_S = 2
#: After a failed booking a job paces alone this long, then tries the shared row again
#: (review #280 N3): one try a minute, so a stalled row or a busy pool costs a job at most one
#: lock timeout (or pool timeout) a minute, not one a call.
QUOTA_RETRY_S = 60.0
#: ``aws_price_quota``'s row for GetProducts in its one Region (module doc, pacing).
GET_PRODUCTS_QUOTA = f"pricing:GetProducts:{PRICING_REGION}"
#: A reservation further ahead than this is no queue of our own jobs (each holds one at a time;
#: 60 s is 300 of them at 5 a second): the database clock moved back, so the bucket starts
#: again from now instead of making every price job wait for the clock to catch up.
QUOTA_AHEAD_S = 60.0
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
#: How often one group's write may end its transaction to fetch refs it found it must cover
#: before it refuses the version switch (PRICE-GROUP). Each round fetches only the refs that the
#: last one found missing: normally one round; more only while another writer records refs.
MAX_WIDEN_ROUNDS = 3
#: At most this many refs widened by one write of one price group (service, Region), across its
#: rounds (module doc, bounded widening; review #262 N3, RN2). It is per group, not per job: a
#: job whose refs switch several groups can widen this many in each. The widen fetches one ref
#: at a time, so N refs take about N x max(0.22 s, one GetProducts round trip), no less than the
#: bucket's (N - 9) / 4.5 s: at least about 87 s for 400 (an estimate; no widen was timed), and
#: about 89 s more for each other price job calling at the same time, since the bucket is the
#: account's (module doc, pacing; PRICE-QUOTA). The smallest caller deadline is
#: ``costmap.arch_prices``' 5 minutes, whose own fetch is at most 40 refs (7 s); the others
#: have 15 or 30. A job cut off by its deadline writes nothing for that
#: group, so the old version stays for every caller. ADR-024 puts a busy group at pilot scale
#: at about 300 listed refs: a cap of 100 would leave about 200 of them reading "price not
#: cached yet" after each EC2 switch.
MAX_WIDEN_REFS = 400
#: A listed ref no caller asked for in this many days is no longer widened (module doc).
LISTED_ASKED_DAYS = 60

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


class Bucket(Protocol):
    """What paces ``get_products``: ``take`` returns when the next call may start."""

    async def take(self) -> None: ...


#: Reserve the next start ``aws_price_quota`` allows for one quota (module doc, pacing). The row
#: holds when the bucket is next empty at the sustained rate (the generic cell rate algorithm's
#: theoretical arrival time): each call moves it one interval (1 / rate) on from itself or from
#: now, whichever is later, and may start once it is at most ``window`` (burst / rate) ahead of
#: now, so a full bucket lets ``burst`` calls go at once and then one each interval. One
#: statement on the database's clock (``clock_timestamp``, read after any wait for the row's
#: lock): a second caller waits for the first to commit and then "proceeds with its operation
#: using the updated version of the row" (PostgreSQL 16, 13.2.1, read 1 Jan 2027). A row more than
#: ``ahead`` seconds on is the clock having moved back, and starts again from now.
TAKE_QUOTA = text(
    "INSERT INTO aws_price_quota AS q (quota, next_at)"
    " VALUES (:quota, clock_timestamp() + make_interval(secs => :interval))"
    " ON CONFLICT (quota) DO UPDATE SET next_at = CASE"
    " WHEN q.next_at > clock_timestamp() + make_interval(secs => :ahead) THEN clock_timestamp()"
    " ELSE greatest(q.next_at, clock_timestamp()) END + make_interval(secs => :interval)"
    " RETURNING greatest(0, extract(epoch FROM q.next_at - clock_timestamp()) - :window)::float8"
    " AS wait"
)


#: The booking's own lock timeout (``QUOTA_LOCK_TIMEOUT_S``), for its transaction only:
#: ``set_config`` with ``is_local`` true ("the new value will only apply during the current
#: transaction", PostgreSQL 16 §9.27.1) is ``SET LOCAL`` ("The effects of SET LOCAL last only
#: till the end of the current transaction", PostgreSQL 16, SET), so the connection goes back to
#: the pool with none. A booking that waits longer for the row's lock fails with
#: ``lock_not_available`` (55P03): "Abort any statement that waits longer than the specified
#: amount of time while attempting to acquire a lock" (PostgreSQL 16, lock_timeout).
QUOTA_LOCK_TIMEOUT = text("SELECT set_config('lock_timeout', :timeout, true)")


class SharedBucket:
    """The account's GetProducts bucket, shared by every process through ``aws_price_quota``
    (module doc, pacing; review #262 RN3), paced a tenth under AWS's (``PACED_BURST``,
    ``PACED_RATE``). ``take`` books the next start on the row, on a connection of the main pool
    held for that one statement and its commit (waiting at most ``QUOTA_LOCK_TIMEOUT_S`` for the
    row's lock), then sleeps with none held. The caller must hold no connection of that pool
    itself (``refresh_prices`` fetches with no transaction open).

    A booking that fails (the database unreachable, the table missing, the pool busy for its
    whole timeout, the row held past the lock timeout) paces that call with the job's own
    ``TokenBucket``, and the calls after it for ``QUOTA_RETRY_S``; then the row is tried again
    (review #280 N3). ``costmap.prices.quota_unshared`` is logged once each time the job starts
    pacing alone, not at every failed try.

    The job's own bucket holds one call: ``rate`` a second with no burst (review #280 NR2). A
    row held past the lock timeout times out every job's booking at about the same moment, so
    jobs fall back together; with the whole burst each, N jobs sent N x 9 calls at once. Now each
    spell starts with one token, and an idle gap inside a spell does not fill the bucket either.
    N jobs alone still send N x 4.5 a second, more than AWS's 5 once N is 2: the accepted
    fail-open, bounded by the spell (one minute, then the row again), botocore's retries and the
    group failing for the run."""

    def __init__(
        self,
        engine: AsyncEngine | None = None,
        *,
        quota: str = GET_PRODUCTS_QUOTA,
        rate: float = PACED_RATE,
        burst: int = PACED_BURST,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._engine = engine
        self.quota = quota
        self.rate = rate
        self.burst = burst
        self._sleep = sleep
        self._clock = clock
        #: The job's own bucket while it paces alone: one call, no burst (class doc, NR2).
        self._local = TokenBucket(rate, 1, clock=clock, sleep=sleep)
        #: While pacing alone: when to try the row again (``None`` while shared).
        self._retry_at: float | None = None

    async def take(self) -> None:
        if self._retry_at is None or self._clock() >= self._retry_at:
            try:
                wait = await self._reserve()
            except (SQLAlchemyError, OSError) as exc:
                if self._retry_at is None:
                    log.warning("costmap.prices.quota_unshared", error=error_summary(exc))
                self._retry_at = self._clock() + QUOTA_RETRY_S
            else:
                self._retry_at = None
                if wait > 0:
                    await self._sleep(wait)
                return
        await self._local.take()

    async def _reserve(self) -> float:
        """Seconds to wait before the booked call may start (0 when the bucket has room)."""
        params = {
            "quota": self.quota,
            "interval": 1 / self.rate,
            "window": self.burst / self.rate,
            "ahead": QUOTA_AHEAD_S,
        }
        async with (self._engine or get_engine()).begin() as conn:
            await conn.execute(QUOTA_LOCK_TIMEOUT, {"timeout": f"{QUOTA_LOCK_TIMEOUT_S}s"})
            return float((await conn.execute(TAKE_QUOTA, params)).scalar_one())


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


async def get_products(client: Any, ref: PriceRef, region: str, bucket: Bucket) -> list[str]:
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
    """``get_products`` with our session, paced by the account's bucket (``SharedBucket``)."""
    client = ours_session().client("pricing", region_name=PRICING_REGION)
    bucket = SharedBucket()

    async def fetch(ref: PriceRef, region: str) -> list[str]:
        return await get_products(client, ref, region, bucket)

    return fetch


Key = tuple[str, str, str]


def ref_key(ref: PriceRef, region: str) -> Key:
    if ref.by_variant:  # never a fetched ref (those are concrete); kept apart all the same
        both = {"filters": ref.filters, "by_variant": ref.by_variant}
        return (ref.service, region, json.dumps(both, sort_keys=True))
    return (ref.service, region, json.dumps(ref.filters, sort_keys=True))


def listed_ref(service: str, region: str, filters_key: str) -> PriceRef | None:
    """The ref an ``aws_price_listed`` row records, or ``None`` when the row holds none.

    Every row ``refresh_prices`` records has ``ref_key``'s third part as ``filters_key``:
    ``json.dumps(ref.filters, sort_keys=True)``, since only concrete refs are fetched
    (``api_filters`` refuses ``by_variant``). The filters and the Region are all a fetch sends
    (``unit_convert`` only prices), so the ref is rebuilt exactly, and checked by working its key
    out again. A row that does not come back to its own key is no ref any caller reads: every
    caller looks rows up by ``ref_key`` of its own refs."""
    try:
        ref = PriceRef(service=service, filters=json.loads(filters_key))
    except (ValueError, ValidationError):  # not JSON, not str -> str, or a bad filter
        return None
    # Built from ``filters`` alone, so it has no ``by_variant`` (review #239 N6: a check for one
    # could never fire); a by_variant key is no ``filters`` JSON and fails the line above.
    if ref_key(ref, region) != (service, region, filters_key):
        return None
    return ref


@dataclass
class RefreshResult:
    ok: list[tuple[str, str]] = field(default_factory=list)
    #: (service, Region, error code): nothing written for the group.
    failed: list[tuple[str, str, str]] = field(default_factory=list)
    #: Refs whose fetch succeeded but found no product (``ref_key``): those asked for, and those
    #: a version switch fetched again (PRICE-GROUP) that AWS no longer lists.
    empty: set[tuple[str, str, str]] = field(default_factory=set)
    #: Refs a written switch fetched again and could not read, with the error code: a failure
    #: that would come back every time (``REPEATING_ERRORS``; review #239 S2). Their rows stay
    #: under the old version, so their callers read them as couldn't price, never zero. Each is
    #: also an ``aws_price_attempt`` row with that code (#239 follow-up n3).
    unfetched: dict[tuple[str, str, str], str] = field(default_factory=dict)
    #: Refs a written switch should have widened beyond ``MAX_WIDEN_REFS``: not fetched, left
    #: under the old version until their own caller asks again (#239 follow-up n2).
    deferred: set[tuple[str, str, str]] = field(default_factory=set)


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


#: A record moves forward only (review #239 S1): versions are the publication time in digits.
#: A ref a caller asked for: its ``asked_at`` moves too (n2).
RECORD_LISTED = text(
    "INSERT INTO aws_price_listed (service, region, filters_key, version, fetched_at, asked_at)"
    " VALUES (:service, :region, :filters_key, :version, :fetched_at, :fetched_at)"
    " ON CONFLICT (service, region, filters_key)"
    " DO UPDATE SET version = EXCLUDED.version, fetched_at = EXCLUDED.fetched_at,"
    " asked_at = EXCLUDED.asked_at"
    " WHERE aws_price_listed.version <= EXCLUDED.version"
)
#: A ref a switch widened (it has a record: ``GROUP_LISTED`` found it): its version only.
RECORD_WIDENED = text(
    "UPDATE aws_price_listed SET version = :version, fetched_at = :fetched_at"
    " WHERE service = :service AND region = :region AND filters_key = :filters_key"
    " AND version <= :version"
)
LISTED = text(
    "SELECT service, region, filters_key, version FROM aws_price_listed"
    " WHERE region = ANY(:regions)"
)
#: The group's records a caller asked for since ``:since``, the most recently asked first (n2).
GROUP_LISTED = text(
    "SELECT filters_key, version FROM aws_price_listed"
    " WHERE service = :service AND region = :region AND asked_at > :since"
    " ORDER BY asked_at DESC, filters_key"
)


#: The current version's SKUs, with its publication time: the newest AWS published (module doc,
#: "Which version is current"; the same order as ``CURRENT_RATES``).
CURRENT_SKUS = text(
    "WITH cur AS ("
    " SELECT version, publication_date FROM aws_price_rate"
    " WHERE service = :service AND region = :region"
    " ORDER BY publication_date DESC, version DESC, fetched_at DESC LIMIT 1)"
    " SELECT DISTINCT r.sku, r.version, r.attrs, cur.publication_date AS published"
    " FROM aws_price_rate r JOIN cur USING (version)"
    " WHERE r.service = :service AND r.region = :region"
)


def _error_code(exc: Exception) -> str:
    if isinstance(exc, ClientError):
        return str(exc.response.get("Error", {}).get("Code", "ClientError"))
    return type(exc).__name__


#: The errors of a fetch that would come back on every fetch of the same ref: a malformed
#: document (a missing key, not JSON), a price that is not a number, the page cap.
REPEATING_ERRORS = (ValueError, KeyError, InvalidOperation, PageCapError)
#: A fetch's errors that fail its (service, Region) only: those, and the ones that pass (a
#: throttle, AWS unreachable). The run goes on to the next group.
FETCH_ERRORS = (ClientError, BotoCoreError, *REPEATING_ERRORS)


@dataclass
class _Fetched:
    """What one group's fetches returned so far: rows by (SKU, term, version), and the refs that
    returned products (``listed``), none (``empty``), or, widened, could not be read
    (``unfetched``, with the error code)."""

    rows: dict[tuple[str, str, str], RateRow] = field(default_factory=dict)
    listed: set[Key] = field(default_factory=set)
    empty: set[Key] = field(default_factory=set)
    unfetched: dict[Key, str] = field(default_factory=dict)
    deferred: set[Key] = field(default_factory=set)


async def _fetch_refs(
    fetch: Fetch, region: str, refs: Mapping[Key, PriceRef], fetched_at: datetime, into: _Fetched
) -> None:
    """Fetch ``refs`` in key order into ``into``. Never called with a transaction open."""
    for key, ref in sorted(refs.items()):
        docs = await fetch(ref, region)
        (into.listed if docs else into.empty).add(key)
        for row in rows_from_price_list(ref.service, region, docs, fetched_at):
            into.rows[(row.sku, row.term, row.version)] = row


async def _widen(
    fetch: Fetch, region: str, refs: Mapping[Key, PriceRef], fetched_at: datetime, into: _Fetched
) -> None:
    """Fetch the refs a switch must cover, one at a time, into ``into``. One whose fetch fails in
    a way that would come back every time (``REPEATING_ERRORS``) is logged and kept apart in
    ``into.unfetched`` (review #239 S2): it adds no row and no record, so it does not hold the
    group. A failure that passes (``ClientError``, ``BotoCoreError``) is raised, and the switch
    is refused. Never called with a transaction open."""
    for key, ref in sorted(refs.items()):
        one = _Fetched()
        try:
            await _fetch_refs(fetch, region, {key: ref}, fetched_at, one)
        except (ClientError, BotoCoreError):
            raise  # a throttle, AWS unreachable: refuse, and the next run tries again
        except REPEATING_ERRORS as exc:
            code = _error_code(exc)
            log.warning("costmap.prices.widen_unfetched", service=key[0], region=region, error=code)
            into.unfetched[key] = code
            continue
        into.rows.update(one.rows)
        into.listed |= one.listed
        into.empty |= one.empty


def _older(got: _Fetched, current: Sequence[Any]) -> bool:
    """Whether a fetch in another version than the current one is older by either key (module
    doc, "Which version is current"): the card would not read it, or the listed records could
    not move to it. Only for a fetch of one version (``_write_group``)."""
    version = next(iter({r.version for r in got.rows.values()}))
    published = max(r.publication_date for r in got.rows.values())
    return version < str(current[0].version) or published < current[0].published


async def _not_covered(
    db: AsyncSession,
    service: str,
    region: str,
    version: str,
    have: Collection[Key],
    since: datetime,
) -> dict[Key, PriceRef]:
    """The refs fetched in full under ``version`` (the group's current one), and asked for by a
    caller since ``since``, that this write has not fetched (nor left out: ``have``): a new
    version must cover them too. The most recently asked first. In the write's transaction."""
    out: dict[Key, PriceRef] = {}
    params = {"service": service, "region": region, "since": since}
    for row in (await db.execute(GROUP_LISTED, params)).all():
        key = (service, region, str(row.filters_key))
        if str(row.version) != version or key in have:
            continue
        ref = listed_ref(service, region, key[2])
        if ref is None:
            log.warning("costmap.prices.listed_unreadable", service=service, region=region)
            continue
        out[key] = ref
    return out


async def _write_group(
    db: AsyncSession,
    fetch: Fetch,
    service: str,
    region: str,
    members: Mapping[Key, PriceRef],
    got: _Fetched,
    fetched_at: datetime,
) -> str | None:
    """Write one group's fetch, all or nothing; ``None`` when written, else why not. A switch to
    a new version first covers the refs fetched in full under the current one (module doc,
    PRICE-GROUP): the transaction ends, they are fetched with none open, and it starts again.
    A fetch older than the current version is never written ("stale_version")."""
    widened: dict[Key, PriceRef] = {}
    since = fetched_at - timedelta(days=LISTED_ASKED_DAYS)
    for rounds in range(MAX_WIDEN_ROUNDS + 1):
        versions = {r.version for r in got.rows.values()}
        if len(versions) > 1:
            return "mixed_versions"
        new_version = next(iter(versions), None)
        async with db.begin():
            # First: another writer of this group finishes (or starts) before this one reads.
            await db.execute(LOCK_GROUP, {"k": group_lock_key(service, region)})
            current = (await db.execute(CURRENT_SKUS, {"service": service, "region": region})).all()
            switching = new_version is not None and bool(current)
            switching = switching and current[0].version != new_version
            if switching and _older(got, current):
                # Another writer switched to a newer version meanwhile, or this run asked
                # before AWS published: writing would split the card from the listed records.
                log.info("costmap.prices.stale_version", service=service, region=region)
                return "stale_version"
            need: dict[Key, PriceRef] = {}
            if switching:
                have = {*members, *widened, *got.deferred}
                cur = str(current[0].version)
                need = await _not_covered(db, service, region, cur, have, since)
                _cap(need, MAX_WIDEN_REFS - len(widened), got, service, region)
            if not need:
                return await _write_rows(
                    db, service, region, members, got, current, switching, fetched_at
                )
        # The transaction has ended (lock released, connection given back): fetch now.
        if rounds == MAX_WIDEN_ROUNDS:
            break
        log.info("costmap.prices.widen", service=service, region=region, refs=len(need))
        try:
            await _widen(fetch, region, need, fetched_at, got)
        except FETCH_ERRORS as exc:
            # A throttle that outlasted botocore's retries, AWS unreachable: the switch is
            # refused, the old version stays, and the next run tries again (PRICE-QUOTA).
            log.warning(
                "costmap.prices.widen_failed",
                service=service,
                region=region,
                error=error_summary(exc),
            )
            return _error_code(exc)
        widened.update(need)
    # Our own writers kept recording refs under the current version (review #239 N2): not AWS
    # publishing, so no miss; the next run asks again.
    log.warning("costmap.prices.switch_refused", service=service, region=region)
    return "group_busy"


def _cap(need: dict[Key, PriceRef], room: int, got: _Fetched, service: str, region: str) -> None:
    """Keep the first ``room`` refs of ``need`` (the most recently asked); the rest are left out
    of this switch (``got.deferred``) and do not hold it (module doc, bounded widening)."""
    over = list(need)[max(room, 0) :]
    if not over:
        return
    for key in over:
        del need[key]
    got.deferred.update(over)
    log.warning("costmap.prices.widen_deferred", service=service, region=region, refs=len(over))


async def _write_rows(
    db: AsyncSession,
    service: str,
    region: str,
    members: Mapping[Key, PriceRef],
    got: _Fetched,
    current: Sequence[Any],
    switching: bool,
    fetched_at: datetime,
) -> str | None:
    """Insert the group's rows and record its refs fetched in full, in the caller's
    transaction (``_write_group``); ``"partial_version"`` instead when a switch would drop a SKU
    of the current version that the asked refs match."""
    rows = got.rows
    new_version = next(iter({r.version for r in rows.values()}), None)
    # The card reads one version per (service, Region): a new version becomes current only if
    # this fetch covered every SKU of the current one that the asked refs match (review #168
    # M5, #181 review I1: a SKU cached under an older or narrower ref, or fetched for one
    # report, never blocks the new version for good).
    if switching:
        fetched_skus = {r.sku for r in rows.values()}
        wanted = [fetched_filters(ref) for ref in members.values()]
        asked = {c.sku for c in current if any(matches(dict(c.attrs), f) for f in wanted)}
        if asked - fetched_skus:
            return "partial_version"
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
    # Same transaction: a ref counts as fetched in full only if its rows are stored. A ref a
    # caller asked for is asked again; a widened one only moves to the new version (n2).
    for key in sorted(got.listed if new_version is not None else ()):
        await db.execute(
            RECORD_LISTED if key in members else RECORD_WIDENED,
            {
                "service": service,
                "region": region,
                "filters_key": key[2],
                "version": new_version,
                "fetched_at": fetched_at,
            },
        )
    # A widened ref that could not be read is an attempt that failed, with its code (n3).
    await record_attempts(db, got.unfetched, fetched_at)
    return None


async def refresh_prices(
    db: AsyncSession,
    refs: Iterable[tuple[PriceRef, str]],
    *,
    fetch: Fetch | None = None,
    now: datetime | None = None,
) -> RefreshResult:
    """Fetch and cache the refs, all or nothing per (service, Region). ``db`` must not be in a
    transaction: each group commits on its own, and no Price List call is made while one is
    open (ADR-029 §8)."""
    fetch = fetch or default_fetch()
    fetched_at = now or datetime.now(UTC)
    groups: dict[tuple[str, str], dict[Key, PriceRef]] = defaultdict(dict)
    for ref, region in refs:
        if ref.service == SPOT_SERVICE:
            continue  # not in the Price List (refresh_spot)
        groups[(ref.service, region)][ref_key(ref, region)] = ref
    result = RefreshResult()
    for (service, region), members in sorted(groups.items()):
        got = _Fetched()
        try:
            await _fetch_refs(fetch, region, members, fetched_at, got)
        except FETCH_ERRORS as exc:
            # One bad answer fails this (service, Region) only; the run goes on.
            log.warning(
                "costmap.prices.fetch_failed",
                service=service,
                region=region,
                error=error_summary(exc),
            )
            result.failed.append((service, region, _error_code(exc)))
            continue
        failure = await _write_group(db, fetch, service, region, members, got, fetched_at)
        if failure is not None:
            result.failed.append((service, region, failure))
            continue
        result.ok.append((service, region))
        result.empty |= got.empty
        result.unfetched.update(got.unfetched)
        result.deferred |= got.deferred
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
    as ``ThrottlingException``, ``partial_version``, ``mixed_versions``, ``stale_version``,
    ``group_busy``, ``PageCapError``), ``no_product``, or ``ok``."""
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


#: Each (service, Region)'s newest version AWS published (module doc, "Which version is
#: current"; review #239 S1: never the run that started last). The services of each Region are
#: walked on ``aws_price_rate_version_idx``, one index entry each: the first in the Region, then
#: the first after the last service found ("Using RECURSIVE, a WITH query can refer to its own
#: output", PostgreSQL 16 §7.8.2), the same rows as ``DISTINCT ON (service, region)`` in that
#: order without reading every version (module doc, n1). ``OFFSET 0`` keeps each group's read
#: a scan of its own rows.
CURRENT_RATES = text(
    "WITH RECURSIVE cur AS ("
    " SELECT f.service, f.region, f.version"
    " FROM (SELECT DISTINCT unnest(CAST(:regions AS text[])) AS region) AS q"
    " CROSS JOIN LATERAL ("
    " SELECT service, region, version FROM aws_price_rate WHERE region = q.region"
    " ORDER BY region, service, publication_date DESC, version DESC, fetched_at DESC"
    " LIMIT 1) AS f"
    " UNION ALL"
    " SELECT n.service, n.region, n.version FROM cur"
    " CROSS JOIN LATERAL ("
    " SELECT service, region, version FROM aws_price_rate"
    " WHERE region = cur.region AND service > cur.service"
    " ORDER BY region, service, publication_date DESC, version DESC, fetched_at DESC"
    " LIMIT 1) AS n)"
    " SELECT r.service, r.region, r.sku, r.term, r.unit, r.usd, r.attrs, r.version,"
    " r.publication_date, r.effective_date, r.fetched_at"
    " FROM cur CROSS JOIN LATERAL ("
    " SELECT * FROM aws_price_rate x"
    " WHERE x.region = cur.region AND x.service = cur.service AND x.version = cur.version"
    " OFFSET 0) AS r"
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
