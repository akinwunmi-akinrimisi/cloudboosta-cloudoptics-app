"""Exchange rates: the viewer's rates, history, staff rate entry (docs/09 §3.2, PRD v2 CUR), and
the rate each workspace paid (PRD v2 FXT)."""

from __future__ import annotations

import re
import uuid
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from pydantic import Field, model_validator
from sqlalchemy import text

from cloudoptics.audit import log as audit
from cloudoptics.audit.log import Actor
from cloudoptics.fx import book, service, shown, stale
from cloudoptics.fx import view as fx_view
from cloudoptics.identity.deps import (
    AdminAccess,
    Session,
    StaffUser,
    User,
    ViewerAccess,
)
from cloudoptics.platform.api import ApiModel, ApiProblem, client_ip, user_actor
from cloudoptics.platform.conditional import VERSIONS

router = APIRouter(prefix="/v1", tags=["fx"])

CURRENCY = Field(pattern=r"^[A-Z]{3}$")


def rate_string(rate: Decimal) -> str:
    """A rate as a decimal string, six places (B1: rates travel as strings, never floats)."""
    return shown.decimal_text(book.rate_text(rate))


class Quote(ApiModel):
    currency: str
    rate: str
    rate_date: date
    basis: Literal["official", "market", "paid"]
    source: Literal["manual", "feed", "paid"]
    estimated: bool


class CurrentRate(ApiModel):
    """The viewer's currency today; ``quote`` is null when no usable rate exists (the web
    shows "rate unavailable", never USD in its place)."""

    currency: str
    basis: Literal["official", "market", "paid"]
    quote: Quote | None


ViewBasis = Literal["official", "market", "paid"]


class ViewQuote(ApiModel):
    """Local currency per 1 USD for a day, with its date and basis (CUR AC6)."""

    rate: str
    rate_date: date
    basis: ViewBasis
    source: Literal["manual", "feed", "paid"]
    estimated: bool


class DayRate(ApiModel):
    date: date
    quote: ViewQuote | None


class MonthRate(ApiModel):
    """A month's average rate, for the tooltip only ("average rate this month"): the daily
    rates weighted by each day's spend before credits (``weighted``), or their plain mean when
    the month has no spend; null when a day with spend has no rate. Amounts are never
    converted at it: each day takes its own rate (``fx.shown``)."""

    month: str
    first: date = Field(alias="from")
    last: date = Field(alias="to")
    rate: str | None
    estimated: bool
    basis: ViewBasis | None
    weighted: bool


class RateGap(ApiModel):
    """A month with a rate paid against the official rate (FXT AC4): ``gap`` is the month's
    bill (after credits) at the rate paid less the same bill at each day's official rate, in
    the currency the bills are paid in, rounded once (half to even, its minor unit); positive
    when the workspace paid more. Null when a day with spend has no official rate, or nothing
    was spent. Decimal strings, never floats (review B1); ``officialRate`` is the month's
    average, for words only."""

    month: str
    paid_rate: str
    official_rate: str | None
    usd: str
    gap: str | None
    estimated: bool


class RateView(ApiModel):
    """The viewer's currency and basis, every day's rate in the window, each month's rate,
    and today's rate (``latest``: forecasts, budgets and monthly savings). A USD view has no
    days or months: nothing is converted. ``bases`` lists the bases this view offers (rate
    paid, official and market once a rate paid exists, FXT AC3) and ``gaps`` each month's
    gap against the official rate (AC4)."""

    currency: Literal["USD", "NGN", "GBP"]
    basis: ViewBasis
    bases: list[ViewBasis]
    latest: ViewQuote | None
    days: list[DayRate]
    months: list[MonthRate]
    gaps: list[RateGap]


def _view_quote(q: book.ViewQuote | None) -> ViewQuote | None:
    if q is None:
        return None
    return ViewQuote(
        rate=rate_string(q.rate),
        rate_date=q.rate_date,
        basis=q.basis,
        source=q.source,
        estimated=q.estimated,
    )


class RateEntry(ApiModel):
    currency: str
    rate_date: date
    basis: Literal["official", "market"]
    rate: str
    source: Literal["manual", "feed"]
    source_note: str | None
    reason: str | None
    #: ``service.STAFF_ENTRANT`` ("Cloudoptics staff") for a manual rate, null for a feed rate:
    #: the history names no staff member, to anyone (the platform audit log keeps who).
    entered_by: str | None
    created_at: datetime


class RateCreate(ApiModel):
    currency: str = CURRENCY
    rate: Decimal = Field(gt=0, max_digits=18, decimal_places=8)
    rate_date: date | None = None
    basis: Literal["official", "market"] = "official"
    source_note: str | None = Field(default=None, max_length=500)
    reason: str | None = Field(default=None, max_length=500)
    confirm: bool = False

    @model_validator(mode="after")
    def _checks(self) -> RateCreate:
        if self.currency == "USD":
            raise ValueError("rates are per 1 USD; USD itself is always 1")
        # The rate desk's day (Lagos), the one a rate's age counts to (``stale.lagos_today``).
        today = stale.lagos_today(datetime.now(UTC))
        if self.rate_date and self.rate_date < today and not (self.reason or "").strip():
            # Between 23:00 and 24:00 UTC that includes the UTC date: say which day counts.
            raise ValueError(
                f"a back-dated rate needs a reason: {self.rate_date.isoformat()} is before "
                f"today's date in Lagos ({today.isoformat()}), the day rates are dated by"
            )
        return self


async def staff_user(user: StaffUser, request: Request) -> Actor:
    """Cloudoptics staff with a multi-factor session (``identity.deps.staff_with_mfa``)."""
    return Actor(
        type="staff",
        id=user.id,
        ip=client_ip(request),
        user_agent=request.headers.get("user-agent"),
    )


Staff = Annotated[Actor, Depends(staff_user)]


@router.get("/tenants/{tenant_id}/fx/current", response_model=CurrentRate)
async def current_rate(
    access: ViewerAccess, session: Session, day: date | None = None
) -> CurrentRate:
    """The rate for the viewer's currency and basis, for ``day`` (default today)."""
    view = await fx_view.view_for(session, access.tenant_id, access.user.id)
    on = day or datetime.now(UTC).date()
    found = (await fx_view.book_for(session, view, on, on)).on(on)
    return CurrentRate(
        currency=view.currency,
        basis=view.basis,
        quote=None
        if found is None
        else Quote(
            currency=found.currency,
            rate=rate_string(found.rate),
            rate_date=found.rate_date,
            basis=found.basis,
            source=found.source,
            estimated=found.estimated,
        ),
    )


@router.get("/tenants/{tenant_id}/fx/view", response_model=RateView)
async def rate_view(
    access: ViewerAccess,
    session: Session,
    start: Annotated[date | None, Query(alias="from")] = None,
    end: Annotated[date | None, Query(alias="to")] = None,
    today: date | None = None,
) -> RateView:
    """The rates the web converts the viewer's amounts with (CUR AC4, AC6, AC7): every day
    from ``from`` to ``to`` (default: the first of the month a year ago to today, at most 400
    days), each month's spend-weighted rate, and today's rate. ``today`` (UTC) pins the date
    for tests and demos."""
    today = today or datetime.now(UTC).date()
    end = end or today
    start = start or (end.replace(day=1) - timedelta(days=365)).replace(day=1)
    if end < start or (end - start).days >= fx_view.MAX_DAYS:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            f"Choose a window of at most {fx_view.MAX_DAYS} days, ending after it starts.",
        )
    view = await fx_view.view_for(session, access.tenant_id, access.user.id)
    rv = await fx_view.rate_view(session, view, start, end, today)
    return RateView(
        currency=view.currency,
        basis=view.basis,
        bases=list(view.bases),
        latest=_view_quote(rv.latest),
        days=[DayRate(date=d, quote=_view_quote(q)) for d, q in rv.days],
        months=[
            MonthRate(
                month=f"{m.month:%Y-%m}",
                first=m.first,
                last=m.last,
                rate=None if m.rate is None else rate_string(m.rate),
                estimated=m.estimated,
                basis=m.basis,
                weighted=m.weighted,
            )
            for m in rv.months
        ],
        gaps=[
            RateGap(
                month=f"{g.month:%Y-%m}",
                paid_rate=rate_string(g.paid_rate),
                official_rate=None if g.official_rate is None else rate_string(g.official_rate),
                usd=shown.decimal_text(shown.round_money(g.usd, "USD")),
                gap=None
                if g.gap is None
                else shown.decimal_text(shown.round_money(g.gap, view.currency)),
                estimated=g.estimated,
            )
            for g in rv.gaps
        ],
    )


@router.get("/fx/rates", response_model=list[RateEntry])
async def rate_history(
    user: User,
    session: Session,
    currency: Annotated[str, Query(pattern=r"^[A-Z]{3}$")],
    start: Annotated[date | None, Query(alias="from")] = None,
    end: Annotated[date | None, Query(alias="to")] = None,
) -> list[RateEntry]:
    """Manual and feed rates for one currency (default: the last 12 months)."""
    end = end or datetime.now(UTC).date()
    start = start or end - timedelta(days=365)
    rows = await service.history(session, currency, start, end)
    return [
        RateEntry.model_validate({**r._mapping, "rate": rate_string(Decimal(r.rate))}) for r in rows
    ]


class StaffRate(ApiModel):
    """The manual rate in force for one currency and basis on the staff Exchange rates page
    (FR-FX-06): its age in working days (Monday to Friday, Lagos) and whether that is more than
    3 (FR-FX-07). Each basis is judged on its own."""

    currency: str
    rate: str
    rate_date: date
    basis: Literal["official", "market"]
    working_days_since_update: int
    stale: bool


class StaffRates(ApiModel):
    """Every currency and basis with a manual rate in force on ``today``, by currency, then
    basis. ``today`` is Lagos's date the ages are counted to; ``staleAfter`` the most working
    days a fresh rate may be (3)."""

    today: date
    stale_after: int
    rates: list[StaffRate]
    #: Currency and basis pairs whose manual rates are all dated after ``today``: none is in
    #: force yet, so they are not in ``rates``.
    future_only: int


@router.get("/admin/fx/rates", response_model=StaffRates)
async def staff_rates(
    staff: Staff, response: Response, session: Session, today: date | None = None
) -> StaffRates:
    """The rate desk (staff with MFA): each currency and basis's rate in force and its age.
    ``today`` (a Lagos date) pins the day for tests and demos. Not kept by a browser or proxy
    (OWASP ASVS 4.0.3 8.2.1), as the partners pages."""
    response.headers["Cache-Control"] = "no-store"
    on = today or stale.lagos_today(datetime.now(UTC))
    return StaffRates(
        today=on,
        stale_after=stale.STALE_AFTER,
        rates=[
            StaffRate(
                currency=r.currency,
                rate=rate_string(r.rate),
                rate_date=r.rate_date,
                basis=r.basis,
                working_days_since_update=r.working_days,
                stale=r.stale,
            )
            for r in await stale.ages(session, on)
        ],
        future_only=await stale.future_only(session, on),
    )


@router.post("/admin/fx/rates", response_model=Quote, status_code=status.HTTP_201_CREATED)
async def set_rate(body: RateCreate, actor: Staff, session: Session) -> Quote:
    """Set a manual rate (staff). A move over 5% is refused with 409 until ``confirm``."""
    try:
        result = await service.set_rate(
            session,
            actor=actor,
            currency=body.currency,
            rate=body.rate,
            # Lagos's date, as the staff page counts a rate's age (``stale.lagos_today``): a UTC
            # date entered between 00:00 and 01:00 there was yesterday, 1 working day old at once.
            rate_date=body.rate_date or stale.lagos_today(datetime.now(UTC)),
            basis=body.basis,
            source_note=body.source_note,
            reason=body.reason,
            confirm=body.confirm,
        )
    except service.LargeRateChangeError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    return Quote(
        currency=result.currency,
        rate=rate_string(body.rate),
        rate_date=result.rate_date,
        basis=result.basis,
        source=result.source,
        estimated=result.estimated,
    )


#: The most amounts one call can show, and the widest span of days it can cover.
MAX_SHOW = 2000
MAX_SHOW_DAYS = 3 * fx_view.MAX_DAYS
#: The most conversions one call makes: each day of a sum counts one, an amount on its own
#: one (review round 2, item 8; the web's store sends no more in a call, lib/shownStore.ts).
MAX_SHOW_WORK = 20_000
TOO_MUCH = f"Ask for at most {MAX_SHOW_WORK:,} days of amounts in one call."


class ShowAmount(ApiModel):
    """One amount to show: ``usd`` at the rate of ``day`` (a past cost) or of today
    (``day`` left out: forecasts, budgets, monthly savings); ``usdOnly``: in USD whatever the
    reader's currency (prices AWS sets in USD); or ``days``: a sum over days, each
    ``[date, usd]`` at its own day's rate. USD figures are decimal strings."""

    usd: Decimal | None = Field(default=None, allow_inf_nan=False)
    day: date | None = None
    usd_only: bool = False
    #: A currency scenario for a forecast (percent, today's rate only): positive, the
    #: currency buys fewer dollars (PRD US-3.2).
    move: int = Field(default=0, ge=-50, le=50)
    days: list[tuple[date, Decimal]] | None = Field(default=None, max_length=fx_view.MAX_DAYS)

    @model_validator(mode="after")
    def _one(self) -> ShowAmount:
        if (self.usd is None) == (self.days is None):
            raise ValueError("give usd or days")
        if self.days is not None and (self.day is not None or self.usd_only or self.move):
            raise ValueError("days stands alone")
        if self.move and (self.day is not None or self.usd_only):
            raise ValueError("a scenario moves today's rate only")
        values = [self.usd] if self.usd is not None else [v for _, v in self.days or []]
        if any(not v.is_finite() or abs(v) >= shown.MAX_USD for v in values):
            raise ValueError("amount out of range")
        return self


class ShowRequest(ApiModel):
    amounts: list[ShowAmount] = Field(max_length=MAX_SHOW)
    #: Pins today (UTC) for tests and demos.
    today: date | None = None


class ShowResult(ApiModel):
    currency: Literal["USD", "NGN", "GBP"]
    basis: ViewBasis
    amounts: list[shown.ShownMoney]
    #: The rates and settings these amounts were worked out from: the exchange rates' data
    #: version and the workspace's. When it changes, the page drops the amounts it kept
    #: (review r2 item 10: a rate entered today reaches open pages at their next call).
    version: str


@router.post("/tenants/{tenant_id}/fx/show", response_model=ShowResult)
async def show_amounts(body: ShowRequest, access: ViewerAccess, session: Session) -> ShowResult:
    """USD amounts in the reader's currency, converted and rounded once here (PRD v2 CUR AC4,
    AC7, B1): each as a decimal string with the rate, its date and basis. The web shows these
    and never multiplies or rounds money itself. A read: nothing is stored or audited."""
    if sum(1 if a.days is None else max(len(a.days), 1) for a in body.amounts) > MAX_SHOW_WORK:
        raise HTTPException(status.HTTP_413_CONTENT_TOO_LARGE, TOO_MUCH)
    today = body.today or datetime.now(UTC).date()
    days = {a.day for a in body.amounts if a.day is not None}
    days |= {d for a in body.amounts for d, _ in a.days or []}
    first, last = min(days | {today}), max(days | {today})
    if (last - first).days >= MAX_SHOW_DAYS:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            f"Ask for amounts within {MAX_SHOW_DAYS} days of each other.",
        )
    view = await fx_view.view_for(session, access.tenant_id, access.user.id)
    shower = await fx_view.shower_for(session, view, first, last, today)

    def one(a: ShowAmount) -> shown.Shown:
        if a.days is not None:
            return shower.days(dict(_summed(a.days)))
        assert a.usd is not None
        if a.usd_only:
            return shown.usd(a.usd)
        if a.move:
            return shower.moved(a.usd, a.move)
        return shower.latest(a.usd) if a.day is None else shower.on(a.usd, a.day)

    versions = (await session.execute(VERSIONS)).one()
    return ShowResult(
        currency=view.currency,
        basis=view.basis,
        amounts=[shown.ShownMoney.of(one(a)) for a in body.amounts],
        version=f"{versions.fx or 0}.{versions.tenant}",
    )


def _summed(pairs: list[tuple[date, Decimal]]) -> dict[date, Decimal]:
    out: dict[date, Decimal] = {}
    for day, value in pairs:
        out[day] = out.get(day, Decimal(0)) + value
    return out


# --- the rate the workspace paid (PRD v2 FXT AC2) -------------------------------------------

PAID_LIST = text(
    "SELECT p.month, p.currency, p.rate, p.entered_at, u.email AS entered_by "
    "FROM fx_rate_paid p LEFT JOIN app_user u ON u.id = p.entered_by "
    "WHERE p.tenant_id = :t AND p.currency = :c ORDER BY p.month DESC"
)
PAID_ONE = text(
    "SELECT month, currency, rate FROM fx_rate_paid "
    "WHERE tenant_id = :t AND currency = :c AND month = :m"
)
PAID_UPSERT = text(
    "INSERT INTO fx_rate_paid (tenant_id, currency, month, rate, entered_by, entered_at) "
    "VALUES (:t, :c, :m, :r, :u, now()) ON CONFLICT (tenant_id, currency, month) "
    "DO UPDATE SET rate = EXCLUDED.rate, entered_by = EXCLUDED.entered_by, "
    "entered_at = EXCLUDED.entered_at"
)
PAID_DELETE = text("DELETE FROM fx_rate_paid WHERE tenant_id = :t AND currency = :c AND month = :m")
MONTH = r"^\d{4}-(0[1-9]|1[0-2])$"


class RatePaid(ApiModel):
    """One month's rate paid: local currency per 1 USD, from the bank or card statement."""

    month: str
    currency: str
    #: Six places, as a decimal string (review B1, N3).
    rate: str
    entered_by: str | None
    entered_at: datetime


class RatesPaid(ApiModel):
    #: The currency the workspace's bills are paid in; rates paid are in it.
    currency: str
    #: Only an admin enters or removes rates paid.
    can_edit: bool
    months: list[RatePaid]


class RatePaidSet(ApiModel):
    rate: Decimal = Field(gt=0, lt=1_000_000_000, max_digits=18, decimal_places=6)
    #: The admin confirms a rate far from the month's official average, or a rate for a month
    #: without one to check it against (sent after a 409; review round 3).
    confirm: bool = False


class OfficialAverage(ApiModel):
    """A month's official rate in the currency the bills are paid in, for an admin entering the
    rate paid (review round 2, item 6): the plain mean of its days' official rates up to today,
    six places, a decimal string; null when no day of it has an official rate."""

    month: str
    currency: str
    rate: str | None


#: A rate paid more than this far from the month's official average, either way, is held back
#: until the admin confirms it (review round 2, item 6): a slipped digit, or the rate entered
#: the wrong way round (USD per naira), would otherwise move every amount at the rate paid. A
#: month without an official rate has nothing to check against, so its rate waits too (review
#: round 3): same code, the title says which.
FAR = Decimal("0.5")
FAR_CODE = "rate_far_from_official"
NO_OFFICIAL = "no official rate"


def _month(value: str) -> date:
    if not re.fullmatch(MONTH, value):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Give the month as YYYY-MM.")
    month = date(int(value[:4]), int(value[5:]), 1)
    if month > datetime.now(UTC).date():
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT, "A rate paid is for a month that has started."
        )
    return month


async def _paid_in(session: Session, tenant_id: uuid.UUID) -> str:
    return str((await session.execute(fx_view.PAID_IN, {"t": tenant_id})).scalar_one()).strip()


async def official_average(
    session: Session, currency: str, month: date, today: date
) -> Decimal | None:
    """The plain mean of ``month``'s official daily rates for ``currency`` up to ``today``
    (each day's rate as every screen reads it, ``fx.book``); None without one."""
    if currency == "USD":
        return None
    last = min((month + timedelta(days=32)).replace(day=1) - timedelta(days=1), today)
    rates = await book.load(session, currency, "official", month, last, today)
    return rates.month_rate(month, {}).rate


def _unchecked(rate: Decimal, average: Decimal | None) -> bool:
    """Does ``rate`` need the admin's confirmation: more than ``FAR`` away from ``average``, or
    no average to check it against (review round 3)?"""
    return average is None or abs(rate / average - 1) > FAR


def _far_title(currency: str, rate: Decimal, on: date, average: Decimal | None) -> str:
    """The 409's title, the rates written as every other sentence writes them (``rate_figure``,
    2 to 6 places; review round 3). The web's demo answers the same (``rateFarTitle``)."""
    typed = f"1 USD = {currency} {shown.rate_figure(rate)}"
    if average is None:
        return (
            f"There is no official rate for {on:%B %Y} to check {typed} against. "
            "Check the statement; if the rate is right, confirm it."
        )
    return (
        f"{typed} is more than {FAR:.0%} away from {on:%B %Y}'s official average of "
        f"{currency} {shown.rate_figure(average)}. Check the statement; if the rate is right, "
        "confirm it."
    )


@router.get("/tenants/{tenant_id}/fx/official/{month}", response_model=OfficialAverage)
async def official_rate(month: str, access: ViewerAccess, session: Session) -> OfficialAverage:
    """The month's official average next to the rate an admin types (review round 2, item 6)."""
    on = _month(month)
    currency = await _paid_in(session, access.tenant_id)
    average = await official_average(session, currency, on, datetime.now(UTC).date())
    return OfficialAverage(
        month=f"{on:%Y-%m}",
        currency=currency,
        rate=None if average is None else rate_string(average),
    )


@router.get("/tenants/{tenant_id}/fx/paid", response_model=RatesPaid)
async def rates_paid(access: ViewerAccess, session: Session) -> RatesPaid:
    """The rates the workspace paid, newest month first, with who entered each and when."""
    currency = await _paid_in(session, access.tenant_id)
    rows = await session.execute(PAID_LIST, {"t": access.tenant_id, "c": currency})
    return RatesPaid(
        currency=currency,
        can_edit=access.role == "admin" and currency != "USD",
        months=[
            RatePaid(
                month=f"{r.month:%Y-%m}",
                currency=r.currency.strip(),
                rate=rate_string(Decimal(r.rate)),
                entered_by=r.entered_by,
                entered_at=r.entered_at,
            )
            for r in rows
        ],
    )


def _audit_row(row: Any) -> dict[str, Any] | None:
    if row is None:
        return None
    return {"month": f"{row.month:%Y-%m}", "currency": row.currency.strip(), "rate": str(row.rate)}


@router.put("/tenants/{tenant_id}/fx/paid/{month}", response_model=RatesPaid)
async def set_rate_paid(
    month: str, body: RatePaidSet, request: Request, access: AdminAccess, session: Session
) -> RatesPaid:
    """An admin enters the month's rate paid (FXT AC2), replacing an earlier entry. Stored
    with who and when; the audit log keeps the before and after."""
    on = _month(month)
    currency = await _paid_in(session, access.tenant_id)
    if currency == "USD":
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "This workspace's bills are paid in USD: there is no rate to enter. "
            "Change the currency your bills are paid in first.",
        )
    average = await official_average(session, currency, on, datetime.now(UTC).date())
    unchecked = _unchecked(body.rate, average)
    if unchecked and not body.confirm:
        raise ApiProblem(
            status.HTTP_409_CONFLICT, FAR_CODE, _far_title(currency, body.rate, on, average)
        )
    key = {"t": access.tenant_id, "c": currency, "m": on}
    before = (await session.execute(PAID_ONE, key)).one_or_none()
    await session.execute(PAID_UPSERT, {**key, "r": body.rate, "u": access.user.id})
    after = _audit_row((await session.execute(PAID_ONE, key)).one())
    if unchecked and after is not None:
        # The admin confirmed a far or unchecked rate: against which average, or none.
        after["confirmed_against"] = NO_OFFICIAL if average is None else rate_string(average)
    await audit.record(
        session,
        tenant_id=access.tenant_id,
        actor=user_actor(request, access.user.id),
        action="fx.rate_paid.set",
        target_type="fx_rate_paid",
        target_id=f"{currency}:{on:%Y-%m}",
        before=_audit_row(before),
        after=after,
    )
    return await rates_paid(access, session)


@router.delete("/tenants/{tenant_id}/fx/paid/{month}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_rate_paid(
    month: str, request: Request, access: AdminAccess, session: Session
) -> None:
    """An admin removes a month's rate paid: that month falls back to the market rate,
    marked estimated (FXT AC7)."""
    on = _month(month)
    currency = await _paid_in(session, access.tenant_id)
    key = {"t": access.tenant_id, "c": currency, "m": on}
    before = (await session.execute(PAID_ONE, key)).one_or_none()
    if before is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No rate paid for that month.")
    await session.execute(PAID_DELETE, key)
    await audit.record(
        session,
        tenant_id=access.tenant_id,
        actor=user_actor(request, access.user.id),
        action="fx.rate_paid.deleted",
        target_type="fx_rate_paid",
        target_id=f"{currency}:{on:%Y-%m}",
        before=_audit_row(before),
    )
