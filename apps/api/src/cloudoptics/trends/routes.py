"""/v1/tenants/{t}/costs/forecast and /costs/changes (PRD US-3.2, FR-ANA-09/12, docs/09 §3.2)."""

from __future__ import annotations

from datetime import UTC, date, datetime
from typing import Literal

from fastapi import APIRouter, Query
from pydantic import Field

from cloudoptics.fx import book
from cloudoptics.fx import view as fx_view
from cloudoptics.fx.routes import Quote, rate_string
from cloudoptics.fx.shown import ShownMoney, as_decimal, decimal_text, round_money
from cloudoptics.identity.deps import Session, ViewerAccess
from cloudoptics.ingestion import queries
from cloudoptics.ingestion.routes import Forecast, MonthParam, chosen_month
from cloudoptics.platform.api import ApiModel
from cloudoptics.platform.conditional import ConditionalGet
from cloudoptics.trends import changes, forecast

router = APIRouter(prefix="/v1/tenants/{tenant_id}/costs", tags=["costs"])


class MonthEnd(ApiModel):
    month: str  # YYYY-MM
    forecast: Forecast
    low: float
    high: float


class MonthAhead(ApiModel):
    month: str  # YYYY-MM
    amount: float
    low: float
    high: float
    #: ``trend``: a straight line through the last 90 days; ``run_rate``: under 28 days of
    #: bills, so the last 7 days' average carries on.
    method: Literal["trend", "run_rate"]


class FxSplit(ApiModel):
    """Last month against the month before in the viewer's currency, each day converted at
    its own rate: the change is ``usageEffect`` + ``fxEffect`` (null without rates, and in a
    USD view)."""

    month: str
    previous_month: str
    usd: float
    previous_usd: float
    #: ``usd`` less ``previous_usd`` as a decimal string, worked out and rounded once here so the
    #: page never subtracts floats (review r2 item 10).
    change_usd: str
    #: Decimal strings, each rounded once on the server (CUR B1).
    local: str | None
    previous_local: str | None
    rate: str | None = Field(description="Month average, local per USD")
    previous_rate: str | None
    usage_effect: str | None
    fx_effect: str | None


class Outlook(ApiModel):
    """USD forecasts. ``quote`` is today's rate for the viewer's currency (CUR AC7; null: no
    usable rate, shown as unavailable); a scenario multiplies it by (1 + movement)."""

    status: Literal["no_data", "ready"]
    currency: str
    basis: Literal["official", "market", "paid"]
    data_through: date | None
    quote: Quote | None
    month_end: MonthEnd | None
    months: list[MonthAhead]
    #: Once-a-month charges (AWS Support, fees) included in each month ahead.
    monthly_charges_usd: float
    #: Tax as a share of the rest over the trend window, added to each month ahead.
    tax_share: float
    trend_days: int
    decomposition: FxSplit | None


def _month(day: date) -> str:
    return f"{day:%Y-%m}"


@router.get("/forecast", response_model=Outlook)
async def get_forecast(
    access: ViewerAccess, session: Session, cond: ConditionalGet, today: date | None = None
) -> Outlook:
    """This month's forecast, the next three months with a range, today's rate and last
    month's usage and exchange-rate effects in the viewer's currency. ``today`` (UTC) pins
    the date for tests."""
    day = today or datetime.now(UTC).date()
    usd = await cond.cached(lambda: forecast.outlook(session, access.tenant_id, day))
    view = await fx_view.view_for(session, access.tenant_id, access.user.id)
    return _outlook(await forecast.in_view(session, usd, view, day))


def _quote(q: book.ViewQuote | None) -> Quote | None:
    if q is None:
        return None
    return Quote(
        currency=q.currency,
        rate=rate_string(q.rate),
        rate_date=q.rate_date,
        basis=q.basis,
        source=q.source,
        estimated=q.estimated,
    )


def _outlook(o: forecast.Outlook) -> Outlook:
    d = o.decomposition
    return Outlook(
        status=o.status,
        currency=o.currency,
        basis=o.basis,
        data_through=o.data_through,
        quote=_quote(o.quote),
        month_end=MonthEnd(
            month=_month(o.month_end_month),
            forecast=Forecast.model_validate(o.month_end),
            low=o.month_end_range[0],
            high=o.month_end_range[1],
        )
        if o.month_end and o.month_end_month and o.month_end_range
        else None,
        months=[
            MonthAhead(
                month=_month(m.month), amount=m.amount, low=m.low, high=m.high, method=m.method
            )
            for m in o.months
        ],
        monthly_charges_usd=o.monthly_charges_usd,
        tax_share=o.tax_share,
        trend_days=o.trend_days,
        decomposition=None
        if d is None
        else FxSplit(
            month=_month(d.month),
            previous_month=_month(d.previous_month),
            usd=d.usd,
            previous_usd=d.previous_usd,
            change_usd=decimal_text(
                round_money(as_decimal(d.usd) - as_decimal(d.previous_usd), "USD")
            ),
            local=d.local,
            previous_local=d.previous_local,
            rate=d.rate,
            previous_rate=d.previous_rate,
            usage_effect=d.usage_effect,
            fx_effect=d.fx_effect,
        ),
    )


class Contributor(ApiModel):
    service_code: str
    service_name: str
    region: str | None
    usd: float
    previous_usd: float
    change_usd: float
    change_percent: float | None  # null: nothing the month before
    usage_type: str | None
    usage_type_change_usd: float
    #: The sentence in USD; the page words it in the viewer's currency.
    sentence: str
    #: The change as its reader reads it: each day of both periods at its own rate, the
    #: difference rounded once (CUR AC7).
    change_shown: ShownMoney | None = None


class Period(ApiModel):
    first: date = Field(alias="from")
    last: date = Field(alias="to")


class Changes(ApiModel):
    """Month to date against the same days last month (usage and purchases); for an ended
    month, the whole month against the whole month before."""

    status: Literal["no_data", "ready"]
    month: str | None
    current: Period | None
    previous: Period | None
    usd: float
    previous_usd: float
    change_usd: float
    rises: list[Contributor]
    falls: list[Contributor]
    #: ``usd`` and ``changeUsd`` as their reader reads them, day by day (CUR AC7).
    usd_shown: ShownMoney | None = None
    change_shown: ShownMoney | None = None


def _usd(amount: float) -> str:
    return f"USD {amount:,.2f}"


def _contributor(c: changes.Contributor) -> Contributor:
    return Contributor(
        service_code=c.service_code,
        service_name=c.service_name,
        region=c.region,
        usd=c.usd,
        previous_usd=c.previous_usd,
        change_usd=c.change_usd,
        change_percent=c.change_percent,
        usage_type=c.usage_type,
        usage_type_change_usd=c.usage_type_change_usd,
        sentence=changes.sentence(c, _usd),
    )


@router.get("/changes", response_model=Changes)
async def get_changes(
    access: ViewerAccess,
    session: Session,
    cond: ConditionalGet,
    today: date | None = None,
    limit: int = Query(changes.TOP, ge=1, le=10),
    month: MonthParam = None,
) -> Changes:
    """The biggest rises and falls by service and region (``limit`` each way). ``month``
    (YYYY-MM, an ended month): that whole month against the whole month before; by
    default the month to date against the same days last month."""
    day = today or datetime.now(UTC).date()
    past = queries.past_month(chosen_month(month, day), day)
    out, w = await cond.cached(lambda: _changes(session, day, limit, past))
    if w is None:
        return out
    shower = await fx_view.reader_shower(
        session, access.tenant_id, access.user.id, [*w.days, *w.previous_days], day
    )

    def shown(c: Contributor, f: changes.Contributor) -> Contributor:
        return c.model_copy(
            update={"change_shown": ShownMoney.of(shower.days(f.days, f.previous_days))}
        )

    return out.model_copy(
        update={
            "usd_shown": ShownMoney.of(shower.days(w.days)),
            "change_shown": ShownMoney.of(shower.days(w.days, w.previous_days)),
            "rises": [shown(c, f) for c, f in zip(out.rises, w.rises, strict=True)],
            "falls": [shown(c, f) for c, f in zip(out.falls, w.falls, strict=True)],
        }
    )


async def _changes(
    session: Session, day: date, limit: int, past: date | None
) -> tuple[Changes, changes.WhatChanged | None]:
    w = await changes.what_changed(session, day, limit, month=past)
    if w is None:
        return Changes(
            status="no_data", month=None, current=None, previous=None, usd=0.0,
            previous_usd=0.0, change_usd=0.0, rises=[], falls=[],
        ), None  # fmt: skip
    return Changes(
        status="ready",
        month=_month(w.month),
        current=Period(first=w.current[0], last=w.current[1]),
        previous=Period(first=w.previous[0], last=w.previous[1]),
        usd=w.usd,
        previous_usd=w.previous_usd,
        change_usd=w.change_usd,
        rises=[_contributor(c) for c in w.rises],
        falls=[_contributor(c) for c in w.falls],
    ), w
