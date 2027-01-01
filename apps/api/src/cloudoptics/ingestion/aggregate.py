"""Daily aggregates for ``cost_daily`` (docs/11b §2.6, PRD FR-ING-08).

Grain: day x account x service x region x usage type x charge category x tag set. Batches
are aggregated as they stream in and merged, so a period never has to fit in memory.

Usage cost per resource and day (``cost_resource_daily``) is kept alongside, for the
before and after comparison of realised savings (PRD US-5.2). Each row also keeps its list
cost (Σ ``ListCost``, null unless every line has one: a partial sum would pass for the
whole) and the parts of its effective cost a Savings Plan and an RI covered (Σ
``EffectiveCost`` by ``CommitmentDiscountType``, kept apart because they carry over to
different targets): ADR-024 A1 and X9, for the price check, the gate and the commitment
utilisation check.

AWS split cost allocation rows (a non-empty ``split_line_item_parent_resource_id``) are extra
rows: the shared resource's own row keeps its cost (split-cost-allocation-data.html, read
16 Dec 2026). They are kept out of both aggregates above, so turning split data on changes no
total, and are collected per day for ``cost_split_daily`` (``split_rows``).
"""

from __future__ import annotations

import hashlib
import json
import re
from collections import defaultdict
from dataclasses import dataclass, field, replace
from datetime import date
from decimal import Decimal
from typing import Any, Literal

import pyarrow as pa
import pyarrow.compute as pc

KEY_COLUMNS = (
    "ChargeDate",
    "SubAccountId",
    "x_ServiceCode",
    "ServiceName",
    "ServiceCategory",
    "RegionId",
    "x_UsageType",
    "ChargeCategory",
    "_tag_hash",
    "x_CommitmentKind",
)
#: Only real AWS account IDs from the bills become accounts (scanned, assumed into).
ACCOUNT_ID = re.compile(r"[0-9]{12}")
SUM_COLUMNS = ("BilledCost", "EffectiveCost", "x_NetCost", "ListCost", "ConsumedQuantity")
_KIND = KEY_COLUMNS.index("x_CommitmentKind")

# Usage cost per resource, day and usage type: read by the billing-only rules (R6b, R10)
# and by verification's before/after comparison (realised savings).
RESOURCE_KEY_COLUMNS = (
    "ChargeDate",
    "SubAccountId",
    "x_ServiceCode",
    "RegionId",
    "x_UsageType",
    "ResourceId",
    "_tag_hash",
)


@dataclass(frozen=True)
class DailyCost:
    usage_date: date
    account_id: str
    service_code: str
    service_name: str
    service_category: str
    region_id: str | None
    usage_type: str | None
    charge_category: str
    tag_set_hash: bytes | None
    billed_cost: Decimal
    effective_cost: Decimal
    net_cost: Decimal
    list_cost: Decimal | None
    usage_quantity: Decimal | None


@dataclass(frozen=True)
class ResourceDailyCost:
    usage_date: date
    account_id: str
    service_code: str
    region_id: str | None
    usage_type: str
    resource_id: str
    tag_set_hash: bytes | None
    effective_cost: Decimal
    usage_quantity: Decimal
    # ADR-024 A1: Σ ListCost (CUR 2.0 pricing_public_on_demand_cost); None unless every line
    # of the group has one (review I2).
    list_cost: Decimal | None = None
    # ADR-024 X9: Σ EffectiveCost of the lines a Savings Plan covered, and of those an RI
    # covered (CommitmentDiscountType "Savings Plan" / "Reservation").
    sp_effective: Decimal = Decimal(0)
    ri_effective: Decimal = Decimal(0)
    # CUR 2.0 capacity reservation status and type of the group's lines (R22, review of #235
    # B2): the distinct values, sorted and comma-separated; None unless every line has one
    # (an export without capacity reservation data, or a line AWS leaves empty).
    capacity_reservation_status: str | None = None
    capacity_reservation_type: str | None = None


#: The capacity reservation columns kept per resource row, in ``ResourceDailyCost`` order.
CAPACITY_RESERVATION_COLUMNS = ("x_CapacityReservationStatus", "x_CapacityReservationType")


# Usage cost per split row and day: who used part of a shared resource (cost map stage 3).
SPLIT_KEY_COLUMNS = (
    "ChargeDate",
    "SubAccountId",
    "RegionId",
    "x_SplitParentResourceId",
    "ResourceId",
    "x_ServiceCode",
    "x_UsageType",
    "_tag_hash",
)
SplitKind = Literal["container", "networking", "other"]


@dataclass(frozen=True)
class SplitDailyCost:
    usage_date: date
    account_id: str
    region_id: str | None
    kind: SplitKind
    parent_resource_id: str
    resource_id: str
    service_code: str
    usage_type: str
    tag_set_hash: bytes | None
    split_cost: Decimal
    unused_cost: Decimal


def split_kind(parent_resource_id: str, service_code: str, usage_type: str = "") -> SplitKind:
    """Which AWS split a split row belongs to.

    ``networking``: the parent is a NAT gateway ARN, or a peering connection or instance with
    EC2/VPC data transfer or NAT gateway usage (networking flexible cost allocation).
    ``container``: ECS tasks and EKS pods (the parent is the EC2 instance).
    ``other``: anything else (S3 prefixes, PCS); stored, not used by the map yet.
    """
    if ":natgateway/" in parent_resource_id:
        return "networking"
    if (
        parent_resource_id.startswith(("pcx-", "i-"))
        and service_code in ("AmazonEC2", "AmazonVPC")
        and ("DataTransfer" in usage_type or "NatGateway" in usage_type)
    ):
        return "networking"
    if service_code in ("AmazonECS", "AmazonEKS"):
        return "container"
    return "other"


@dataclass
class _Sums:
    billed: float = 0.0
    effective: float = 0.0
    net: float = 0.0
    list_cost: float | None = None
    quantity: float | None = None

    def add(self, other: _Sums) -> None:
        self.billed += other.billed
        self.effective += other.effective
        self.net += other.net
        if other.list_cost is not None:
            self.list_cost = (self.list_cost or 0.0) + other.list_cost
        if other.quantity is not None:
            self.quantity = (self.quantity or 0.0) + other.quantity


def none_first(*values: Any) -> tuple[Any, ...]:
    """A sort key over ``values`` that puts None before every other value, at each position.

    Python cannot order None against a str, a date or bytes (``TypeError``), and any text key
    from the bill can be None: ``focus._text`` reads CUR's "" ("not applicable") as null. One
    line could stop the whole load: a Usage line with a resource ID and no usage type, on a
    resource with another usage type that day (DEP-TRIAGE-2 finding b, CUR-ROBUST).

    Each value is preceded by whether it is set: ``(False, None)`` sorts before ``(True, v)``,
    and two Nones are equal (never compared with ``<``). Values that are never None keep the
    order they had. Flat, one tuple per row: a sort of 400,000 resource rows takes about a
    quarter longer than with the plain key (a tuple of pairs took more than twice as long)."""
    key: list[Any] = []
    for value in values:
        key.append(value is not None)
        key.append(value)
    return tuple(key)


def tag_hash(tags: list[tuple[str, str]] | None) -> tuple[bytes | None, dict[str, str]]:
    """SHA-256 of the sorted tag pairs; ``None`` for untagged rows.

    AWS writes a key only when it has a value (resource_tags, CUR 2.0 data dictionary, read
    1 Jan 2027), so keys are unique. A map that repeats a key with a null value would have
    compared None with a str; sorted None first, the last value (a real one) is kept."""
    if not tags:
        return None, {}
    pairs = dict(sorted(tags, key=lambda kv: none_first(*kv)))
    canonical = json.dumps(pairs, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).digest(), pairs


def _money(value: float) -> Decimal:
    return Decimal(f"{value:.6f}")


def _zero(column: Any) -> Any:
    """True where the amount is 0 or missing."""
    filled: Any = pc.fill_null(column, pa.scalar(0.0))
    zero: Any = pc.equal(filled, pa.scalar(0.0))
    return pc.fill_null(zero, pa.scalar(True))


@dataclass
class DailyAggregator:
    tag_sets: dict[bytes, dict[str, str]] = field(default_factory=dict)
    accounts: dict[str, str | None] = field(default_factory=dict)
    _sums: dict[tuple[Any, ...], _Sums] = field(default_factory=dict)
    # [effective, quantity, list, list line count, SP-covered, RI-covered, line count]
    _resource_sums: dict[tuple[Any, ...], list[float]] = field(default_factory=dict)
    # Per CAPACITY_RESERVATION_COLUMNS: (lines with a value, the distinct values)
    _resource_cr: dict[tuple[Any, ...], list[tuple[int, set[str]]]] = field(default_factory=dict)
    _split_sums: dict[tuple[Any, ...], list[float]] = field(default_factory=dict)

    def update(self, focus: pa.Table) -> None:
        hashes: list[bytes | None] = []
        for tags in focus["Tags"].to_pylist():
            digest, pairs = tag_hash(tags)
            if digest is not None:
                self.tag_sets.setdefault(digest, pairs)
            hashes.append(digest)
        table = focus.append_column("_tag_hash", pa.array(hashes, pa.binary()))
        parent: Any = table["x_SplitParentResourceId"]
        is_split: Any = pc.fill_null(pc.not_equal(parent, pa.scalar("")), pa.scalar(False))
        if pc.any(is_split).as_py():
            self._update_splits(table.filter(is_split))
            # Only a split row with no cost of its own (AWS writes UnblendedCost 0: the parent
            # keeps the cost) leaves the totals. One that carries cost is a charge and stays,
            # so nothing billed is dropped (review of #148).
            costless: Any = pc.and_(_zero(table["EffectiveCost"]), _zero(table["BilledCost"]))
            table = table.filter(pc.invert(pc.and_(is_split, costless)))

        for acct, name in zip(
            table["SubAccountId"].to_pylist(), table["SubAccountName"].to_pylist(), strict=True
        ):
            if acct and ACCOUNT_ID.fullmatch(acct) and (name or acct not in self.accounts):
                self.accounts[acct] = name

        grouped = table.group_by(list(KEY_COLUMNS), use_threads=False).aggregate(
            [(c, "sum") for c in SUM_COLUMNS]
            + [("ListCost", "count"), ("ConsumedQuantity", "count")]
        )
        columns = [grouped[c].to_pylist() for c in KEY_COLUMNS]
        billed, effective, net, list_cost, quantity = (
            grouped[f"{c}_sum"].to_pylist() for c in SUM_COLUMNS
        )
        list_n = grouped["ListCost_count"].to_pylist()
        quantity_n = grouped["ConsumedQuantity_count"].to_pylist()
        for i, key in enumerate(zip(*columns, strict=True)):
            sums = _Sums(
                billed[i] or 0.0,
                effective[i] or 0.0,
                net[i] or 0.0,
                list_cost[i] if list_n[i] else None,
                quantity[i] if quantity_n[i] else None,
            )
            if key in self._sums:
                self._sums[key].add(sums)
            else:
                self._sums[key] = sums
        self._update_resources(table)

    def _update_resources(self, table: pa.Table) -> None:
        no: Any = pa.scalar(False)
        named: Any = pc.not_equal(table["ResourceId"], pa.scalar(""))
        account: Any = pc.is_valid(table["SubAccountId"])
        wanted = pc.and_(
            pc.and_(pc.fill_null(named, no), account),
            pc.equal(table["ChargeCategory"], pa.scalar("Usage")),
        )
        rows = table.filter(wanted)
        if rows.num_rows == 0:
            return
        effective: Any = pc.fill_null(rows["EffectiveCost"], pa.scalar(0.0))
        kind: Any = rows["CommitmentDiscountType"]
        for name, value in (("x_SpEffective", "Savings Plan"), ("x_RiEffective", "Reservation")):
            covered: Any = pc.fill_null(pc.equal(kind, pa.scalar(value)), pa.scalar(False))
            rows = rows.append_column(name, pc.if_else(covered, effective, pa.scalar(0.0)))
        grouped = rows.group_by(list(RESOURCE_KEY_COLUMNS), use_threads=False).aggregate(
            [
                ("EffectiveCost", "sum"),
                ("ConsumedQuantity", "sum"),
                ("ListCost", "sum"),
                ("ListCost", "count"),
                ("x_SpEffective", "sum"),
                ("x_RiEffective", "sum"),
                ("ChargeCategory", "count"),  # every line: the filter above made it "Usage"
                *((c, "count") for c in CAPACITY_RESERVATION_COLUMNS),  # lines with a value
                *((c, "distinct") for c in CAPACITY_RESERVATION_COLUMNS),
            ]
        )
        columns = [grouped[c].to_pylist() for c in RESOURCE_KEY_COLUMNS]
        cost = grouped["EffectiveCost_sum"].to_pylist()
        quantity = grouped["ConsumedQuantity_sum"].to_pylist()
        list_cost = grouped["ListCost_sum"].to_pylist()
        list_n = grouped["ListCost_count"].to_pylist()
        sp = grouped["x_SpEffective_sum"].to_pylist()
        ri = grouped["x_RiEffective_sum"].to_pylist()
        lines = grouped["ChargeCategory_count"].to_pylist()
        cr: list[tuple[list[Any], list[Any]]] = [
            (grouped[f"{c}_count"].to_pylist(), grouped[f"{c}_distinct"].to_pylist())
            for c in CAPACITY_RESERVATION_COLUMNS
        ]
        for i, key in enumerate(zip(*columns, strict=True)):
            if any(n[i] for n, _ in cr):
                seen = self._resource_cr.setdefault(key, [(0, set()), (0, set())])
                for j, (n, values) in enumerate(cr):
                    seen[j] = (seen[j][0] + n[i], seen[j][1] | set(values[i]))
            sums = self._resource_sums.setdefault(key, [0.0] * 7)
            sums[0] += cost[i] or 0.0
            sums[1] += quantity[i] or 0.0
            sums[2] += list_cost[i] or 0.0
            sums[3] += list_n[i] or 0
            sums[4] += sp[i] or 0.0
            sums[5] += ri[i] or 0.0
            sums[6] += lines[i] or 0

    def _update_splits(self, rows: pa.Table) -> None:
        if rows.num_rows == 0:
            return
        grouped = rows.group_by(list(SPLIT_KEY_COLUMNS), use_threads=False).aggregate(
            [("x_SplitCost", "sum"), ("x_SplitUnusedCost", "sum")]
        )
        columns = [grouped[c].to_pylist() for c in SPLIT_KEY_COLUMNS]
        split = grouped["x_SplitCost_sum"].to_pylist()
        unused = grouped["x_SplitUnusedCost_sum"].to_pylist()
        for i, key in enumerate(zip(*columns, strict=True)):
            sums = self._split_sums.setdefault(key, [0.0, 0.0])
            sums[0] += split[i] or 0.0
            sums[1] += unused[i] or 0.0

    def split_rows(self) -> list[SplitDailyCost]:
        rows = [
            SplitDailyCost(
                usage_date=key[0],
                account_id=key[1] or "",
                region_id=key[2],
                kind=split_kind(key[3], key[5] or "", key[6] or ""),
                parent_resource_id=key[3],
                resource_id=key[4] or "",
                service_code=key[5] or "Unknown",
                usage_type=key[6] or "",
                tag_set_hash=key[7],
                split_cost=_money(split),
                unused_cost=_money(unused),
            )
            for key, (split, unused) in self._split_sums.items()
            if key[1] and ACCOUNT_ID.fullmatch(key[1])
        ]
        rows.sort(
            key=lambda r: none_first(
                r.usage_date,
                r.account_id,
                r.parent_resource_id,
                r.resource_id,
                r.usage_type,
                r.tag_set_hash or b"",
            )
        )
        return rows

    def _capacity_reservation(self, key: tuple[Any, ...], lines: float) -> list[str | None]:
        """Each capacity reservation column's values, or None unless every line had one."""
        seen = self._resource_cr.get(key)
        if seen is None:
            return [None, None]
        return [",".join(sorted(v)) if n == lines else None for n, v in seen]

    def resource_rows(self) -> list[ResourceDailyCost]:
        """Sorted by day, account, resource and usage type, None first (``none_first``).

        A Usage line with no usage type keeps its own row, with usage type "" (what CUR wrote;
        ``cost_resource_daily.usage_type`` is NOT NULL, as split rows store it), so its cost is
        neither dropped nor added to another usage type's row."""
        keyed = sorted(
            self._resource_sums.items(),
            key=lambda item: none_first(item[0][0], item[0][1], item[0][5], item[0][4]),
        )
        return [
            ResourceDailyCost(
                usage_date=key[0],
                account_id=key[1],
                service_code=key[2],
                region_id=key[3],
                usage_type=key[4] or "",
                resource_id=key[5],
                tag_set_hash=key[6],
                effective_cost=_money(cost),
                usage_quantity=_money(quantity),
                list_cost=_money(list_cost) if list_n == lines else None,
                sp_effective=_money(sp),
                ri_effective=_money(ri),
                capacity_reservation_status=self._capacity_reservation(key, lines)[0],
                capacity_reservation_type=self._capacity_reservation(key, lines)[1],
            )
            for key, (cost, quantity, list_cost, list_n, sp, ri, lines) in keyed
        ]

    def _amortise_commitment_fees(self) -> dict[tuple[Any, ...], _Sums]:
        """The sums with each day's used commitment taken off that day's recurring fees.

        Used when the export lacks commitment columns (see ``focus``): covered usage already
        carries its effective cost, so the fee keeps only the unused part. The fees are
        amortised into copies, so ``finish()`` can be called again (MAP-RELOAD item 4: in place,
        a second call took the used part off again and zeroed the unused fee).
        """
        used: dict[tuple[date, str], float] = defaultdict(float)
        fees: dict[tuple[date, str], list[tuple[Any, ...]]] = defaultdict(list)
        for key, sums in self._sums.items():
            kind = key[_KIND]
            if kind in ("sp_used", "ri_used"):
                used[(key[0], kind[:2])] += sums.effective
            elif kind in ("sp_fee", "ri_fee"):
                fees[(key[0], kind[:2])].append(key)
        out = dict(self._sums)
        for slot, fee_keys in fees.items():
            total_fee = sum(self._sums[k].effective for k in fee_keys)
            take = min(used.get(slot, 0.0), total_fee)
            if total_fee <= 0 or take <= 0:
                continue
            for k in fee_keys:
                s = self._sums[k]
                out[k] = replace(s, effective=s.effective - take * s.effective / total_fee)
        return out

    def finish(self) -> list[DailyCost]:
        merged: dict[tuple[Any, ...], _Sums] = {}
        for key, sums in self._amortise_commitment_fees().items():
            merged.setdefault(key[:_KIND], _Sums()).add(sums)
        rows = [
            DailyCost(
                usage_date=key[0],
                account_id=key[1],
                service_code=key[2],
                service_name=key[3],
                service_category=key[4],
                region_id=key[5],
                usage_type=key[6],
                charge_category=key[7],
                tag_set_hash=key[8],
                billed_cost=_money(s.billed),
                effective_cost=_money(s.effective),
                net_cost=_money(s.net),
                list_cost=None if s.list_cost is None else _money(s.list_cost),
                usage_quantity=None if s.quantity is None else _money(s.quantity),
            )
            for key, s in merged.items()
        ]
        rows.sort(
            key=lambda r: none_first(r.usage_date, r.account_id, r.service_code, r.charge_category)
        )
        return rows
