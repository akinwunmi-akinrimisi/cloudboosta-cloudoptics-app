"""/v1/tenants/{t}/costs/credits (PRD US-2.4, PRD v2 CRD, docs/09 §3.2): the runway, the
balance, and the cliff (the first full month without credits and what to cut before it)."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Literal

from fastapi import APIRouter, HTTPException, Request, status
from pydantic import Field, model_validator
from sqlalchemy import text

from cloudoptics.audit import log as audit
from cloudoptics.credits import cliff as cliffs
from cloudoptics.credits import runout, service
from cloudoptics.fx import view as fx_view
from cloudoptics.fx.shown import ShownMoney
from cloudoptics.identity.deps import AdminAccess, Session, ViewerAccess
from cloudoptics.platform.api import ApiModel, user_actor
from cloudoptics.platform.conditional import ConditionalGet
from cloudoptics.platform.ids import uuid7

router = APIRouter(prefix="/v1/tenants/{tenant_id}/costs/credits", tags=["costs"])

INSERT_BALANCE = text(
    "INSERT INTO credit_balance (id, tenant_id, amount_usd, as_of, expires_on, note, "
    "entered_by, parts) VALUES (:id, :t, :amount, :as_of, :expires, :note, :by, "
    "CAST(:parts AS jsonb))"
)


class CreditOut(ApiModel):
    amount_usd: float
    expires_on: date | None


class BalanceOut(ApiModel):
    amount_usd: float
    as_of: date
    expires_on: date | None
    note: str | None
    entered_by: str | None
    entered_at: datetime
    #: Each credit entered (one when entered as a total), soonest expiry first.
    credits: list[CreditOut] = Field(default_factory=list)


class DayCredits(ApiModel):
    date: date
    amount: float


class Credits(ApiModel):
    """The credits runway, in USD. ``status``: ``no_credits`` (none applied, no balance),
    ``no_balance`` (credits applied but no balance entered, so no runway), ``ok``,
    ``ending_soon`` (90 days or fewer left), ``used_up``, ``balance_outdated`` (the bills show
    more credits applied since the balance than it held: enter it again) or ``expiry_unknown``
    (in place of ``ok``: a credit entered without its expiry date, so the run-out date may be
    earlier; ``expiryUnknown`` says so on every status). ``daysLeft`` count from today;
    ``depletionDate`` is the last day the credits fully cover (with ``expiryUnknown``, the
    latest it could be)."""

    status: service.Status
    data_through: date | None
    applied_month_usd: float
    burn_usd_day: float
    burn_days: int
    spend_before_credits_usd_month: float
    balance: BalanceOut | None
    used_since_balance_usd: float | None
    remaining_usd: float | None
    days_left: int | None
    depletion_date: date | None
    expires_first: bool
    daily: list[DayCredits]
    #: What expires unused at this burn (AWS does not refund expired credits).
    expiring_unused_usd: float = 0.0
    #: ``appliedMonthUsd`` and ``usedSinceBalanceUsd`` as their reader reads them: each day
    #: at its own rate, rounded once (CUR AC7).
    applied_month_shown: ShownMoney | None = None
    used_since_balance_shown: ShownMoney | None = None
    #: What is left, the burn and what expires unused look ahead: today's rate (CUR AC7).
    remaining_shown: ShownMoney | None = None
    burn_shown: ShownMoney | None = None
    expiring_unused_shown: ShownMoney | None = None
    #: A credit has no expiry date (a balance entered before it was required): the run-out date
    #: may be earlier than ``depletionDate``.
    expiry_unknown: bool = False


def _out(r: service.Runway) -> Credits:
    b = r.balance
    return Credits(
        status=r.status,
        data_through=r.data_through,
        applied_month_usd=r.applied_month_usd,
        burn_usd_day=r.burn_usd_day,
        burn_days=r.burn_days,
        spend_before_credits_usd_month=r.spend_before_credits_usd_month,
        balance=None
        if b is None
        else BalanceOut(
            amount_usd=b.amount_usd,
            as_of=b.as_of,
            expires_on=b.expires_on,
            note=b.note,
            entered_by=b.entered_by,
            entered_at=b.created_at,
            credits=[
                CreditOut(amount_usd=float(c.amount), expires_on=c.expires_on)
                for c in runout.in_order(b.credits)
            ],
        ),
        used_since_balance_usd=r.used_since_balance_usd,
        remaining_usd=r.remaining_usd,
        days_left=r.days_left,
        depletion_date=r.depletion_date,
        expires_first=r.expires_first,
        daily=[DayCredits(date=d, amount=a) for d, a in r.daily],
        expiring_unused_usd=r.expiring_unused_usd,
        expiry_unknown=r.expiry_unknown,
    )


async def _shown(
    session: Session, access: ViewerAccess, r: service.Runway, today: date | None = None
) -> Credits:
    today = today or datetime.now(UTC).date()
    days = [*r.month_days, *r.since_balance_days]
    shower = await fx_view.reader_shower(session, access.tenant_id, access.user.id, days, today)
    remaining = r.remaining_exact
    return _out(r).model_copy(
        update={
            "applied_month_shown": ShownMoney.of(shower.days(r.month_days)),
            "used_since_balance_shown": None
            if r.balance is None
            else ShownMoney.of(shower.days(r.since_balance_days)),
            "remaining_shown": None
            if remaining is None
            else ShownMoney.of(shower.latest(remaining)),
            "burn_shown": ShownMoney.of(shower.latest(r.burn_exact)),
            "expiring_unused_shown": ShownMoney.of(shower.latest(r.expiring_unused)),
        }
    )


@router.get("", response_model=Credits)
async def get_credits(
    access: ViewerAccess, session: Session, cond: ConditionalGet, today: date | None = None
) -> Credits:
    """``today`` (UTC) defaults to now; it exists so tests and demos can pin the month, as on
    the other cost routes."""
    day = today or datetime.now(UTC).date()
    return await _shown(session, access, await service.runway(session, day), day)


class CutOut(ApiModel):
    """One open recommendation on the "cut before the cliff" list."""

    id: uuid.UUID
    title: str
    saving_usd_month: float
    #: The monthly saving in the reader's currency, at today's rate.
    saving_shown: ShownMoney
    risk_level: str
    effort: str


class Cliff(ApiModel):
    """The cliff (PRD v2 CRD AC3, AC4; ``credits.cliff``). ``month``: the first full month
    without credits; ``bill*``: its forecast bill with no credits (``method`` as on the
    Forecast page), at today's rate in the reader's currency, with the range. ``cuts``: from 90
    days before the run-out, the open recommendations that cut the bill most, biggest monthly
    saving first (at most five); ``null`` further out or once the credits are gone.
    ``billAfterCuts*``: the first full month with every cut done. The weekly review (REV) reads
    ``cuts``."""

    status: service.Status
    depletion_date: date | None
    days_left: int | None
    expires_first: bool
    #: As on ``/costs/credits``: no month or bill then unless ending soon or used up.
    expiry_unknown: bool
    month: date | None
    method: Literal["trend", "run_rate"] | None
    bill_usd: float | None
    bill_shown: ShownMoney | None
    bill_low_shown: ShownMoney | None
    bill_high_shown: ShownMoney | None
    cuts: list[CutOut] | None
    cuts_total_shown: ShownMoney | None
    bill_after_cuts_shown: ShownMoney | None


@router.get("/cliff", response_model=Cliff)
async def get_cliff(
    access: ViewerAccess, session: Session, cond: ConditionalGet, today: date | None = None
) -> Cliff:
    """Not on the Overview (its forecast reads 90 days of bills): the Costs page asks for it."""
    day = today or datetime.now(UTC).date()
    c = await cliffs.cliff(session, day)
    shower = await fx_view.reader_shower(session, access.tenant_id, access.user.id, [], day)
    r, bill, after = c.runway, c.bill, c.bill_after_cuts
    exact = bill.exact_amounts() if bill else None

    def at_today(usd: float | Decimal) -> ShownMoney:
        return ShownMoney.of(shower.latest(usd))

    return Cliff(
        status=r.status,
        depletion_date=r.depletion_date,
        days_left=r.days_left,
        expires_first=r.expires_first,
        expiry_unknown=r.expiry_unknown,
        month=c.month,
        method=bill.method if bill else None,
        bill_usd=bill.amount if bill else None,
        bill_shown=at_today(exact[0]) if exact else None,
        bill_low_shown=at_today(exact[1]) if exact else None,
        bill_high_shown=at_today(exact[2]) if exact else None,
        cuts=None
        if c.cuts is None
        else [
            CutOut(
                id=s.id,
                title=s.title,
                saving_usd_month=float(round(s.savings_usd_month, 2)),
                saving_shown=at_today(s.savings_usd_month),
                risk_level=s.risk_level,
                effort=s.effort,
            )
            for s in c.cuts
        ],
        cuts_total_shown=None if c.cuts is None else at_today(c.cuts_total),
        bill_after_cuts_shown=None if after is None else at_today(after),
    )


class CreditIn(ApiModel):
    """One credit as the AWS Billing console's Credits page shows it: its "Amount remaining"
    and the date it expires (every AWS credit has one; its Duration ends on it)."""

    amount_usd: float = Field(ge=0, le=1e9)
    expires_on: date


class BalanceIn(ApiModel):
    """The balance shown in the AWS Billing console (Credits page): one total (``amountUsd``,
    ``expiresOn``), or each credit with its own expiry (``credits``). Every credit's expiry date
    is required. ``asOf``: the day the amounts are as of; by default the last day of last month,
    as AWS's "Amount remaining" is as of the last billing cycle ("Estimated amount remaining"
    is today's)."""

    amount_usd: float | None = Field(default=None, ge=0, le=1e9)
    as_of: date | None = None
    expires_on: date | None = None
    credits: list[CreditIn] | None = Field(default=None, min_length=1, max_length=20)
    note: str | None = Field(default=None, max_length=200)

    @model_validator(mode="after")
    def _check(self) -> BalanceIn:
        if self.note is not None:
            self.note = self.note.strip() or None
        if (self.amount_usd is None) == (self.credits is None):
            raise ValueError("Give either amountUsd or credits.")
        if self.credits is not None and self.expires_on is not None:
            raise ValueError("With credits, give each credit's own expiresOn.")
        if self.amount_usd is not None and self.expires_on is None:
            raise ValueError("Give the date the credits expire (expiresOn).")
        return self

    def parts(self) -> list[tuple[Decimal, date]]:
        if self.credits is not None:
            return [(_cents(c.amount_usd), c.expires_on) for c in self.credits]
        if self.expires_on is None:  # refused by _check already
            raise ValueError("Give the date the credits expire (expiresOn).")
        return [(_cents(self.amount_usd or 0), self.expires_on)]


def _cents(value: float) -> Decimal:
    return round(Decimal(str(value)), 2)


@router.put("/balance", response_model=Credits)
async def put_balance(
    body: BalanceIn, request: Request, access: AdminAccess, session: Session
) -> Credits:
    today = datetime.now(UTC).date()
    as_of = body.as_of or runout.last_cycle_end(today)
    if as_of > today:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT, "The balance date cannot be in the future."
        )
    parts = body.parts()
    expiries = [e for _, e in parts]
    if any(e < as_of for e in expiries):
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT, "Credits cannot expire before the balance date."
        )
    total = sum((a for a, _ in parts), Decimal(0))
    if total > Decimal("1e9"):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "The balance is too large.")
    # The total and the earliest expiry too, so the previous release reads one figure (0083).
    stored = None
    if body.credits is not None:
        stored = json.dumps([{"amountUsd": str(a), "expiresOn": e.isoformat()} for a, e in parts])
    await session.execute(
        INSERT_BALANCE,
        {
            "id": uuid7(),
            "t": access.tenant_id,
            "amount": total,
            "as_of": as_of,
            "expires": min(expiries),
            "note": body.note,
            "by": access.user.id,
            "parts": stored,
        },
    )
    await audit.record(
        session,
        tenant_id=access.tenant_id,
        actor=user_actor(request, access.user.id),
        action="credits.balance_set",
        target_type="tenant",
        target_id=str(access.tenant_id),
        after={
            "amountUsd": float(total),
            "asOf": as_of.isoformat(),
            "expiresOn": min(expiries).isoformat(),
            "credits": len(parts),
        },
    )
    return await _shown(session, access, await service.runway(session, today))
