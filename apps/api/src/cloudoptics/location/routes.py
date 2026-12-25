"""/v1/tenants/{t}/location (PRD v2 stage 6a; ADR-035): the data-location map (LOC AC2, AC3) and
the region planner. Viewers and above.

While ``data_location`` is off (the default, LOC AC1) both routes answer exactly as a route that
does not exist: 404 "Not Found", after the membership check (a non-member learns nothing either
way). Both are reads: no AWS call, no write, no audit row. The planner may queue
``location.prices`` (``location.jobs``) for prices the shared cache doesn't hold yet.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

from fastapi import APIRouter, Depends, HTTPException, status

from cloudoptics.costmap import price_source
from cloudoptics.fx import view as fx_view
from cloudoptics.fx.shown import Shower, ShownMoney
from cloudoptics.identity.deps import Session, ViewerAccess
from cloudoptics.location import catalog, datamap, jobs, places, planner
from cloudoptics.platform.api import ApiModel
from cloudoptics.platform.settings import get_settings

NOTICE = (
    "Information only, not legal advice: where your AWS bill says your data is stored, and the "
    "rule texts we have read. Ask a lawyer how the rules apply to you."
)
PLANNER_BASIS = (
    "List prices before discounts, credits and commitments, for your last 30 days of usage. "
    "No latency figures: we show none without an official source."
)


async def require_location(access: ViewerAccess) -> None:
    """404 unless the data-location setting is on (after the membership check)."""
    if not get_settings().data_location:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Not Found")


router = APIRouter(
    prefix="/v1/tenants/{tenant_id}/location",
    tags=["location"],
    dependencies=[Depends(require_location)],
)


class PlaceOut(ApiModel):
    code: str
    name: str
    country: str
    kind: places.PlaceKind
    parent: str | None

    @classmethod
    def of(cls, p: places.Place) -> PlaceOut:
        return cls(code=p.code, name=p.name, country=p.country, kind=p.kind, parent=p.parent)


class RuleOut(ApiModel):
    """A rule text. ``reviewed`` false: not read yet, so no link and no summary."""

    key: str
    title: str
    publisher: str
    reviewed: bool
    url: str | None
    read_on: date | None
    says: str | None


class DataRowOut(ApiModel):
    """One stored-data service in one Region of one account. ``where``: inside Nigeria or Kenya,
    outside, or ``couldnt_tell`` (no Region on the bill, or one AWS's lists don't name).
    ``firstDay``, ``lastDay``, ``billRows`` and ``usageTypes`` say which bill lines it came from.
    ``resources`` is null when the bill names no resource for these lines."""

    account_id: str
    service: str
    kind: catalog.StoreKind
    region_id: str | None
    place: PlaceOut | None
    where: datamap.Where
    first_day: date
    last_day: date
    bill_rows: int
    usage_types: list[str]
    resources: int | None
    resource_ids: list[str]


class DataMapOut(ApiModel):
    notice: str
    first_day: date | None
    last_day: date | None
    inside: int
    outside: int
    couldnt_tell: int
    rows: list[DataRowOut]
    rules: list[RuleOut]


def rules_out() -> list[RuleOut]:
    """Every rule text listed; a link, read date and summary only for those read (LOC AC3)."""
    out = []
    for r in catalog.RULES:
        read = r.url is not None and r.read_on is not None and r.says is not None
        out.append(
            RuleOut(
                key=r.key,
                title=r.title,
                publisher=r.publisher,
                reviewed=read,
                url=r.url if read else None,
                read_on=r.read_on if read else None,
                says=r.says if read else None,
            )
        )
    return out


@router.get("/data-map", response_model=DataMapOut)
async def data_map(access: ViewerAccess, session: Session) -> DataMapOut:
    found = await datamap.data_map(session)
    rows = [
        DataRowOut(
            account_id=r.account_id,
            service=r.service,
            kind=r.kind,
            region_id=r.region_id,
            place=None if r.place is None else PlaceOut.of(r.place),
            where=r.where,
            first_day=r.first_day,
            last_day=r.last_day,
            bill_rows=r.bill_rows,
            usage_types=sorted(r.usage_types)[: datamap.MAX_USAGE_TYPES],
            resources=len(r.resource_ids) or None,
            resource_ids=sorted(r.resource_ids)[: datamap.MAX_RESOURCE_IDS],
        )
        for r in found.rows
    ]
    return DataMapOut(
        notice=NOTICE,
        first_day=found.first_day,
        last_day=found.last_day,
        inside=sum(r.where == "inside" for r in rows),
        outside=sum(r.where == "outside" for r in rows),
        couldnt_tell=sum(r.where == "couldnt_tell" for r in rows),
        rows=rows,
        rules=rules_out(),
    )


# --- The region planner -------------------------------------------------------------------------


class CellOut(ApiModel):
    location: str
    status: catalog.Status
    text: str
    note: str


class ServiceOut(ApiModel):
    family: str
    label: str
    cells: list[CellOut]


class LocationOut(ApiModel):
    """One location's month (the last 30 days of usage) at list price, over the lines it could
    price: ``now`` (from the bill), ``estimated`` (there) and ``difference`` (estimated - now;
    negative is cheaper). All null when it priced none. ``couldntPrice`` is the bill's list
    cost of the lines it couldn't price (never counted as 0)."""

    place: PlaceOut
    why: str
    now: ShownMoney | None
    estimated: ShownMoney | None
    difference: ShownMoney | None
    couldnt_price: ShownMoney | None
    priced_lines: int
    couldnt_price_lines: int


class EstimateOut(ApiModel):
    location: str
    amount: ShownMoney | None
    reason: str | None
    #: Where it was priced: the location, or Africa (Cape Town) for a service the Lagos zone
    #: does not offer.
    priced_in: str | None


class LineOut(ApiModel):
    account_id: str
    service: str
    usage_type: str
    region_id: str
    quantity: str | None
    now: ShownMoney | None
    estimates: list[EstimateOut]


class PlannerOut(ApiModel):
    basis: str
    first_day: date | None
    last_day: date | None
    locations: list[LocationOut]
    services: list[ServiceOut]
    lines: list[LineOut]
    not_compared: ShownMoney | None
    not_compared_lines: int
    global_cost: ShownMoney | None
    global_lines: int
    #: Prices the cache didn't hold were asked for; the page says to look again later.
    prices_asked: bool


def _money(shower: Shower, usd: Decimal | None) -> ShownMoney | None:
    # A month's figure at today's rate (CUR AC7), rounded once here.
    return None if usd is None else ShownMoney.of(shower.latest(usd))


def _quantity(q: Decimal | None) -> str | None:
    return None if q is None else format(q, "f")


def _estimate(shower: Shower, location: str, est: planner.Estimate) -> EstimateOut:
    return EstimateOut(
        location=location,
        amount=_money(shower, est.usd),
        reason=None if est.reason is None else planner.REASON_TEXT[est.reason],
        priced_in=est.priced_in,
    )


def _services(lines: list[planner.Line]) -> list[ServiceOut]:
    families = sorted({ln.family for ln in lines}, key=lambda f: (catalog.label_of(f), f))
    out = []
    for family in families:
        cells = []
        for loc in catalog.LOCATIONS:
            st, note = catalog.availability(loc, family)
            cells.append(CellOut(location=loc, status=st, text=catalog.STATUS_TEXT[st], note=note))
        out.append(ServiceOut(family=family, label=catalog.label_of(family), cells=cells))
    return out


@router.get("/planner", response_model=PlannerOut)
async def region_planner(
    access: ViewerAccess, session: Session, today: date | None = None
) -> PlannerOut:
    """``today`` (UTC) defaults to now; tests pin it."""
    now = datetime.now(UTC)
    day = today or now.date()
    first, last, lines = await planner.usage_lines(session)
    regions = sorted(
        set(catalog.LOCATIONS)
        | {catalog.CAPE_TOWN}
        | {ln.region_id for ln in lines if ln.region_id is not None}
    )
    card = await price_source.load_rate_card(session, regions, day)
    misses = await price_source.load_misses(session, regions)
    got = planner.compare(
        lines,
        card,
        misses,
        first,
        last,
        retry_before=now - timedelta(days=price_source.MISS_RETRY_DAYS),
    )
    shower = await fx_view.reader_shower(session, access.tenant_id, access.user.id, [], day)
    locations = []
    for plan in got.plans:
        priced = plan.priced > 0
        locations.append(
            LocationOut(
                place=PlaceOut.of(places.PLACES[plan.location]),
                why=catalog.WHY[plan.location],
                now=_money(shower, plan.current_usd if priced else None),
                estimated=_money(shower, plan.estimated_usd if priced else None),
                difference=_money(shower, plan.difference_usd),
                couldnt_price=_money(shower, plan.couldnt_usd if plan.couldnt else None),
                priced_lines=plan.priced,
                couldnt_price_lines=plan.couldnt,
            )
        )
    out_lines = [
        LineOut(
            account_id=ln.account_id,
            service=catalog.label_of(ln.family),
            usage_type=ln.usage_type,
            region_id=ln.region_id or "",
            quantity=_quantity(ln.quantity),
            now=_money(shower, ln.list_usd),
            estimates=[_estimate(shower, loc, got.estimates[loc][i]) for loc in catalog.LOCATIONS],
        )
        for i, ln in enumerate(got.lines)
    ]
    asked = await jobs.defer_prices(got.wanted)
    return PlannerOut(
        basis=PLANNER_BASIS,
        first_day=first,
        last_day=last,
        locations=locations,
        services=_services(got.lines),
        lines=out_lines,
        not_compared=_money(shower, got.not_compared_usd if got.not_compared else None),
        not_compared_lines=got.not_compared,
        global_cost=_money(shower, got.global_usd if got.global_lines else None),
        global_lines=got.global_lines,
        prices_asked=asked,
    )
