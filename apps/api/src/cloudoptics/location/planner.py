"""The region planner (PRD v2 stage 6a; ADR-035 §4): what the workspace's current AWS usage would
cost at list price in Africa (Cape Town), the Lagos Local Zone and Europe (Ireland).

**Method** (Well-Architected COST07-BP02: "Starting with the highest costs by service and usage
type, calculate the costs in other Regions"). The bill's usage lines over the last 30 days that
have data are grouped by account, service, Region and usage type, and the ``MAX_LINES`` with the
highest list cost are compared. For each one and each location:

- the line's own list cost (CUR 2.0 ``pricing_public_on_demand_cost``, ``list_cost_usd``) is
  "now"; a line without it is "couldn't price" (A1b: older bills don't carry it), never 0;
- the location's list price for the same usage type comes from the shared Price List cache
  (``costmap.price_source``: fetched from our own account, never the customer's; ADR-024 §3.2,
  FQ9 = a). Its quantity is priced through every tier from the start of the month
  (``RateCard.tiered``), so a free first tier is never the rate;
- a usage type with several prices at the location (EC2 hours for Linux, Windows, ...) is told
  apart by the line's own billed list rate: the products in the line's Region whose rate is
  that rate are found at the location, and priced when they cost the same there
  (``_same_product``). Otherwise it is "couldn't price", never a guess;
- a service the Lagos Local Zone does not offer is priced in Africa (Cape Town), where it would
  run (``catalog.availability``); one a location does not offer is "couldn't price: not offered".

Both sides are list prices (before discounts, credits and commitments), as in the price check
(ADR-024 A1). Money stays ``Decimal`` and unrounded here: the route rounds each figure once, in
the reader's currency (``fx.shown``). No latency figure is shown: AWS publishes none for these
routes (ADR-035 §4).

**Prices not cached yet.** The planner makes no AWS call. A price the cache can't answer is
"couldn't price: price not cached yet" and its ref is returned in ``wanted``; the route queues
``location.prices`` (``location.jobs``), which fetches them with ``price_source.refresh_prices``.
A ref AWS lists no product for is remembered there (``aws_price_miss``) and read here as "AWS
lists no price for this here".

Pure (no I/O) apart from ``usage_lines``.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any, Literal

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from cloudoptics.costmap import price_source
from cloudoptics.costmap.options.rates import (
    CouldntPrice,
    RateCard,
    RateRow,
    bare_usage_type,
    strip_region_prefix,
)
from cloudoptics.costmap.options.schema import PLACEHOLDERS, PriceRef
from cloudoptics.location import catalog

WINDOW_DAYS = 30
MAX_LINES = 50
#: A product in the line's Region is the line's when its rate is within this share of the line's
#: billed list rate (list cost / quantity; both sides rounded by AWS).
RATE_MATCH = Decimal("0.005")
#: Attributes that name a place, not a product: never used to tell products apart.
LOCATION_KEYS = frozenset(
    {
        "location",
        "locationtype",
        "regioncode",
        "usagetype",
        "fromlocation",
        "fromlocationtype",
        "fromregioncode",
        "tolocation",
        "tolocationtype",
        "toregioncode",
        "begin_range",
        "end_range",
        "availabilityzone",
        "instancesku",
    }
)

USAGE_LINES = text(
    "SELECT provider_account_id AS account_id, service_code, region_id, usage_type, "
    "sum(usage_quantity) AS quantity, sum(list_cost_usd) AS list_usd, "
    "count(*) AS n, count(list_cost_usd) AS listed, count(usage_quantity) AS measured "
    "FROM cost_daily WHERE provider = 'aws' AND charge_category = 'Usage' "
    "AND usage_date BETWEEN :first AND :last AND usage_type IS NOT NULL "
    "GROUP BY provider_account_id, service_code, region_id, usage_type"
)
LAST_DAY = text("SELECT max(usage_date) FROM cost_daily WHERE provider = 'aws'")

Reason = Literal[
    "no_list_cost",
    "not_offered",
    "not_cached",
    "aws_lists_none",
    "several_prices",
    "stale",
]
REASON_TEXT: dict[Reason, str] = {
    "no_list_cost": "Your older bills don't include list prices for this",
    "not_offered": "Not offered here",
    "not_cached": "Price not fetched yet; we've asked for it",
    "aws_lists_none": "AWS lists no price for this here",
    "several_prices": "AWS lists several prices for this and your bill doesn't say which",
    "stale": "Prices are out of date; we've asked again",
}


@dataclass(frozen=True)
class Line:
    """One usage type of one account in one Region, summed over the window."""

    account_id: str
    service_code: str
    region_id: str | None
    usage_type: str
    quantity: Decimal | None
    #: ``None`` unless every summed row carries a list cost (A1b).
    list_usd: Decimal | None

    @property
    def family(self) -> str:
        return catalog.family_of(self.service_code, self.usage_type)


@dataclass(frozen=True)
class Estimate:
    usd: Decimal | None
    reason: Reason | None = None
    #: Where it was priced: the location, or the Lagos zone's parent Region.
    priced_in: str | None = None


@dataclass
class Plan:
    location: str
    current_usd: Decimal = Decimal(0)
    estimated_usd: Decimal = Decimal(0)
    couldnt_usd: Decimal = Decimal(0)
    priced: int = 0
    couldnt: int = 0

    @property
    def difference_usd(self) -> Decimal | None:
        return self.estimated_usd - self.current_usd if self.priced else None


@dataclass
class Comparison:
    first_day: date | None
    last_day: date | None
    lines: list[Line]
    estimates: dict[str, list[Estimate]]
    plans: list[Plan]
    #: Lines past ``MAX_LINES`` (by list cost) and lines with no Region (global services).
    not_compared_usd: Decimal = Decimal(0)
    not_compared: int = 0
    global_usd: Decimal = Decimal(0)
    global_lines: int = 0
    #: (service, bare usage type, Region): refs the cache couldn't answer.
    wanted: set[tuple[str, str, str]] = field(default_factory=set)


def _region(value: str | None) -> str | None:
    value = (value or "").strip()
    return None if not value or value.lower() == "global" else value


def ref_for(service: str, usage_type: str, extra: Mapping[str, str] | None = None) -> PriceRef:
    """The Price List ref of a usage type at any location: its bare usage type (and the
    attributes that pick one product, when there are several)."""
    filters = {"usagetype__bare": strip_region_prefix(usage_type)}
    for key, value in sorted((extra or {}).items()):
        if "__" not in key and value and not value.startswith("$") and value not in PLACEHOLDERS:
            filters[key] = value
    return PriceRef(service=service, filters=filters)


def _key(service: str, usage_type: str, region: str) -> tuple[str, str, str]:
    return (service, strip_region_prefix(usage_type), region)


def _skus(card: RateCard, service: str, region: str, bare: str) -> dict[str, list[RateRow]] | None:
    """The cached products of one usage type in ``region`` (``None``: not cached or stale)."""
    rows = card.service_rows(service, region)
    if isinstance(rows, CouldntPrice):
        return None
    out: dict[str, list[RateRow]] = {}
    for row in rows:
        if bare_usage_type(row.attrs.get("usagetype", "")) == bare:
            out.setdefault(row.sku, []).append(row)
    return out


def _varying(by_sku: Mapping[str, list[RateRow]]) -> set[str]:
    """The attributes that tell one product of a usage type from another in one Region."""
    values: dict[str, set[str]] = {}
    for rows in by_sku.values():
        attrs = rows[0].attrs
        for key in {k for r in by_sku.values() for k in r[0].attrs}:
            if key.lower() not in LOCATION_KEYS:
                values.setdefault(key, set()).add(attrs.get(key, ""))
    return {key for key, seen in values.items() if len(seen) > 1}


def _same_product(card: RateCard, line: Line, where: str) -> Decimal | Reason:
    """``line``'s usage at ``where`` when its usage type names several products there.

    The products in the line's own Region whose single rate is the line's billed list rate are
    the ones it can be. Each is found at ``where`` by the attributes that tell products apart in
    either place (operating system, licence, operation, ...). When every one ``where`` lists
    costs the same there, that is the estimate; otherwise "several prices", never a guess.
    (EC2 lists Linux, Windows' infrastructure-only "box" product and bring-your-own-licence
    Windows at one rate: they are one price wherever they are listed.) A product ``where``
    doesn't list can't run there and is left out; none listed is "AWS lists none".
    """
    if line.region_id is None or line.quantity is None or line.list_usd is None:
        return "several_prices"
    bare = bare_usage_type(line.usage_type)
    here = _skus(card, line.service_code, line.region_id, bare)
    if here is None or not here:
        rows = card.service_rows(line.service_code, line.region_id)
        stale = isinstance(rows, CouldntPrice) and rows.reason == "stale"
        return "stale" if stale else "not_cached"
    if line.quantity <= 0 or line.list_usd <= 0:
        return "several_prices"
    billed = line.list_usd / line.quantity
    hits = [
        rows[0]
        for rows in here.values()
        if len(rows) == 1 and abs(rows[0].usd - billed) <= billed * RATE_MATCH
    ]
    there = _skus(card, line.service_code, where, bare)
    if not hits or not there:
        return "several_prices"
    keys = _varying(here) | _varying(there)
    costs: set[Decimal] = set()
    for hit in hits:
        ref = ref_for(
            line.service_code, line.usage_type, {k: hit.attrs[k] for k in keys if k in hit.attrs}
        )
        got = card.tiered(ref, where, line.quantity, Decimal(0))
        if isinstance(got, CouldntPrice):
            if got.reason == "no_sku":
                continue
            return "several_prices"
        costs.add(got)
    if not costs:
        return "aws_lists_none"
    return costs.pop() if len(costs) == 1 else "several_prices"


def estimate(
    card: RateCard,
    misses: Mapping[tuple[str, str, str], price_source.Miss],
    line: Line,
    location: str,
    wanted: set[tuple[str, str, str]],
    retry_before: datetime | None = None,
) -> Estimate:
    """The list price of ``line``'s usage at ``location``. Refs the cache can't answer, and
    misses looked for before ``retry_before``, are added to ``wanted``."""
    if line.list_usd is None or line.quantity is None:
        return Estimate(None, "no_list_cost")
    status, _ = catalog.availability(location, line.family)
    if status == "no":
        return Estimate(None, "not_offered")
    where = catalog.CAPE_TOWN if status == "parent" else location
    if where == line.region_id:
        return Estimate(line.list_usd, priced_in=where)
    ref = ref_for(line.service_code, line.usage_type)
    got = card.tiered(ref, where, line.quantity, Decimal(0))
    if isinstance(got, CouldntPrice) and got.reason == "many_skus" and line.region_id:
        found = _same_product(card, line, where)
        if isinstance(found, Decimal):
            return Estimate(found, priced_in=where)
        if found in ("not_cached", "stale"):
            # The line's own Region tells the products apart: fetch its prices too.
            wanted.add(_key(line.service_code, line.usage_type, line.region_id))
        return Estimate(None, found)
    if isinstance(got, CouldntPrice):
        if got.reason == "many_skus":
            return Estimate(None, "several_prices")
        miss = misses.get(price_source.ref_key(ref, where))
        if got.reason != "stale" and miss is not None:
            if retry_before is not None and miss.looked_at < retry_before:
                wanted.add(_key(line.service_code, line.usage_type, where))
            return Estimate(None, "aws_lists_none")
        wanted.add(_key(line.service_code, line.usage_type, where))
        return Estimate(None, "stale" if got.reason == "stale" else "not_cached")
    return Estimate(got, priced_in=where)


def compare(
    lines: Sequence[Line],
    card: RateCard,
    misses: Mapping[tuple[str, str, str], price_source.Miss],
    first_day: date | None = None,
    last_day: date | None = None,
    locations: Sequence[str] = catalog.LOCATIONS,
    retry_before: datetime | None = None,
) -> Comparison:
    regional = [ln for ln in lines if ln.region_id is not None]
    out = Comparison(first_day, last_day, [], {}, [])
    for ln in lines:
        if ln.region_id is None:
            out.global_lines += 1
            out.global_usd += ln.list_usd or Decimal(0)
    # Highest list cost first; lines with no list cost last (they can't be compared anyway).
    ranked = sorted(
        regional,
        key=lambda ln: (
            ln.list_usd is None,
            -(ln.list_usd or Decimal(0)),
            ln.service_code,
            ln.usage_type,
            ln.region_id or "",
            ln.account_id,
        ),
    )
    out.lines = ranked[:MAX_LINES]
    for ln in ranked[MAX_LINES:]:
        out.not_compared += 1
        out.not_compared_usd += ln.list_usd or Decimal(0)
    for location in locations:
        plan = Plan(location)
        got = [estimate(card, misses, ln, location, out.wanted, retry_before) for ln in out.lines]
        for ln, est in zip(out.lines, got, strict=True):
            if est.usd is None:
                plan.couldnt += 1
                plan.couldnt_usd += ln.list_usd or Decimal(0)
            else:
                plan.priced += 1
                plan.current_usd += ln.list_usd or Decimal(0)
                plan.estimated_usd += est.usd
        out.estimates[location] = got
        out.plans.append(plan)
    return out


def lines_from(rows: Sequence[Any]) -> list[Line]:
    """``USAGE_LINES`` rows as lines: a sum with a missing list cost or quantity is ``None``
    (``sum()`` skips nulls, so a partial sum would pass for a whole one)."""
    return [
        Line(
            account_id=str(r.account_id).strip(),
            service_code=str(r.service_code),
            region_id=_region(r.region_id),
            usage_type=str(r.usage_type),
            quantity=Decimal(r.quantity) if int(r.measured) == int(r.n) else None,
            list_usd=Decimal(r.list_usd) if int(r.listed) == int(r.n) else None,
        )
        for r in rows
    ]


async def usage_lines(session: AsyncSession) -> tuple[date | None, date | None, list[Line]]:
    """The workspace's usage lines over the last ``WINDOW_DAYS`` days with data (tenant-scoped
    transaction)."""
    last = (await session.execute(LAST_DAY)).scalar_one_or_none()
    if last is None:
        return None, None, []
    first = last - timedelta(days=WINDOW_DAYS - 1)
    rows = (await session.execute(USAGE_LINES, {"first": first, "last": last})).all()
    return first, last, lines_from(rows)
