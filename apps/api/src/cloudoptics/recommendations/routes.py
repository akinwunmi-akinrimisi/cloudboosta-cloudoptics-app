"""/v1/tenants/{t}/recommendations: what the engine found, best first (docs/09 §3.3)."""

from __future__ import annotations

import json
import uuid
from datetime import date, datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, HTTPException, Query, Request, status
from pydantic import Field, model_validator
from sqlalchemy import text

from cloudoptics.analysis.settings import (
    DEFAULT_IGNORE_TAG,
    DEFAULT_NONPROD_PATTERN,
    DEFAULT_NONPROD_TAG_KEYS,
    DEFAULT_SCHEDULE_END,
    DEFAULT_SCHEDULE_START,
    MAX_PATTERN_LENGTH,
    RULE_IDS,
    RuleSettings,
    load_rule_settings,
    pattern_problem,
    window_problem,
)
from cloudoptics.audit import log as audit
from cloudoptics.identity.deps import AdminAccess, MemberAccess, Session, ViewerAccess
from cloudoptics.metrics.puller import usage
from cloudoptics.platform.api import ApiModel, user_actor
from cloudoptics.platform.conditional import ConditionalGet
from cloudoptics.platform.ids import uuid7
from cloudoptics.platform.settings import get_settings
from cloudoptics.providers.base import ProviderName
from cloudoptics.recommendations.queries import OPEN

router = APIRouter(prefix="/v1/tenants/{tenant_id}/recommendations", tags=["recommendations"])

# Literal statements only; request values are always bound parameters.
LIST_RECOMMENDATIONS = text(
    "SELECT id, type, rule_id, provider, provider_account_id AS account_id, region_id, "
    "resource_id, title, current_config, "
    "recommended_config, cost_now_usd_month, cost_after_usd_month, savings_usd_month, "
    "savings_basis, effort, reversibility, restart_required, risk_score, risk_level, "
    "risk_factors, confidence, confidence_notes, priority_score, evidence, fix, primary_of, "
    "status, assignee_id, first_detected_at, last_evaluated_at, done_at, verified_at, "
    "changed_at, verification, realised_savings_usd_month, realised_basis, realised_at "
    "FROM recommendation "
    "WHERE (NOT :open_only OR status = ANY(:open)) "
    "AND (CAST(:rule AS text) IS NULL OR rule_id = :rule) "
    "AND (CAST(:account AS text) IS NULL OR provider_account_id = :account) "
    "AND (CAST(:risk AS text) IS NULL OR risk_level = :risk) "
    "AND (CAST(:assignee AS uuid) IS NULL OR assignee_id = :assignee) "
    "AND (:alternatives OR primary_of IS NULL) "
    "ORDER BY priority_score DESC, savings_usd_month DESC, id LIMIT 500"
)
GET_RECOMMENDATION = text(
    "SELECT id, type, rule_id, provider, provider_account_id AS account_id, region_id, "
    "resource_id, title, current_config, "
    "recommended_config, cost_now_usd_month, cost_after_usd_month, savings_usd_month, "
    "savings_basis, effort, reversibility, restart_required, risk_score, risk_level, "
    "risk_factors, confidence, confidence_notes, priority_score, evidence, fix, primary_of, "
    "status, assignee_id, first_detected_at, last_evaluated_at, done_at, verified_at, "
    "changed_at, verification, realised_savings_usd_month, realised_basis, realised_at "
    "FROM recommendation "
    "WHERE id = :id"
)


class Recommendation(ApiModel):
    id: uuid.UUID
    type: str
    rule_id: str
    account_id: str
    region_id: str
    resource_id: str
    title: str
    current_config: dict[str, Any]
    recommended_config: dict[str, Any]
    cost_now_usd_month: float
    cost_after_usd_month: float
    savings_usd_month: float
    savings_basis: Literal["effective_rate", "list_price"]
    effort: Literal["S", "M", "L"]
    reversibility: Literal["reversible", "with_snapshot", "irreversible"]
    restart_required: bool
    risk_score: int
    risk_level: Literal["low", "medium", "high"]
    risk_factors: list[dict[str, Any]]
    confidence: Literal["high", "medium", "low"]
    confidence_notes: list[str]
    priority_score: float
    evidence: list[dict[str, Any]]
    fix: dict[str, Any]
    primary_of: uuid.UUID | None
    status: str
    assignee_id: uuid.UUID | None
    first_detected_at: datetime
    last_evaluated_at: datetime
    done_at: datetime | None = None
    # When a scan confirmed the change (PRD US-5.2), and when the change happened.
    verified_at: datetime | None = None
    changed_at: datetime | None = None
    # The last check: ``check`` (what was seen), ``outcome``, ``estimateUsdMonth`` and the
    # last ``measurement`` of the bills before and after the change.
    verification: dict[str, Any] | None = None
    # Normalised to 30 days; null until 7 days of bills after the change are in.
    realised_savings_usd_month: float | None = None
    # cur: from the resource's own costs in the bills; estimate: the bills do not show it.
    realised_basis: Literal["cur", "estimate"] | None = None
    realised_at: datetime | None = None
    # The cloud (ADR-018); added after the other fields so AWS responses only gain this key.
    provider: ProviderName = "aws"


class RuleTotal(ApiModel):
    rule_id: str
    count: int
    savings_usd_month: float


class RecommendationSummary(ApiModel):
    """Open recommendations; alternatives (``primaryOf`` set) are not counted twice."""

    open_count: int
    savings_usd_month: float
    by_rule: list[RuleTotal]
    last_evaluated_at: datetime | None
    verified_count: int = 0
    # Marked done, waiting for a scan to confirm it; and done but not seen 72 hours on.
    awaiting_verification_count: int = 0
    not_verified_count: int = 0
    # Savings credited a month (PRD US-5.2), once per resource: measured from the bills,
    # and estimated (verified, before 7 days of bills or when the bills do not show the
    # resource). Resolved outside Cloudoptics counts only when the bills show the drop.
    realised_savings_usd_month: float = 0.0
    estimated_realised_usd_month: float = 0.0


def _model(row: Any) -> Recommendation:
    data = dict(row._mapping)
    data["account_id"] = data["account_id"].strip()
    return Recommendation.model_validate(data)


@router.get("", response_model=list[Recommendation])
async def list_recommendations(
    access: ViewerAccess,
    session: Session,
    cond: ConditionalGet,
    state: Annotated[Literal["open", "all"], Query(alias="status")] = "open",
    rule_id: Annotated[str | None, Query(alias="ruleId")] = None,
    account_id: Annotated[str | None, Query(alias="accountId")] = None,
    risk_level: Annotated[Literal["low", "medium", "high"] | None, Query(alias="risk")] = None,
    assignee: Annotated[str | None, Query(description="A user ID, or 'me'")] = None,
    alternatives: bool = False,
) -> list[Recommendation]:
    assignee_id: uuid.UUID | None = None
    if assignee == "me":
        assignee_id = access.user.id
    elif assignee:
        try:
            assignee_id = uuid.UUID(assignee)
        except ValueError as exc:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "invalid_assignee") from exc
    rows = await session.execute(
        LIST_RECOMMENDATIONS,
        {
            "open_only": state == "open",
            "open": OPEN,
            "rule": rule_id,
            "account": account_id,
            "risk": risk_level,
            "assignee": assignee_id,
            "alternatives": alternatives,
        },
    )
    return [_model(r) for r in rows]


OUTCOMES = text(
    "SELECT (SELECT count(*) FROM recommendation WHERE status = 'verified') AS verified, "
    "(SELECT count(*) FROM recommendation WHERE status = 'done') AS awaiting, "
    "(SELECT count(*) FROM recommendation WHERE status = 'not_verified') AS not_verified, "
    "coalesce(sum(realised) FILTER (WHERE basis = 'cur'), 0) AS realised, "
    "coalesce(sum(coalesce(realised, estimate)) FILTER (WHERE basis IS DISTINCT FROM 'cur'), 0) "
    "AS estimated FROM (SELECT DISTINCT ON (coalesce(resource_ref::text, id::text)) "
    "realised_savings_usd_month AS realised, realised_basis AS basis, "
    "coalesce((verification->>'estimateUsdMonth')::numeric, savings_usd_month) AS estimate "
    "FROM recommendation WHERE status = 'verified' OR (status = 'resolved_externally' "
    "AND realised_basis = 'cur' AND realised_savings_usd_month > 0) "
    "ORDER BY coalesce(resource_ref::text, id::text), status = 'verified' DESC, "
    "verified_at DESC NULLS LAST) credited"
)


@router.get("/summary", response_model=RecommendationSummary)
async def recommendation_summary(
    access: ViewerAccess, session: Session, cond: ConditionalGet
) -> RecommendationSummary:
    rows = (
        await session.execute(
            text(
                "SELECT rule_id, count(*) AS n, sum(savings_usd_month) AS savings "
                "FROM recommendation WHERE status = ANY(:open) AND primary_of IS NULL "
                "GROUP BY rule_id ORDER BY sum(savings_usd_month) DESC"
            ),
            {"open": OPEN},
        )
    ).all()
    last = (
        await session.execute(text("SELECT max(last_evaluated_at) FROM recommendation"))
    ).scalar_one()
    outcome = (await session.execute(OUTCOMES)).one()
    return RecommendationSummary(
        open_count=sum(r.n for r in rows),
        savings_usd_month=round(sum(float(r.savings) for r in rows), 2),
        by_rule=[RuleTotal(rule_id=r.rule_id, count=r.n, savings_usd_month=float(r.savings))
                 for r in rows],
        last_evaluated_at=last,
        verified_count=outcome.verified,
        awaiting_verification_count=outcome.awaiting,
        not_verified_count=outcome.not_verified,
        realised_savings_usd_month=round(float(outcome.realised), 2),
        estimated_realised_usd_month=round(float(outcome.estimated), 2),
    )  # fmt: skip


@router.get("/{recommendation_id}", response_model=Recommendation)
async def get_recommendation(
    recommendation_id: uuid.UUID, access: ViewerAccess, session: Session
) -> Recommendation:
    row = (await session.execute(GET_RECOMMENDATION, {"id": recommendation_id})).first()
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "recommendation_not_found")
    return _model(row)


# Marking done starts the verification clock and keeps what the change is checked against;
# moving back to open (reopening) forgets any earlier verification and realised savings.
SET_STATUS = text(
    "UPDATE recommendation SET status = :s, "
    "done_at = CASE WHEN :done THEN now() WHEN :reset THEN NULL ELSE done_at END, "
    "baseline = CASE WHEN :done THEN jsonb_build_object('currentConfig', current_config, "
    "'recommendedConfig', recommended_config, 'costNowUsdMonth', cost_now_usd_month, "
    "'savingsUsdMonth', savings_usd_month) WHEN :reset THEN NULL ELSE baseline END, "
    "verification = CASE WHEN :reset THEN NULL ELSE verification END, "
    "verified_at = CASE WHEN :reset THEN NULL ELSE verified_at END, "
    "changed_at = CASE WHEN :reset THEN NULL ELSE changed_at END, "
    "realised_savings_usd_month = CASE WHEN :reset THEN NULL "
    "ELSE realised_savings_usd_month END, "
    "realised_basis = CASE WHEN :reset THEN NULL ELSE realised_basis END, "
    "realised_at = CASE WHEN :reset THEN NULL ELSE realised_at END WHERE id = :id"
)


class RecommendationChange(ApiModel):
    """Members move a recommendation through its lifecycle (PRD FR-REC-07) and assign it.

    ``done`` means the fix was applied; a scan confirms it within 72 hours (``verified``)
    or finds it unchanged (``not_verified``, PRD US-5.1/5.2). Dismissing needs
    a reason, which is kept for the audit trail and for tuning the rules. Assigning a new
    recommendation makes it ``assigned``; ``assigneeId: null`` unassigns it.
    """

    status: Literal["new", "in_progress", "done", "dismissed"] | None = None
    reason: str | None = Field(default=None, max_length=500)
    assignee_id: uuid.UUID | None = None

    @model_validator(mode="after")
    def _check(self) -> RecommendationChange:
        if self.status is None and "assignee_id" not in self.model_fields_set:
            raise ValueError("Change the status, the assignee or both.")
        if self.status == "dismissed" and not (self.reason or "").strip():
            raise ValueError("A reason is required to dismiss a recommendation.")
        return self


async def _apply(
    session: Any,
    request: Request,
    access: Any,
    recommendation_id: uuid.UUID,
    change: RecommendationChange,
    entries: list[dict[str, Any]],
    assigned: list[uuid.UUID] | None = None,
) -> bool:
    """Apply one change with its history; False when not found. Its audit entries are added
    to ``entries``, for ``_write_audit`` once every recommendation's own writes are done. Newly
    assigned recommendations are added to ``assigned``, for the email."""
    row = (
        await session.execute(
            text("SELECT status, assignee_id FROM recommendation WHERE id = :id FOR UPDATE"),
            {"id": recommendation_id},
        )
    ).one_or_none()
    if row is None:
        return False
    actor = user_actor(request, access.user.id)
    new_status = change.status
    if "assignee_id" in change.model_fields_set and change.assignee_id != row.assignee_id:
        await session.execute(
            text("UPDATE recommendation SET assignee_id = :a WHERE id = :id"),
            {"a": change.assignee_id, "id": recommendation_id},
        )
        await _event(session, access, recommendation_id, "assigned", assignee=change.assignee_id)
        if change.assignee_id is not None and assigned is not None:
            assigned.append(recommendation_id)
        entries.append(
            {
                "tenant_id": access.tenant_id,
                "actor": actor,
                "action": "recommendation.assigned",
                "target_type": "recommendation",
                "target_id": str(recommendation_id),
                "before": {"assigneeId": str(row.assignee_id) if row.assignee_id else None},
                "after": {"assigneeId": str(change.assignee_id) if change.assignee_id else None},
            }
        )
        if new_status is None and change.assignee_id and row.status == "new":
            new_status = "assigned"  # type: ignore[assignment]
        if new_status is None and change.assignee_id is None and row.status == "assigned":
            new_status = "new"
    if new_status is not None and new_status != row.status:
        await session.execute(
            SET_STATUS,
            {
                "s": new_status,
                "done": new_status == "done",
                "reset": new_status in ("done", *OPEN),
                "id": recommendation_id,
            },
        )
        await _event(
            session,
            access,
            recommendation_id,
            "status_changed",
            from_status=row.status,
            to_status=new_status,
            body=change.reason,
        )
        entries.append(
            {
                "tenant_id": access.tenant_id,
                "actor": actor,
                "action": "recommendation.status_changed",
                "target_type": "recommendation",
                "target_id": str(recommendation_id),
                "before": {"status": row.status},
                "after": {"status": new_status, "reason": change.reason},
            }
        )
    return True


async def _write_audit(session: Any, entries: list[dict[str, Any]]) -> None:
    """The audit entries, in the order collected, after every recommendation's own writes.

    Those writes check foreign keys on people's rows (``assignee_id``, an event's
    ``actor_id``), and an audit entry holds the workspace's chain lock until the commit.
    Waiting for a person's row while holding that lock deadlocked with DELETE /v1/me, which
    locks the person's row first and then the chain (40P01; review of PR #200 at c153fc1,
    ADR-027). Same transaction, same entries and order: only the moment they are written moved."""
    for entry in entries:
        await audit.record(session, **entry)


async def _event(
    session: Any,
    access: Any,
    recommendation_id: uuid.UUID,
    kind: str,
    *,
    from_status: str | None = None,
    to_status: str | None = None,
    assignee: uuid.UUID | None = None,
    body: str | None = None,
) -> uuid.UUID:
    event_id = uuid7()
    await session.execute(
        text(
            "INSERT INTO recommendation_event (id, tenant_id, recommendation_id, actor_id, kind, "
            "from_status, to_status, assignee_id, body) VALUES (:id, :t, :r, :u, :kind, :f, "
            ":to, :a, :body)"
        ),
        {
            "id": event_id,
            "t": access.tenant_id,
            "r": recommendation_id,
            "u": access.user.id,
            "kind": kind,
            "f": from_status,
            "to": to_status,
            "a": assignee,
            "body": body,
        },
    )
    return event_id


async def _check_assignee(session: Any, access: Any, change: RecommendationChange) -> None:
    if change.assignee_id is None:
        return
    member = (
        await session.execute(
            text("SELECT 1 FROM membership WHERE tenant_id = :t AND user_id = :u"),
            {"t": access.tenant_id, "u": change.assignee_id},
        )
    ).scalar_one_or_none()
    if member is None:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "assignee_not_a_member")


@router.patch("/{recommendation_id}", response_model=Recommendation)
async def change_recommendation(
    recommendation_id: uuid.UUID,
    body: RecommendationChange,
    request: Request,
    access: MemberAccess,
    session: Session,
) -> Recommendation:
    await _check_assignee(session, access, body)
    assigned: list[uuid.UUID] = []
    entries: list[dict[str, Any]] = []
    if not await _apply(session, request, access, recommendation_id, body, entries, assigned):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "recommendation_not_found")
    await _write_audit(session, entries)
    await _email_assignee(session, access, body.assignee_id, assigned)
    return await get_recommendation(recommendation_id, access, session)


async def _email_assignee(
    session: Any, access: Any, assignee_id: uuid.UUID | None, ids: list[uuid.UUID]
) -> None:
    """Tell the assignee (PRD US-5.1), unless they assigned it to themselves."""
    if assignee_id is None or not ids or assignee_id == access.user.id:
        return
    key = str(uuid7())
    if get_settings().jobs_mode == "inline":
        from cloudoptics.recommendations.notify import send_assignment_email

        await send_assignment_email(
            session, access.tenant_id, assignee_id, access.user.id, ids, key
        )
    else:
        from cloudoptics.platform.jobs import get_job_app
        from cloudoptics.recommendations.jobs import defer_assignment_email

        await defer_assignment_email(
            get_job_app(),
            str(access.tenant_id),
            str(assignee_id),
            str(access.user.id),
            [str(i) for i in ids],
            key,
        )


class BulkChange(RecommendationChange):
    ids: list[uuid.UUID] = Field(min_length=1, max_length=200)


class BulkResult(ApiModel):
    updated: int


@router.post("/bulk", response_model=BulkResult)
async def change_many(
    body: BulkChange, request: Request, access: MemberAccess, session: Session
) -> BulkResult:
    """The same change for up to 200 recommendations at once (PRD US-3.4)."""
    await _check_assignee(session, access, body)
    change = RecommendationChange.model_validate(
        body.model_dump(include=body.model_fields_set - {"ids"})
    )
    updated = 0
    assigned: list[uuid.UUID] = []
    entries: list[dict[str, Any]] = []
    for rid in dict.fromkeys(body.ids):
        updated += await _apply(session, request, access, rid, change, entries, assigned)
    await _write_audit(session, entries)
    await _email_assignee(session, access, body.assignee_id, assigned)
    return BulkResult(updated=updated)


class Comment(ApiModel):
    body: str = Field(min_length=1, max_length=2000)


class RecommendationEvent(ApiModel):
    id: uuid.UUID
    # A status change without an actor was made by Cloudoptics (a verification check).
    kind: Literal["status_changed", "assigned", "commented", "savings_measured"]
    actor_id: uuid.UUID | None
    actor_name: str | None
    from_status: str | None
    to_status: str | None
    assignee_id: uuid.UUID | None
    assignee_name: str | None
    body: str | None
    created_at: datetime


EVENTS = text(
    "SELECT e.id, e.kind, e.actor_id, coalesce(a.display_name, a.email::text) AS actor_name, "
    "e.from_status, e.to_status, e.assignee_id, "
    "coalesce(s.display_name, s.email::text) AS assignee_name, e.body, e.created_at "
    "FROM recommendation_event e LEFT JOIN app_user a ON a.id = e.actor_id "
    "LEFT JOIN app_user s ON s.id = e.assignee_id WHERE e.recommendation_id = :r "
    "ORDER BY e.created_at, e.id"
)


@router.get("/{recommendation_id}/events", response_model=list[RecommendationEvent])
async def list_events(
    recommendation_id: uuid.UUID, access: ViewerAccess, session: Session
) -> list[RecommendationEvent]:
    """The history: who changed, assigned or commented on it, oldest first."""
    await get_recommendation(recommendation_id, access, session)
    rows = await session.execute(EVENTS, {"r": recommendation_id})
    return [RecommendationEvent.model_validate(r._mapping) for r in rows]


@router.post(
    "/{recommendation_id}/comments",
    response_model=list[RecommendationEvent],
    status_code=status.HTTP_201_CREATED,
)
async def add_comment(
    recommendation_id: uuid.UUID, body: Comment, access: MemberAccess, session: Session
) -> list[RecommendationEvent]:
    await get_recommendation(recommendation_id, access, session)
    await _event(session, access, recommendation_id, "commented", body=body.body.strip())
    return await list_events(recommendation_id, access, session)


class UsageDay(ApiModel):
    day: date
    average: float | None
    maximum: float | None


class UsageSeries(ApiModel):
    metric: str
    days: list[UsageDay]


@router.get("/{recommendation_id}/usage", response_model=list[UsageSeries])
async def recommendation_usage(
    recommendation_id: uuid.UUID, access: ViewerAccess, session: Session
) -> list[UsageSeries]:
    """Daily CPU, network or connection use of the resource, for the evidence charts.
    Empty for resources without usage data (volumes, addresses, load balancers)."""
    resource = (
        await session.execute(
            text("SELECT resource_ref FROM recommendation WHERE id = :id"),
            {"id": recommendation_id},
        )
    ).one_or_none()
    if resource is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "recommendation_not_found")
    if resource.resource_ref is None:
        return []
    return [
        UsageSeries(
            metric=s.metric,
            days=[UsageDay(day=d, average=avg, maximum=peak) for d, avg, peak in s.days],
        )
        for s in await usage(session, resource.resource_ref)
    ]


settings_router = APIRouter(
    prefix="/v1/tenants/{tenant_id}/rule-settings", tags=["recommendations"]
)


class RuleSettingsBody(ApiModel):
    """What the rules look for (PRD FR-REC-08). Saving re-runs the rules straight away."""

    disabled_rules: list[str] = Field(default_factory=list, max_length=len(RULE_IDS))
    ignore_tag: str = Field(
        default=DEFAULT_IGNORE_TAG, min_length=1, max_length=128, pattern=r"^[\w.:/=+\-@ ]+$"
    )
    idle_cpu_percent: float = Field(default=5.0, ge=1, le=20)
    idle_days: int = Field(default=14, ge=7, le=30)
    # R7 non-production scheduling (PRD FR-ANA-07).
    nonprod_pattern: str = Field(
        default=DEFAULT_NONPROD_PATTERN, min_length=1, max_length=MAX_PATTERN_LENGTH
    )
    nonprod_tag_keys: list[
        Annotated[str, Field(min_length=1, max_length=128, pattern=r"^[\w.:/=+\-@ ]+$")]
    ] = Field(default_factory=lambda: list(DEFAULT_NONPROD_TAG_KEYS), min_length=1, max_length=10)
    schedule_start: str = Field(default=DEFAULT_SCHEDULE_START)
    schedule_end: str = Field(default=DEFAULT_SCHEDULE_END)

    @model_validator(mode="after")
    def _known_rules(self) -> RuleSettingsBody:
        unknown = sorted(set(self.disabled_rules) - set(RULE_IDS))
        if unknown:
            raise ValueError(f"Unknown rules: {', '.join(unknown)}")
        problem = pattern_problem(self.nonprod_pattern) or window_problem(
            self.schedule_start, self.schedule_end
        )
        if problem:
            raise ValueError(problem)
        return self


class RuleSettingsView(ApiModel):
    rules: list[str]
    settings: RuleSettingsBody


@settings_router.get("", response_model=RuleSettingsView)
async def get_rule_settings(access: ViewerAccess, session: Session) -> RuleSettingsView:
    current = await load_rule_settings(session)
    return RuleSettingsView(
        rules=RULE_IDS, settings=RuleSettingsBody.model_validate(current.to_json())
    )


@settings_router.put("", response_model=RuleSettingsView)
async def put_rule_settings(
    body: RuleSettingsBody, request: Request, access: AdminAccess, session: Session
) -> RuleSettingsView:
    before = (await load_rule_settings(session)).to_json()
    after = RuleSettings.from_json(body.model_dump(by_alias=True)).to_json()
    await session.execute(
        text(
            "INSERT INTO rule_setting (tenant_id, settings, updated_by) VALUES (:t, "
            "CAST(:s AS jsonb), :u) ON CONFLICT (tenant_id) DO UPDATE SET "
            "settings = EXCLUDED.settings, updated_by = EXCLUDED.updated_by, updated_at = now()"
        ),
        {"t": access.tenant_id, "s": json.dumps(after), "u": access.user.id},
    )
    saved = RuleSettings.from_json(after)
    if get_settings().jobs_mode == "inline":
        from cloudoptics.analysis.engine import run_analysis

        # Its own transaction cannot see this one's row yet, so it gets the settings.
        await run_analysis(access.tenant_id, settings=saved)
    else:
        from cloudoptics.analysis.jobs import defer_analysis
        from cloudoptics.platform.jobs import get_job_app

        await defer_analysis(get_job_app(), str(access.tenant_id))
    # After the inline run: its verification writes audit entries in its own transaction,
    # and this one would hold the tenant's audit chain lock until it commits.
    await audit.record(
        session,
        tenant_id=access.tenant_id,
        actor=user_actor(request, access.user.id),
        action="rule_settings.updated",
        target_type="tenant",
        target_id=str(access.tenant_id),
        before=before,
        after=after,
    )
    return RuleSettingsView(rules=RULE_IDS, settings=RuleSettingsBody.model_validate(after))
