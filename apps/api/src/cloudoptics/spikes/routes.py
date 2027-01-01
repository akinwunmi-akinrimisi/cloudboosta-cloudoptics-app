"""/v1/tenants/{t}/spike-warnings (4b-ALR, ADR-039 §9): the settings and the recent warnings.

With ``Settings.spike_warning`` off every route answers 404, after the workspace and role
checks. Reading is for any member of the workspace; changing the settings is an admin's, and
turning the warning on needs the Growth plan's ``spike_warning`` while billing is on (403
``plan_limit``). Money is sent as decimal strings, rounded once (half to even).
"""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_HALF_EVEN, Decimal
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import Field
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from cloudoptics.audit import log as audit
from cloudoptics.billing.service import PLAN_LIMIT_TITLE
from cloudoptics.identity.deps import AdminAccess, Session, TenantAccess, ViewerAccess
from cloudoptics.platform.api import ApiModel, ApiProblem, user_actor
from cloudoptics.platform.settings import get_settings
from cloudoptics.spikes import detect, service, words

CENT = Decimal("0.01")
#: The warnings the list shows.
SHOWN_DAYS = 14
#: Hours in the longest month: a run's metrics times this is the most a month can read.
MONTH_HOURS = 31 * 24


def switched_on() -> None:
    if not get_settings().spike_warning:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Not found")


async def _viewer(access: ViewerAccess) -> TenantAccess:
    switched_on()
    return access


async def _admin(access: AdminAccess) -> TenantAccess:
    switched_on()
    return access


SpikeViewer = Annotated[TenantAccess, Depends(_viewer)]
SpikeAdmin = Annotated[TenantAccess, Depends(_admin)]

router = APIRouter(prefix="/v1/tenants/{tenant_id}/spike-warnings", tags=["spikes"])

SAVE = text(
    "INSERT INTO spike_setting (tenant_id, enabled, ratio, floor_usd, quiet_start, quiet_end, "
    "daily_cap, updated_by, updated_at) VALUES (:t, :enabled, :ratio, :floor, :qs, :qe, :cap, "
    ":u, now()) ON CONFLICT (tenant_id) DO UPDATE SET enabled = EXCLUDED.enabled, "
    "ratio = EXCLUDED.ratio, floor_usd = EXCLUDED.floor_usd, quiet_start = EXCLUDED.quiet_start, "
    "quiet_end = EXCLUDED.quiet_end, daily_cap = EXCLUDED.daily_cap, "
    "updated_by = EXCLUDED.updated_by, updated_at = EXCLUDED.updated_at"
)
CHECKS = text(
    "SELECT c.id, c.provider_account_id, k.status, k.reason, k.metrics, k.gaps, k.checked_hour, "
    "b.cap_metrics, b.used_metrics FROM cloud_connection c "
    "LEFT JOIN spike_check k ON k.connection_id = c.id "
    "LEFT JOIN map_cw_budget b ON b.connection_id = c.id AND b.month = :m "
    "WHERE c.provider = 'aws' AND c.status <> 'disconnected' ORDER BY c.id"
)
EPISODES = text(
    "SELECT e.id, e.connection_id, e.account_id, e.region, e.source, e.item, e.started_at, "
    "e.last_spike_at, e.ended_at, e.first_usd, e.first_baseline_usd, e.peak_usd, e.peak_at, "
    "EXISTS (SELECT 1 FROM notification n WHERE n.dedupe_key = 'spike:' || CAST(e.id AS text) "
    "AND n.status = 'sent') AS told FROM spike_episode e WHERE e.started_at >= :since "
    "ORDER BY e.started_at DESC, e.item LIMIT 200"
)
# AWS's bill for the episode's source, account, Region and day, once that day is complete
# (the connection's newest bill day is still filling: reporting.review.completeness).
BILLED = text(
    "SELECT (SELECT max(usage_date) FROM cost_daily WHERE connection_id = :c) AS newest, "
    "sum(effective_cost_usd) AS usd FROM cost_daily WHERE connection_id = :c "
    "AND provider_account_id = :a AND region_id = :r AND usage_date = :d "
    "AND charge_category = 'Usage' "
    "AND ((CAST(:s AS text) = 'bedrock' AND (service_code ILIKE '%bedrock%' "
    "OR usage_type ILIKE '%TokenCount%' OR usage_type ILIKE '%-tokens')) "
    "OR (CAST(:s AS text) = 'compute' AND usage_type ILIKE '%BoxUsage%') "
    "OR (CAST(:s AS text) = 'nat' AND usage_type ILIKE '%NatGateway-Bytes%'))"
)


def money(value: Decimal) -> str:
    return str(Decimal(value).quantize(CENT, rounding=ROUND_HALF_EVEN))


class SettingsOut(ApiModel):
    enabled: bool
    ratio: str
    floor_usd: str
    quiet_start: int
    quiet_end: int
    daily_cap: int


def _out(s: detect.Setting) -> SettingsOut:
    return SettingsOut(
        enabled=s.enabled,
        ratio=money(s.ratio),
        floor_usd=money(s.floor_usd),
        quiet_start=s.quiet_start,
        quiet_end=s.quiet_end,
        daily_cap=s.daily_cap,
    )


class SettingsBody(ApiModel):
    """A change: fields left out keep their value. A spike is an hour at least ``ratio``
    times usual *and* at least ``floorUsd`` above it; quiet hours are the workspace's local
    hours ``[quietStart, quietEnd)`` (equal: none); ``dailyCap`` messages a local day at most."""

    enabled: bool | None = None
    ratio: Decimal | None = Field(default=None, ge=Decimal("1.2"), le=Decimal(20), decimal_places=2)
    floor_usd: Decimal | None = Field(
        default=None, ge=Decimal(1), le=Decimal(100_000), decimal_places=2
    )
    quiet_start: int | None = Field(default=None, ge=0, le=23)
    quiet_end: int | None = Field(default=None, ge=0, le=23)
    daily_cap: int | None = Field(default=None, ge=1, le=24)


class Gap(ApiModel):
    account: str
    region: str
    source: str
    item: str
    reason: str
    text: str


class ConnectionCheck(ApiModel):
    connection_id: uuid.UUID
    account_id: str
    #: checked, couldnt_check or paused; null: not checked yet.
    status: str | None
    reason: str | None
    reason_text: str | None
    #: The start of the newest complete hour judged (UTC).
    checked_hour: datetime | None
    #: GetMetricData metrics the last run read, and at most a month of such runs: each counts in
    #: the connection's accepted monthly CloudWatch limit (``capMetrics``, ``usedMetrics``).
    metrics_per_run: int
    metrics_per_month: int
    cap_metrics: int | None
    used_metrics: int | None
    gaps: list[Gap]


class SettingsView(ApiModel):
    settings: SettingsOut
    defaults: SettingsOut
    #: False while billing is on and the plan lacks the spike warning (Growth and Scale).
    entitled: bool
    connections: list[ConnectionCheck]


def _gap(g: dict[str, Any]) -> Gap:
    reason = str(g.get("reason", ""))
    return Gap(
        account=str(g.get("account", "")),
        region=str(g.get("region", "")),
        source=str(g.get("source", "")),
        item=str(g.get("item", "")),
        reason=reason,
        text=words.REASON.get(reason, ""),
    )


async def _view(session: AsyncSession, tenant_id: uuid.UUID) -> SettingsView:
    now = datetime.now(UTC)
    current = await service.load_setting(session)
    rows = await session.execute(CHECKS, {"m": now.date().replace(day=1)})
    connections = [
        ConnectionCheck(
            connection_id=r.id,
            account_id=str(r.provider_account_id).strip(),
            status=r.status,
            reason=r.reason,
            reason_text=words.REASON.get(r.reason) if r.reason else None,
            checked_hour=r.checked_hour,
            metrics_per_run=int(r.metrics or 0),
            metrics_per_month=int(r.metrics or 0) * MONTH_HOURS,
            cap_metrics=None if r.cap_metrics is None else int(r.cap_metrics),
            used_metrics=None if r.used_metrics is None else int(r.used_metrics),
            gaps=[_gap(g) for g in (r.gaps or [])],
        )
        for r in rows
    ]
    return SettingsView(
        settings=_out(current),
        defaults=_out(detect.DEFAULTS),
        entitled=await service.entitled(session, tenant_id, now),
        connections=connections,
    )


@router.get("/settings", response_model=SettingsView)
async def get_settings_view(access: SpikeViewer, session: Session) -> SettingsView:
    return await _view(session, access.tenant_id)


@router.put("/settings", response_model=SettingsView)
async def put_settings(
    body: SettingsBody, request: Request, access: SpikeAdmin, session: Session
) -> SettingsView:
    before = await service.load_setting(session)
    change = body.model_dump(exclude_none=True)
    after = detect.Setting(
        enabled=change.get("enabled", before.enabled),
        ratio=change.get("ratio", before.ratio),
        floor_usd=change.get("floor_usd", before.floor_usd),
        quiet_start=change.get("quiet_start", before.quiet_start),
        quiet_end=change.get("quiet_end", before.quiet_end),
        daily_cap=change.get("daily_cap", before.daily_cap),
    )
    if after.enabled and not await service.entitled(session, access.tenant_id, datetime.now(UTC)):
        raise ApiProblem(status.HTTP_403_FORBIDDEN, "plan_limit", PLAN_LIMIT_TITLE)
    await session.execute(
        SAVE,
        {
            "t": access.tenant_id,
            "enabled": after.enabled,
            "ratio": after.ratio,
            "floor": after.floor_usd,
            "qs": after.quiet_start,
            "qe": after.quiet_end,
            "cap": after.daily_cap,
            "u": access.user.id,
        },
    )
    await audit.record(
        session,
        tenant_id=access.tenant_id,
        actor=user_actor(request, access.user.id),
        action="spike_settings.updated",
        target_type="tenant",
        target_id=str(access.tenant_id),
        before=_out(before).model_dump(by_alias=True),
        after=_out(after).model_dump(by_alias=True),
    )
    return await _view(session, access.tenant_id)


class Billed(ApiModel):
    day: date
    amount_usd: str
    #: What the amount covers: every charge of the source (``bedrock``: Amazon Bedrock,
    #: ``compute``: EC2 instance hours, ``nat``: NAT gateway data processing) in the account and
    #: Region that day, not only the line that jumped.
    scope: str


class Warning_(ApiModel):
    id: uuid.UUID
    account_id: str
    region: str
    source: str
    item: str
    started_at: datetime
    last_spike_at: datetime
    ended_at: datetime | None
    #: The first hour's estimate and usual (USD, list prices), and the highest hour's.
    estimate_usd: str
    baseline_usd: str
    peak_usd: str
    peak_at: datetime
    #: Every figure above is an estimate from usage; ``billed`` is AWS's bill for that day,
    #: null until the day's bill is in.
    is_estimate: bool
    billed: Billed | None
    told: bool


class WarningList(ApiModel):
    items: list[Warning_]


async def _billed(session: AsyncSession, r: Any) -> Billed | None:
    day = r.started_at.astimezone(UTC).date()
    row = (
        await session.execute(
            BILLED,
            {"c": r.connection_id, "a": r.account_id, "r": r.region, "d": day, "s": r.source},
        )
    ).one()
    if row.newest is None or row.newest <= day or row.usd is None:
        return None
    return Billed(day=day, amount_usd=money(row.usd), scope=r.source)


@router.get("", response_model=WarningList)
async def list_warnings(access: SpikeViewer, session: Session) -> WarningList:
    since = datetime.now(UTC) - timedelta(days=SHOWN_DAYS)
    rows = list(await session.execute(EPISODES, {"since": since}))
    items = [
        Warning_(
            id=r.id,
            account_id=str(r.account_id).strip(),
            region=r.region,
            source=r.source,
            item=r.item,
            started_at=r.started_at,
            last_spike_at=r.last_spike_at,
            ended_at=r.ended_at,
            estimate_usd=money(r.first_usd),
            baseline_usd=money(r.first_baseline_usd),
            peak_usd=money(r.peak_usd),
            peak_at=r.peak_at,
            is_estimate=True,
            billed=await _billed(session, r),
            told=bool(r.told),
        )
        for r in rows
    ]
    return WarningList(items=items)
