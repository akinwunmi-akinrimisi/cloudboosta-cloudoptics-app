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

**M9's capacity units and requests** (5b-MOVES PR A2; ``arch.lcus``). The route reads each
ALB's hourly ``ConsumedLCUs``, and its request metrics where a merge adds paid rule evaluations
(PR #279 reviews S1 and n-r1-1), from the series the workload profile already stores
(``map_metric_series``). When a card shown waits for a series not stored fresh
(``ArchPlan.reads``, after the moves kept before: an ALB M10 removes is never asked for) it
queues ``costmap.arch_lcus`` (per application; one run per connection at a time). The job makes
the same plan (``arch_routes.planned``) and reads only those series (review n-r1-7), with the
customer's resource role and through ``cw_reader``: every call is reserved first against the
connection's accepted monthly CloudWatch read limit and the workspace's daily metrics budget,
and counted in the month's spend. The job:

- runs only while the moves are on for the workspace, for a usable, mapped connection whose
  admin accepted the CloudWatch charge (``cw_accepted_at``), and for an application of it, on
  its first ``MAX_ALBS`` ALBs (the route names the others "not read");
- never creates or raises a limit: a new month starts from the last accepted one, as the
  profile's does; with none it reads nothing (``no_limit``);
- on a refusal of the month's limit pauses the month, as the profile does (``paused``); on a
  refusal of the daily budget waits for the next UTC day with the same try (``deferred``: a wait
  is no try, review n-r1-6);
- on any error but cancellation (review n-r1-4: an AWS error, our broker's renewal in progress,
  a database error, or running past ``READ_DEADLINE_S``, a minute inside the worker's deadline)
  logs the error's class and AWS's code only (``logs.error_summary``) and backs off
  (``BACKOFF``); after the last retry fails it is tried once more ``FAILED_WAIT`` later; after
  that one fails too, the next round starts ``REST`` later.

Each job says why it waits (its ``wait`` argument: the day's budget, a back-off, the held try or
the week's rest; review n-r1-3), and the route says so (``lcu_state``): being read now, read
after 00:05 UTC tomorrow, tried again at about a time, failed on every try so far and tried once
more, or failed on every try and tried again in a week. While a job waits or runs, a view queues
nothing (the queueing lock holds one waiting job only; a running one is looked for too, N7).
During the week's rest a view starts the read at once only when the customer changed what the
code can see since: this month's limit raised or the stack updated (the rest job records the
limit and the stack version it saw; the charge is accepted once, before any read).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import uuid
from collections import defaultdict
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, time, timedelta
from decimal import Decimal
from typing import Any, Literal

import procrastinate
import structlog
from pydantic import ValidationError
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from cloudoptics.connectors.aws import resource_role_arn, session_name
from cloudoptics.connectors.crypto import get_encryptor
from cloudoptics.connectors.service import (
    ConnectionNotFoundError,
    get_connection,
    get_session_factory,
)
from cloudoptics.costmap import cw_reader, price_source, profile_jobs
from cloudoptics.costmap.arch import detect, lcus
from cloudoptics.costmap.arch.prices import UNCACHED
from cloudoptics.costmap.jobs import _after_commit_run
from cloudoptics.costmap.model import MapNodeRecord
from cloudoptics.costmap.options.rates import CouldntPrice, RateCard
from cloudoptics.costmap.options.schema import PriceRef
from cloudoptics.costmap.profile import plan
from cloudoptics.costmap.profile.series import Series
from cloudoptics.inventory.scanner import USABLE
from cloudoptics.metrics.puller import BUDGET_API
from cloudoptics.platform.db import get_sessionmaker, scope
from cloudoptics.platform.logs import error_summary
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
#: transfer between zones, Lambda duration and the Application Load Balancer hour (AWSELB, M9).
SERVICES = frozenset(
    {"AmazonEC2", "AmazonRDS", "AmazonElastiCache", "AWSDataTransfer", "AWSLambda", "AWSELB"}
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


# --- M9's capacity units and requests (5b-MOVES PR A2) -------------------------------------------

LCU_TASK = "costmap:costmap.arch_lcus"
LCU_LOCK = "costmap-arch-lcus"
#: The STS session name's job part (``connectors.aws.session_name``).
SESSION_JOB = "map-moves"
#: The most ALBs of one application read in a run, the first by node id of its M9 groups (one
#: ``GetMetricData`` call holds 500 metrics); the route names the others "not read".
MAX_ALBS = 200
#: After the last back-off retry failed, the read is tried once more this much later (PR #279
#: review S2), by a job held under the application's queueing lock, so views meanwhile start
#: nothing.
FAILED_WAIT = timedelta(days=1)
#: The held try's attempt: one past the last retry.
HELD = len(BACKOFF) + 1
#: The tries of a round: the first, the back-off retries and the held one.
TRIES = HELD + 1
#: After the held try failed too, the next round starts this much later (review n-r1-6), by a
#: job held under the queueing lock; a view starts it at once only when the customer changed
#: what the code can see since (``_changed``).
REST = timedelta(days=7)
#: The read stops itself this long after it starts, a minute inside the worker's deadline
#: (``platform.jobs.TASK_TIMEOUTS``: 5 minutes), so a read that runs out of time backs off like
#: any other failure (review n-r1-4).
READ_DEADLINE_S = 4 * 60

LcuStatus = Literal["off", "skipped", "fresh", "no_limit", "read", "paused", "deferred", "failed"]
#: Why a job of the read waits (its ``wait`` argument, review n-r1-3): "" queued by a view to run
#: now, the day's budget, a back-off after a failed try, the held try, or the week's rest.
Wait = Literal["", "day", "retry", "held", "rest"]

GROUP_CONNECTION = text("SELECT connection_id FROM map_group WHERE id = :g")
# What the route says when an ALB has no fresh series: the connection's CloudWatch state and
# this month's limit (a paused month, or one used up), and what the customer may have changed
# since a round of tries failed (review n-r1-6): the limit and the stack's version.
CW_STATE = text(
    "SELECT c.status, c.provider = 'aws' AND c.map_access = 'on' AS mapped, "
    "c.cw_accepted_at IS NOT NULL AS accepted, c.stack_version AS stack, "
    "EXISTS (SELECT 1 FROM map_cw_budget b WHERE b.connection_id = c.id) AS limited, "
    "coalesce((SELECT b.paused_at IS NOT NULL OR b.used_metrics >= b.cap_metrics "
    "FROM map_cw_budget b WHERE b.connection_id = c.id AND b.month = :m), false) AS full, "
    "(SELECT b.cap_metrics FROM map_cw_budget b WHERE b.connection_id = c.id "
    "AND b.month = :m) AS cap "
    "FROM cloud_connection c WHERE c.id = :c"
)
# The application's read waiting or running (PR #279 review S2, N7): one job at most waits under
# its queueing lock ("queueing_lock allows a single job in todo status"), and a running one is
# found too, so a view never queues a second beside it. Filtered on the run lock (the
# connection's), which Procrastinate indexes for todo and doing jobs.
LCU_JOB = text(
    "SELECT id, status, scheduled_at, args ->> 'attempt' AS attempt, args ->> 'wait' AS wait, "
    "args ->> 'since' AS since, args ->> 'cap' AS cap, args ->> 'stack' AS stack "
    "FROM procrastinate_jobs "
    "WHERE lock = :run AND status IN ('todo', 'doing') AND queueing_lock = :q "
    "AND args ->> 'tenant_id' = :t ORDER BY id DESC LIMIT 1"
)
# The workspace's CloudWatch metrics read today (``cw_reader.reserve``'s daily budget).
USED_TODAY = text(
    "SELECT coalesce((SELECT units FROM aws_api_usage WHERE tenant_id = :t AND day = :d "
    "AND api = :api), 0)"
)
# Drops the week's rest job when the customer changed something since (the route, before it
# queues the read now): Procrastinate's own cancel, deleting a job still waiting ("todo") only.
DROP_JOB = text("SELECT procrastinate_cancel_job_v1(:id, false, true)")
# What the rest job records, for a view to compare (``_changed``).
REST_SIGNALS = text(
    "SELECT c.stack_version AS stack, (SELECT b.cap_metrics FROM map_cw_budget b "
    "WHERE b.connection_id = c.id AND b.month = :m) AS cap "
    "FROM cloud_connection c WHERE c.id = :c"
)


def m9_albs(nodes: Iterable[MapNodeRecord]) -> list[MapNodeRecord]:
    """The ALBs of the application's M9 groups (two or more in one VPC with one scheme and one
    IP address type), by node id."""
    return sorted((x for xs in lcus.groups(nodes).values() for x in xs), key=lambda x: x.node_id)


async def stored_lcus(
    db: AsyncSession, connection_id: uuid.UUID, albs: Iterable[MapNodeRecord]
) -> dict[str, Series]:
    """Series key -> each stored hourly series M9 may read of these ALBs (``lcus.METRICS``: the
    profile's or this job's)."""
    keys = sorted({lcus.key(x, m) for x in albs for m in lcus.METRICS})
    if not keys:
        return {}
    got = await profile_jobs._stored(db, connection_id, keys)
    return {key: series for (key, period), series in got.items() if period == lcus.PERIOD}


def wanted(
    reads: Iterable[tuple[str, str]],
    albs: Iterable[MapNodeRecord],
    stored: Mapping[str, Series],
    now: datetime,
) -> list[tuple[MapNodeRecord, str]]:
    """(ALB, metric) for each series a card shown waits for (``ArchPlan.reads``) and not stored
    fresh: what the job reads, by ALB id and then in ``lcus.METRICS`` order."""
    by_id = {x.node_id: x for x in albs}
    kinds: dict[str, set[str]] = defaultdict(set)
    for i, kind in reads:
        if i in by_id:
            kinds[i].add(kind)
    return [
        (by_id[i], m)
        for i in sorted(kinds)
        for m in lcus.METRICS
        if any(m in lcus.SERIES[k] for k in kinds[i])
        and lcus.read(stored.get(lcus.key(by_id[i], m)), now) is None
    ]


def _when(at: datetime) -> str:
    at = at.astimezone(UTC)
    return f"{at:%H:%M} UTC on {at.day} {at:%b %Y}"


def _day(at: datetime) -> str:
    at = at.astimezone(UTC)
    return f"{at.day} {at:%b %Y}"


def next_day(at: datetime) -> datetime:
    """00:05 UTC the next day: the daily budget is a UTC day's."""
    return datetime.combine(at.astimezone(UTC).date() + timedelta(days=1), time(0, 5), UTC)


def _since(value: str | None) -> datetime | None:
    try:
        return datetime.fromisoformat(value) if value else None
    except ValueError:
        return None


@dataclass(frozen=True)
class LcuState:
    """What the route says of the ALBs without their series, by node id, and whether (and from
    when: None is now) it queues the read once the request commits; ``drop``: the week's rest
    job it drops first (the customer changed something since)."""

    reasons: dict[str, str] = field(default_factory=dict)
    queue: bool = False
    at: datetime | None = None
    drop: int | None = None


def _changed(job: Any, state: Any) -> bool:
    """Whether the customer changed what the code can see since every try failed (review
    n-r1-6; no new signal): this month's limit above the one the rest job saw, or the stack's
    version other than the one it saw (a signal it could not read is not compared). The charge's
    acceptance can't change meanwhile: the read runs only once it is accepted, and it is
    accepted once (``deploy_routes``)."""
    if str(job.cap or "").isdigit() and state.cap is not None and state.cap > int(job.cap):
        return True
    return job.stack is not None and (state.stack or "") != job.stack


def _waiting(job: Any, state: Any, now: datetime) -> str | None:
    """What the card says of the application's job, from why it waits (review n-r1-3), never
    from today's budget; None: the week's rest after the customer changed something (the route
    drops it and queues the read now)."""
    due = job.scheduled_at
    if job.status == "doing" or due is None or due <= now:
        return detect.LCU_READING
    wait = job.wait or ""
    if wait == "day":
        return detect.LCU_WAIT_DAY.format(when=_when(due))
    if wait == "held":
        tries = int(job.attempt) if str(job.attempt).isdigit() else HELD
        return detect.LCU_FAILED.format(tries=tries, when=_when(due))
    if wait == "rest":
        if _changed(job, state):
            return None
        since = _since(job.since)
        day = _day(since) if since is not None else _day(due - REST)
        return detect.LCU_GAVE_UP.format(tries=TRIES, day=day, when=_when(due))
    return detect.LCU_RETRY.format(when=_when(due))


async def lcu_state(
    db: AsyncSession,
    tenant_id: uuid.UUID,
    connection_id: uuid.UUID,
    group_id: uuid.UUID,
    missing: Sequence[tuple[MapNodeRecord, str]],
    past_limit: Collection[str],
    now: datetime,
) -> LcuState:
    """Why the ``missing`` series (those a card shown waits for, ``Planned.wanted``) aren't
    there, by ALB, and whether the job should read them. Never while the connection can't be
    read, its admin hasn't accepted the CloudWatch charge or this month's limit is reached; never
    for an ALB past the job's ``MAX_ALBS`` or in an account without the resource role. Otherwise
    from the application's job (``_waiting``); with none, queued now, or for 00:05 UTC tomorrow
    when today's budget can't cover the series."""
    albs = {x.node_id: x for x, _ in missing}
    if not albs:
        return LcuState()
    state = (
        await db.execute(CW_STATE, {"c": connection_id, "m": profile_jobs.month_of(now.date())})
    ).first()
    if state is None or state.status not in USABLE or not state.mapped:
        return LcuState()
    if not state.accepted or not state.limited:
        return LcuState(dict.fromkeys(albs, detect.LCU_NOT_ACCEPTED))
    if state.full:
        return LcuState(dict.fromkeys(albs, detect.LCU_MONTH_LIMIT))
    access = {
        str(r.provider_account_id).strip(): bool(r.resource_access)
        for r in await db.execute(profile_jobs.ACCESS, {"c": connection_id})
    }
    reasons: dict[str, str] = {}
    readable: list[str] = []
    for i, x in sorted(albs.items()):
        if i in past_limit:
            reasons[i] = detect.LCU_TOO_MANY.format(limit=MAX_ALBS)
        elif not access.get(x.account_id, False):
            reasons[i] = detect.LCU_NO_ROLE
        else:
            readable.append(i)
    if not readable:
        return LcuState(reasons)
    job = (
        await db.execute(
            LCU_JOB,
            {
                "run": f"{LCU_LOCK}:{connection_id}",
                "q": f"{LCU_LOCK}:{group_id}",
                "t": str(tenant_id),
            },
        )
    ).first()
    why = None if job is None else _waiting(job, state, now)
    if why is not None:
        return LcuState({**reasons, **dict.fromkeys(readable, why)})
    needed = sum(1 for x, _ in missing if x.node_id in readable)
    used = (
        await db.execute(
            USED_TODAY, {"t": tenant_id, "d": now.astimezone(UTC).date(), "api": BUDGET_API}
        )
    ).scalar_one()
    drop = None if job is None else int(job.id)
    if get_settings().metrics_daily_budget - int(used) < needed:
        at = next_day(now)
        why = detect.LCU_WAIT_DAY.format(when=_when(at))
        return LcuState({**reasons, **dict.fromkeys(readable, why)}, True, at, drop)
    return LcuState({**reasons, **dict.fromkeys(readable, detect.LCU_READING)}, True, None, drop)


async def defer_lcus(
    tenant_id: uuid.UUID,
    connection_id: uuid.UUID,
    group_id: uuid.UUID,
    *,
    attempt: int = 0,
    at: datetime | None = None,
    wait: Wait = "",
    **recorded: str,
) -> bool:
    """Queue the read once per application (its queueing lock), one run per connection at a
    time, saying why it waits (``wait``; the rest job also records what ``_changed`` compares).
    A job for later waits as a ``mutex`` job, holding the queueing lock, so reading the page
    meanwhile queues nothing. False when one was waiting already."""
    from cloudoptics.platform import jobs

    app, lock = jobs.get_job_app(), f"{LCU_LOCK}:{group_id}"
    return await jobs.defer_once(
        app,
        LCU_TASK,
        lock,
        f"{LCU_LOCK}:{connection_id}",
        schedule_at=at,
        lock_mode=None if at is None else "mutex",
        tenant_id=str(tenant_id),
        connection_id=str(connection_id),
        group_id=str(group_id),
        attempt=str(attempt),
        wait=wait,
        **recorded,
    )


def lcus_after_commit(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    connection_id: uuid.UUID,
    group_id: uuid.UUID,
    at: datetime | None = None,
) -> None:
    """Queue the read once ``session``'s transaction commits (queued jobs only, while the moves
    are on for the workspace); ``at``: not before then (tomorrow's budget)."""
    settings = get_settings()
    if settings.jobs_mode != "queue" or not settings.moves_enabled(tenant_id):
        return

    async def queue() -> None:
        try:
            await defer_lcus(
                tenant_id, connection_id, group_id, at=at, wait="" if at is None else "day"
            )
        except Exception as exc:  # nobody awaits this task: the type only (public CI logs)
            log.warning("costmap.arch_lcus.not_queued", error=error_summary(exc))

    _after_commit_run(session, queue)


async def _cw_rates(db: AsyncSession, regions: Sequence[str], at: datetime) -> dict[str, Decimal]:
    """USD per ``GetMetricData`` metric in each Region (the profile's rate card entry); a Region
    without one is left out, so its reads count as unpriced, never free."""
    card = await price_source.load_rate_card(db, sorted(regions), at.date())
    ref = profile_jobs.cw_ref()
    out: dict[str, Decimal] = {}
    for region in regions:
        got = card.resolve(ref, region, None)
        if not isinstance(got, CouldntPrice):
            out[region] = got.usd
    return out


def _queries(todo: Sequence[tuple[MapNodeRecord, str]], at: datetime) -> list[plan.MetricQuery]:
    start, end = lcus.window(at)
    return [
        plan.MetricQuery(
            metric_key=lcus.key(x, metric),
            namespace=plan.ALB,
            metric=metric,
            dimensions=(("LoadBalancer", lcus.dimension(x)),),
            stat=lcus.STAT,
            tier="H",
            start=start,
            end=end,
            account_id=x.account_id,
            region=str(x.region),
        )
        for x, metric in todo
    ]


async def _read_lcus(
    db: AsyncSession,
    tenant_id: uuid.UUID,
    connection_id: uuid.UUID,
    todo: Sequence[tuple[MapNodeRecord, str]],
    access: Mapping[str, bool],
    role: tuple[str, str | None],
    at: datetime,
    rates: Mapping[str, Decimal],
) -> LcuStatus:
    """Read and store each call, account by account; an account without the resource role is
    left unread (the route says so). Any error but a budget refusal is the caller's."""
    external_id, stack = role
    factory = get_session_factory()
    by_account: dict[str, list[tuple[MapNodeRecord, str]]] = defaultdict(list)
    for x, metric in todo:
        by_account[x.account_id].append((x, metric))
    for account_id, mine in sorted(by_account.items()):
        if not access.get(account_id, False):
            continue
        try:
            aws = factory.assume(
                resource_role_arn(account_id, stack),
                external_id,
                session_name(tenant_id, SESSION_JOB),
            )
            for call in plan.pack(_queries(mine, at)):
                got = await cw_reader.run_calls(
                    db, aws, connection_id, [call], tenant_id=tenant_id, now=at, rates=rates
                )
                async with db.begin():
                    await scope(db, tenant_id=tenant_id)
                    await cw_reader.store_series(
                        db, connection_id, got, tenant_id=tenant_id, now=at
                    )
        except cw_reader.BudgetExhausted as exc:
            if exc.reason == "day":
                return "deferred"
            async with db.begin():
                await scope(db, tenant_id=tenant_id)
                month = profile_jobs.month_of(at.date())
                await db.execute(profile_jobs.PAUSE, {"c": connection_id, "m": month})
            return "paused"
    return "read"


async def _lcus(
    tenant_id: uuid.UUID, connection_id: uuid.UUID, group_id: uuid.UUID, at: datetime
) -> tuple[LcuStatus, list[tuple[MapNodeRecord, str]]]:
    """The series a card waits for, read; and which they were."""
    # The route's plan (``planned``): imported here, as those modules import this one.
    from cloudoptics.costmap import arch_routes, cost_routes, group_routes

    month = profile_jobs.month_of(at.date())
    async with get_sessionmaker()() as db:
        async with db.begin():
            await scope(db, tenant_id=tenant_id)
            try:
                conn = await get_connection(db, connection_id)
            except ConnectionNotFoundError:
                return "skipped", []
            state = (await db.execute(profile_jobs.CONNECTION_STATE, {"c": connection_id})).one()
            owner = (await db.execute(GROUP_CONNECTION, {"g": group_id})).scalar_one_or_none()
            if (
                conn.status not in USABLE
                or not state.mapped
                or state.cw_accepted_at is None
                or owner != connection_id
            ):
                return "skipped", []
            costed = await cost_routes._costed(db, connection_id)
            if costed is None or costed.start is None:
                return "skipped", []
            group = await group_routes._group(db, tenant_id, group_id)
            got = await arch_routes.planned(db, tenant_id, group, costed, at)
            first = {x.node_id for x in got.albs[:MAX_ALBS]}
            todo = [(x, m) for x, m in got.wanted(at) if x.node_id in first]
            if not todo:
                return "fresh", []
            budget = (
                await db.execute(profile_jobs.BUDGET, {"c": connection_id, "m": month})
            ).first()
            if budget is None:
                # A new month starts from the last accepted limit; none is never made up here.
                cap = (
                    await db.execute(profile_jobs.LATEST_CAP, {"c": connection_id})
                ).scalar_one_or_none()
                if cap is None:
                    return "no_limit", todo
                await db.execute(
                    profile_jobs.ENSURE_BUDGET,
                    {"t": tenant_id, "c": connection_id, "m": month, "cap": cap},
                )
                budget = (
                    await db.execute(profile_jobs.BUDGET, {"c": connection_id, "m": month})
                ).one()
            if budget.paused_at is not None:
                return "paused", todo
            access = {
                str(r.provider_account_id).strip(): bool(r.resource_access)
                for r in await db.execute(profile_jobs.ACCESS, {"c": connection_id})
            }
            role = (
                get_encryptor().decrypt(bytes(conn.external_id_enc), tenant_id),
                conn.stack_name,
            )
            rates = await _cw_rates(db, sorted({str(x.region) for x, _ in todo}), at)
        return await _read_lcus(db, tenant_id, connection_id, todo, access, role, at, rates), todo


async def arch_lcus_run(
    tenant_id: uuid.UUID,
    connection_id: uuid.UUID,
    group_id: uuid.UUID,
    *,
    now: datetime | None = None,
    attempt: int = 0,
) -> LcuStatus:
    """Read the series the application's M9 cards wait for (see the module docstring). Any
    error but cancellation is a failed try and backs off (review n-r1-4). Returns what
    happened."""
    if not get_settings().moves_enabled(tenant_id):
        return "off"
    at = now or datetime.now(UTC)
    todo: list[tuple[MapNodeRecord, str]] = []
    try:
        async with asyncio.timeout(READ_DEADLINE_S):
            status, todo = await _lcus(tenant_id, connection_id, group_id, at)
    except Exception as exc:  # the class and AWS's code only (public CI logs)
        log.warning(
            "costmap.arch_lcus.read_failed",
            connection_id=str(connection_id),
            error=error_summary(exc),
        )
        status = "failed"
    log.info(
        "costmap.arch_lcus.done",
        connection_id=str(connection_id),
        status=status,
        albs=len({x.node_id for x, _ in todo}),
        metrics=len(todo),
        attempt=attempt,
    )
    if status in ("deferred", "failed"):
        await _again(tenant_id, connection_id, group_id, status, attempt, at)
    return status


async def _recorded(tenant_id: uuid.UUID, connection_id: uuid.UUID, at: datetime) -> dict[str, str]:
    """What the week's rest job records for ``_changed``: when the round failed, and this
    month's limit and the stack's version then (a signal it can't read is left out)."""
    out = {"since": at.isoformat()}
    try:
        async with get_sessionmaker()() as db, db.begin():
            await scope(db, tenant_id=tenant_id)
            month = profile_jobs.month_of(at.date())
            row = (await db.execute(REST_SIGNALS, {"c": connection_id, "m": month})).first()
    except Exception as exc:
        log.warning("costmap.arch_lcus.signals_unread", error=error_summary(exc))
        return out
    if row is not None:
        out["stack"] = row.stack or ""
        if row.cap is not None:
            out["cap"] = str(row.cap)
    return out


async def _again(
    tenant_id: uuid.UUID,
    connection_id: uuid.UUID,
    group_id: uuid.UUID,
    status: LcuStatus,
    attempt: int,
    at: datetime,
) -> None:
    """The daily budget refused: the same try at 00:05 UTC tomorrow (a wait is no try, review
    n-r1-6). A try failed: the next after ``BACKOFF``; after the last retry, the held try
    ``FAILED_WAIT`` later; after that, a new round ``REST`` later. A job the queueing lock drops
    (one queued meanwhile) is logged: that one reads instead, from its own attempt (N7)."""
    recorded: dict[str, str] = {}
    wait: Wait
    if status == "deferred":
        nxt, wait, when = attempt, "day", next_day(at)
    elif attempt < len(BACKOFF):
        nxt, wait, when = attempt + 1, "retry", at + BACKOFF[attempt]
    elif attempt < HELD:
        nxt, wait, when = HELD, "held", at + FAILED_WAIT
    else:
        nxt, wait, when = 0, "rest", at + REST
        recorded = await _recorded(tenant_id, connection_id, at)
    try:
        queued = await defer_lcus(
            tenant_id, connection_id, group_id, attempt=nxt, at=when, wait=wait, **recorded
        )
    except Exception as exc:
        log.warning("costmap.arch_lcus.not_queued", error=error_summary(exc))
        return
    if queued is False:
        log.info("costmap.arch_lcus.retry_dropped", connection_id=str(connection_id), attempt=nxt)


def _uuid(value: str) -> uuid.UUID | None:
    try:
        return uuid.UUID(value)
    except ValueError:
        return None


@blueprint.task(name="costmap.arch_lcus", queue=QUEUE, retry=0)
async def arch_lcus(
    tenant_id: str,
    connection_id: str,
    group_id: str,
    attempt: str = "0",
    wait: str = "",
    since: str = "",
    cap: str = "",
    stack: str = "",
) -> str:
    """``wait``, ``since``, ``cap`` and ``stack`` are for the route to read (``lcu_state``)."""
    ids = [_uuid(tenant_id), _uuid(connection_id), _uuid(group_id)]
    if any(i is None for i in ids):
        return "skipped"
    t, c, g = (i for i in ids if i is not None)
    return await arch_lcus_run(t, c, g, attempt=int(attempt) if attempt.isdigit() else 0)
