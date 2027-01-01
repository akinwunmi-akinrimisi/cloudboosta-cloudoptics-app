"""/v1/admin/partners: the design-partner programme for Cloudoptics staff (PRD v2 stage 3c;
ADR-034; migration 0087).

Staff only: every route depends on ``STAFF_DEPENDENCY``, the shared staff check
``identity.deps.staff_member`` (SEC-A, #232: ``staff_with_mfa`` decides from the token's
claims, platform admin with an MFA session, before the request takes a database session; then
the account's row is checked again). It is named in one place. ``partner_staff`` then opens the
analytics read scope itself, whatever the staff check does. A workspace's own members get 403.
Workspaces are named ``{workspace_id}``, not ``{tenant_id}``: staff are not their members.

- ``GET    /``: every partner with its activation, the "connected AWS within 15 minutes" verdict,
  its actions, how many of the six questions are answered, and the totals and exit-gate share
  across partners. Each partner listed gets ``partner.listed`` in its own audit log.
- ``POST   /`` ``{workspaceId}``: put a workspace in the programme (404 unknown, 409 already in).
- ``GET    /{workspace_id}``: one partner, with the six questions (their wording from
  ``partner_questions``) and the answers, who recorded each and when. ``partner.viewed``.
  A HEAD on either read writes no audit row and carries no body length: it shows nothing
  (``platform/head.py``).
- ``DELETE /{workspace_id}``: take it out of the programme; its answers go too.
- ``PUT    /{workspace_id}/answers/{question}`` ``{answer}``: record or edit one answer.
- ``DELETE /{workspace_id}/answers/{question}``: clear one answer.

Everything is read from records the app already keeps (``analytics.activation`` has the
definitions): the funnel's first-time steps, when the workspace's first member who is not staff
signed up, the connections' validation runs and the workspace's audit log (rows its people
wrote; never a staff member's, even when staff are members), each figure with the ids of its
rows. Nothing new is collected about the customer; the answers are what staff write down.
Staff are the platform-admin list (``platform_admin_emails``), compared in SQL as a bound list.

Reads happen in each workspace's own scope, with the staff scope on (the workspace tables have
no staff policy, as in the deployment review routes); the audit rows are written after every
read, in workspace id order, so the chains' locks are held only from there to the commit.
Writes go in the workspace's chain, then the platform's (support access's order). An answer's
text is never logged and never in an audit row: the rows say which question, and who, and when
(the audit log outlives the workspace). Who added a partner or recorded an answer is stored as
the staff member's user id (``ON DELETE SET NULL``) and shown as their email at read time, or as
former staff once the account is gone. Responses are ``Cache-Control: no-store``.
"""

from __future__ import annotations

import logging
import re
import uuid
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Path, Request, Response, status
from pydantic import ConfigDict, Field, field_validator
from pydantic.alias_generators import to_camel
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from cloudoptics.analytics.activation import (
    ACTION_MEASURES,
    CONNECT_WINDOW_SECONDS,
    COUNTED_ACTIONS,
    WORKSPACE_STEPS,
    AuditRow,
    ConnectOutcome,
    ConnectStatus,
    CouldntCheck,
    Event,
    GateVerdict,
    classify_connect,
    connect_gate,
    count_actions,
)
from cloudoptics.analytics.partner_questions import ANSWER_MAX_CHARS, QUESTIONS
from cloudoptics.audit import log as audit
from cloudoptics.audit.log import Actor
from cloudoptics.identity.deps import CurrentUser, Session, staff_member
from cloudoptics.platform.api import ApiModel, client_ip
from cloudoptics.platform.db import scope
from cloudoptics.platform.head import is_head
from cloudoptics.platform.settings import get_settings

log = logging.getLogger(__name__)

router = APIRouter(prefix="/v1/admin/partners", tags=["partners"])

#: The staff check every route depends on: the shared one (SEC-A, #232), platform admin with an
#: MFA session, checked before the request's database session is taken. Named only here
#: (``test_route_membership`` checks this object); it opens no scope (``partner_staff`` does).
STAFF_DEPENDENCY = staff_member

# Literal statements only; every value is a bound parameter.
NOW = text("SELECT now()")
# Staff read and write the answers, and add and remove partners, only with this on as well as
# the workspace's scope (0087's staff_notes, staff_add, staff_remove), and list the partners with
# it (analytics_read): set here, not left to the staff check (the shared one sets no scope).
STAFF_SCOPE = text("SELECT set_config('app.analytics_read', 'on', true)")
PARTNERS = text(
    "SELECT tenant_id, added_at, added_by FROM design_partner ORDER BY added_at, tenant_id"
)
PARTNER = text("SELECT tenant_id, added_at, added_by FROM design_partner WHERE tenant_id = :t")
# In the workspace's scope, staff who wrote in its audit log can be read (0041).
USER_EMAIL = text("SELECT email::text FROM app_user WHERE id = :u")
TENANT_NAME = text("SELECT name FROM tenant WHERE id = :t")
FUNNEL_ROWS = text("SELECT id, event, occurred_at FROM funnel_event WHERE tenant_id = :t")
# The clock's start: when the workspace's first member who is not staff signed up.
START = text(
    "SELECT u.id::text AS id, u.created_at FROM membership m JOIN app_user u ON u.id = m.user_id "
    "WHERE m.tenant_id = :t AND NOT (lower(u.email::text) = ANY(:staff)) "
    "ORDER BY m.created_at, m.user_id LIMIT 1"
)
# The first validation of an AWS connection that came back healthy or degraded (activation.py).
FIRST_AWS_SUCCESS = text(
    "SELECT s.id::text AS id, s.finished_at FROM sync_run s "
    "JOIN cloud_connection c ON c.id = s.connection_id "
    "WHERE s.tenant_id = :t AND c.provider = 'aws' AND s.job_type = 'connection.validate' "
    "AND s.status = 'succeeded' AND s.finished_at IS NOT NULL "
    "ORDER BY s.finished_at, s.id LIMIT 1"
)
# The first successful validation still on record, of any cloud (a lost first connection).
FIRST_ANY_SUCCESS = text(
    "SELECT min(finished_at) FROM sync_run WHERE tenant_id = :t "
    "AND job_type = 'connection.validate' AND status = 'succeeded'"
)
AWS_LIVE = text(
    "SELECT EXISTS (SELECT 1 FROM cloud_connection WHERE tenant_id = :t AND provider = 'aws' "
    "AND (status IN ('healthy', 'degraded') OR health IN ('healthy', 'degraded')))"
)
OTHER_CLOUD = text(
    "SELECT EXISTS (SELECT 1 FROM cloud_connection c WHERE c.tenant_id = :t "
    "AND c.provider <> 'aws' AND (c.status IN ('healthy', 'degraded') "
    "OR c.health IN ('healthy', 'degraded') OR EXISTS (SELECT 1 FROM sync_run s "
    "WHERE s.connection_id = c.id AND s.job_type = 'connection.validate' "
    "AND s.status = 'succeeded')))"
)
# The customer's people only: a row a staff member's account wrote is not theirs, even when staff
# are members. Only ``after ->> 'status'`` of a row is read: a dismissal's reason is free text.
ACTION_ROWS = text(
    "SELECT a.id, a.action, a.target_id, a.after ->> 'status' AS status FROM audit_log a "
    "WHERE a.tenant_id = :t AND a.actor_type = 'user' AND a.action = ANY(:actions) "
    "AND NOT EXISTS (SELECT 1 FROM app_user u WHERE u.id = a.actor_id "
    "AND lower(u.email::text) = ANY(:staff)) ORDER BY a.id"
)
LAST_ACTION = text(
    "SELECT a.id, a.occurred_at FROM audit_log a WHERE a.tenant_id = :t "
    "AND a.actor_type = 'user' AND NOT EXISTS (SELECT 1 FROM app_user u "
    "WHERE u.id = a.actor_id AND lower(u.email::text) = ANY(:staff)) ORDER BY a.id DESC LIMIT 1"
)
ANSWERED = text("SELECT count(*) FROM design_partner_answer WHERE tenant_id = :t")
ANSWERS = text(
    "SELECT a.question, a.answer, u.email::text AS recorded_by_email, a.recorded_at "
    "FROM design_partner_answer a LEFT JOIN app_user u ON u.id = a.recorded_by "
    "WHERE a.tenant_id = :t ORDER BY a.question"
)
ADD = text(
    "INSERT INTO design_partner (tenant_id, added_by) VALUES (:t, :u) "
    "ON CONFLICT (tenant_id) DO NOTHING RETURNING tenant_id"
)
REMOVE = text("DELETE FROM design_partner WHERE tenant_id = :t")
SAVE_ANSWER = text(
    "INSERT INTO design_partner_answer (tenant_id, question, answer, recorded_by) "
    "VALUES (:t, :q, :a, :u) ON CONFLICT (tenant_id, question) DO UPDATE SET "
    "answer = EXCLUDED.answer, recorded_by = EXCLUDED.recorded_by, "
    "recorded_at = now() RETURNING question, answer, recorded_at"
)
CLEAR_ANSWER = text("DELETE FROM design_partner_answer WHERE tenant_id = :t AND question = :q")

NOT_A_PARTNER = "Not a design partner"
WORKSPACE_NOT_FOUND = "Workspace not found"
ALREADY_A_PARTNER = "Already a design partner"
ANSWER_NOT_SAVED = "Could not save the answer. Try again."
ANSWER_EMPTY = "Write the answer, or clear it."
TARGET_TYPE = "design_partner"

# C0 controls and DEL, except tab and new line (kept: answers may have lines). Lone surrogates
# never get here: the string type refuses them (422).
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")


@dataclass(frozen=True)
class PartnerStaff:
    user: CurrentUser
    actor: Actor


Staff = Annotated[CurrentUser, Depends(STAFF_DEPENDENCY)]


async def partner_staff(
    user: Staff, request: Request, response: Response, session: Session
) -> PartnerStaff:
    """Cloudoptics staff with an MFA session (``STAFF_DEPENDENCY``), in the staff scope. Nothing
    staff read here is kept by a browser or proxy (OWASP ASVS 4.0.3 8.2.1)."""
    response.headers["Cache-Control"] = "no-store"
    await session.execute(STAFF_SCOPE)
    actor = Actor(
        type="staff",
        id=user.id,
        ip=client_ip(request),
        user_agent=request.headers.get("user-agent"),
    )
    return PartnerStaff(user=user, actor=actor)


PartnerAccess = Annotated[PartnerStaff, Depends(partner_staff)]
WorkspaceId = Annotated[uuid.UUID, Path(description="The partner's workspace id")]
Question = Annotated[int, Path(ge=1, le=len(QUESTIONS), description="The question, 1 to 6")]


# --- Response models --------------------------------------------------------------------------


class StepRow(ApiModel):
    """A first-time funnel step (``funnel_event``) and when it happened."""

    event_id: int
    at: datetime


class Steps(ApiModel):
    """``connected`` is the funnel's: a cloud's first validation that worked (any cloud)."""

    workspace_created: StepRow | None
    connect_started: StepRow | None
    connected: StepRow | None
    first_costs: StepRow | None
    first_recommendation: StepRow | None


class ConnectView(ApiModel):
    """ "Connected AWS within 15 minutes" for one partner (``activation.classify_connect``)."""

    status: ConnectStatus
    reason: CouldntCheck | None
    seconds: int | None
    started_at: datetime | None  # when the first member who is not staff signed up
    start_user_id: uuid.UUID | None  # that member's app_user row
    connected_at: datetime | None
    end_run_id: str | None  # the first succeeded AWS connection.validate sync_run


class Measure(ApiModel):
    count: int
    audit_ids: list[int]


class Actions(ApiModel):
    recommendations_acted_on: Measure
    recommendations_dismissed: Measure
    budgets_created: Measure
    alert_settings_changed: Measure
    exports_made: Measure
    reports_sent: Measure


class LastAction(ApiModel):
    """The newest audit row a person in the workspace wrote, never staff (not a visit: reads
    are not recorded)."""

    audit_id: int
    at: datetime


class PartnerRow(ApiModel):
    workspace_id: uuid.UUID
    workspace_name: str
    added_at: datetime
    added_by_email: str | None  # None: former staff (the account is gone)
    steps: Steps
    connect: ConnectView
    actions: Actions
    last_action: LastAction | None
    answered: int


class Answer(ApiModel):
    question: int
    wording: str
    answer: str | None
    recorded_by_email: str | None  # with an answer, None is former staff
    recorded_at: datetime | None


class PartnerDetail(PartnerRow):
    answers: list[Answer]


class Gate(ApiModel):
    """The stage 3c exit gate's "60% connected within 15 minutes", over the partners, and its
    other number (at least 8 active partners), never folded into the verdict."""

    within: int
    later: int
    not_connected: int
    other_cloud: int
    too_soon: int
    couldnt_check: int
    counted: int  # the share's denominator
    share: Decimal | None  # 4 dp, half even; None when no partner can be counted
    threshold: Decimal
    verdict: GateVerdict  # met / not met only when the partners that couldn't be checked agree
    median_seconds: int | None
    window_seconds: int
    partner_target: int


class StepCounts(ApiModel):
    workspace_created: int
    connect_started: int
    connected: int
    first_costs: int
    first_recommendation: int


class ActionCounts(ApiModel):
    recommendations_acted_on: int
    recommendations_dismissed: int
    budgets_created: int
    alert_settings_changed: int
    exports_made: int
    reports_sent: int


class Totals(ApiModel):
    partners: int
    steps: StepCounts  # partners that reached each step
    actions: ActionCounts  # the partners' counts added up
    all_six_answered: int


class PartnerList(ApiModel):
    as_of: datetime
    gate: Gate
    totals: Totals
    partners: list[PartnerRow]


# --- Request bodies ---------------------------------------------------------------------------


class _Body(ApiModel):
    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True, extra="forbid")


class PartnerAdd(_Body):
    workspace_id: uuid.UUID


class AnswerBody(_Body):
    answer: str = Field(max_length=ANSWER_MAX_CHARS)

    @field_validator("answer")
    @classmethod
    def _clean(cls, value: str) -> str:
        """Control characters dropped (tabs and new lines kept, ``\\r\\n`` made ``\\n``), then
        trimmed; an empty answer is cleared with DELETE instead."""
        value = _CONTROL.sub("", value.replace("\r\n", "\n").replace("\r", "\n")).strip()
        if not value:
            raise ValueError(ANSWER_EMPTY)
        return value


# --- Reads ------------------------------------------------------------------------------------


@dataclass(frozen=True)
class _Partner:
    row: PartnerRow
    outcome: ConnectOutcome


def _connect_view(o: ConnectOutcome) -> ConnectView:
    return ConnectView(
        status=o.status,
        reason=o.reason,
        seconds=o.seconds,
        started_at=o.start.at if o.start else None,
        start_user_id=uuid.UUID(str(o.start.id)) if o.start else None,
        connected_at=o.end.at if o.end else None,
        end_run_id=str(o.end.id) if o.end else None,
    )


def _staff() -> list[str]:
    """The staff list, lower case, as a bound parameter."""
    return sorted(get_settings().platform_admins)


async def _email(session: AsyncSession, user: uuid.UUID | None) -> str | None:
    if user is None:
        return None
    return (await session.execute(USER_EMAIL, {"u": user})).scalar()


async def _read(
    session: AsyncSession, staff: PartnerStaff, partner: Any, as_of: datetime
) -> _Partner:
    """One partner, read in its workspace's own scope."""
    tenant_id = partner.tenant_id
    await scope(session, user_id=staff.user.id, tenant_id=tenant_id)
    t = {"t": tenant_id}
    who = {**t, "staff": _staff()}
    name = (await session.execute(TENANT_NAME, t)).scalar_one()
    events = {r.event: Event(r.id, r.occurred_at) for r in await session.execute(FUNNEL_ROWS, t)}
    member = (await session.execute(START, who)).first()
    first = (await session.execute(FIRST_AWS_SUCCESS, t)).first()
    outcome = classify_connect(
        Event(member.id, member.created_at) if member else None,
        Event(first.id, first.finished_at) if first else None,
        as_of,
        connected=events.get("connected"),
        first_run_at=(await session.execute(FIRST_ANY_SUCCESS, t)).scalar(),
        aws_unrecorded=bool((await session.execute(AWS_LIVE, t)).scalar_one()),
        other_cloud=bool((await session.execute(OTHER_CLOUD, t)).scalar_one()),
    )
    found = await session.execute(ACTION_ROWS, {**who, "actions": list(COUNTED_ACTIONS)})
    counted = count_actions(AuditRow(r.id, r.action, r.target_id, r.status) for r in found)
    last = (await session.execute(LAST_ACTION, who)).first()
    answered = int((await session.execute(ANSWERED, t)).scalar_one())

    def step(event: str) -> StepRow | None:
        e = events.get(event)
        return StepRow(event_id=int(e.id), at=e.at) if e else None

    row = PartnerRow(
        workspace_id=tenant_id,
        workspace_name=name,
        added_at=partner.added_at,
        added_by_email=await _email(session, partner.added_by),
        steps=Steps(**{s: step(s) for s in WORKSPACE_STEPS}),
        connect=_connect_view(outcome),
        actions=Actions(
            **{
                m.key: Measure(count=len(counted[m.key]), audit_ids=counted[m.key])
                for m in ACTION_MEASURES
            }
        ),
        last_action=LastAction(audit_id=last.id, at=last.occurred_at) if last else None,
        answered=answered,
    )
    return _Partner(row=row, outcome=outcome)


async def _partner(session: AsyncSession, staff: PartnerStaff, workspace_id: uuid.UUID) -> Any:
    """The partner row, read in the workspace's scope; 404 when it is not a partner."""
    await scope(session, user_id=staff.user.id, tenant_id=workspace_id)
    row = (await session.execute(PARTNER, {"t": workspace_id})).first()
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, NOT_A_PARTNER)
    return row


async def _answers(session: AsyncSession, workspace_id: uuid.UUID) -> list[Answer]:
    stored = {r.question: r for r in await session.execute(ANSWERS, {"t": workspace_id})}
    return [_answer(n, stored.get(n)) for n in sorted(QUESTIONS)]


def _answer(question: int, row: Any | None) -> Answer:
    return Answer(
        question=question,
        wording=QUESTIONS[question],
        answer=row.answer if row else None,
        recorded_by_email=row.recorded_by_email if row else None,
        recorded_at=row.recorded_at if row else None,
    )


async def _audit_both(
    session: AsyncSession,
    staff: PartnerStaff,
    workspace_id: uuid.UUID,
    action: str,
    after: dict[str, Any],
) -> None:
    """The workspace's chain (in its scope; the workspace sees it), then the platform's."""
    await scope(session, user_id=staff.user.id, tenant_id=workspace_id)
    for chain, extra in ((workspace_id, {}), (None, {"tenantId": str(workspace_id)})):
        await audit.record(
            session,
            tenant_id=chain,
            actor=staff.actor,
            action=action,
            target_type=TARGET_TYPE,
            target_id=str(workspace_id),
            after={**after, **extra},
        )


# --- Routes -----------------------------------------------------------------------------------


@router.get("", response_model=PartnerList)
async def list_partners(request: Request, staff: PartnerAccess, session: Session) -> PartnerList:
    """Every partner, oldest first, and the totals and exit-gate share across them."""
    as_of = (await session.execute(NOW)).scalar_one()
    partners = (await session.execute(PARTNERS)).all()  # analytics_read (0087)
    read = [await _read(session, staff, p, as_of) for p in partners]
    gate = connect_gate(p.outcome for p in read)
    rows = [p.row for p in read]
    totals = Totals(
        partners=len(rows),
        steps=StepCounts(
            **{s: sum(1 for r in rows if getattr(r.steps, s) is not None) for s in WORKSPACE_STEPS}
        ),
        actions=ActionCounts(
            **{m.key: sum(getattr(r.actions, m.key).count for r in rows) for m in ACTION_MEASURES}
        ),
        all_six_answered=sum(1 for r in rows if r.answered == len(QUESTIONS)),
    )
    # Every read first; then one audit row per workspace listed, in workspace id order.
    head = is_head(request, changes_body=True)  # no audit row, no length: platform/head.py
    for row in [] if head else sorted(rows, key=lambda r: r.workspace_id):
        await scope(session, user_id=staff.user.id, tenant_id=row.workspace_id)
        await audit.record(
            session,
            tenant_id=row.workspace_id,
            actor=staff.actor,
            action="partner.listed",
            target_type=TARGET_TYPE,
            target_id=str(row.workspace_id),
            after={},
        )
    return PartnerList(
        as_of=as_of,
        gate=Gate(
            within=gate.within,
            later=gate.later,
            not_connected=gate.not_connected,
            too_soon=gate.too_soon,
            couldnt_check=gate.couldnt_check,
            other_cloud=gate.other_cloud,
            counted=gate.counted,
            share=gate.share,
            threshold=gate.threshold,
            verdict=gate.verdict,
            median_seconds=gate.median_seconds,
            window_seconds=CONNECT_WINDOW_SECONDS,
            partner_target=gate.target,
        ),
        totals=totals,
        partners=rows,
    )


@router.post("", response_model=PartnerRow, status_code=status.HTTP_201_CREATED)
async def add_partner(body: PartnerAdd, staff: PartnerAccess, session: Session) -> PartnerRow:
    """Put a workspace in the design-partner programme."""
    workspace_id = body.workspace_id
    await scope(session, user_id=staff.user.id, tenant_id=workspace_id)
    if (await session.execute(TENANT_NAME, {"t": workspace_id})).first() is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, WORKSPACE_NOT_FOUND)
    added = await session.execute(ADD, {"t": workspace_id, "u": staff.user.id})
    if added.first() is None:
        raise HTTPException(status.HTTP_409_CONFLICT, ALREADY_A_PARTNER)
    partner = await _partner(session, staff, workspace_id)
    as_of = (await session.execute(NOW)).scalar_one()
    row = (await _read(session, staff, partner, as_of)).row
    await _audit_both(session, staff, workspace_id, "partner.added", {})
    return row


@router.get("/{workspace_id}", response_model=PartnerDetail)
async def partner_detail(
    workspace_id: WorkspaceId, request: Request, staff: PartnerAccess, session: Session
) -> PartnerDetail:
    """One partner: its activation, actions and the six questions with their answers."""
    partner = await _partner(session, staff, workspace_id)
    as_of = (await session.execute(NOW)).scalar_one()
    row = (await _read(session, staff, partner, as_of)).row
    answers = await _answers(session, workspace_id)
    if not is_head(request, changes_body=True):  # no length either: platform/head.py
        await _audit_both(session, staff, workspace_id, "partner.viewed", {})
    return PartnerDetail(**row.model_dump(), answers=answers)


@router.delete("/{workspace_id}", status_code=status.HTTP_204_NO_CONTENT)
async def remove_partner(workspace_id: WorkspaceId, staff: PartnerAccess, session: Session) -> None:
    """Take a workspace out of the programme; its answers are deleted with it."""
    await _partner(session, staff, workspace_id)
    answered = int((await session.execute(ANSWERED, {"t": workspace_id})).scalar_one())
    await session.execute(REMOVE, {"t": workspace_id})
    await _audit_both(session, staff, workspace_id, "partner.removed", {"answersDeleted": answered})


@router.put("/{workspace_id}/answers/{question}", response_model=Answer)
async def save_answer(
    workspace_id: WorkspaceId,
    question: Question,
    body: AnswerBody,
    staff: PartnerAccess,
    session: Session,
) -> Answer:
    """Record or edit the partner's answer to one question, as the signed-in staff member."""
    await _partner(session, staff, workspace_id)
    params = {"t": workspace_id, "q": question, "a": body.answer, "u": staff.user.id}
    try:
        async with session.begin_nested():
            saved = (await session.execute(SAVE_ANSWER, params)).one()
    except SQLAlchemyError as exc:
        # The error's text would carry the answer (its bound parameters): type and ids only.
        log.warning(
            "partner answer not saved: %s (workspace %s, question %s)",
            type(exc).__name__,
            workspace_id,
            question,
        )
        raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR, ANSWER_NOT_SAVED) from None
    await _audit_both(
        session, staff, workspace_id, "partner.answer_recorded", {"question": question}
    )
    return Answer(
        question=question,
        wording=QUESTIONS[question],
        answer=saved.answer,
        recorded_by_email=staff.user.email,
        recorded_at=saved.recorded_at,
    )


@router.delete("/{workspace_id}/answers/{question}", status_code=status.HTTP_204_NO_CONTENT)
async def clear_answer(
    workspace_id: WorkspaceId, question: Question, staff: PartnerAccess, session: Session
) -> None:
    """Clear one answer (nothing to clear is not an error)."""
    await _partner(session, staff, workspace_id)
    cleared = await session.execute(CLEAR_ANSWER, {"t": workspace_id, "q": question})
    if getattr(cleared, "rowcount", 0):
        await _audit_both(
            session, staff, workspace_id, "partner.answer_cleared", {"question": question}
        )
