"""Exchange rates: the viewer's rates, history, and staff rate entry (docs/09 §3.2, PRD v2 CUR)."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import Field, model_validator

from cloudoptics.audit.log import Actor
from cloudoptics.fx import book, service, shown
from cloudoptics.fx import view as fx_view
from cloudoptics.identity.deps import Session, User, ViewerAccess, is_platform_admin
from cloudoptics.platform.api import ApiModel, client_ip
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


class RateView(ApiModel):
    """The viewer's currency and basis, every day's rate in the window, each month's rate,
    and today's rate (``latest``: forecasts, budgets and monthly savings). A USD view has no
    days or months: nothing is converted."""

    currency: Literal["USD", "NGN", "GBP"]
    basis: ViewBasis
    bases: list[ViewBasis]
    latest: ViewQuote | None
    days: list[DayRate]
    months: list[MonthRate]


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
        today = datetime.now(UTC).date()
        if self.rate_date and self.rate_date < today and not (self.reason or "").strip():
            raise ValueError("a back-dated rate needs a reason")
        return self


async def staff_user(user: User, request: Request) -> Actor:
    """Cloudoptics staff only (``identity.deps.is_platform_admin``)."""
    if not is_platform_admin(user):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Cloudoptics staff only")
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


@router.post("/admin/fx/rates", response_model=Quote, status_code=status.HTTP_201_CREATED)
async def set_rate(body: RateCreate, actor: Staff, session: Session) -> Quote:
    """Set a manual rate (staff). A move over 5% is refused with 409 until ``confirm``."""
    try:
        result = await service.set_rate(
            session,
            actor=actor,
            currency=body.currency,
            rate=body.rate,
            rate_date=body.rate_date or datetime.now(UTC).date(),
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
