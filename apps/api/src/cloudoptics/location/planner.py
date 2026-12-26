"""The region planner (PRD v2 stage 6a; ADR-035 §4): what the workspace's current AWS usage would
cost at list price in Africa (Cape Town), the Lagos Local Zone and Europe (Ireland).

**Method** (Well-Architected COST07-BP02: "Starting with the highest costs by service and usage
type, calculate the costs in other Regions"). The bill's usage lines over the last 30 days that
have data are grouped by account, service, Region and usage type, and the ``MAX_LINES`` with the
highest list cost are compared. For each one and each location:

- the line's own list cost (CUR 2.0 ``pricing_public_on_demand_cost``, ``list_cost_usd``) is
  "now"; a line without it is "couldn't price" (A1b: older bills don't carry it), never 0, and
  a sum over lines one of which lacks it is no figure (``Tally``);
- the line's product is found by its own billed list rate (list cost / quantity) among every
  product of its usage type in its own Region (EC2 hours are Linux, Windows, SQL Server, ... at
  different rates), then looked up at the location by the attributes that tell those products
  apart (operating system, licence, operation; ``estimate``). Its quantity is priced through
  every tier from the start of the month (``rates.tier_cost``), so a free first tier is never
  the rate. A rate no product has, or products that cost differently there, is "couldn't
  price", never a guess;
- prices come from the shared Price List cache (``costmap.price_source``: fetched from our own
  account, never the customer's; ADR-024 §3.2, FQ9 = a). A usage type's cached rows are read as
  all its products only when its own ref was fetched in full under the version the card reads
  (``aws_price_listed``; ``Cache``): other refs fetch fewer (review #227 item 2);
- a service the Lagos Local Zone does not offer is priced in Africa (Cape Town), where it would
  run (``catalog.availability``), and the plan counts those lines (``Plan.elsewhere``); one a
  location does not offer is "couldn't price: not offered".

Both sides are list prices (before discounts, credits and commitments), as in the price check
(ADR-024 A1). Money stays ``Decimal`` and unrounded here: the route rounds each figure once, in
the reader's currency (``fx.shown``). No latency figure is shown: AWS publishes none for these
routes (ADR-035 §4).

**Prices not cached yet.** The planner makes no AWS call. A price the cache can't answer is
"couldn't price: price not cached yet" and its ref is returned in ``wanted``; the route queues
``location.prices`` (``location.jobs``), which fetches them with ``price_source.refresh_prices``.
A ref AWS lists no product for is remembered there (``aws_price_miss``) and read here as "AWS
lists no price for this here", asked again after ``price_source.MISS_RETRY_DAYS``.

**Cost** (review #227 round 2 S4: 50 lines over 10,200 cached rows took 21.6 s, matching every
row against every line). ``Cache.index`` reads each (service, Region)'s cached rows once per
request, by bare usage type and SKU; a line then looks its products up, so the work is
O(lines + rows). The route runs ``compare`` in a worker thread after it has given its database
connection back (``db.release``).

Pure (no I/O) apart from ``usage_lines``.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal
from functools import cached_property
from typing import Any, Literal

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from cloudoptics.costmap import price_source
from cloudoptics.costmap.options.rates import (
    CouldntPrice,
    RateCard,
    RateRow,
    bare_usage_type,
    matches,
    strip_region_prefix,
    tier_cost,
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
    "no_quantity",
    "not_offered",
    "not_cached",
    "aws_lists_none",
    "unknown_product",
    "several_prices",
    "stale",
]
REASON_TEXT: dict[Reason, str] = {
    "no_list_cost": "Your older bills don't include list prices for this",
    "no_quantity": "Your bill doesn't give a usage quantity for this",
    "not_offered": "Not offered here",
    "not_cached": "Price not fetched yet",
    "aws_lists_none": "AWS lists no price for this here",
    "unknown_product": "We can't tell from your bill's price which AWS product this is",
    "several_prices": "AWS lists several prices for this and your bill doesn't say which",
    "stale": "Prices are out of date",
}


@dataclass(frozen=True)
class Line:
    """One usage type of one account in one Region, summed over the window."""

    account_id: str
    service_code: str
    region_id: str | None
    usage_type: str
    #: ``None`` unless every summed row carries a quantity.
    quantity: Decimal | None
    #: ``None`` unless every summed row carries a list cost (A1b).
    list_usd: Decimal | None

    # Each read once per line (review #227 round 2 S4: the usage type's Region prefix is a
    # regular expression).
    @cached_property
    def stripped(self) -> str:
        """The usage type without its Region prefix, in its listed case."""
        return strip_region_prefix(self.usage_type)

    @cached_property
    def bare(self) -> str:
        return self.stripped.lower()

    @cached_property
    def ref(self) -> PriceRef:
        """Its Price List ref at any location (``ref_for``)."""
        return PriceRef(service=self.service_code, filters={"usagetype__bare": self.stripped})

    @cached_property
    def family(self) -> str:
        return catalog.family_of(self.service_code, self.usage_type)


@dataclass(frozen=True)
class Estimate:
    usd: Decimal | None
    reason: Reason | None = None
    #: Where it was priced: the location, or the Lagos zone's parent Region.
    priced_in: str | None = None


@dataclass
class Tally:
    """Lines counted together and their list cost. The cost is ``None`` once any line lacks
    one: a sum that skips a line would pass for the whole (review #227 item 1)."""

    lines: int = 0
    #: Lines without a list cost on the bill.
    unlisted: int = 0
    known_usd: Decimal = Decimal(0)

    def add(self, usd: Decimal | None) -> None:
        self.lines += 1
        if usd is None:
            self.unlisted += 1
        else:
            self.known_usd += usd

    @property
    def usd(self) -> Decimal | None:
        return self.known_usd if self.lines and not self.unlisted else None


@dataclass
class Plan:
    location: str
    #: Over the priced lines only, which always carry a list cost.
    current_usd: Decimal = Decimal(0)
    estimated_usd: Decimal = Decimal(0)
    priced: int = 0
    couldnt: Tally = field(default_factory=Tally)
    #: Priced lines priced somewhere else, by where (Lagos: Africa (Cape Town), the parent
    #: Region, for what the zone doesn't offer).
    elsewhere: dict[str, int] = field(default_factory=dict)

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
    #: Lines past ``MAX_LINES`` (by list cost), and lines with no Region (global services).
    not_compared: Tally = field(default_factory=Tally)
    no_region: Tally = field(default_factory=Tally)
    #: (service, bare usage type, Region): refs the cache couldn't answer.
    wanted: set[tuple[str, str, str]] = field(default_factory=set)
    #: Each compared line's Price List unit where it runs (``Cache.unit``), in ``lines`` order.
    units: list[str | None] = field(default_factory=list)


Products = dict[str, list[RateRow]]


@dataclass(frozen=True)
class Indexed:
    """One (service, Region)'s current cached rows, read once: the version the card reads, and
    bare usage type (lower case) -> SKU -> its rows (one, or its tiers)."""

    version: str
    by_type: Mapping[str, Products]


@dataclass
class Cache:
    """What the shared price cache holds for the planner (``price_source``).

    ``listed``: ``ref_key`` -> the Price List version a ref was last fetched in full under
    (``aws_price_listed``). The cache is shared, and other refs are narrower: S5b fetches EC2
    hours for Linux only (``costmap/options/ec2_on_demand.yaml``). So the rows of a usage type
    are all its products only when its own ref (``ref_for``) was fetched under the version the
    card reads; otherwise they may be some of them (review #227 item 2)."""

    card: RateCard
    misses: Mapping[tuple[str, str, str], price_source.Miss]
    listed: Mapping[tuple[str, str, str], str]
    _index: dict[tuple[str, str], Indexed | CouldntPrice] = field(
        default_factory=dict, init=False, repr=False
    )

    def index(self, service: str, region: str) -> Indexed | CouldntPrice:
        """``service``'s cached rows in ``region`` by usage type and SKU (each row's usage type
        read once, the first time it is asked for), or why there are none to read."""
        got = self._index.get((service, region))
        if got is None:
            rows = self.card.service_rows(service, region)
            if isinstance(rows, CouldntPrice):
                got = rows
            else:
                by_type: dict[str, Products] = {}
                for row in rows:
                    usage = bare_usage_type(row.attrs.get("usagetype", ""))
                    by_type.setdefault(usage, {}).setdefault(row.sku, []).append(row)
                got = Indexed(rows[0].version, by_type)
            self._index[(service, region)] = got
        return got

    def unit(self, line: Line) -> str | None:
        """The Price List unit of ``line``'s usage type where it runs ("Hrs", "GB-Mo"), when its
        cached products there name one."""
        if line.region_id is None:
            return None
        got = self.index(line.service_code, line.region_id)
        if isinstance(got, CouldntPrice):
            return None
        units = {r.unit for rows in got.by_type.get(line.bare, {}).values() for r in rows}
        return units.pop() if len(units) == 1 else None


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


def _products(
    cache: Cache,
    line: Line,
    region: str,
    wanted: set[tuple[str, str, str]],
    retry_before: datetime | None,
) -> Products | Reason:
    """Every product (SKU -> its rows) of ``line``'s usage type in ``region``, or why the cache
    can't say. Refs to fetch are added to ``wanted``: a stale or partial answer, and a "none"
    looked for before ``retry_before``."""
    want = (line.service_code, line.stripped, region)
    key = price_source.ref_key(line.ref, region)
    got = cache.index(line.service_code, region)
    if isinstance(got, CouldntPrice) and got.reason == "stale":
        wanted.add(want)
        return "stale"
    if not isinstance(got, CouldntPrice) and cache.listed.get(key) == got.version:
        return got.by_type.get(line.bare) or "aws_lists_none"
    miss = cache.misses.get(key)
    if miss is None:
        wanted.add(want)
        return "not_cached"
    if retry_before is not None and miss.looked_at < retry_before:
        wanted.add(want)
    return "aws_lists_none" if miss.reason == "no_product" else "not_cached"


def _varying(by_sku: Mapping[str, list[RateRow]]) -> set[str]:
    """The attributes that tell one product of a usage type from another in one Region."""
    firsts = [rows[0].attrs for rows in by_sku.values()]
    keys = {k for attrs in firsts for k in attrs if k.lower() not in LOCATION_KEYS}
    return {k for k in keys if len({attrs.get(k, "") for attrs in firsts}) > 1}


def _telling(attrs: Mapping[str, str], keys: set[str]) -> dict[str, str]:
    """The attributes among ``keys`` that pick one product, as ``ref_for`` takes them."""
    out = {}
    for key in sorted(keys):
        value = attrs.get(key, "")
        if "__" not in key and value and not value.startswith("$") and value not in PLACEHOLDERS:
            out[key] = value
    return out


def _identify(home: Products, quantity: Decimal, list_usd: Decimal) -> list[RateRow]:
    """The products in the line's own Region it can be: those whose one rate is the line's
    billed list rate (list cost / quantity, within ``RATE_MATCH``), or the only product when it
    is tiered (a blended rate names no tier)."""
    if len(home) == 1:
        [rows] = home.values()
        if len(rows) > 1:
            return rows[:1]
    if quantity <= 0:
        return []
    billed = list_usd / quantity
    return [
        rows[0]
        for rows in home.values()
        if len(rows) == 1 and abs(rows[0].usd - billed) <= billed * RATE_MATCH
    ]


def estimate(
    cache: Cache,
    line: Line,
    location: str,
    wanted: set[tuple[str, str, str]],
    retry_before: datetime | None = None,
) -> Estimate:
    """The list price of ``line``'s usage at ``location``; never a guess.

    The line's product is always found by its own billed rate among every product of its usage
    type in its own Region (EC2 hours are Linux, Windows, SQL Server, ... at different rates),
    then looked up at the location by the attributes that tell those products apart in either
    place (operating system, licence, operation). When every product it can be costs the same
    there, that is the estimate; otherwise "several prices". (EC2 lists Linux, Windows'
    infrastructure-only "box" product and bring-your-own-licence Windows at one rate: they are
    one price wherever they are listed.) A product the location doesn't list can't run there
    and is left out; none listed is "AWS lists none". Refs the cache can't answer are added to
    ``wanted``."""
    if line.list_usd is None:
        return Estimate(None, "no_list_cost")
    status, _ = catalog.availability(location, line.family)
    if status == "no":
        return Estimate(None, "not_offered")
    where = catalog.CAPE_TOWN if status == "parent" else location
    if where == line.region_id:
        return Estimate(line.list_usd, priced_in=where)
    if line.quantity is None:
        return Estimate(None, "no_quantity")
    if line.region_id is None:
        return Estimate(None, "unknown_product")
    there = _products(cache, line, where, wanted, retry_before)
    if there == "aws_lists_none":
        return Estimate(None, "aws_lists_none")
    home = _products(cache, line, line.region_id, wanted, retry_before)
    if isinstance(there, str):
        return Estimate(None, there)
    if isinstance(home, str):
        return Estimate(None, "unknown_product" if home == "aws_lists_none" else home)
    hits = _identify(home, line.quantity, line.list_usd)
    if not hits:
        return Estimate(None, "unknown_product")
    keys = _varying(home) | _varying(there)
    costs: set[Decimal] = set()
    for hit in hits:
        # Its products there: the one product the attributes name (each SKU's rows share them;
        # only the tiers' ranges differ), priced through its tiers.
        telling = _telling(hit.attrs, keys)
        found = [rows for rows in there.values() if matches(rows[0].attrs, telling)]
        if not found:
            continue
        if len(found) > 1:
            return Estimate(None, "several_prices")
        costs.add(tier_cost(found[0], line.quantity, Decimal(0)))
    if not costs:
        return Estimate(None, "aws_lists_none")
    if len(costs) > 1:
        return Estimate(None, "several_prices")
    return Estimate(costs.pop(), priced_in=where)


def compare(
    lines: Sequence[Line],
    cache: Cache,
    first_day: date | None = None,
    last_day: date | None = None,
    locations: Sequence[str] = catalog.LOCATIONS,
    retry_before: datetime | None = None,
) -> Comparison:
    out = Comparison(first_day, last_day, [], {}, [])
    regional = []
    for ln in lines:
        if ln.region_id is None:
            out.no_region.add(ln.list_usd)
        else:
            regional.append(ln)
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
        out.not_compared.add(ln.list_usd)
    for location in locations:
        plan = Plan(location)
        got = [estimate(cache, ln, location, out.wanted, retry_before) for ln in out.lines]
        for ln, est in zip(out.lines, got, strict=True):
            if est.usd is None or ln.list_usd is None:
                plan.couldnt.add(ln.list_usd)
                continue
            plan.priced += 1
            plan.current_usd += ln.list_usd
            plan.estimated_usd += est.usd
            if est.priced_in is not None and est.priced_in != location:
                plan.elsewhere[est.priced_in] = plan.elsewhere.get(est.priced_in, 0) + 1
        out.estimates[location] = got
        out.plans.append(plan)
    out.units = [cache.unit(ln) for ln in out.lines]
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
