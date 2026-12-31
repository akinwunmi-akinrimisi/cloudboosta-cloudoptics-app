"""/v1/tenants/{t}/digest (PRD US-6.4) and /reports (US-7.1, docs/09 §3.2 "Reports")."""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Annotated, Any

from fastapi import APIRouter, HTTPException, Path, Query, Request, status
from pydantic import EmailStr, Field
from sqlalchemy import text

from cloudoptics.audit import log as audit
from cloudoptics.fx import view as fx_view
from cloudoptics.identity.deps import AdminAccess, Session, ViewerAccess
from cloudoptics.platform import db
from cloudoptics.platform.api import ApiModel, user_actor
from cloudoptics.platform.conditional import ConditionalGet
from cloudoptics.platform.settings import get_settings
from cloudoptics.reporting import digest, monthly

log = logging.getLogger(__name__)

router = APIRouter(prefix="/v1/tenants/{tenant_id}/digest", tags=["reporting"])


class DigestPreview(ApiModel):
    week_start: date
    week_end: date
    subject: str
    text: str
    html: str


@router.get("/preview", response_model=DigestPreview)
async def preview(
    access: ViewerAccess,
    session: Session,
    week: Annotated[date | None, Query(description="The week's Monday")] = None,
) -> DigestPreview:
    """The digest for a week (default: the last full week, Monday to Sunday in the
    workspace's time zone), as it would be emailed."""
    if week is not None and week.weekday() != 0:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "A week starts on a Monday.")
    tz_name = (
        await session.execute(
            text("SELECT time_zone FROM tenant WHERE id = :t"), {"t": access.tenant_id}
        )
    ).scalar_one()
    local = datetime.now(UTC).astimezone(digest.zone(tz_name)).date()
    today = datetime.now(UTC).date()
    week_start = week or digest.week_before(local)
    built = await digest.build(session, access.tenant_id, week_start)
    if built is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No bills for last week yet")
    view = await fx_view.view_for(session, access.tenant_id, access.user.id)
    words = await fx_view.wording(
        session, access.tenant_id, view.currency, built.first_day, built.week_end, today
    )
    subject, body_text, body_html = digest.render(built, get_settings().app_url, words)
    return DigestPreview(
        week_start=built.week_start,
        week_end=built.week_end,
        subject=subject,
        text=body_text,
        html=body_html,
    )


reports_router = APIRouter(prefix="/v1/tenants/{tenant_id}/reports", tags=["reporting"])

MONTH = r"^\d{4}-(0[1-9]|1[0-2])$"


class ReportListItem(ApiModel):
    month: str
    generated_at: datetime
    spend_usd: float
    #: A decimal string in the paid-in currency, as the report holds it (review round 2, item 11).
    spend_local: Decimal | None
    currency: str


class ReportList(ApiModel):
    reports: list[ReportListItem]
    #: The last full month, shown as a draft until its report is made.
    latest_month: str


class ReportView(ApiModel):
    report: monthly.MonthlyReport
    #: False: worked out now from the current data (the stored report is made on the 3rd
    #: working day of the next month).
    stored: bool


class ReportSettings(ApiModel):
    """Addresses that get the report besides the members (who can turn it off)."""

    emails: list[EmailStr] = Field(default_factory=list, max_length=20)


class SendResult(ApiModel):
    sent_to: int
    #: Recipients who may have it already, so it is not sent to them again (ADR-038 §8): an
    #: earlier send to them is in flight or had no clear answer (their line is ``sending``),
    #: or this send's answer never came.
    held_back: int
    report: monthly.MonthlyReport


async def _local_today(session: Any, tenant_id: uuid.UUID) -> date:
    tz_name = (
        await session.execute(text("SELECT time_zone FROM tenant WHERE id = :t"), {"t": tenant_id})
    ).scalar_one()
    return datetime.now(UTC).astimezone(digest.zone(tz_name)).date()


async def _month(session: Any, tenant_id: uuid.UUID, month: str) -> date:
    first = date.fromisoformat(f"{month}-01")
    if first >= monthly.month_start(await _local_today(session, tenant_id)):
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT, "A report covers a month that has ended."
        )
    return first


@reports_router.get("", response_model=ReportList)
async def list_reports(access: ViewerAccess, session: Session, cond: ConditionalGet) -> ReportList:
    rows = await session.execute(
        text("SELECT month, generated_at, content FROM monthly_report ORDER BY month DESC")
    )
    today = await _local_today(session, access.tenant_id)
    return ReportList(
        reports=[
            ReportListItem(
                month=f"{r.month:%Y-%m}",
                generated_at=r.generated_at,
                spend_usd=r.content["spend"]["usd"],
                spend_local=r.content["spend"]["local"],
                currency=r.content["currency"],
            )
            for r in rows
        ],
        latest_month=f"{monthly.previous_month(today):%Y-%m}",
    )


@reports_router.get("/settings", response_model=ReportSettings)
async def get_report_settings(access: ViewerAccess, session: Session) -> ReportSettings:
    return ReportSettings(emails=await monthly.extra_emails(session))


@reports_router.put("/settings", response_model=ReportSettings)
async def put_report_settings(
    body: ReportSettings, request: Request, access: AdminAccess, session: Session
) -> ReportSettings:
    emails = sorted({str(e).lower() for e in body.emails})
    await session.execute(
        text(
            "INSERT INTO report_setting (tenant_id, emails, updated_by) VALUES (:t, :e, :u) "
            "ON CONFLICT (tenant_id) DO UPDATE SET emails = EXCLUDED.emails, "
            "updated_by = EXCLUDED.updated_by, updated_at = now()"
        ),
        {"t": access.tenant_id, "e": emails, "u": access.user.id},
    )
    await audit.record(
        session,
        tenant_id=access.tenant_id,
        actor=user_actor(request, access.user.id),
        action="report_settings.updated",
        target_type="tenant",
        target_id=str(access.tenant_id),
        after={"emails": emails},
    )
    return ReportSettings(emails=emails)


@reports_router.get("/{month}", response_model=ReportView)
async def get_report(
    month: Annotated[str, Path(pattern=MONTH)],
    access: ViewerAccess,
    session: Session,
    cond: ConditionalGet,
) -> ReportView:
    first = await _month(session, access.tenant_id, month)
    saved = await monthly.stored(session, first)
    if saved is not None:
        return ReportView(report=saved, stored=True)

    async def build() -> ReportView:
        built = await monthly.build(session, access.tenant_id, first)
        if built is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "No bills for this month")
        return ReportView(report=built, stored=False)

    return await cond.cached(build)


@reports_router.post("/{month}/send", response_model=SendResult)
async def send_report(
    month: Annotated[str, Path(pattern=MONTH)],
    request: Request,
    access: AdminAccess,
    session: Session,
) -> SendResult:
    """Make the report again from the current data, store it and email every recipient."""
    first = await _month(session, access.tenant_id, month)
    built = await monthly.build(session, access.tenant_id, first)
    if built is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No bills for this month")
    await monthly.store(session, access.tenant_id, built, access.user.id)
    emails = await monthly.outgoing(session, access.tenant_id, built, again=True)
    # Each email's line is claimed with the stored report (ADR-038 §8), which commits: that
    # releases its row (the upsert's lock) and gives the connection back before Postmark is
    # called (ADR-029 §8). A line already ``sending`` is held back and its email not sent;
    # an email whose answer never came stays ``sending``, so the job's next run does not
    # send it again. The outcomes and the audit row, which says how many went out and how
    # many were held back (counts only, as the answer), are written after the send.
    claimed, lines = await monthly.claim_again(session, access.tenant_id, built.month, emails)
    await db.release(session)
    results = await monthly.attempt_all(claimed, access.tenant_id)
    sent = sum(outcome == "sent" for outcome, _ in results)
    unknown = sum(outcome == "unknown" for outcome, _ in results)
    held_back = len(emails) - len(claimed) + unknown
    try:
        await db.resume(session)
        await monthly.record(session, lines, results)
        await audit.record(
            session,
            tenant_id=access.tenant_id,
            actor=user_actor(request, access.user.id),
            action="report.sent",
            target_type="report",
            target_id=month,
            after={"sentTo": sent, "heldBack": held_back},
        )
    except Exception as exc:
        if not db.is_busy(exc):
            raise
        # The report is stored and the emails went out: a "busy, try again" would send them
        # all again. The answer stands; the email log's lines stay ``sending`` (never sent
        # again; docs/11g RB-12 step 6) and the audit line is missing, as after a crash here.
        log.warning(
            "monthly report %s for tenant %s sent, not recorded: %s",
            month,
            access.tenant_id,
            type(exc).__name__,
        )
        await session.rollback()
    return SendResult(sent_to=sent, held_back=held_back, report=built)
