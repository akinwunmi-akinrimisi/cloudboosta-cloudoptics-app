"""/v1/tenants/{t}/location (PRD v2 stage 6a; ADR-035): the data-location map (LOC AC2, AC3) and
the region planner. Viewers and above.

While ``data_location`` is off (the default, LOC AC1) both routes answer exactly as a route that
does not exist: 404 "Not Found", after the membership check (a non-member learns nothing either
way). Both are reads: no AWS call, no write, no audit row. The planner may queue
``location.prices`` (``location.jobs``) for prices the shared cache doesn't hold yet, but never
one whose last fetch failed within the hour (``price_source.ATTEMPT_COOLDOWN``). It takes no date
from the reader: staleness and asks go by the server's clock (``server_now``; review #227 round 2
S1: ``?today=`` let any viewer make fresh prices "stale" and queue fetches).
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Annotated

import structlog
from fastapi import APIRouter, Depends, HTTPException, Request, status
from starlette.concurrency import run_in_threadpool

from cloudoptics.costmap import price_source
from cloudoptics.fx import view as fx_view
from cloudoptics.fx.shown import Shower, ShownMoney
from cloudoptics.identity.deps import Session, ViewerAccess
from cloudoptics.location import catalog, datamap, jobs, places, planner
from cloudoptics.platform import db
from cloudoptics.platform.api import ApiModel
from cloudoptics.platform.head import is_head
from cloudoptics.platform.jobs import JobQueueBusyError
from cloudoptics.platform.settings import get_settings

log = structlog.get_logger(__name__)

#: On both cards (review #227 item 9).
NOTICE = (
    "Information only, not legal advice. This shows where your AWS bills say your storage, "
    "databases, logs and backups are, and extracts from rule texts we have read. It does not "
    "say whether a rule applies to you or whether you comply. Ask a lawyer."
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


def server_now() -> datetime:
    """The server's clock (UTC). A dependency so tests can pin it; never the reader's."""
    return datetime.now(UTC)


Now = Annotated[datetime, Depends(server_now)]


class PlaceOut(ApiModel):
    """``parentName``: a Local Zone's parent Region by name (review #227 round 2 N7)."""

    code: str
    name: str
    country: str
    kind: places.PlaceKind
    parent: str | None
    parent_name: str | None

    @classmethod
    def of(cls, p: places.Place) -> PlaceOut:
        parent = None if p.parent is None else places.PLACES.get(p.parent)
        return cls(
            code=p.code,
            name=p.name,
            country=p.country,
            kind=p.kind,
            parent=p.parent,
            parent_name=None if parent is None else parent.name,
        )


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
    """One stored-data service in one Region of one account. ``where``: in Nigeria or Kenya,
    outside both, or ``couldnt_tell`` (no Region on the bill, or one AWS's lists don't name);
    ``flag`` says it in the words shown ("In Nigeria", "Outside Nigeria and Kenya", "Couldn't
    tell"). ``firstDay``, ``lastDay``, ``billRows`` and ``usageTypes`` say which bill lines it
    came from. ``resources`` is null when the bill names no resource for these lines."""

    account_id: str
    service: str
    kind: catalog.StoreKind
    region_id: str | None
    place: PlaceOut | None
    where: datamap.Where
    flag: str
    first_day: date
    last_day: date
    bill_rows: int
    usage_types: list[str]
    resources: int | None
    resource_ids: list[str]


class DataGroupOut(ApiModel):
    """The rows of one group (``catalog.GROUPS``): storage and databases, then logs, streams and
    recovery. A group with no rows is left out."""

    key: catalog.Group
    label: str
    rows: list[DataRowOut]


class DataMapOut(ApiModel):
    notice: str
    first_day: date | None
    last_day: date | None
    #: Rows in Nigeria or Kenya, outside both, and couldn't tell (every group).
    inside: int
    outside: int
    couldnt_tell: int
    groups: list[DataGroupOut]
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
            flag=r.flag,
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
        groups=[
            DataGroupOut(key=key, label=label, rows=group)
            for key, label in catalog.GROUPS.items()
            if (group := [row for row, r in zip(rows, found.rows, strict=True) if r.group == key])
        ],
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


class LinesCostOut(ApiModel):
    """Lines counted together and the bill's list cost of them. ``amount`` is null when there
    are none, and when any of them has no list cost on the bill (``unlistedLines``): a sum
    missing a line would pass for the whole, so there is no figure, never 0 (review #227
    item 1)."""

    amount: ShownMoney | None
    lines: int
    unlisted_lines: int


class ElsewhereOut(ApiModel):
    """Priced lines priced at another location: the Lagos zone's services it doesn't offer,
    in Africa (Cape Town)."""

    place: PlaceOut
    lines: int


class SourceOut(ApiModel):
    title: str
    url: str
    read_on: date


class LocationOut(ApiModel):
    """One location's month (the last 30 days of usage) at list price, over the lines it could
    price: ``now`` (from the bill), ``estimated`` (there) and ``difference`` (estimated - now;
    negative is cheaper), each shown once rounded and the difference taken from the two shown
    figures, so they add up. All null when it priced none. ``elsewhere``: how many of the priced
    lines were priced at another location. ``couldntPrice``: the lines it couldn't price.
    ``why``: only what ``whySources`` say, each with the day we read it (review #227 round 2
    S3)."""

    place: PlaceOut
    why: str
    why_sources: list[SourceOut]
    now: ShownMoney | None
    estimated: ShownMoney | None
    difference: ShownMoney | None
    priced_lines: int
    elsewhere: list[ElsewhereOut]
    couldnt_price: LinesCostOut


class EstimateOut(ApiModel):
    location: str
    amount: ShownMoney | None
    reason: str | None
    #: Where it was priced: the location, or Africa (Cape Town) for a service the Lagos zone
    #: does not offer.
    priced_in: str | None


class LineOut(ApiModel):
    """``quantity`` in ``unit``, the Price List's unit for the usage type where it runs ("Hrs",
    "GB-Mo"); ``unit`` is null when the cache doesn't hold that usage type there."""

    account_id: str
    service: str
    usage_type: str
    region_id: str
    quantity: str | None
    unit: str | None
    now: ShownMoney | None
    estimates: list[EstimateOut]


class PricesOut(ApiModel):
    """What the page did about the prices the cache didn't hold (``jobs.Ask``): ``none``
    missing, ``asked`` (a fetch queued), ``waiting`` (one already queued took them in),
    ``cooling_down`` (their last fetch failed within the hour) or ``not_asked``. ``text`` says
    it in the words shown; null for ``none``."""

    status: jobs.Ask
    text: str | None


class PlannerOut(ApiModel):
    notice: str
    basis: str
    first_day: date | None
    last_day: date | None
    locations: list[LocationOut]
    services: list[ServiceOut]
    lines: list[LineOut]
    #: Lines past the costliest ``planner.MAX_LINES``, and lines with no Region (global
    #: services): not compared.
    not_compared: LinesCostOut
    no_region: LinesCostOut
    prices: PricesOut


def _money(shower: Shower, usd: Decimal | None) -> ShownMoney | None:
    # A month's figure at today's rate (CUR AC7), rounded once here.
    return None if usd is None else ShownMoney.of(shower.latest(usd))


def _lines_cost(shower: Shower, tally: planner.Tally) -> LinesCostOut:
    return LinesCostOut(
        amount=_money(shower, tally.usd), lines=tally.lines, unlisted_lines=tally.unlisted
    )


def _location(shower: Shower, plan: planner.Plan) -> LocationOut:
    now = est = difference = None
    if plan.priced:
        shown_now = shower.latest(plan.current_usd)
        shown_est = shower.latest(plan.estimated_usd)
        # From the two shown figures, each rounded once: Now - There adds up on the card.
        shown_diff = replace(shown_est, amount=shown_est.amount - shown_now.amount)
        now, est, difference = (
            ShownMoney.of(shown_now),
            ShownMoney.of(shown_est),
            ShownMoney.of(shown_diff),
        )
    why = catalog.WHY[plan.location]
    return LocationOut(
        place=PlaceOut.of(places.PLACES[plan.location]),
        why=why.text,
        why_sources=[SourceOut(title=s.title, url=s.url, read_on=s.read_on) for s in why.sources],
        now=now,
        estimated=est,
        difference=difference,
        priced_lines=plan.priced,
        elsewhere=[
            ElsewhereOut(place=PlaceOut.of(places.PLACES[code]), lines=n)
            for code, n in sorted(plan.elsewhere.items())
        ],
        couldnt_price=_lines_cost(shower, plan.couldnt),
    )


def _quantity(q: Decimal | None) -> str | None:
    # Without the database's trailing zeros ("720", not "720.000000"), never in exponent form.
    return None if q is None else format(q.normalize(), "f")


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


async def _ask(
    request: Request, wanted: set[jobs.Ref], cooling: set[tuple[str, str, str]]
) -> jobs.Ask:
    """Queue the refs the cache lacks but those whose last fetch failed within the cooldown.
    A busy job queue is a page that says so, never a 503 on a read (review #227 round 2 N4).
    A HEAD queues nothing (``platform/head.py``): ``not_asked``."""
    to_ask = {ref for ref in wanted if jobs.key_of(ref) not in cooling}
    if not to_ask:
        return "cooling_down" if wanted else "none"
    if is_head(request, changes_body=True):
        return "not_asked"
    try:
        return await jobs.defer_prices(to_ask)
    except JobQueueBusyError:
        log.warning("location.prices.queue_busy", refs=len(to_ask))
        return "not_asked"


@router.get("/planner", response_model=PlannerOut)
async def region_planner(
    request: Request, access: ViewerAccess, session: Session, now: Now
) -> PlannerOut:
    day = now.date()
    first, last, lines = await planner.usage_lines(session)
    regions = sorted(
        set(catalog.LOCATIONS)
        | {catalog.CAPE_TOWN}
        | {ln.region_id for ln in lines if ln.region_id is not None}
    )
    cache = planner.Cache(
        await price_source.load_rate_card(session, regions, day),
        await price_source.load_misses(session, regions),
        await price_source.load_listed(session, regions),
    )
    cooling = await price_source.recent_attempts(session, regions, now)
    shower = await fx_view.reader_shower(session, access.tenant_id, access.user.id, [], day)
    # Everything read: the connection goes back before the CPU work and the job queue
    # (round 2 S4; ADR-029 §8).
    await db.release(session)
    got = await run_in_threadpool(
        planner.compare,
        lines,
        cache,
        first,
        last,
        retry_before=now - timedelta(days=price_source.MISS_RETRY_DAYS),
    )
    locations = [_location(shower, plan) for plan in got.plans]
    out_lines = [
        LineOut(
            account_id=ln.account_id,
            service=catalog.label_of(ln.family),
            usage_type=ln.usage_type,
            region_id=ln.region_id or "",
            quantity=_quantity(ln.quantity),
            unit=got.units[i],
            now=_money(shower, ln.list_usd),
            estimates=[_estimate(shower, loc, got.estimates[loc][i]) for loc in catalog.LOCATIONS],
        )
        for i, ln in enumerate(got.lines)
    ]
    asked = await _ask(request, got.wanted, cooling)
    return PlannerOut(
        notice=NOTICE,
        basis=PLANNER_BASIS,
        first_day=first,
        last_day=last,
        locations=locations,
        services=_services(got.lines),
        lines=out_lines,
        not_compared=_lines_cost(shower, got.not_compared),
        no_region=_lines_cost(shower, got.no_region),
        prices=PricesOut(status=asked, text=jobs.ASK_TEXT[asked]),
    )
