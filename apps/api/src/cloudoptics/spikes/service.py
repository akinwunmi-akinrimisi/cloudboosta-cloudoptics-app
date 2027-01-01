"""The spike warning's hourly check of one workspace (4b-ALR, ADR-039).

``check_tenant`` runs as ``spikes.check`` (queueing lock and run lock per workspace, the job
deadline, two retries):

1. Nothing while the switch (``Settings.spike_warning``) or the workspace's setting is off, or
   while billing is on and the plan lacks ``spike_warning`` (Growth and Scale).
2. Per AWS connection whose admin accepted the CloudWatch charge: this month's read limit
   (``map_cw_budget``, made from last month's accepted cap as the profile job makes it; never
   made up or raised), then per account with the read-only resource role, per Region and source
   the bill of the last 14 days (or the inventory's running instances) shows in use: ListMetrics
   (active metrics only), then one GetMetricData read of four weeks and the hours to judge,
   through ``cw_reader.run_calls`` (each call reserved against the accepted monthly limit and
   the daily budget first; a refusal reads nothing more).
3. Each line (account, Region, source, item) is priced from the stored Price List; a missing
   price is fetched once from our own account (with the Price List cooldown) and otherwise the
   line is "couldn't estimate" with its reason (``spike_check.gaps``), never zero.
4. Each complete hour not yet judged (``detect.hours_to_judge``): a spike opens or extends the
   line's episode; ``END_HOURS`` hours that are not spikes end it.
5. Then one message for every episode not yet told, unless it is quiet hours in the workspace's
   zone or the local day's cap of messages is used: claim, send, record (``notifications.once``),
   so an unclear outcome is never sent again.

Logs carry ids and error types only (``platform.logs.error_summary``).
"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any, Literal

from botocore.exceptions import BotoCoreError, ClientError
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.concurrency import run_in_threadpool

from cloudoptics.anomalies.service import load_settings as load_alert_settings
from cloudoptics.billing import catalogue
from cloudoptics.billing import service as billing
from cloudoptics.connectors.aws import AssumedSession, resource_role_arn, session_name
from cloudoptics.connectors.crypto import get_encryptor
from cloudoptics.connectors.service import get_session_factory
from cloudoptics.costmap import cw_reader, price_source
from cloudoptics.costmap.options.rates import CouldntPrice, RateCard
from cloudoptics.costmap.options.schema import PriceRef
from cloudoptics.costmap.profile import plan
from cloudoptics.costmap.profile_jobs import BUDGET, ENSURE_BUDGET, LATEST_CAP, PAUSE, cw_ref
from cloudoptics.notifications import once, preferences
from cloudoptics.notifications.email import Email
from cloudoptics.platform.db import get_sessionmaker, scope
from cloudoptics.platform.ids import uuid7
from cloudoptics.platform.logs import error_summary
from cloudoptics.platform.settings import get_settings
from cloudoptics.reporting.digest import zone
from cloudoptics.spikes import alert, detect, models

log = logging.getLogger(__name__)

SESSION_JOB = "spike-warning"
KIND = "spike_warning"
USABLE = ("healthy", "degraded")
#: The bill days read to find the Regions and services in use.
IN_USE_DAYS = 14
#: An episode not told within this long after it began is not told (a long outage's backlog).
TELL_WITHIN = timedelta(hours=48)
Status = Literal["off", "not_entitled", "checked"]


def clock() -> datetime:
    """The job's time (tests set it)."""
    return datetime.now(UTC)


def episode_key(episode_id: uuid.UUID) -> str:
    return f"spike:{episode_id}"


def slot_key(day: date, n: int) -> str:
    return f"spike-msg:{day.isoformat()}:{n}"


SETTING = text(
    "SELECT enabled, ratio, floor_usd, quiet_start, quiet_end, daily_cap FROM spike_setting"
)
TIME_ZONE = text("SELECT time_zone FROM tenant WHERE id = :t")
CONNECTIONS = text(
    "SELECT c.id, c.status, c.cw_accepted_at, c.stack_name, c.external_id_enc, k.checked_hour "
    "FROM cloud_connection c LEFT JOIN spike_check k ON k.connection_id = c.id "
    "WHERE c.provider = 'aws' AND c.status <> 'disconnected' ORDER BY c.id"
)
ACCOUNTS = text(
    "SELECT provider_account_id, resource_access FROM cloud_account WHERE connection_id = :c "
    "ORDER BY provider_account_id"
)
# The Regions each account's bill shows a source in, over the last IN_USE_DAYS days.
IN_USE = text(
    "SELECT provider_account_id AS account_id, region_id AS region, "
    "bool_or(service_code ILIKE '%bedrock%' OR usage_type ILIKE '%TokenCount%' "
    "OR usage_type ILIKE '%-tokens') AS bedrock, "
    "bool_or(usage_type ILIKE '%BoxUsage%') AS compute, "
    "bool_or(usage_type ILIKE '%NatGateway-Bytes%') AS nat "
    "FROM cost_daily WHERE connection_id = :c AND usage_date >= :since "
    "AND region_id IS NOT NULL AND charge_category = 'Usage' "
    "GROUP BY provider_account_id, region_id"
)
# Running EC2 instances in the inventory: compute in use, and the vCPU price mix.
INSTANCES = text(
    "SELECT provider_account_id AS account_id, region_id AS region, "
    "config->>'instanceType' AS itype, "
    "config->>'platform' AS platform FROM resource WHERE connection_id = :c "
    "AND resource_type = 'ec2_instance' AND deleted_at IS NULL AND state = 'running' "
    "AND coalesce(config->>'lifecycle', 'on-demand') = 'on-demand'"
)
OPEN_EPISODES = text(
    "SELECT id, account_id, region, source, item, under_hours, peak_usd FROM spike_episode "
    "WHERE connection_id = :c AND ended_at IS NULL"
)
START_EPISODE = text(
    "INSERT INTO spike_episode (id, tenant_id, connection_id, account_id, region, source, item, "
    "started_at, last_spike_at, first_usd, first_baseline_usd, peak_usd, peak_baseline_usd, "
    "peak_at) VALUES (:id, :t, :c, :a, :r, :s, :i, :h, :h, :usd, :base, :usd, :base, :h) "
    "ON CONFLICT DO NOTHING"
)
EXTEND_EPISODE = text(
    "UPDATE spike_episode SET last_spike_at = :h, under_hours = 0, "
    "peak_at = CASE WHEN :usd > peak_usd THEN :h ELSE peak_at END, "
    "peak_baseline_usd = CASE WHEN :usd > peak_usd THEN :base ELSE peak_baseline_usd END, "
    "peak_usd = greatest(peak_usd, :usd) WHERE id = :id AND ended_at IS NULL"
)
UNDER_EPISODE = text(
    "UPDATE spike_episode SET under_hours = :n, ended_at = :ended "
    "WHERE id = :id AND ended_at IS NULL"
)
RECORD_CHECK = text(
    "INSERT INTO spike_check (tenant_id, connection_id, checked_hour, status, reason, metrics, "
    "gaps, checked_at) VALUES (:t, :c, :h, :status, :reason, :metrics, CAST(:gaps AS jsonb), "
    "now()) ON CONFLICT (tenant_id, connection_id) DO UPDATE SET "
    "checked_hour = coalesce(EXCLUDED.checked_hour, spike_check.checked_hour), "
    "status = EXCLUDED.status, reason = EXCLUDED.reason, metrics = EXCLUDED.metrics, "
    "gaps = EXCLUDED.gaps, checked_at = EXCLUDED.checked_at"
)
# Episodes begun within TELL_WITHIN whose line was never claimed, or whose send certainly
# failed (the next message tries it again).
UNTOLD = text(
    "SELECT e.id, e.source, e.item, e.account_id, e.region, e.started_at, e.last_spike_at, "
    "e.ended_at, e.first_usd, e.first_baseline_usd, "
    "coalesce(a.name, e.account_id) AS account_label FROM spike_episode e "
    "LEFT JOIN cloud_account a ON a.connection_id = e.connection_id "
    "AND a.provider_account_id = e.account_id "
    "WHERE e.started_at >= :since AND NOT EXISTS (SELECT 1 FROM notification n "
    "WHERE n.dedupe_key = 'spike:' || CAST(e.id AS text) AND n.status <> 'failed') "
    "ORDER BY e.started_at, e.source, e.item"
)
# The day's message slots already used: sent, being sent (outcome unknown) or skipped.
SLOTS_USED = text(
    "SELECT dedupe_key FROM notification WHERE dedupe_key LIKE :prefix AND status <> 'failed'"
)
NO_RECIPIENT = text(
    "INSERT INTO notification (id, tenant_id, kind, dedupe_key, recipients, subject, status) "
    "VALUES (:id, :t, 'spike_warning', :k, '{}', :subject, 'skipped') "
    "ON CONFLICT (tenant_id, dedupe_key) DO UPDATE SET recipients = EXCLUDED.recipients, "
    "subject = EXCLUDED.subject, status = EXCLUDED.status, error = NULL, created_at = now() "
    "WHERE notification.status = 'failed'"
)


@dataclass(frozen=True)
class Part:
    """One series of a line and its price per metric unit (None: not priced)."""

    key: str
    ref: PriceRef | None


@dataclass
class Line:
    account: str
    region: str
    source: models.Source
    item: str
    parts: list[Part] = field(default_factory=list)
    #: Why it can't be estimated before any price is looked up (a reason key).
    why: str | None = None


@dataclass
class Run:
    """One connection's run: what was read, and what couldn't be."""

    metrics: int = 0
    gaps: list[dict[str, str]] = field(default_factory=list)
    series: dict[str, dict[datetime, float]] = field(default_factory=dict)
    #: (account, Region, source) read without an error: its open episodes not read now had no
    #: use in the hours judged.
    read: set[tuple[str, str, str]] = field(default_factory=set)

    def gap(
        self, reason: str, account: str = "", region: str = "", source: str = "", item: str = ""
    ) -> None:
        self.gaps.append(
            {"account": account, "region": region, "source": source, "item": item, "reason": reason}
        )


async def load_setting(session: AsyncSession) -> detect.Setting:
    row = (await session.execute(SETTING)).first()
    if row is None:
        return detect.DEFAULTS
    return detect.Setting(
        enabled=bool(row.enabled),
        ratio=Decimal(row.ratio),
        floor_usd=Decimal(row.floor_usd),
        quiet_start=int(row.quiet_start),
        quiet_end=int(row.quiet_end),
        daily_cap=int(row.daily_cap),
    )


async def entitled(session: AsyncSession, tenant_id: uuid.UUID, now: datetime) -> bool:
    """PRD section 7: the Growth plan's ``spike_warning``, while billing is on."""
    if not get_settings().billing_enabled:
        return True
    plan_ = billing.effective_plan(await billing.load(session, tenant_id), tenant_id, now)
    return "spike_warning" in catalogue.FEATURES[plan_]


async def check_tenant(tenant_id: uuid.UUID, *, now: datetime | None = None) -> Status:
    """One hourly check of the workspace (module doc)."""
    if not get_settings().spike_warning:
        return "off"
    at = now or clock()
    maker = get_sessionmaker()
    async with maker() as db:
        async with db.begin():
            await scope(db, tenant_id=tenant_id)
            setting = await load_setting(db)
            if not setting.enabled:
                return "off"
            if not await entitled(db, tenant_id, at):
                return "not_entitled"
            connections = list(await db.execute(CONNECTIONS))
        for conn in connections:
            await _check_connection(db, tenant_id, conn, setting, at)
    await tell(tenant_id, setting, at)
    return "checked"


async def _record(
    db: AsyncSession,
    tenant_id: uuid.UUID,
    connection_id: uuid.UUID,
    status: str,
    reason: str | None,
    run: Run | None = None,
    hour: datetime | None = None,
) -> None:
    async with db.begin():
        await scope(db, tenant_id=tenant_id)
        await _write_check(db, tenant_id, connection_id, status, reason, run, hour)


async def _write_check(
    db: AsyncSession,
    tenant_id: uuid.UUID,
    connection_id: uuid.UUID,
    status: str,
    reason: str | None,
    run: Run | None,
    hour: datetime | None,
) -> None:
    await db.execute(
        RECORD_CHECK,
        {
            "t": tenant_id,
            "c": connection_id,
            "h": hour,
            "status": status,
            "reason": reason,
            "metrics": run.metrics if run else 0,
            "gaps": json.dumps(run.gaps if run else []),
        },
    )


def _in_use(
    bill: Sequence[Any], instances: Sequence[Any]
) -> dict[str, dict[str, set[models.Source]]]:
    """account -> Region -> the sources in use there."""
    out: dict[str, dict[str, set[models.Source]]] = defaultdict(lambda: defaultdict(set))
    for r in bill:
        account = str(r.account_id).strip()
        for source in models.SOURCES:
            if getattr(r, source):
                out[account][r.region].add(source)
    for r in instances:
        out[str(r.account_id).strip()][r.region].add("compute")
    return out


async def _check_connection(
    db: AsyncSession, tenant_id: uuid.UUID, conn: Any, setting: detect.Setting, at: datetime
) -> None:
    if conn.status not in USABLE:
        await _record(db, tenant_id, conn.id, "couldnt_check", "connection_not_usable")
        return
    if conn.cw_accepted_at is None:
        await _record(db, tenant_id, conn.id, "couldnt_check", "cloudwatch_not_accepted")
        return
    hours = detect.hours_to_judge(at, conn.checked_hour)
    if not hours:
        return
    month = at.astimezone(UTC).date().replace(day=1)
    async with db.begin():
        await scope(db, tenant_id=tenant_id)
        budget = (await db.execute(BUDGET, {"c": conn.id, "m": month})).first()
        if budget is None:
            # A new month: the profile job's rule, last month's accepted cap (never made up).
            cap = (await db.execute(LATEST_CAP, {"c": conn.id})).scalar_one_or_none()
            if cap is not None:
                await db.execute(
                    ENSURE_BUDGET, {"t": tenant_id, "c": conn.id, "m": month, "cap": cap}
                )
                budget = (await db.execute(BUDGET, {"c": conn.id, "m": month})).first()
        accounts = [
            (str(r.provider_account_id).strip(), bool(r.resource_access))
            for r in await db.execute(ACCOUNTS, {"c": conn.id})
        ]
        since = at.astimezone(UTC).date() - timedelta(days=IN_USE_DAYS)
        bill = list(await db.execute(IN_USE, {"c": conn.id, "since": since}))
        instances = list(await db.execute(INSTANCES, {"c": conn.id}))
        in_use = _in_use(bill, instances)
        regions = sorted({r for a in in_use.values() for r in a})
        rates = await _cw_rates(db, regions, at)
    if budget is None:
        await _record(db, tenant_id, conn.id, "couldnt_check", "no_read_limit")
        return
    if budget.paused_at is not None:
        await _record(db, tenant_id, conn.id, "paused", "read_limit_reached")
        return
    external_id = get_encryptor().decrypt(bytes(conn.external_id_enc), tenant_id)
    run = Run()
    start, end = hours[0] - detect.HISTORY, hours[-1] + detect.HOUR
    lines: list[Line] = []
    queries: list[plan.MetricQuery] = []
    sessions: dict[str, AssumedSession] = {}
    factory = get_session_factory()
    for account, access in accounts:
        if account not in in_use:
            continue
        if not access:
            run.gap("no_resource_access", account)
            continue
        try:
            aws = await run_in_threadpool(
                factory.assume,
                resource_role_arn(account, conn.stack_name),
                external_id,
                session_name(tenant_id, SESSION_JOB),
            )
        except (ClientError, BotoCoreError) as exc:
            log.warning(
                "spike warning: connection %s account not assumed (%s)",
                conn.id,
                error_summary(exc),
            )
            run.gap("assume_failed", account)
            continue
        sessions[account] = aws
        for region, sources in sorted(in_use[account].items()):
            for source in models.SOURCES:
                if source not in sources:
                    continue
                try:
                    found = await _discover(aws, account, region, source, start, end)
                except (ClientError, BotoCoreError, cw_reader.PlanError) as exc:
                    log.warning(
                        "spike warning: connection %s ListMetrics failed (%s)",
                        conn.id,
                        error_summary(exc),
                    )
                    run.gap(_read_reason(exc), account, region, source)
                    continue
                for line_, qs in found:
                    lines.append(line_)
                    queries.extend(qs)
                run.read.add((account, region, source))
    for call in plan.pack(queries):
        try:
            got = await cw_reader.run_calls(
                db,
                sessions[call.account_id],
                conn.id,
                [call],
                tenant_id=tenant_id,
                now=at,
                rates=rates,
            )
        except cw_reader.BudgetExhausted as exc:
            if exc.reason == "month":
                async with db.begin():
                    await scope(db, tenant_id=tenant_id)
                    await db.execute(PAUSE, {"c": conn.id, "m": month})
                await _record(db, tenant_id, conn.id, "paused", "read_limit_reached", run)
            else:
                await _record(db, tenant_id, conn.id, "couldnt_check", "daily_budget", run)
            return
        except (ClientError, BotoCoreError, cw_reader.PlanError) as exc:
            log.warning(
                "spike warning: connection %s GetMetricData failed (%s)",
                conn.id,
                error_summary(exc),
            )
            for q in call.queries:
                run.read.discard((call.account_id, call.region, _source_of(q.namespace)))
            run.gap(_read_reason(exc), call.account_id, call.region)
            continue
        run.metrics += len(call.queries)
        for (key, _), s in got.items():
            step = timedelta(seconds=s.period_s)
            run.series[key] = {
                s.start + i * step: v for i, v in enumerate(s.values) if v is not None
            }
    estimates = await _estimates(db, lines, instances, run, at)
    thresholds = detect.Thresholds(setting.ratio, setting.floor_usd)
    seen: set[tuple[str, str, str, str]] = {(x.account, x.region, x.source, x.item) for x in lines}
    status = "checked" if run.read or not run.gaps else "couldnt_check"
    reason = None if status == "checked" else run.gaps[0]["reason"]
    # The hours judged and the newest hour recorded commit together: a retry after a failure
    # never counts an hour under the thresholds twice.
    async with db.begin():
        await scope(db, tenant_id=tenant_id)
        if status == "checked":
            await _judge(db, tenant_id, conn.id, hours, estimates, seen, run, thresholds)
        await _write_check(
            db, tenant_id, conn.id, status, reason, run, hours[-1] if status == "checked" else None
        )


#: ClientError codes that mean the role may not read here (an organization policy, a role edited
#: by hand): "couldn't check" with its own reason, as the access templates have always granted
#: ``cloudwatch:GetMetricData`` and ``cloudwatch:ListMetrics`` to the resource role.
DENIED = frozenset({"AccessDenied", "AccessDeniedException", "UnauthorizedOperation"})


def _read_reason(exc: Exception) -> str:
    if isinstance(exc, ClientError) and exc.response.get("Error", {}).get("Code") in DENIED:
        return "no_permission"
    return "read_failed"


def _source_of(namespace: str) -> str:
    return {"AWS/Bedrock": "bedrock", "AWS/Usage": "compute", "AWS/NATGateway": "nat"}.get(
        namespace, ""
    )


async def _cw_rates(db: AsyncSession, regions: Sequence[str], at: datetime) -> dict[str, Decimal]:
    """USD per GetMetricData metric by Region (the reservation counts the month's charge); a
    Region the card can't price counts its metrics as unpriced (``cw_reader.reserve``)."""
    if not regions:
        return {}
    card = await price_source.load_rate_card(db, list(regions), at.date())
    ref = cw_ref()
    out: dict[str, Decimal] = {}
    for region in regions:
        got = card.resolve(ref, region, None)
        if not isinstance(got, CouldntPrice):
            out[region] = got.usd
    return out


def _query(
    account: str,
    region: str,
    namespace: str,
    metric: str,
    dims: Mapping[str, str],
    stat: str,
    start: datetime,
    end: datetime,
) -> plan.MetricQuery:
    return plan.MetricQuery(
        metric_key=plan.series_key(account, region, namespace, metric, dims, stat),
        namespace=namespace,
        metric=metric,
        dimensions=tuple(sorted(dims.items())),
        stat=stat,
        tier="H",
        start=start,
        end=end,
        account_id=account,
        region=region,
    )


async def _discover(
    aws: AssumedSession,
    account: str,
    region: str,
    source: models.Source,
    start: datetime,
    end: datetime,
) -> list[tuple[Line, list[plan.MetricQuery]]]:
    """The lines of one source in one Region with a recent point, and their queries."""
    out: list[tuple[Line, list[plan.MetricQuery]]] = []
    if source == "bedrock":
        by_model: dict[str, list[plan.MetricQuery]] = defaultdict(list)
        for metric in ("InputTokenCount", "OutputTokenCount"):
            for dims in await cw_reader.list_active(aws, region, "AWS/Bedrock", metric):
                # Only ModelId alone: the ModelId + ContextWindow subset counts the same tokens.
                if set(dims) == {"ModelId"}:
                    by_model[dims["ModelId"]].append(
                        _query(account, region, "AWS/Bedrock", metric, dims, "Sum", start, end)
                    )
        for model_id, qs in sorted(by_model.items()):
            refs = models.bedrock_refs(model_id)
            line_ = Line(account, region, "bedrock", model_id)
            if isinstance(refs, str):
                line_.why = refs
                out.append((line_, []))  # nothing to read for a line that can't be priced
                continue
            by_metric = {q.metric: q for q in qs}
            for metric, ref in zip(("InputTokenCount", "OutputTokenCount"), refs, strict=True):
                if metric in by_metric:
                    line_.parts.append(Part(by_metric[metric].metric_key, ref))
            out.append((line_, list(by_metric.values())))
    elif source == "nat":
        by_gateway: dict[str, list[plan.MetricQuery]] = defaultdict(list)
        zonal: dict[str, list[plan.MetricQuery]] = defaultdict(list)
        for metric in ("BytesInFromSource", "BytesInFromDestination"):
            for dims in await cw_reader.list_active(aws, region, "AWS/NATGateway", metric):
                q = _query(account, region, "AWS/NATGateway", metric, dims, "Sum", start, end)
                if set(dims) == {"NatGatewayId"}:
                    by_gateway[dims["NatGatewayId"]].append(q)
                elif set(dims) == {"NatGatewayId", "AvailabilityZone"}:
                    zonal[dims["NatGatewayId"]].append(q)  # a Regional NAT gateway's zones
        for gateway in sorted(set(by_gateway) | set(zonal)):
            qs = by_gateway.get(gateway) or zonal[gateway]
            line_ = Line(
                account, region, "nat", gateway, [Part(q.metric_key, models.NAT_REF) for q in qs]
            )
            out.append((line_, qs))
    else:
        usage = (("Service", "EC2"), ("Type", "Resource"), ("Resource", "vCPU"))
        for dims in await cw_reader.list_active(aws, region, "AWS/Usage", "ResourceCount", usage):
            cls = dims.get("Class", "")
            if set(dims) != {"Service", "Type", "Resource", "Class"} or not cls.endswith(
                "/OnDemand"
            ):
                continue
            q = _query(account, region, "AWS/Usage", "ResourceCount", dims, "Average", start, end)
            out.append((Line(account, region, "compute", cls, [Part(q.metric_key, None)]), [q]))
    return out


async def _card(db: AsyncSession, regions: Sequence[str], at: datetime) -> RateCard:
    async with db.begin():
        return await price_source.load_rate_card(db, sorted(regions), at.date())


async def _fetch_missing(
    db: AsyncSession, missing: Mapping[tuple[str, str, str], tuple[PriceRef, str]], at: datetime
) -> None:
    """Fetch refs the card lacks from our own account's Price List (``location.prices``'s
    rules: not again within ``price_source.ATTEMPT_COOLDOWN`` after a failure; misses and
    outcomes remembered). ``db`` has no transaction open."""
    async with db.begin():
        cooling = await price_source.recent_attempts(db, sorted({k[1] for k in missing}), at)
    wanted = {k: v for k, v in missing.items() if k not in cooling}
    if not wanted:
        return
    try:
        result = await price_source.refresh_prices(db, list(wanted.values()), now=at)
    except asyncio.CancelledError:
        await asyncio.shield(_record_attempts(dict.fromkeys(wanted, "cancelled"), at))
        raise
    except Exception as exc:  # our session, the fetch, a deadlock: the cooldown applies
        log.error("spike warning: price fetch failed (%s)", error_summary(exc))
        await _record_attempts(dict.fromkeys(wanted, type(exc).__name__), at)
        return
    async with db.begin():
        await price_source.record_misses(db, price_source.misses_of(result, wanted), at)
        await price_source.record_attempts(db, price_source.outcomes_of(result, wanted), at)


async def _record_attempts(outcomes: Mapping[tuple[str, str, str], str], at: datetime) -> None:
    try:
        async with get_sessionmaker()() as db, db.begin():
            await price_source.record_attempts(db, outcomes, at)
    except Exception as exc:  # the database itself gone: the next run asks again
        log.error("spike warning: price attempt not recorded (%s)", error_summary(exc))


def _unit_price(card: RateCard, ref: PriceRef, region: str) -> Decimal | str:
    """USD per metric unit (a token, a byte), or a reason key."""
    got = card.resolve(ref, region, None)
    if isinstance(got, CouldntPrice):
        return "no_price"
    if got.unit == "GB":
        return got.usd / models.GIB
    per = models.TOKEN_UNITS.get(got.unit)
    return "unit" if per is None else got.usd / per


def _vcpu_price(
    card: RateCard, account: str, region: str, cls: str, instances: Sequence[Any]
) -> Decimal | str:
    """USD per vCPU-hour of one AWS/Usage class: the account's running instances of that class
    in the Region, their Linux On-Demand rates over their vCPUs."""
    wanted = cls.removesuffix("/OnDemand")
    mine = [
        r
        for r in instances
        if str(r.account_id).strip() == account
        and r.region == region
        and r.itype
        and models.vcpu_class(r.itype) == wanted
    ]
    if not mine:
        return "no_instances_of_class"
    usd, vcpus = Decimal(0), Decimal(0)
    for r in mine:
        if r.platform and not str(r.platform).lower().startswith("linux"):
            return "not_linux"
        rows = card.sku_rows(models.ec2_ref(r.itype), region)
        if isinstance(rows, CouldntPrice) or len(rows) != 1 or not rows[0].attrs.get("vcpu"):
            return "no_price"
        usd += rows[0].usd
        vcpus += Decimal(str(rows[0].attrs["vcpu"]))
    return usd / vcpus if vcpus else "no_price"


def _refs(
    lines: Sequence[Line], instances: Sequence[Any]
) -> dict[tuple[str, str, str], tuple[PriceRef, str]]:
    refs: dict[tuple[str, str, str], tuple[PriceRef, str]] = {}
    for line_ in lines:
        for part in line_.parts:
            if part.ref is not None:
                refs[price_source.ref_key(part.ref, line_.region)] = (part.ref, line_.region)
        if line_.source == "compute":
            wanted = line_.item.removesuffix("/OnDemand")
            for r in instances:
                if (
                    str(r.account_id).strip() == line_.account
                    and r.region == line_.region
                    and r.itype
                    and models.vcpu_class(r.itype) == wanted
                ):
                    ref = models.ec2_ref(r.itype)
                    refs[price_source.ref_key(ref, line_.region)] = (ref, line_.region)
    return refs


def _prices(
    card: RateCard, lines: Sequence[Line], instances: Sequence[Any]
) -> dict[int, list[Decimal] | str]:
    """Per line (by index): the USD per unit of each part, or the reason it isn't priced."""
    out: dict[int, list[Decimal] | str] = {}
    for n, line_ in enumerate(lines):
        if line_.why is not None:
            out[n] = line_.why
            continue
        if line_.source == "compute":
            got = _vcpu_price(card, line_.account, line_.region, line_.item, instances)
            out[n] = got if isinstance(got, str) else [got]
            continue
        per: list[Decimal] = []
        why: str | None = None
        for part in line_.parts:
            assert part.ref is not None
            price = _unit_price(card, part.ref, line_.region)
            if isinstance(price, str):
                why = price
                break
            per.append(price)
        out[n] = why if why is not None else (per or "no_price")
    return out


async def _estimates(
    db: AsyncSession,
    lines: Sequence[Line],
    instances: Sequence[Any],
    run: Run,
    at: datetime,
) -> dict[tuple[str, str, str, str], dict[datetime, Decimal]]:
    """Each priced line's USD by hour (no point: no use). An unpriced line is a gap, never
    zero; a missing price is fetched once first."""
    regions = sorted({line_.region for line_ in lines})
    if not regions:
        return {}
    card = await _card(db, regions, at)
    prices = _prices(card, lines, instances)
    if any(p == "no_price" for p in prices.values()):
        refs = _refs(lines, instances)
        missing = {
            k: v
            for k, v in refs.items()
            if isinstance(card.resolve(v[0], v[1], None), CouldntPrice)
        }
        if missing:
            await _fetch_missing(db, missing, at)
            card = await _card(db, regions, at)
            prices = _prices(card, lines, instances)
    out: dict[tuple[str, str, str, str], dict[datetime, Decimal]] = {}
    for n, line_ in enumerate(lines):
        price = prices[n]
        if isinstance(price, str):
            run.gap(price, line_.account, line_.region, line_.source, line_.item)
            continue
        by_hour: dict[datetime, Decimal] = defaultdict(Decimal)
        for part, per in zip(line_.parts, price, strict=True):
            for hour, value in run.series.get(part.key, {}).items():
                by_hour[hour] += Decimal(str(value)) * per
        out[(line_.account, line_.region, line_.source, line_.item)] = dict(by_hour)
    return out


async def _judge(
    db: AsyncSession,
    tenant_id: uuid.UUID,
    connection_id: uuid.UUID,
    hours: Sequence[datetime],
    estimates: Mapping[tuple[str, str, str, str], Mapping[datetime, Decimal]],
    seen: set[tuple[str, str, str, str]],
    run: Run,
    t: detect.Thresholds,
) -> None:
    """Open, extend or end each line's episode for each hour, oldest first."""
    open_ = {
        (str(r.account_id).strip(), r.region, r.source, r.item): r
        for r in await db.execute(OPEN_EPISODES, {"c": connection_id})
    }
    under = {k: int(r.under_hours) for k, r in open_.items()}
    ids = {k: r.id for k, r in open_.items()}
    # Open episodes whose line had no recent point, in a Region and source read now: no use.
    # A line seen but not priced now is left as it is (couldn't estimate, never zero).
    quiet = {k for k in open_ if k not in seen and (k[0], k[1], k[2]) in run.read}
    for hour in hours:
        for key, series in sorted(estimates.items()):
            usd = series.get(hour, Decimal(0))
            usual = detect.baseline(series, hour)
            if detect.is_spike(usd, usual, t):
                if key in ids:
                    await db.execute(
                        EXTEND_EPISODE, {"id": ids[key], "h": hour, "usd": usd, "base": usual}
                    )
                    under[key] = 0
                else:
                    ids[key] = uuid7()
                    under[key] = 0
                    account, region, source, item = key
                    await db.execute(
                        START_EPISODE,
                        {
                            "id": ids[key],
                            "t": tenant_id,
                            "c": connection_id,
                            "a": account,
                            "r": region,
                            "s": source,
                            "i": item,
                            "h": hour,
                            "usd": usd,
                            "base": usual,
                        },
                    )
            elif key in ids:
                await _under(db, ids, under, key, hour)
        for key in sorted(quiet):
            if key in ids:
                await _under(db, ids, under, key, hour)


async def _under(
    db: AsyncSession,
    ids: dict[tuple[str, str, str, str], uuid.UUID],
    under: dict[tuple[str, str, str, str], int],
    key: tuple[str, str, str, str],
    hour: datetime,
) -> None:
    under[key] = under.get(key, 0) + 1
    ended = hour + detect.HOUR if under[key] >= detect.END_HOURS else None
    await db.execute(UNDER_EPISODE, {"id": ids[key], "n": under[key], "ended": ended})
    if ended is not None:
        del ids[key]
        del under[key]


# --- Telling: quiet hours, the daily cap, claim-send-record ----------------------------------


async def tell(tenant_id: uuid.UUID, setting: detect.Setting, at: datetime) -> int:
    """Send one message with every episode not yet told, unless it is quiet hours or the local
    day's messages are used up (the next allowed message takes them). Returns emails sent."""
    async with get_sessionmaker()() as db, db.begin():
        await scope(db, tenant_id=tenant_id)
        out = await prepare(db, tenant_id, setting, at)
    result = await once.send_outgoing(
        tenant_id, out, what="spike warning", ref=f"for tenant {tenant_id}"
    )
    return 0 if result is None else result.count


async def prepare(
    db: AsyncSession, tenant_id: uuid.UUID, setting: detect.Setting, at: datetime
) -> once.Outgoing | None:
    """The message to send now, in a tenant-scoped transaction; sends nothing."""
    tz = zone(str((await db.execute(TIME_ZONE, {"t": tenant_id})).scalar_one()))
    day = detect.local_day(at, tz)
    # A message whose outcome is unknown is never sent again: staff read this warning (RB-12).
    await once.stuck(db, tenant_id, f"spike-msg:{day.isoformat()}:%", "spike warning", f"{day}")
    if detect.in_quiet_hours(at, tz, setting.quiet_start, setting.quiet_end):
        return None
    rows = (await db.execute(UNTOLD, {"since": at - TELL_WITHIN})).all()
    if not rows:
        return None
    people = await preferences.recipients(db, tenant_id, "anomaly_alert", ("admin", "member"))
    extra = (await load_alert_settings(db)).emails
    to = sorted({p.email for p in people} | set(extra))
    items = tuple(
        alert.Item(
            episode_id=r.id,
            source=r.source,
            item=r.item,
            account=str(r.account_label).strip(),
            region=r.region,
            started_at=r.started_at,
            last_spike_at=r.last_spike_at,
            ended_at=r.ended_at,
            estimate_usd=Decimal(r.first_usd),
            usual_usd=Decimal(r.first_baseline_usd),
        )
        for r in rows
    )
    message = alert.Alert(items, tz, get_settings().app_url)
    subject, body_text, body_html = alert.email(message)
    if not to:
        for r in rows:
            await db.execute(
                NO_RECIPIENT,
                {"id": uuid7(), "t": tenant_id, "k": episode_key(r.id), "subject": subject},
            )
        return None
    used = {
        str(k)
        for (k,) in await db.execute(SLOTS_USED, {"prefix": f"spike-msg:{day.isoformat()}:%"})
    }
    free = [n for n in range(1, setting.daily_cap + 1) if slot_key(day, n) not in used]
    if not free:
        return None  # the day's messages are used: the next allowed message takes these
    lines = [once.Line(KIND, slot_key(day, free[0]))]
    lines += [once.Line(KIND, episode_key(r.id)) for r in rows]
    email = Email(to, subject, body_text, body_html, tag="spike-warning")
    return once.Outgoing(lines, [email], subject)
