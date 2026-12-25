"""The data-location map (PRD v2 LOC AC2; ADR-035 §3): each workspace's storage, databases, logs,
streams and recovery copies by AWS Region and country, from its bill only.

**Source.** The bill lines the app already holds (``cost_daily``, one row per day, account,
service, Region and usage type) over the last 30 days that have data, and the resources the bill
names for them (``cost_resource_daily``). No AWS call is made. A row is one service in one Region
of one account; it says which days, how many bill rows and which usage types it was read from,
so it can be traced back to the bill. Usage lines only (``charge_category = 'Usage'``): a tax,
credit or fee line stores nothing (review #227 item 3). Rows come in the groups of
``catalog.GROUPS``.

**Couldn't tell.** A line with no Region, ``global``, or a Region AWS's lists (``places``) don't
name has no country: its row says "couldn't tell", never inside or outside (PRD principle 4).
Each row's ``flag`` says where in neutral words ("In Nigeria", "Outside Nigeria and Kenya";
``places.flag``), never whether a rule is met.
``resources`` is ``None`` when the bill names no resource for the row's lines (the export does
not carry resource ids for them), never 0.

Read in the caller's tenant-scoped transaction (RLS limits every query to the workspace).
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any, Literal

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from cloudoptics.location import catalog, places

WINDOW_DAYS = 30
#: Resource ids listed per row (the count is always whole).
MAX_RESOURCE_IDS = 20
MAX_USAGE_TYPES = 5

LAST_DAY = text("SELECT max(usage_date) FROM cost_daily WHERE provider = 'aws'")
# Every service that can hold data, and EC2's EBS lines; the fold (``catalog.store_of``) decides.
STORE_LINES = text(
    "SELECT provider_account_id AS account_id, service_code, region_id, usage_type, "
    "count(*) AS n, min(usage_date) AS first, max(usage_date) AS last FROM cost_daily "
    "WHERE provider = 'aws' AND charge_category = 'Usage' "
    "AND usage_date BETWEEN :first AND :last "
    "AND (service_code = ANY(CAST(:stores AS text[])) "
    "OR (service_code = 'AmazonEC2' AND usage_type LIKE '%EBS:%')) "
    "GROUP BY provider_account_id, service_code, region_id, usage_type"
)
STORE_RESOURCES = text(
    "SELECT DISTINCT provider_account_id AS account_id, service_code, region_id, usage_type, "
    "resource_id FROM cost_resource_daily "
    "WHERE provider = 'aws' AND usage_date BETWEEN :first AND :last "
    "AND (service_code = ANY(CAST(:stores AS text[])) "
    "OR (service_code = 'AmazonEC2' AND usage_type LIKE '%EBS:%'))"
)

Where = Literal["inside", "outside", "couldnt_tell"]


@dataclass
class Row:
    account_id: str
    service: str
    kind: catalog.StoreKind
    group: catalog.Group
    region_id: str | None
    place: places.Place | None
    first_day: date
    last_day: date
    bill_rows: int = 0
    usage_types: set[str] = field(default_factory=set)
    resource_ids: set[str] = field(default_factory=set)

    @property
    def where(self) -> Where:
        inside = places.in_scope(self.place)
        return "couldnt_tell" if inside is None else ("inside" if inside else "outside")

    @property
    def flag(self) -> str:
        return places.flag(self.place)


@dataclass(frozen=True)
class DataMap:
    first_day: date | None
    last_day: date | None
    rows: list[Row]


def _region(value: str | None) -> str | None:
    value = (value or "").strip()
    return None if not value or value.lower() == "global" else value


def fold(lines: Sequence[Any], resources: Sequence[Any]) -> list[Row]:
    """One row per (account, stored-data service, Region). Lines of other services are left
    out; resources join the row of their own line."""
    rows: dict[tuple[str, str, str | None], Row] = {}
    for ln in lines:
        store = catalog.store_of(ln.service_code, ln.usage_type)
        if store is None:
            continue
        region = _region(ln.region_id)
        key = (str(ln.account_id).strip(), store.name, region)
        row = rows.get(key)
        if row is None:
            row = rows[key] = Row(
                key[0], store.name, store.kind, store.group, region, places.place(region),
                ln.first, ln.last,
            )  # fmt: skip
        row.first_day = min(row.first_day, ln.first)
        row.last_day = max(row.last_day, ln.last)
        row.bill_rows += int(ln.n)
        if ln.usage_type:
            row.usage_types.add(str(ln.usage_type))
    for res in resources:
        store = catalog.store_of(res.service_code, res.usage_type)
        if store is None or not res.resource_id:
            continue
        key = (str(res.account_id).strip(), store.name, _region(res.region_id))
        if key in rows:
            rows[key].resource_ids.add(str(res.resource_id))
    order: dict[Where, int] = {"outside": 0, "couldnt_tell": 1, "inside": 2}
    return sorted(
        rows.values(),
        key=lambda r: (order[r.where], r.service, r.region_id or "~", r.account_id),
    )


async def data_map(session: AsyncSession) -> DataMap:
    last = (await session.execute(LAST_DAY)).scalar_one_or_none()
    if last is None:
        return DataMap(None, None, [])
    first = last - timedelta(days=WINDOW_DAYS - 1)
    params = {"first": first, "last": last, "stores": sorted(catalog.STORE_CODES)}
    lines = list((await session.execute(STORE_LINES, params)).all())
    resources = list((await session.execute(STORE_RESOURCES, params)).all())
    return DataMap(first, last, fold(lines, resources))
