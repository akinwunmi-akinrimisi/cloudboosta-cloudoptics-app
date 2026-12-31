"""Deployment advice routes (ADR-024 §10; plan Task 8): the workload profile and the CloudWatch
opt-in.

Every route here, and every later S5b route, depends on ``require_deploy``: while deployment
advice is off for the workspace it answers 404 ``{"detail": "Not available for this
workspace."}``, after the membership check, so a non-member learns nothing either way.

- ``GET  /map/applications/{g}/profile`` (viewer): the application's workloads with their
  allow-listed features, what we couldn't check and the month's CloudWatch reads.
- ``GET  /connections/{c}/map/cloudwatch`` (viewer): the opt-in figures from the connection's own
  plan (Q14): first build and monthly metrics, the monthly limit and their charge at the
  run-time Price List rate, or why it could not be priced.
- ``POST /connections/{c}/map/cloudwatch/accept`` (admin): records the acceptance, creates the
  month's read limit (FQ6) and queues the first build. Audited.
- ``PUT  /connections/{c}/map/cloudwatch-limit`` (admin): raises the month's limit, at most ten
  times the planned monthly count. Audited.
- ``POST /map/applications/{g}/moves/{move}/done`` (member): marks a move of the application's
  latest ready report as done for one workload, or not done; it records only and changes
  nothing in AWS (AC8; plan Task 20). Audited when it changes something. With done, an optional
  ``actualEngineerDays`` (0-365, two decimals) records what the move took (C1, plan Task 38).
- ``GET  /map/applications/{g}/drift`` (viewer): the daily drift check's state of each item it
  follows for the application's current workloads (plan Task 37): state, since when, and the
  last margin in percent. The margin of an item the customer read routes hide is null: the
  same rule (``deploy_views.is_hidden`` with ``costmap_deploy_review`` now, through
  ``drift_digest.item_view``), so a pending or rejected option, or one the gate hides since
  review was turned on, shows none (S47).

Plan Task 27 (viewer unless said; ``deploy_views`` builds the answers): every route reads the
application's latest ready report, and the workload and option must be in it (404 otherwise).

- ``GET  /map/applications/{g}/moves``: the tune moves, with the API's total range (S44).
- ``GET  /map/applications/{g}/options``: other ways to run each workload, behind the review gate
  (S47, X5), and the known options we don't assess.
- ``GET  /map/applications/{g}/options/{w}/{o}?variant=``: one option in full (AC2); 404 while
  it is being checked by Cloudboosta.
- ``GET  /map/applications/{g}/options/{w}/{o}/break-even?variant=``: cost against traffic; 404
  while being checked.
- ``GET  /map/applications/{g}/report``: the report's sections, from the stored wording (no
  model call).
- ``POST /map/applications/{g}/report/run`` (member): queue the report again; 202.

Plan Task 28, "Ask Cloudboosta to build this" (X6, FQ3 = a, S48, AC8):

- ``POST /map/applications/{g}/build-requests`` (member) ``{workloadId, itemId}``: records the
  team's request for one plan item of the latest ready report, by its ``plan_item_id`` (an
  option's id, ``option/variant`` with a variant, or a tune move's id). Only advice we give now
  can be asked for: the item must be one of the stored plan's options or tune moves (never the
  present setup's row, which isn't advice) and recommended or listed (404 when it isn't in the
  plan, 409 when it is there but not advised, the drift check withdrew it (listed with
  ``TRAFFIC_CHANGED``, which the report job marks a request on as changed; code
  ``build_withdrawn``), or Cloudboosta's rejection of it stands: the report's row says so, or the
  row is pending and the newest review under the key it stores is rejected). A recommended option
  still being checked by Cloudboosta may be asked for: the request records interest and shows no
  figure (plan Task 28; ADR-024). The request keeps the item's ``decision_key`` as the report
  stored it (0074 for an option, 0077 for a move), so the report job marks it changed when the
  advice moves (``deploy_reviews`` step 2). One open (or contacted) request per item, held by
  0077's partial unique index: asking again answers the existing one with 200, and nothing is
  recorded, audited or emailed again, whether it was there before or another request made it a
  moment earlier (the group lock also takes two requests at once one at a time). A new request
  answers 201, is audited (``costmap.build_requested``) and, once committed, emails Cloudoptics
  staff a link to it and nothing else (``jobs.build_request_email_after_commit``). Nothing is sent
  to AWS.
- ``GET  /map/applications/{g}/build-requests`` (viewer): the application's requests, newest
  first, each with ``changed`` (the advice moved after the request: Cloudboosta will contact
  the team).

Response shapes are the web's (``apps/web/src/api/deploy.ts``); the captures in
``apps/web/src/api/__fixtures__/deploy.*.json`` are written by the tests.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import ROUND_HALF_EVEN, Decimal
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from fastapi.responses import JSONResponse
from pydantic import ConfigDict, Field, model_validator
from pydantic.alias_generators import to_camel
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from cloudoptics.audit import log as audit
from cloudoptics.costmap import build, profile_jobs
from cloudoptics.costmap import deploy_views as views
from cloudoptics.costmap import jobs as costmap_jobs
from cloudoptics.costmap.deploy.rank import TRAFFIC_CHANGED
from cloudoptics.costmap.deploy_reviews import STILL_ADVISED
from cloudoptics.costmap.drift_digest import item_view, latest_stored
from cloudoptics.costmap.group_routes import CONNECTION, ONE_GROUP, short_id
from cloudoptics.costmap.report.copy import (
    ACTUAL_DAYS_ONLY_DONE,
    BUILD_ITEM_NOT_FOUND,
    BUILD_NOT_ADVISED,
    BUILD_REJECTED,
    BUILD_REQUEST_RACE,
    BUILD_WITHDRAWN,
    REASON_TEXT,
)
from cloudoptics.fx import view as fx_view
from cloudoptics.identity.deps import AdminAccess, MemberAccess, Session, ViewerAccess
from cloudoptics.platform.api import ApiModel, ApiProblem, user_actor
from cloudoptics.platform.settings import get_settings

NOT_AVAILABLE = "Not available for this workspace."
RAISE_ONLY = "The limit can only be raised."
TOO_HIGH = "The limit can be at most ten times the planned monthly reads ({limit:,})."
NOT_ACCEPTED = "Turn on traffic reading first."
MOVE_NOT_FOUND = "Move not found"
NO_PRICE = "The CloudWatch price could not be read, so this can't be turned on yet."
LIMIT_FACTOR = 10
MICRO = Decimal("0.000001")
PER_1000_STEP = Decimal("0.0001")


class DeployNotAvailableError(Exception):
    """S5b is off for this workspace: ``main`` answers 404 ``{"detail": NOT_AVAILABLE}``.

    Not an ``HTTPException``: the house problem+json handler would reshape the body, and the plan
    fixes it exactly so that an off workspace cannot be told from a route that does not exist yet.
    """


async def require_deploy(access: ViewerAccess) -> None:
    """404 unless S5b deployment advice is on for this workspace (after the membership check)."""
    if not get_settings().deploy_enabled(access.tenant_id):
        raise DeployNotAvailableError


def not_available() -> JSONResponse:
    """The exact 404 body every S5b route gives when deployment advice is off."""
    return JSONResponse({"detail": NOT_AVAILABLE}, status_code=status.HTTP_404_NOT_FOUND)


router = APIRouter(
    prefix="/v1/tenants/{tenant_id}", tags=["deploy"], dependencies=[Depends(require_deploy)]
)

GROUP_SNAPSHOT = text(
    "SELECT w.snapshot_id FROM map_workload w JOIN map_snapshot s ON s.id = w.snapshot_id "
    "WHERE w.group_id = :g ORDER BY s.started_at DESC, s.id DESC LIMIT 1"
)
GROUP_WORKLOADS = text(
    "SELECT w.workload_id, w.kind, w.over_limit, w.month_cost_usd, n.name, n.native_id "
    "FROM map_workload w LEFT JOIN map_node n "
    "ON n.snapshot_id = w.snapshot_id AND n.node_id = w.primary_node "
    "WHERE w.snapshot_id = :s AND w.group_id = :g "
    "ORDER BY w.month_cost_usd DESC, w.workload_id"
)
LATEST_PROFILES = text(
    "SELECT DISTINCT ON (workload_id) workload_id, features, coverage FROM map_profile "
    "WHERE connection_id = :c AND workload_id = ANY(:w) "
    "ORDER BY workload_id, computed_at DESC, id DESC"
)
ACCEPTED = text("SELECT cw_accepted_at FROM cloud_connection WHERE id = :c")
# The drift check's rows for the application's current workloads (primary key order, S14).
DRIFT_VIEW = text(
    "SELECT workload_id, option_id, state, since, last_margin FROM map_drift_state "
    "WHERE connection_id = :c AND workload_id = ANY(:w) ORDER BY workload_id, option_id"
)
PCT_STEP = Decimal("0.001")
ACCEPT = text(
    "UPDATE cloud_connection SET cw_accepted_at = now(), cw_accepted_by = :u "
    "WHERE id = :c AND cw_accepted_at IS NULL RETURNING cw_accepted_at"
)
# The move is in the application's latest ready report, for this workload (plan Task 20).
MOVE_IN_LATEST_REPORT = text(
    "SELECT 1 FROM map_move_eval e WHERE e.report_id = (SELECT r.id FROM map_report r "
    "WHERE r.group_id = :g AND r.status = 'ready' ORDER BY r.created_at DESC, r.id DESC "
    "LIMIT 1) AND e.workload_id = :w AND e.move_id = :m"
)
# Done again with new actual engineer-days (C1, plan Task 38) records them; done again without
# them, or with the same figure, changes nothing (and nothing is returned, so nothing audited).
MARK_DONE = text(
    "INSERT INTO map_move_done (tenant_id, group_id, workload_id, move_id, done_by, done_at, "
    "actual_engineer_days) VALUES (:t, :g, :w, :m, :u, now(), :days) "
    "ON CONFLICT (tenant_id, group_id, workload_id, move_id) DO UPDATE "
    "SET actual_engineer_days = EXCLUDED.actual_engineer_days "
    "WHERE EXCLUDED.actual_engineer_days IS NOT NULL "
    "AND map_move_done.actual_engineer_days IS DISTINCT FROM EXCLUDED.actual_engineer_days "
    "RETURNING done_at"
)
MARK_NOT_DONE = text(
    "DELETE FROM map_move_done WHERE tenant_id = :t AND group_id = :g AND workload_id = :w "
    "AND move_id = :m RETURNING done_at"
)
SET_CAP = text(
    "UPDATE map_cw_budget SET cap_metrics = :cap, "
    "paused_at = CASE WHEN used_metrics < :cap THEN NULL ELSE paused_at END "
    "WHERE connection_id = :c AND month = :m"
)

# The features the screens show (ADR-024 §2.4), by their API names.
FEATURES: dict[str, str] = {
    "req_month": "reqMonth",
    "rate_p50_m": "rateP50M",
    "rate_p95_m": "rateP95M",
    "rate_max_m": "rateMaxM",
    "busy_share": "busyShare",
    "peak_to_mean_h": "peakToMeanH",
    "zero_hour_share": "zeroHourShare",
    "quiet_hour_share": "quietHourShare",
    "weekly": "weekly",
    "weekend_ratio": "weekendRatio",
}

# What we couldn't check, in the customer's words (key -> item, detail, where to fix it).
COULDNT: dict[str, tuple[str, str, str | None]] = {
    "history": (
        "Traffic history",
        "Less than 28 days of history, so the daily and weekly patterns may still change.",
        None,
    ),
    "cpu": (
        "Server load",
        "CloudWatch had no CPU readings for these servers in the last 28 days.",
        None,
    ),
    "capacity_history": (
        "Servers running each hour",
        REASON_TEXT["capacity_history"],
        None,
    ),
    "memory": (
        "Memory use",
        "Memory use is in CloudWatch only with the CloudWatch agent installed. We never ask "
        "you to install it: it adds to your AWS bill.",
        None,
    ),
    "latency": (
        "Response times",
        "CloudWatch had no response times for this front door in the last 28 days.",
        None,
    ),
    "minute_rates": (
        "Minute-by-minute traffic",
        "Not read yet: it is read once a week.",
        None,
    ),
    "not_profiled": (
        "Traffic",
        "Not read yet: the first reading runs after traffic reading is turned on.",
        None,
    ),
    "over_limit": (
        "Over the profiling limit",
        "Only the 50 costliest workloads of an account are read, to keep the CloudWatch charge "
        "small.",
        None,
    ),
}


class DeployCouldntCheck(ApiModel):
    key: str
    item: str
    detail: str
    fix: Literal["update_access", "answer_q5", "answer_q6", "raise_limit", "day_rate"] | None


class ProfileFeatures(ApiModel):
    req_month: float | None = None
    rate_p50_m: float | None = None
    rate_p95_m: float | None = None
    rate_max_m: float | None = None
    busy_share: float | None = None
    peak_to_mean_h: float | None = None
    zero_hour_share: float | None = None
    quiet_hour_share: float | None = None
    weekly: list[float] | None = None
    weekend_ratio: float | None = None


class WorkloadProfile(ApiModel):
    workload_id: str
    kind: str
    label: str
    features: ProfileFeatures
    couldnt_check: list[DeployCouldntCheck]
    tier_dates: dict[str, str]
    history_days: int
    over_limit: bool


class CloudWatchMonth(ApiModel):
    month_usd: Decimal | None
    metrics_this_month: int
    cap_metrics: int
    paused: bool


class ProfileView(ApiModel):
    workloads: list[WorkloadProfile]
    cloudwatch: CloudWatchMonth


class DriftRow(ApiModel):
    workload_id: str
    option_id: str
    state: Literal["clear", "watching", "crossed"]
    since_date: date
    #: The last margin, (C_present - C_alt) / C_present, in percent; null for an option the
    #: customer read routes hide (pending, rejected or gated since review was turned on; S47).
    margin_pct: Decimal | None


class DriftView(ApiModel):
    workloads: list[DriftRow]


class CloudWatchOptIn(ApiModel):
    accepted: bool
    accepted_at: datetime | None
    first_build_metrics: int
    monthly_metrics: int
    cap_metrics: int
    rate_per_1000_usd: Decimal | None
    first_build_usd: Decimal | None
    month_usd: Decimal | None
    price_date: date | None
    couldnt_price: str | None


class DoneBody(ApiModel):
    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True, extra="forbid")

    workload_id: str = Field(pattern=r"^w-[0-9a-f]{16}$")
    done: bool
    #: C1 (plan Task 38): what the move took the team, in engineer-days; only with done.
    actual_engineer_days: Decimal | None = Field(None, ge=0, le=365, decimal_places=2)

    @model_validator(mode="after")
    def _days_only_when_done(self) -> DoneBody:
        if self.actual_engineer_days is not None and not self.done:
            raise ValueError(ACTUAL_DAYS_ONLY_DONE)
        return self


class LimitBody(ApiModel):
    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True, extra="forbid")

    cap_metrics: int = Field(gt=0, le=10_000_000)


def _couldnt(key: str) -> DeployCouldntCheck:
    item, detail, fix = COULDNT[key]
    return DeployCouldntCheck(key=key, item=item, detail=detail, fix=fix)


def _features(stored: dict[str, Any] | None) -> ProfileFeatures:
    if not stored:
        return ProfileFeatures()
    out: dict[str, Any] = {name: stored.get(name) for name in FEATURES}
    weekly = out.get("weekly")
    if weekly is not None and (len(weekly) != 168 or any(v is None for v in weekly)):
        out["weekly"] = None  # a partial week shape is not shown
    return ProfileFeatures(**out)


def _usd(value: Decimal | None, step: Decimal = MICRO) -> Decimal | None:
    return None if value is None else value.quantize(step)


async def _month(session: AsyncSession, connection_id: uuid.UUID) -> CloudWatchMonth:
    month = profile_jobs.month_of(profile_jobs.today())
    row = (await session.execute(profile_jobs.BUDGET, {"c": connection_id, "m": month})).first()
    if row is None:
        return CloudWatchMonth(month_usd=None, metrics_this_month=0, cap_metrics=0, paused=False)
    return CloudWatchMonth(
        month_usd=_usd(Decimal(str(row.spent_usd))) if row.unpriced_metrics == 0 else None,
        metrics_this_month=int(row.used_metrics),
        cap_metrics=int(row.cap_metrics),
        paused=row.paused_at is not None,
    )


@router.get("/map/applications/{group_id}/profile", response_model=ProfileView)
async def application_profile(
    group_id: uuid.UUID, access: ViewerAccess, session: Session
) -> ProfileView:
    group = (await session.execute(ONE_GROUP, {"t": access.tenant_id, "g": group_id})).first()
    if group is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Group not found")
    snapshot = (await session.execute(GROUP_SNAPSHOT, {"g": group_id})).scalar_one_or_none()
    rows = (
        []
        if snapshot is None
        else (await session.execute(GROUP_WORKLOADS, {"s": snapshot, "g": group_id})).all()
    )
    profiles = {
        r.workload_id: r
        for r in await session.execute(
            LATEST_PROFILES,
            {"c": group.connection_id, "w": [r.workload_id for r in rows]},
        )
    }
    out: list[WorkloadProfile] = []
    for r in rows:
        p = profiles.get(r.workload_id)
        coverage: dict[str, Any] = dict(p.coverage) if p is not None else {}
        keys = ["over_limit"] if r.over_limit else list(coverage.get("couldnt_check", []))
        if p is None and not r.over_limit:
            keys = ["not_profiled"]
        out.append(
            WorkloadProfile(
                workload_id=r.workload_id,
                kind=r.kind,
                label=r.name or short_id(r.native_id or r.workload_id),
                features=_features(None if p is None else dict(p.features)),
                couldnt_check=[_couldnt(k) for k in keys if k in COULDNT],
                tier_dates={str(k): str(v) for k, v in coverage.get("read_dates", {}).items()},
                history_days=int(coverage.get("history_days", 0)),
                over_limit=bool(r.over_limit),
            )
        )
    return ProfileView(workloads=out, cloudwatch=await _month(session, group.connection_id))


@router.get("/map/applications/{group_id}/drift", response_model=DriftView)
async def application_drift(
    group_id: uuid.UUID, access: ViewerAccess, session: Session
) -> DriftView:
    group = (await session.execute(ONE_GROUP, {"t": access.tenant_id, "g": group_id})).first()
    if group is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Group not found")
    snapshot = (await session.execute(GROUP_SNAPSHOT, {"g": group_id})).scalar_one_or_none()
    if snapshot is None:
        return DriftView(workloads=[])
    ids = [
        r.workload_id
        for r in await session.execute(GROUP_WORKLOADS, {"s": snapshot, "g": group_id})
    ]
    stored = await latest_stored(session, group_id, review_on=get_settings().costmap_deploy_review)
    view = item_view(stored)
    out: list[DriftRow] = []
    for r in await session.execute(DRIFT_VIEW, {"c": group.connection_id, "w": ids}):
        out.append(
            DriftRow(
                workload_id=r.workload_id,
                option_id=r.option_id,
                state=r.state,
                since_date=r.since,
                margin_pct=None
                if view(r.workload_id, r.option_id)[0]
                else (Decimal(str(r.last_margin)) * 100).quantize(PCT_STEP, ROUND_HALF_EVEN),
            )
        )
    return DriftView(workloads=out)


async def _connection(
    session: AsyncSession, tenant_id: uuid.UUID, connection_id: uuid.UUID
) -> None:
    found = (
        await session.execute(CONNECTION, {"t": tenant_id, "c": connection_id})
    ).scalar_one_or_none()
    if found is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Connection not found")


async def _opt_in(session: AsyncSession, connection_id: uuid.UUID) -> CloudWatchOptIn:
    accepted_at = (await session.execute(ACCEPTED, {"c": connection_id})).scalar_one_or_none()
    e = await profile_jobs.estimate(session, connection_id)
    return CloudWatchOptIn(
        accepted=accepted_at is not None,
        accepted_at=accepted_at,
        first_build_metrics=e.first_build_metrics,
        monthly_metrics=e.monthly_metrics,
        cap_metrics=e.cap_metrics,
        rate_per_1000_usd=_usd(e.rate_per_1000_usd, PER_1000_STEP),
        first_build_usd=_usd(e.first_build_usd),
        month_usd=_usd(e.month_usd),
        price_date=e.price_date,
        couldnt_price=e.couldnt_price,
    )


@router.get("/connections/{connection_id}/map/cloudwatch", response_model=CloudWatchOptIn)
async def cloudwatch_opt_in(
    connection_id: uuid.UUID, access: ViewerAccess, session: Session
) -> CloudWatchOptIn:
    await _connection(session, access.tenant_id, connection_id)
    return await _opt_in(session, connection_id)


@router.post("/connections/{connection_id}/map/cloudwatch/accept", response_model=CloudWatchOptIn)
async def accept_cloudwatch(
    connection_id: uuid.UUID, request: Request, access: AdminAccess, session: Session
) -> CloudWatchOptIn:
    t = access.tenant_id
    await _connection(session, t, connection_id)
    shown = await _opt_in(session, connection_id)
    if shown.accepted:
        return shown  # accepted already: nothing changes, nothing is audited twice
    if shown.couldnt_price is not None or shown.month_usd is None or shown.first_build_usd is None:
        # Review I5: accepting is consent to the charge shown (Q14); with none shown, no consent.
        why = NO_PRICE if shown.couldnt_price is None else f"{NO_PRICE[:-1]}: {shown.couldnt_price}"
        raise HTTPException(status.HTTP_409_CONFLICT, why)
    took = (await session.execute(ACCEPT, {"c": connection_id, "u": access.user.id})).first()
    if took is None:
        # Review M3: another admin's accept committed after our read; theirs is the one recorded.
        return await _opt_in(session, connection_id)
    month = profile_jobs.month_of(profile_jobs.today())
    await session.execute(
        profile_jobs.ENSURE_BUDGET,
        {"t": t, "c": connection_id, "m": month, "cap": shown.cap_metrics},
    )
    await audit.record(
        session,
        tenant_id=t,
        actor=user_actor(request, access.user.id),
        action="costmap.cloudwatch_accepted",
        target_type="cloud_connection",
        target_id=str(connection_id),
        after={
            "firstBuildMetrics": shown.first_build_metrics,
            "monthlyMetrics": shown.monthly_metrics,
            "capMetrics": shown.cap_metrics,
            "firstBuildUsd": None if shown.first_build_usd is None else str(shown.first_build_usd),
            "monthUsd": None if shown.month_usd is None else str(shown.month_usd),
            "priceDate": None if shown.price_date is None else shown.price_date.isoformat(),
        },
    )
    costmap_jobs.profile_after_commit(session, t, connection_id)
    return await _opt_in(session, connection_id)


@router.put("/connections/{connection_id}/map/cloudwatch-limit", response_model=CloudWatchOptIn)
async def raise_cloudwatch_limit(
    connection_id: uuid.UUID,
    body: LimitBody,
    request: Request,
    access: AdminAccess,
    session: Session,
) -> CloudWatchOptIn:
    t = access.tenant_id
    await _connection(session, t, connection_id)
    shown = await _opt_in(session, connection_id)
    if not shown.accepted:
        raise HTTPException(status.HTTP_409_CONFLICT, NOT_ACCEPTED)
    month = profile_jobs.month_of(profile_jobs.today())
    await session.execute(
        profile_jobs.ENSURE_BUDGET,
        {"t": t, "c": connection_id, "m": month, "cap": shown.cap_metrics},
    )
    current = (await session.execute(profile_jobs.BUDGET, {"c": connection_id, "m": month})).one()
    if body.cap_metrics <= current.cap_metrics:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, RAISE_ONLY)
    limit = LIMIT_FACTOR * max(shown.monthly_metrics, profile_jobs.MIN_CAP)
    if body.cap_metrics > limit:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, TOO_HIGH.format(limit=limit))
    await session.execute(SET_CAP, {"c": connection_id, "m": month, "cap": body.cap_metrics})
    await audit.record(
        session,
        tenant_id=t,
        actor=user_actor(request, access.user.id),
        action="costmap.cloudwatch_limit_raised",
        target_type="cloud_connection",
        target_id=str(connection_id),
        before={"capMetrics": int(current.cap_metrics)},
        after={"capMetrics": body.cap_metrics, "month": month.isoformat()},
    )
    return await _opt_in(session, connection_id)


@router.post(
    "/map/applications/{group_id}/moves/{move_id}/done",
    status_code=status.HTTP_204_NO_CONTENT,
    response_class=Response,
)
async def mark_move_done(
    group_id: uuid.UUID,
    move_id: str,
    body: DoneBody,
    request: Request,
    access: MemberAccess,
    session: Session,
) -> Response:
    """Records that the team made (or undid) a move; nothing is sent to AWS (AC8)."""
    t = access.tenant_id
    group = (await session.execute(ONE_GROUP, {"t": t, "g": group_id})).first()
    if group is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Group not found")
    # The group lock first, as regroups and the report job take it, then the rows; the group
    # is read again under it, since a change that held the lock may have removed it.
    await build.lock_connection(session, group.connection_id)
    group = (await session.execute(ONE_GROUP, {"t": t, "g": group_id})).first()
    if group is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Group not found")
    found = await session.execute(
        MOVE_IN_LATEST_REPORT, {"g": group_id, "w": body.workload_id, "m": move_id}
    )
    if found.first() is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, MOVE_NOT_FOUND)
    keys = {"g": group_id, "w": body.workload_id, "m": move_id}
    if body.done:
        changed = await session.execute(
            MARK_DONE, {**keys, "t": t, "u": access.user.id, "days": body.actual_engineer_days}
        )
    else:
        changed = await session.execute(MARK_NOT_DONE, {**keys, "t": t})
    if changed.first() is not None:  # done twice, or undone twice: nothing to record
        await audit.record(
            session,
            tenant_id=t,
            actor=user_actor(request, access.user.id),
            action="costmap.move_done",
            target_type="map_group",
            target_id=str(group_id),
            after={
                "workloadId": body.workload_id,
                "moveId": move_id,
                "done": body.done,
                **(
                    {"actualEngineerDays": str(body.actual_engineer_days)}
                    if body.actual_engineer_days is not None
                    else {}
                ),
            },
        )
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# --- The latest report: moves, options, break-even and the report (plan Task 27) ---------------

LATEST_READY = text(
    "SELECT id, created_at, plan, pack, narrative, narrative_source, model_id, wording_note, "
    "legend FROM map_report WHERE group_id = :g AND status = 'ready' "
    "ORDER BY created_at DESC, id DESC LIMIT 1"
)
OPTION_REVIEWS = text(
    "SELECT workload_id, option_id, variant, review FROM map_option_eval WHERE report_id = :r"
)
DONE_MOVES = text("SELECT workload_id, move_id FROM map_move_done WHERE group_id = :g")
OPEN_BUILD_REQUESTS = text(
    "SELECT workload_id, item_id FROM map_build_request WHERE group_id = :g AND status <> 'closed'"
)
NODE_NAMES = text(
    "SELECT node_id, name, native_id FROM map_node WHERE snapshot_id = :s AND node_id = ANY(:ids)"
)
REAL_NAMES = text("SELECT narrative_real_names FROM tenant WHERE id = :t")
REPORT_NOT_FOUND = "Report not found"
WORKLOAD_NOT_FOUND = "Workload not found"
OPTION_NOT_FOUND = "Option not found"


@dataclass(frozen=True)
class _Latest:
    connection_id: uuid.UUID
    report: Any
    stored: views.Stored
    #: Each label's real id (workload or node) to the name the customer knows it by.
    names: dict[str, str]


async def _latest(session: AsyncSession, tenant_id: uuid.UUID, group_id: uuid.UUID) -> _Latest:
    """The application's latest ready report, or 404 (the group must be the caller's)."""
    group = (await session.execute(ONE_GROUP, {"t": tenant_id, "g": group_id})).first()
    if group is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Group not found")
    report = (await session.execute(LATEST_READY, {"g": group_id})).first()
    if report is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, REPORT_NOT_FOUND)
    reviews = {
        (r.workload_id, r.option_id, r.variant): r.review
        for r in await session.execute(OPTION_REVIEWS, {"r": report.id})
    }
    snapshot = (await session.execute(GROUP_SNAPSHOT, {"g": group_id})).scalar_one_or_none()
    rows = (
        []
        if snapshot is None
        else (await session.execute(GROUP_WORKLOADS, {"s": snapshot, "g": group_id})).all()
    )
    names = {r.workload_id: r.name or short_id(r.native_id or r.workload_id) for r in rows}
    legend = [(str(p[0]), str(p[1])) for p in report.legend or []]
    nodes = [rid for _, rid in legend if rid and rid not in names]
    if nodes and snapshot is not None:
        for n in await session.execute(NODE_NAMES, {"s": snapshot, "ids": nodes}):
            names[n.node_id] = n.name or short_id(n.native_id or n.node_id)
    plan: dict[str, Any] = dict(report.plan or {})
    labels = dict(names)
    for wp in plan.get("workloads") or []:
        w = str(wp.get("workload_id"))
        labels.setdefault(w, next((lb for lb, rid in legend if rid == w), short_id(w)))
    stored = views.Stored(
        report_id=str(report.id),
        created_at=report.created_at,
        plan=plan,
        reviews=reviews,
        labels=labels,
        review_on=get_settings().costmap_deploy_review,
    )
    return _Latest(group.connection_id, report, stored, names)


def _option_of(latest: _Latest, workload_id: str, option_id: str, variant: str | None) -> Any:
    """The workload's option in the latest report, shown in full; 404 for a workload or an
    option not in the report, and for an option being checked by Cloudboosta (S47)."""
    workloads = {str(wp.get("workload_id")) for wp in latest.stored.plan.get("workloads") or []}
    if workload_id not in workloads:
        raise HTTPException(status.HTTP_404_NOT_FOUND, WORKLOAD_NOT_FOUND)
    o = views.find_option(latest.stored, workload_id, option_id, variant)
    if o is None or views.is_hidden(latest.stored, o):
        raise HTTPException(status.HTTP_404_NOT_FOUND, OPTION_NOT_FOUND)
    return o


async def _shown[V: ApiModel](session: AsyncSession, access: ViewerAccess, view: V) -> V:
    """``view`` with each range also in the reader's currency at today's rate (CUR AC7;
    review round 2, item 2): converted and rounded here, never on the web."""
    today = datetime.now(UTC).date()
    shower = await fx_view.reader_shower(session, access.tenant_id, access.user.id, [], today)
    views.show_ranges(view, shower)
    return view


@router.get("/map/applications/{group_id}/moves", response_model=views.MovesView)
async def application_moves(
    group_id: uuid.UUID, access: ViewerAccess, session: Session
) -> views.MovesView:
    """The tune moves of the latest report, each workload's, with the API's total range."""
    latest = await _latest(session, access.tenant_id, group_id)
    done = {(r.workload_id, r.move_id) for r in await session.execute(DONE_MOVES, {"g": group_id})}
    requested = {
        (r.workload_id, r.item_id)
        for r in await session.execute(OPEN_BUILD_REQUESTS, {"g": group_id})
    }
    return await _shown(session, access, views.moves_view(latest.stored, done, requested))


@router.get("/map/applications/{group_id}/options", response_model=views.OptionsView)
async def application_options(
    group_id: uuid.UUID, access: ViewerAccess, session: Session
) -> views.OptionsView:
    """Other ways to run each workload, behind the review gate, and the known options we
    don't assess (with why)."""
    latest = await _latest(session, access.tenant_id, group_id)
    return await _shown(session, access, views.options_view(latest.stored))


@router.get(
    "/map/applications/{group_id}/options/{workload_id}/{option_id}",
    response_model=views.OptionDetail,
)
async def application_option(
    group_id: uuid.UUID,
    workload_id: str,
    option_id: str,
    access: ViewerAccess,
    session: Session,
    variant: str | None = None,
) -> views.OptionDetail:
    latest = await _latest(session, access.tenant_id, group_id)
    o = _option_of(latest, workload_id, option_id, variant)
    return await _shown(session, access, views.option_detail(latest.stored, o))


@router.get(
    "/map/applications/{group_id}/options/{workload_id}/{option_id}/break-even",
    response_model=views.BreakEvenView,
)
async def application_break_even(
    group_id: uuid.UUID,
    workload_id: str,
    option_id: str,
    access: ViewerAccess,
    session: Session,
    variant: str | None = None,
) -> views.BreakEvenView:
    latest = await _latest(session, access.tenant_id, group_id)
    o = _option_of(latest, workload_id, option_id, variant)
    profile = (
        await session.execute(LATEST_PROFILES, {"c": latest.connection_id, "w": [workload_id]})
    ).first()
    features = dict(profile.features) if profile is not None and profile.features else {}
    trend = features.get("trend_month_pct")
    range12w, why = views.traffic_range12w(latest.stored, workload_id)
    view = views.break_even_view(
        o, float(trend) if isinstance(trend, int | float) else None, range12w, why
    )
    return await _shown(session, access, view)


@router.get("/map/applications/{group_id}/report", response_model=views.ReportView)
async def application_report(
    group_id: uuid.UUID, access: ViewerAccess, session: Session
) -> views.ReportView:
    """The latest report as stored: its validated wording, else template text. No model call."""
    latest = await _latest(session, access.tenant_id, group_id)
    r = latest.report
    real = bool((await session.execute(REAL_NAMES, {"t": access.tenant_id})).scalar())
    pack = views.stored_pack(r.pack, r.legend, real)
    return views.report_view(
        stored=latest.stored,
        pack=pack,
        narrative=r.narrative,
        narrative_source=r.narrative_source,
        model_id=r.model_id,
        wording_note=r.wording_note,
        names=latest.names,
    )


@router.post(
    "/map/applications/{group_id}/report/run",
    status_code=status.HTTP_202_ACCEPTED,
    response_class=Response,
)
async def run_application_report(
    group_id: uuid.UUID, access: MemberAccess, session: Session
) -> Response:
    """Queue the application's report again (once: ``defer_once`` by application)."""
    group = (await session.execute(ONE_GROUP, {"t": access.tenant_id, "g": group_id})).first()
    if group is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Group not found")
    costmap_jobs.report_after_commit(session, access.tenant_id, group_id)
    return Response(status_code=status.HTTP_202_ACCEPTED)


# --- Ask Cloudboosta to build this (plan Task 28; X6, FQ3) -------------------------------------

LATEST_READY_PLAN = text(
    "SELECT id, plan FROM map_report WHERE group_id = :g AND status = 'ready' "
    "ORDER BY created_at DESC, id DESC LIMIT 1"
)
OPTION_ITEMS = text(
    "SELECT option_id, variant, decision_key, review FROM map_option_eval "
    "WHERE report_id = :r AND workload_id = :w"
)
MOVE_ITEMS = text(
    "SELECT move_id, decision_key FROM map_move_eval WHERE report_id = :r AND workload_id = :w"
)
# The newest review of the option under the key the latest report stores for it: a rejection
# counts at once, before the next report writes ``review = rejected`` (#199 review 1), but only
# while it is the newest (re-review). The report job opens a review only once no live review
# and no rejection holds (``deploy_reviews`` step 1: a saving that moved past the threshold
# re-checks a rejected option under the same key), so a newer review always replaced the
# rejections before it, as the report's own ``review`` reads it.
NEWEST_REVIEW = text(
    "SELECT status FROM map_review WHERE group_id = :g AND workload_id = :w AND option_id = :o "
    "AND variant = :v AND decision_key = :key ORDER BY created_at DESC, id DESC LIMIT 1"
)
OPEN_BUILD_REQUEST = text(
    "SELECT id, workload_id, item_id, status, requested_at, changed_at FROM map_build_request "
    "WHERE group_id = :g AND workload_id = :w AND item_id = :i AND status <> 'closed' "
    "ORDER BY requested_at, id LIMIT 1"
)
# One open (or contacted) request per item, by 0077's partial unique index: no row made means
# the item has one, which the route answers (the dedupe rule; a lost race answers the same way).
INSERT_BUILD_REQUEST = text(
    "INSERT INTO map_build_request (id, tenant_id, group_id, report_id, workload_id, item_id, "
    "kind, decision_key, requested_by) VALUES (:id, :t, :g, :r, :w, :i, :kind, :key, :u) "
    "ON CONFLICT (tenant_id, group_id, workload_id, item_id) WHERE status <> 'closed' "
    "DO NOTHING RETURNING id, workload_id, item_id, status, requested_at, changed_at"
)
GROUP_BUILD_REQUESTS = text(
    "SELECT id, workload_id, item_id, status, requested_at, changed_at FROM map_build_request "
    "WHERE group_id = :g ORDER BY requested_at DESC, id DESC LIMIT 500"
)


class BuildRequestBody(ApiModel):
    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True, extra="forbid")

    workload_id: str = Field(pattern=r"^w-[0-9a-f]{16}$")
    #: ``report.pack.plan_item_id``: the option id (``option/variant``) or the tune move's id.
    item_id: str = Field(min_length=1, max_length=130)


class BuildRequestOut(ApiModel):
    id: str
    workload_id: str
    item_id: str
    status: Literal["open", "contacted", "closed"]
    requested_at: datetime
    #: The advice moved after the request (``changed_at`` is set): Cloudboosta will contact the
    #: team.
    changed: bool


def _build_request(r: Any) -> BuildRequestOut:
    return BuildRequestOut(
        id=str(r.id),
        workload_id=r.workload_id,
        item_id=r.item_id,
        status=r.status,
        requested_at=r.requested_at,
        changed=r.changed_at is not None,
    )


@dataclass(frozen=True)
class _Item:
    kind: Literal["option", "move"]
    status: str
    decision_key: bytes | None
    #: The report row's ``review`` (0074): ``rejected`` (Cloudboosta's rejection stands under
    #: its key, whatever the review setting; the customer reads "Not recommended after
    #: Cloudboosta's review"), ``pending``, ``approved``, or None (no review needed, or review
    #: off, and no rejection standing).
    review: str | None = None
    #: The daily drift check withdrew the option (plan Task 37): listed with ``TRAFFIC_CHANGED``,
    #: which the report job's step 2 counts as a change, so it isn't advice to ask for.
    withdrawn: bool = False
    option_id: str = ""
    variant: str = ""


def _key(row: Any | None) -> bytes | None:
    return None if row is None or row.decision_key is None else bytes(row.decision_key)


async def _items(
    session: AsyncSession, report_id: uuid.UUID, plan: Any, workload_id: str
) -> dict[str, _Item]:
    """The workload's items in the report's stored plan (its options and tune moves, what the
    customer reads; never the present setup's row, which isn't advice), by ``plan_item_id``,
    with the plan's status and the key and review the report stored on each row."""
    wp = next(
        (
            w
            for w in (plan or {}).get("workloads") or []
            if isinstance(w, dict) and w.get("workload_id") == workload_id
        ),
        None,
    )
    if wp is None:
        return {}
    rows = {
        (o.option_id, o.variant): o
        for o in await session.execute(OPTION_ITEMS, {"r": report_id, "w": workload_id})
    }
    moves = {
        m.move_id: m for m in await session.execute(MOVE_ITEMS, {"r": report_id, "w": workload_id})
    }
    out: dict[str, _Item] = {}
    for m in wp.get("tune") or []:
        out[str(m["move_id"])] = _Item("move", str(m["status"]), _key(moves.get(m["move_id"])))
    for o in wp.get("options") or []:
        option, variant = str(o["option_id"]), str(o.get("variant") or "")
        row = rows.get((option, variant))
        out.setdefault(  # the first of the plan's order, as the report's rows (``plan_rows``)
            views.item_id_of(o),
            _Item(
                "option",
                str(o["status"]),
                _key(row),
                review=None if row is None else row.review,
                withdrawn=o.get("reason_key") == TRAFFIC_CHANGED,
                option_id=option,
                variant=variant,
            ),
        )
    return out


async def _open_request(session: AsyncSession, keys: Mapping[str, Any]) -> Any | None:
    """The item's open (or contacted) request, if any (the dedupe rule, 0077's index)."""
    return (await session.execute(OPEN_BUILD_REQUEST, keys)).first()


async def _rejected_now(
    session: AsyncSession, group_id: uuid.UUID, workload_id: str, item: _Item
) -> bool:
    """Cloudboosta's rejection of the option stands under the key the report stored for it:
    the report row says so, or the row is pending and the newest review under that key is
    rejected (staff decided since; the next report writes the row). Staff decide only pending
    reviews, so for any other row (approved, or no review: none needed, or review off) the row
    already says what the report says (#199 verify), a standing rejection included whatever
    the review setting (#192 follow-up). A report stored before that, when review off ignored
    rejections, has no review on the row: the request follows the row until the next report."""
    if item.kind != "option":
        return False
    if item.review == "rejected":
        return True
    if item.review != "pending" or item.decision_key is None:
        return False
    newest = (
        await session.execute(
            NEWEST_REVIEW,
            {
                "g": group_id,
                "w": workload_id,
                "o": item.option_id,
                "v": item.variant,
                "key": item.decision_key,
            },
        )
    ).first()
    return newest is not None and newest.status == "rejected"


@router.post(
    "/map/applications/{group_id}/build-requests",
    response_model=BuildRequestOut,
    status_code=status.HTTP_201_CREATED,
)
async def request_build(
    group_id: uuid.UUID,
    body: BuildRequestBody,
    request: Request,
    response: Response,
    access: MemberAccess,
    session: Session,
) -> BuildRequestOut:
    """Ask Cloudboosta to build one advised item (module docstring). Records only: nothing is
    sent to AWS (AC8)."""
    t = access.tenant_id
    group = (await session.execute(ONE_GROUP, {"t": t, "g": group_id})).first()
    if group is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Group not found")
    # The group lock first, as the report job takes it: the item is read from the report the
    # job last committed, and two requests for one item are taken one at a time.
    await build.lock_connection(session, group.connection_id)
    latest = (await session.execute(LATEST_READY_PLAN, {"g": group_id})).first()
    if latest is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, REPORT_NOT_FOUND)
    report_id = latest.id
    items = await _items(session, report_id, latest.plan, body.workload_id)
    if not items:
        raise HTTPException(status.HTTP_404_NOT_FOUND, WORKLOAD_NOT_FOUND)
    item = items.get(body.item_id)
    if item is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, BUILD_ITEM_NOT_FOUND)
    if item.withdrawn:  # its own words: the customer reads it listed, "no longer recommended"
        raise ApiProblem(status.HTTP_409_CONFLICT, "build_withdrawn", BUILD_WITHDRAWN)
    if item.status not in STILL_ADVISED:
        raise HTTPException(status.HTTP_409_CONFLICT, BUILD_NOT_ADVISED)
    if await _rejected_now(session, group_id, body.workload_id, item):
        raise HTTPException(status.HTTP_409_CONFLICT, BUILD_REJECTED)
    keys = {"g": group_id, "w": body.workload_id, "i": body.item_id}
    made = (
        await session.execute(
            INSERT_BUILD_REQUEST,
            {
                **keys,
                "id": uuid.uuid4(),
                "t": t,
                "r": report_id,
                "kind": item.kind,
                "key": item.decision_key,
                "u": access.user.id,
            },
        )
    ).first()
    if made is None:  # the item has an open request (0077's index): a repeat, or a lost race
        existing = await _open_request(session, keys)
        if existing is None:  # staff closed it in between (their PATCH takes no group lock)
            raise HTTPException(status.HTTP_409_CONFLICT, BUILD_REQUEST_RACE)
        response.status_code = status.HTTP_200_OK
        return _build_request(existing)
    await audit.record(
        session,
        tenant_id=t,
        actor=user_actor(request, access.user.id),
        action="costmap.build_requested",
        target_type="map_build_request",
        target_id=str(made.id),
        after={
            "groupId": str(group_id),
            "workloadId": body.workload_id,
            "itemId": body.item_id,
            "kind": item.kind,
        },
    )
    costmap_jobs.build_request_email_after_commit(session, made.id)
    return _build_request(made)


@router.get("/map/applications/{group_id}/build-requests", response_model=list[BuildRequestOut])
async def application_build_requests(
    group_id: uuid.UUID, access: ViewerAccess, session: Session
) -> list[BuildRequestOut]:
    """The application's build requests, newest first."""
    group = (await session.execute(ONE_GROUP, {"t": access.tenant_id, "g": group_id})).first()
    if group is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Group not found")
    rows = await session.execute(GROUP_BUILD_REQUESTS, {"g": group_id})
    return [_build_request(r) for r in rows]


__all__ = ["NOT_AVAILABLE", "require_deploy", "router"]
