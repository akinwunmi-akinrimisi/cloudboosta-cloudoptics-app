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

**M9's capacity units** (5b-MOVES PR A2; ``arch.lcus``). The route reads each ALB's hourly
``ConsumedLCUs`` from the series the workload profile already stores (``map_metric_series``).
For the ALBs of an application's M9 groups with no fresh series it queues ``costmap.arch_lcus``
(per application; one run per connection at a time), which reads only those ALBs, with the
customer's resource role and through ``cw_reader``: every call is reserved first against the
connection's accepted monthly CloudWatch read limit and the workspace's daily metrics budget,
and counted in the month's spend. The job:

- runs only while the moves are on for the workspace, for a usable, mapped connection whose
  admin accepted the CloudWatch charge (``cw_accepted_at``), and for an application of it;
- never creates or raises a limit: a new month starts from the last accepted one, as the
  profile's does; with none it reads nothing (``no_limit``);
- on a refusal of the month's limit pauses the month, as the profile does (``paused``); on a
  refusal of the daily budget waits for the next UTC day (``deferred``);
- on a failed call logs the error's class and AWS's code only (``logs.error_summary``) and is
  queued again (``BACKOFF``).
"""

from __future__ import annotations

import hashlib
import json
import re
import uuid
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from datetime import UTC, datetime, time, timedelta
from decimal import Decimal
from typing import Literal

import procrastinate
import structlog
from botocore.exceptions import BotoCoreError, ClientError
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
from cloudoptics.costmap import build, costs, cw_reader, price_source, profile_jobs
from cloudoptics.costmap.arch import detect, lcus
from cloudoptics.costmap.arch.prices import UNCACHED
from cloudoptics.costmap.jobs import _after_commit_run
from cloudoptics.costmap.model import MapNodeRecord
from cloudoptics.costmap.options.rates import CouldntPrice, RateCard
from cloudoptics.costmap.options.schema import PriceRef
from cloudoptics.costmap.profile import plan
from cloudoptics.costmap.profile.series import Series
from cloudoptics.inventory.scanner import USABLE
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


# --- M9's capacity units (5b-MOVES PR A2) --------------------------------------------------------

LCU_TASK = "costmap:costmap.arch_lcus"
LCU_LOCK = "costmap-arch-lcus"
#: The STS session name's job part (``connectors.aws.session_name``).
SESSION_JOB = "map-moves"
#: The most ALBs of one application read in a run (one ``GetMetricData`` call holds 500).
MAX_ALBS = 200

LcuStatus = Literal["off", "skipped", "fresh", "no_limit", "read", "paused", "deferred", "failed"]

ALB_MEMBERS = text(
    "SELECT n.node_id, n.kind, n.arn, n.native_id, n.account_id, n.region, n.az, n.vpc_id, "
    "n.subnet_id, n.name, n.tags, n.cfn_stack, n.attrs FROM map_membership m "
    "JOIN map_node n ON n.snapshot_id = m.snapshot_id AND n.node_id = m.node_id "
    "WHERE m.snapshot_id = :s AND m.group_id = :g AND m.share > 0 AND n.kind = 'alb' "
    "ORDER BY n.node_id LIMIT :limit"
)
GROUP_CONNECTION = text("SELECT connection_id FROM map_group WHERE id = :g")
# What the route says when an ALB has no fresh series: the connection's CloudWatch state and
# this month's limit (a paused month, or one used up).
CW_STATE = text(
    "SELECT c.status, c.provider = 'aws' AND c.map_access = 'on' AS mapped, "
    "c.cw_accepted_at IS NOT NULL AS accepted, "
    "EXISTS (SELECT 1 FROM map_cw_budget b WHERE b.connection_id = c.id) AS limited, "
    "coalesce((SELECT b.paused_at IS NOT NULL OR b.used_metrics >= b.cap_metrics "
    "FROM map_cw_budget b WHERE b.connection_id = c.id AND b.month = :m), false) AS full "
    "FROM cloud_connection c WHERE c.id = :c"
)


def m9_albs(nodes: Iterable[MapNodeRecord]) -> list[MapNodeRecord]:
    """The ALBs of the application's M9 groups (two or more in one VPC with one scheme)."""
    return [x for xs in lcus.groups(nodes).values() for x in xs]


async def stored_lcus(
    db: AsyncSession, connection_id: uuid.UUID, albs: Iterable[MapNodeRecord]
) -> dict[str, Series]:
    """Series key -> the stored hourly ``ConsumedLCUs`` series (the profile's or this job's)."""
    keys = sorted({lcus.key(x) for x in albs})
    if not keys:
        return {}
    got = await profile_jobs._stored(db, connection_id, keys)
    return {key: series for (key, period), series in got.items() if period == lcus.PERIOD}


async def lcu_reason(
    db: AsyncSession,
    connection_id: uuid.UUID,
    unread: Sequence[MapNodeRecord],
    now: datetime,
) -> tuple[str | None, bool]:
    """Why the ``unread`` ALBs have no capacity units, and whether the job should read them:
    never while the connection can't be read, its admin hasn't accepted the CloudWatch charge,
    this month's limit is reached or no account of theirs has the resource role."""
    state = (
        await db.execute(CW_STATE, {"c": connection_id, "m": profile_jobs.month_of(now.date())})
    ).first()
    if state is None or state.status not in USABLE or not state.mapped:
        return None, False
    if not state.accepted or not state.limited:
        return detect.LCU_NOT_ACCEPTED, False
    if state.full:
        return detect.LCU_MONTH_LIMIT, False
    access = {
        str(r.provider_account_id).strip(): bool(r.resource_access)
        for r in await db.execute(profile_jobs.ACCESS, {"c": connection_id})
    }
    if not any(access.get(x.account_id, False) for x in unread):
        return detect.LCU_NO_ROLE, False
    return detect.LCU_READING, True


async def defer_lcus(
    tenant_id: uuid.UUID,
    connection_id: uuid.UUID,
    group_id: uuid.UUID,
    *,
    attempt: int = 0,
    at: datetime | None = None,
) -> None:
    """Queue the read once per application (its queueing lock), one run per connection at a
    time. A retry (``at``) waits as a ``mutex`` job, holding the queueing lock, so reading the
    page meanwhile queues nothing."""
    from cloudoptics.platform import jobs

    app, lock = jobs.get_job_app(), f"{LCU_LOCK}:{group_id}"
    await jobs.defer_once(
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
    )


def lcus_after_commit(
    session: AsyncSession, tenant_id: uuid.UUID, connection_id: uuid.UUID, group_id: uuid.UUID
) -> None:
    """Queue the read once ``session``'s transaction commits (queued jobs only, while the moves
    are on for the workspace)."""
    settings = get_settings()
    if settings.jobs_mode != "queue" or not settings.moves_enabled(tenant_id):
        return

    async def queue() -> None:
        try:
            await defer_lcus(tenant_id, connection_id, group_id)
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


def _queries(albs: Sequence[MapNodeRecord], at: datetime) -> list[plan.MetricQuery]:
    start, end = lcus.window(at)
    return [
        plan.MetricQuery(
            metric_key=lcus.key(x),
            namespace=plan.ALB,
            metric=lcus.METRIC,
            dimensions=(("LoadBalancer", lcus.dimension(x)),),
            stat=lcus.STAT,
            tier="H",
            start=start,
            end=end,
            account_id=x.account_id,
            region=str(x.region),
        )
        for x in albs
    ]


async def _read_lcus(
    db: AsyncSession,
    tenant_id: uuid.UUID,
    connection_id: uuid.UUID,
    albs: Sequence[MapNodeRecord],
    access: Mapping[str, bool],
    role: tuple[str, str | None],
    at: datetime,
    rates: Mapping[str, Decimal],
) -> LcuStatus:
    """Read and store each call, account by account; an account without the resource role is
    left unread (the route says so)."""
    external_id, stack = role
    factory = get_session_factory()
    by_account: dict[str, list[MapNodeRecord]] = defaultdict(list)
    for x in albs:
        by_account[x.account_id].append(x)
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
        except (ClientError, BotoCoreError, cw_reader.PlanError) as exc:
            log.warning(
                "costmap.arch_lcus.read_failed",
                connection_id=str(connection_id),
                error=error_summary(exc),
            )
            return "failed"
    return "read"


async def arch_lcus_run(
    tenant_id: uuid.UUID,
    connection_id: uuid.UUID,
    group_id: uuid.UUID,
    *,
    now: datetime | None = None,
    attempt: int = 0,
) -> LcuStatus:
    """Read the ``ConsumedLCUs`` of the application's M9 ALBs with no fresh series (see the
    module docstring). Returns what happened."""
    if not get_settings().moves_enabled(tenant_id):
        return "off"
    at = now or datetime.now(UTC)
    month = profile_jobs.month_of(at.date())
    async with get_sessionmaker()() as db:
        async with db.begin():
            await scope(db, tenant_id=tenant_id)
            try:
                conn = await get_connection(db, connection_id)
            except ConnectionNotFoundError:
                return "skipped"
            state = (await db.execute(profile_jobs.CONNECTION_STATE, {"c": connection_id})).one()
            owner = (await db.execute(GROUP_CONNECTION, {"g": group_id})).scalar_one_or_none()
            snapshot = await costs.newest_costed_snapshot(db, connection_id)
            if (
                conn.status not in USABLE
                or not state.mapped
                or state.cw_accepted_at is None
                or owner != connection_id
                or snapshot is None
            ):
                return "skipped"
            rows = await db.execute(ALB_MEMBERS, {"s": snapshot, "g": group_id, "limit": MAX_ALBS})
            albs = m9_albs(build._record(r) for r in rows)
            stored = await stored_lcus(db, connection_id, albs)
            todo = [x for x in albs if lcus.read(stored.get(lcus.key(x)), at) is None]
            if not todo:
                return "fresh"
            budget = (
                await db.execute(profile_jobs.BUDGET, {"c": connection_id, "m": month})
            ).first()
            if budget is None:
                # A new month starts from the last accepted limit; none is never made up here.
                cap = (
                    await db.execute(profile_jobs.LATEST_CAP, {"c": connection_id})
                ).scalar_one_or_none()
                if cap is None:
                    return "no_limit"
                await db.execute(
                    profile_jobs.ENSURE_BUDGET,
                    {"t": tenant_id, "c": connection_id, "m": month, "cap": cap},
                )
                budget = (
                    await db.execute(profile_jobs.BUDGET, {"c": connection_id, "m": month})
                ).one()
            if budget.paused_at is not None:
                return "paused"
            access = {
                str(r.provider_account_id).strip(): bool(r.resource_access)
                for r in await db.execute(profile_jobs.ACCESS, {"c": connection_id})
            }
            role = (
                get_encryptor().decrypt(bytes(conn.external_id_enc), tenant_id),
                conn.stack_name,
            )
            rates = await _cw_rates(db, sorted({str(x.region) for x in todo}), at)
        status = await _read_lcus(db, tenant_id, connection_id, todo, access, role, at, rates)
    log.info(
        "costmap.arch_lcus.done",
        connection_id=str(connection_id),
        status=status,
        albs=len(todo),
        attempt=attempt,
    )
    if status in ("deferred", "failed") and attempt < len(BACKOFF):
        # The daily budget refused: the next UTC day. A call failed: after ``BACKOFF``. Then
        # left; the next read of the page queues it again.
        at_next = (
            datetime.combine(at.date() + timedelta(days=1), time(0, 5), UTC)
            if status == "deferred"
            else at + BACKOFF[attempt]
        )
        try:
            await defer_lcus(tenant_id, connection_id, group_id, attempt=attempt + 1, at=at_next)
        except Exception as exc:
            log.warning("costmap.arch_lcus.not_queued", error=error_summary(exc))
    return status


def _uuid(value: str) -> uuid.UUID | None:
    try:
        return uuid.UUID(value)
    except ValueError:
        return None


@blueprint.task(name="costmap.arch_lcus", queue=QUEUE, retry=0)
async def arch_lcus(tenant_id: str, connection_id: str, group_id: str, attempt: str = "0") -> str:
    ids = [_uuid(tenant_id), _uuid(connection_id), _uuid(group_id)]
    if any(i is None for i in ids):
        return "skipped"
    t, c, g = (i for i in ids if i is not None)
    return await arch_lcus_run(t, c, g, attempt=int(attempt) if attempt.isdigit() else 0)
