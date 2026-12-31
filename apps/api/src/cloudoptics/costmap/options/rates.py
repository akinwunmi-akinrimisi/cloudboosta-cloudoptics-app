"""The rate card: catalogue price refs resolved against cached Price List rows (ADR-024 §3.2,
plan Task 11). Pure (S40): the rows come from ``costmap/price_source.py``, which fetches them
from **our** account (FQ9 = a, X3).

**Rows.** ``rows_from_price_list`` turns ``GetProducts`` ``PriceList`` strings ("The list of
products that match your filters. The list contains both the product metadata and the price
information.",
https://docs.aws.amazon.com/aws-cost-management/latest/APIReference/API_pricing_GetProducts.html,
read 20 Dec 2026) into one row per on-demand price dimension:
``terms.OnDemand.<term>.priceDimensions.<rateCode>`` with its ``unit``,
``beginRange``/``endRange`` (kept in ``attrs`` for tiers) and ``pricePerUnit.USD``.
``version`` and ``publicationDate`` come from the product document, ``effectiveDate`` from the
term.

**Tiers.** A SKU with several on-demand price dimensions (``beginRange``/``endRange``) is
tiered; ``resolve`` refuses it with ``CouldntPrice("tiered")`` and ``tiered`` prices a quantity
at the account's monthly position, so a free first tier never becomes the rate (review #168 I1).

**Resolution.** A ref matches a row when every filter matches the row's product attributes:
``attr: value`` is an equality and ``attr__contains: value`` a substring, both case-insensitive
(the Filter docs: "TERM_MATCH is equivalent to EQUALS", matching "not case sensitive",
https://docs.aws.amazon.com/aws-cost-management/latest/APIReference/API_pricing_Filter.html, read
20 Dec 2026). ``usagetype__bare: value`` is an equality on the usage type without its Region
prefix (``EUW2-``, ``USE1-``, eu-west-1's ``EU-``; us-east-1 Lambda rows have none), so
``Fargate-GB-Hours`` never also catches ``Fargate-ARM-GB-Hours`` or ``Outposts-...`` rows (review
of 22 Dec 2026). A ref's ``by_variant`` filters join its ``filters`` once the variant is known.
Zero matching SKUs or more than one is "couldn't price" (§3.2); no default number exists
anywhere.

**Versions are never mixed.** For each (service, Region) the card keeps only the rows of the
newest version AWS published (greatest ``publication_date``, then ``version``, then
``fetched_at``: the order ``price_source.CURRENT_RATES`` reads, review #239 S1; never the run
that started last); every lookup reads that version. ``versions()`` reports it for the report's
``facts_hash``.

**Stale.** If that version was last fetched more than ``STALE_AFTER_DAYS`` before ``today``, every
lookup is ``CouldntPrice("stale", STALE_MESSAGE)``: a report never prices with old rates.

**Spot.** EC2 Spot prices are not in the Price List; ``spot_p50`` is the time-weighted median over
the last 30 days of our ``DescribeSpotPriceHistory`` points for the customer's Availability Zone
**IDs** (names differ between accounts; §3.2, T24). A ref with service ``EC2SpotHistory`` routes
there. Spot follows the same 35-day rule: if the last successful fetch for the Region
(``spot_fetched``) is older, the answer is ``CouldntPrice("stale")``, however recent the points
look (review #168 I2).
"""

from __future__ import annotations

import json
import re
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any, Literal

from cloudoptics.costmap.options.schema import PLACEHOLDERS, PriceRef

STALE_AFTER_DAYS = 35
STALE_MESSAGE = "prices are out of date; we'll try again"
SPOT_SERVICE = "EC2SpotHistory"
SPOT_WINDOW_DAYS = 30
#: Hours in a month for per_month_to_per_hour (AWS's 730-hour month on its pricing pages).
HOURS_PER_MONTH = Decimal(730)

#: Every Region's usage-type prefix (#181 review M5), read from each Region's AmazonVPC Price
#: List (https://pricing.us-east-1.amazonaws.com/offers/v1.0/aws/AmazonVPC/current/<region>/
#: index.json, 22 Dec 2026). eu-west-1's is "EU"; us-east-1 rows carry "USE1" or, for some
#: services (Lambda, ELB, EC2), none. An allow-list, so "EC2-..." is never read as a Region.
#: Local Zones carry their own: every product of the Lagos Local Zone's EC2 file
#: (af-south-1-los-1, version 20261224172308, read 25 Dec 2026) starts "LOS1-" (ADR-035). Other
#: Local Zones' prefixes are not checked, so their usage types keep them (never matched).
REGION_PREFIXES = frozenset(
    [
        "AFS1",
        "APE1",
        "APE2",
        "APN1",
        "APN2",
        "APN3",
        "APS1",
        "APS2",
        "APS3",
        "APS4",
        "APS5",
        "APS6",
        "APS7",
        "APS8",
        "APS9",
        "CAN1",
        "CAN2",
        "EU",
        "EUC1",
        "EUC2",
        "EUN1",
        "EUS1",
        "EUS2",
        "EUW2",
        "EUW3",
        "ILC1",
        "LOS1",
        "MEC1",
        "MES1",
        "MXC1",
        "SAE1",
        "SAW1",
        "UGE1",
        "UGW1",
        "USE1",
        "USE2",
        "USW1",
        "USW2",
    ]
)
_REGION_PREFIX = re.compile(r"^(?:" + "|".join(sorted(REGION_PREFIXES)) + r")-")

Reason = Literal[
    "no_sku",
    "many_skus",
    "tiered",
    "stale",
    "region_missing",
    "refresh_failed",
    "edge_location",
    "licensed_engine",
]


@dataclass(frozen=True)
class Rate:
    sku: str
    usd: Decimal
    unit: str
    version: str
    publication_date: datetime
    effective_date: datetime


@dataclass(frozen=True)
class CouldntPrice:
    reason: Reason
    detail: str


@dataclass(frozen=True)
class RateRow:
    """One cached price dimension (a row of ``aws_price_rate``)."""

    service: str
    region: str
    sku: str
    term: str
    unit: str
    usd: Decimal
    attrs: Mapping[str, str]
    version: str
    publication_date: datetime
    effective_date: datetime
    fetched_at: datetime


@dataclass(frozen=True)
class SpotPoint:
    """One cached Spot price change (a row of ``aws_spot_price``)."""

    region: str
    az_id: str
    instance_type: str
    product_description: str
    at: datetime
    usd: Decimal


def _when(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def rows_from_price_list(
    service: str, region: str, price_list: Iterable[str], fetched_at: datetime
) -> list[RateRow]:
    """``GetProducts`` ``PriceList`` strings → rows (on-demand terms only)."""
    rows: list[RateRow] = []
    for raw in price_list:
        doc: dict[str, Any] = json.loads(raw)
        product = doc["product"]
        attrs = {str(k): str(v) for k, v in product.get("attributes", {}).items()}
        attrs["productFamily"] = str(product.get("productFamily", ""))
        for term_code, term in doc.get("terms", {}).get("OnDemand", {}).items():
            for rate_code, dim in term.get("priceDimensions", {}).items():
                usd = dim.get("pricePerUnit", {}).get("USD")
                if usd is None:
                    continue
                rows.append(
                    RateRow(
                        service=service,
                        region=region,
                        sku=str(product["sku"]),
                        term=f"OnDemand/{term_code}/{rate_code}",
                        unit=str(dim.get("unit", "")),
                        usd=Decimal(str(usd)),
                        attrs={
                            **attrs,
                            "begin_range": str(dim.get("beginRange", "0")),
                            "end_range": str(dim.get("endRange", "Inf")),
                        },
                        version=str(doc["version"]),
                        publication_date=_when(str(doc["publicationDate"])),
                        effective_date=_when(str(term["effectiveDate"])),
                        fetched_at=fetched_at,
                    )
                )
    return rows


def strip_region_prefix(usage_type: str) -> str:
    """The usage type without its Region prefix, in its listed case (a ``usagetype__bare``
    filter value: sent to the Price List as ``CONTAINS``)."""
    return _REGION_PREFIX.sub("", usage_type.strip())


def bare_usage_type(usage_type: str) -> str:
    """The usage type without its Region prefix, lower case."""
    return strip_region_prefix(usage_type).lower()


#: Price List ``databaseEngine`` of an RDS DB instance per ``Engine`` as DescribeDBInstances
#: returns it (CreateDBInstance "Valid Values", read 31 Dec 2026): the open-source engines only.
#: An Aurora engine (``aurora-mysql``, ``aurora-postgresql``) is priced by the Aurora options,
#: never as an RDS DB instance (review #262 S2): an Aurora instance read as its own workload
#: (its cluster not read) is not counted under ``rds_instance``.
RDS_ENGINES: Mapping[str, str] = {
    "mysql": "MySQL",
    "postgres": "PostgreSQL",
    "mariadb": "MariaDB",
}
#: Oracle, SQL Server and Db2 are priced by licence model and edition, and RDS Custom
#: (``custom-oracle-*``, ``custom-sqlserver-*``) is its own product: not priced yet, with its own
#: reason (review #262 N6).
LICENSED_ENGINES = ("oracle-", "sqlserver-", "db2-", "custom-")
LICENSED = "Oracle, SQL Server, Db2 and RDS Custom are priced by licence and edition"
#: Why a CloudFront price can't be picked: AWS charges by the edge location that served the
#: viewer, and the customer's Region doesn't say which (ADR-024 §3.3).
EDGE_LOCATION = "CloudFront is charged by where the viewers are served from, which isn't read yet"


def rds_engine(engine: object) -> str | CouldntPrice:
    """The ``$db_engine`` value of an RDS DB instance's ``Engine`` as read, or why it isn't
    priced: a licensed engine (``licensed_engine``), an Aurora engine, another engine or none
    read (``no_sku``: no RDS DB instance product is picked for it)."""
    name = engine.strip().lower() if isinstance(engine, str) else ""
    if name in RDS_ENGINES:
        return RDS_ENGINES[name]
    if name.startswith(LICENSED_ENGINES):
        return CouldntPrice("licensed_engine", f"AmazonRDS: {LICENSED}")
    if name.startswith("aurora"):
        return CouldntPrice("no_sku", "AmazonRDS: an Aurora engine is priced by the Aurora options")
    return CouldntPrice("no_sku", "AmazonRDS: the engine is needed to pick a price")


def concrete(
    ref: PriceRef, variant: str | None, context: Mapping[str, str] | None
) -> PriceRef | CouldntPrice:
    """Fill the placeholders of a ref: ``$variant`` from ``variant``, the others from
    ``context``, and add the variant's ``by_variant`` filters. A placeholder left empty, or a
    variant the ref has no filters for, is not guessed: the ref couldn't be priced. An edge
    location is never filled from the Region: ``edge_location``."""
    values = dict(context or {})
    if variant is not None:
        values["$variant"] = variant
    filters: dict[str, str] = {}
    for key, value in ref.filters.items():
        if value in PLACEHOLDERS:
            if value == "$edge_location" and not values.get(value):
                return CouldntPrice("edge_location", f"{ref.service}: {EDGE_LOCATION}")
            if not values.get(value):
                return CouldntPrice("no_sku", f"{ref.service}: {value} is needed to pick a price")
            filters[key] = values[value]
        else:
            filters[key] = value
    if ref.by_variant:
        if variant is None or variant not in ref.by_variant:
            return CouldntPrice("no_sku", f"{ref.service}: a variant is needed to pick a price")
        filters.update(ref.by_variant[variant])
    return PriceRef(service=ref.service, filters=filters, unit_convert=ref.unit_convert)


def matches(attrs: Mapping[str, str], filters: Mapping[str, str]) -> bool:
    """Every filter against the row's attributes; attribute names and values case-insensitive
    (the Filter docs), the usage type's Region prefix read in its listed case."""
    original = {k.lower(): v for k, v in attrs.items()}
    lowered = {k: v.lower() for k, v in original.items()}
    for key, value in filters.items():
        if key.endswith("__contains"):
            have = lowered.get(key.removesuffix("__contains").lower())
            if have is None or value.lower() not in have:
                return False
        elif key.endswith("__bare"):
            listed = original.get(key.removesuffix("__bare").lower())
            if listed is None or bare_usage_type(listed) != value.lower():
                return False
        elif lowered.get(key.lower()) != value.lower():
            return False
    return True


def _convert(usd: Decimal, unit_convert: str) -> Decimal:
    if unit_convert == "per_hour_to_per_second":
        return usd / 3600
    if unit_convert == "per_month_to_per_hour":
        return usd / HOURS_PER_MONTH
    if unit_convert == "per_million":
        return usd * 1_000_000
    return usd


def _range(value: str) -> Decimal | None:
    if value.lower() in ("inf", ""):
        return None
    try:
        return Decimal(value)
    except InvalidOperation:
        return None


def tier_cost(
    rows: Sequence[RateRow], quantity: Decimal, position: Decimal, unit_convert: str = ""
) -> Decimal:
    """The cost of ``quantity`` units added at monthly ``position`` across one SKU's price
    dimensions (its tiers by ``beginRange`` / ``endRange``; one row is one tier from 0)."""
    start, end = position, position + quantity
    cost = Decimal(0)
    for row in rows:
        lo = _range(row.attrs.get("begin_range", "0")) or Decimal(0)
        hi = _range(row.attrs.get("end_range", "Inf"))
        overlap = (end if hi is None else min(end, hi)) - max(start, lo)
        if overlap > 0:
            cost += overlap * _convert(row.usd, unit_convert)
    return cost


def _median_weighted(segments: list[tuple[Decimal, float]]) -> Decimal:
    ordered = sorted(segments, key=lambda s: s[0])
    total = sum(w for _, w in ordered)
    running = 0.0
    for price, weight in ordered:
        running += weight
        if running >= total / 2:
            return price
    return ordered[-1][0]


@dataclass
class RateCard:
    """The rates one report prices with. Build it with ``price_source.load_rate_card``."""

    rows: Sequence[RateRow]
    spot: Sequence[SpotPoint]
    today: date
    #: (service, Region) pairs whose latest refresh failed and that have no cached rows.
    failed: frozenset[tuple[str, str]] | set[tuple[str, str]] = frozenset()
    #: Region -> the last successful Spot history fetch (``aws_spot_fetch``). A Region with no
    #: entry has never been fetched; one older than ``STALE_AFTER_DAYS`` is stale.
    spot_fetched: Mapping[str, datetime] = field(default_factory=dict)
    _current: dict[tuple[str, str], list[RateRow]] = field(init=False, repr=False)

    def __post_init__(self) -> None:
        by_version: dict[tuple[str, str], dict[str, list[RateRow]]] = defaultdict(
            lambda: defaultdict(list)
        )
        for row in self.rows:
            by_version[(row.service, row.region)][row.version].append(row)
        self._current = {}
        for key, versions in by_version.items():
            newest = max(
                versions,
                key=lambda v: (
                    max(r.publication_date for r in versions[v]),
                    v,
                    max(r.fetched_at for r in versions[v]),
                ),
            )
            self._current[key] = sorted(versions[newest], key=lambda r: (r.sku, r.term))

    def versions(self) -> dict[str, dict[str, str]]:
        out: dict[str, dict[str, str]] = defaultdict(dict)
        for (service, region), rows in sorted(self._current.items()):
            out[service][region] = rows[0].version
        return dict(out)

    def _rows(self, ref: PriceRef, region: str) -> list[RateRow] | CouldntPrice:
        rows = self._current.get((ref.service, region))
        if not rows:
            if (ref.service, region) in self.failed:
                return CouldntPrice("refresh_failed", f"{ref.service} prices for {region}")
            return CouldntPrice("region_missing", f"no {ref.service} prices for {region}")
        fetched = max(r.fetched_at for r in rows)
        # A UTC day, as ``today`` is: the database hands ``fetched_at`` over in its session's zone.
        if fetched.astimezone(UTC).date() < self.today - timedelta(days=STALE_AFTER_DAYS):
            return CouldntPrice("stale", STALE_MESSAGE)
        return rows

    def _one_sku(
        self, ref: PriceRef, region: str, variant: str | None, context: Mapping[str, str] | None
    ) -> list[RateRow] | CouldntPrice:
        filled = concrete(ref, variant, context)
        if isinstance(filled, CouldntPrice):
            return filled
        rows = self._rows(filled, region)
        if isinstance(rows, CouldntPrice):
            return rows
        hits = [r for r in rows if matches(r.attrs, filled.filters)]
        skus = sorted({r.sku for r in hits})
        if not skus:
            return CouldntPrice("no_sku", f"no {ref.service} SKU in {region} matches")
        if len(skus) > 1:
            return CouldntPrice("many_skus", f"{len(skus)} {ref.service} SKUs in {region} match")
        return sorted(hits, key=lambda r: _range(r.attrs.get("begin_range", "0")) or Decimal(0))

    def service_rows(self, service: str, region: str) -> list[RateRow] | CouldntPrice:
        """Every current row of one service and Region (the newest complete fetch), or why
        there are none to read (stale, missing, refresh failed): the price check matches a bill
        line's usage type against them (plan Task 14)."""
        return self._rows(PriceRef(service=service, filters={}), region)

    def sku_rows(
        self,
        ref: PriceRef,
        region: str,
        variant: str | None = None,
        context: Mapping[str, str] | None = None,
    ) -> list[RateRow] | CouldntPrice:
        """The price dimensions of the one SKU the ref names (one row, or its tiers by
        ``beginRange``), for a caller that needs the tiers themselves (the list rate of a tiered
        SKU, plan Task 14). The same rules as ``resolve``: zero or several SKUs, a stale or
        missing Region, is "couldn't price"."""
        return self._one_sku(ref, region, variant, context)

    def resolve(
        self,
        ref: PriceRef,
        region: str,
        variant: str | None,
        context: Mapping[str, str] | None = None,
    ) -> Rate | CouldntPrice:
        """The unit rate of the one SKU the ref names. A SKU with more than one price dimension
        is tiered: ``CouldntPrice("tiered")``, and the caller prices it with ``tiered`` at the
        account's monthly position. One tier is never the rate, least of all a free first tier
        (``"0.0000000000"`` from ``beginRange`` 0), which would price usage at zero."""
        if ref.service == SPOT_SERVICE:
            return self._spot_rate(ref, region, variant, context)
        hits = self._one_sku(ref, region, variant, context)
        if isinstance(hits, CouldntPrice):
            return hits
        if len(hits) > 1:
            return CouldntPrice(
                "tiered", f"{ref.service} {hits[0].sku} has {len(hits)} tiers; use tiered()"
            )
        first = hits[0]
        return Rate(
            sku=first.sku,
            usd=_convert(first.usd, ref.unit_convert),
            unit=first.unit,
            version=first.version,
            publication_date=first.publication_date,
            effective_date=first.effective_date,
        )

    def tiered(
        self,
        ref: PriceRef,
        region: str,
        quantity: Decimal,
        position: Decimal,
        variant: str | None = None,
        context: Mapping[str, str] | None = None,
    ) -> Decimal | CouldntPrice:
        """The cost of ``quantity`` units added at the account's monthly ``position`` (units
        already used this month), across the SKU's tiers (§3.2: Lambda tiers per architecture,
        Region and account)."""
        hits = self._one_sku(ref, region, variant, context)
        if isinstance(hits, CouldntPrice):
            return hits
        return tier_cost(hits, quantity, position, ref.unit_convert)

    def spot_p50(
        self,
        region: str,
        az_ids: Sequence[str],
        instance_type: str,
        product_description: str = "Linux/UNIX",
    ) -> Decimal | CouldntPrice:
        fetched = self.spot_fetched.get(region)
        if fetched is None:
            return CouldntPrice("region_missing", f"no Spot history fetched for {region}")
        if fetched.astimezone(UTC).date() < self.today - timedelta(days=STALE_AFTER_DAYS):
            return CouldntPrice("stale", STALE_MESSAGE)
        end = datetime.combine(self.today, datetime.min.time(), UTC)
        start = end - timedelta(days=SPOT_WINDOW_DAYS)
        segments: list[tuple[Decimal, float]] = []
        for az in sorted(set(az_ids)):
            points = sorted(
                (
                    p
                    for p in self.spot
                    if p.region == region
                    and p.az_id == az
                    and p.instance_type == instance_type
                    and p.product_description.lower() == product_description.lower()
                    and p.at < end
                ),
                key=lambda p: p.at,
            )
            before = [p for p in points if p.at <= start]
            inside = [p for p in points if p.at > start]
            timeline = ([before[-1]] if before else []) + inside
            az_segments: list[tuple[Decimal, float]] = []
            for i, point in enumerate(timeline):
                seg_start = max(point.at, start)
                seg_end = timeline[i + 1].at if i + 1 < len(timeline) else end
                seconds = (seg_end - seg_start).total_seconds()
                if seconds > 0:
                    az_segments.append((point.usd, seconds))
            total = sum(w for _, w in az_segments)
            # Each AZ weighs the same whatever share of the window its history covers.
            segments += [(price, weight / total) for price, weight in az_segments if total]
        if not segments:
            return CouldntPrice(
                "no_sku", f"no Spot history for {instance_type} in {region} {list(az_ids)}"
            )
        return _median_weighted(segments)

    def _spot_rate(
        self, ref: PriceRef, region: str, variant: str | None, context: Mapping[str, str] | None
    ) -> Rate | CouldntPrice:
        filled = concrete(ref, variant, context)
        if isinstance(filled, CouldntPrice):
            return filled
        az_ids = [a for a in (context or {}).get("az_ids", "").split(",") if a]
        if not az_ids:
            return CouldntPrice("no_sku", "Spot needs the workload's Availability Zone IDs")
        itype = filled.filters.get("instanceType", "")
        desc = filled.filters.get("productDescription", "Linux/UNIX")
        p50 = self.spot_p50(region, az_ids, itype, desc)
        if isinstance(p50, CouldntPrice):
            return p50
        when = datetime.combine(self.today, datetime.min.time(), UTC)
        return Rate(
            sku=f"spot:{itype}",
            usd=_convert(p50, ref.unit_convert),
            unit="Hrs",
            version=f"spot-p50-{self.today.isoformat()}",
            publication_date=when,
            effective_date=when,
        )
