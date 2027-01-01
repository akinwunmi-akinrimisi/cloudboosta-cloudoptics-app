"""The Price List references the architecture moves read (ADR-023 §6; no prices in code).

Attribute names and values are those of the public Price List rows for eu-west-2 (bulk files
of AmazonRDS 18 Dec, AmazonElastiCache 24 Dec and AWSDataTransfer 16 Dec 2026, read 25 Dec
2026; ``tests/fixtures/pricing/price_list_eu_west_2_arch.json``):

- RDS instance hours: ``productFamily`` "Database Instance", ``databaseEngine``,
  ``deploymentOption`` "Single-AZ" or "Multi-AZ", ``licenseModel`` "No license required" and
  the usage type ``InstanceUsage:<class>`` or ``Multi-AZUsage:<class>`` (an
  "On-demand capacity reservation" row, ``UnusedBox:<class>``, carries the same attributes);
- RDS storage: ``productFamily`` "Database Storage", the engine's own row (an "Any" row sits
  beside it) and ``RDS:GP2-Storage`` / ``RDS:Multi-AZ-GP2-Storage`` (GP3 likewise);
- ElastiCache: ``productFamily`` "Cache Instance", ``cacheEngine`` and ``NodeUsage:<type>``
  (extended support and Outposts rows share the type);
- data transfer between Availability Zones: ``transferType`` "IntraRegion", usage type
  ``DataTransfer-Regional-Bytes``, charged "for both inbound and outbound traffic"
  (https://docs.aws.amazon.com/cur/latest/userguide/cur-data-transfers-charges.html, read
  25 Dec 2026). The NAT gateway, ALB hour and Lambda references are the option catalogue's
  own.

``graviton_twins``: the Graviton classes of the same size, newest first; the move prices each
and keeps the cheapest (in eu-west-2 cache.r7g.large costs more than cache.r5.large).
"""

from __future__ import annotations

import re
from collections.abc import Collection
from dataclasses import dataclass, field

from cloudoptics.costmap.arch.model import PriceUsed
from cloudoptics.costmap.options.catalogue import load_catalogue
from cloudoptics.costmap.options.rates import CouldntPrice, Rate, RateCard, concrete
from cloudoptics.costmap.options.schema import PriceRef
from cloudoptics.costmap.price_source import ref_key

#: Price List ``databaseEngine`` per RDS ``Engine``; others (licensed engines) are not priced.
RDS_ENGINES = {"postgres": "PostgreSQL", "mysql": "MySQL", "mariadb": "MariaDB"}
#: Price List ``cacheEngine`` per ElastiCache ``Engine``.
CACHE_ENGINES = {"redis": "Redis", "valkey": "Valkey", "memcached": "Memcached"}
RDS_STORAGE = {"gp2": "GP2", "gp3": "GP3"}
#: x86 family -> Graviton families, newest first (EC2 instance type names: "g - AWS Graviton
#: processors"; ElastiCache supported node types list m7g, m6g, r7g, r6g and t4g).
GRAVITON = {"m": ("m7g", "m6g"), "r": ("r7g", "r6g"), "t": ("t4g",)}
_CLASS = re.compile(
    r"^(?P<prefix>db\.|cache\.)(?P<family>[a-z]+)(?P<gen>\d+)(?P<suffix>[a-z-]*)\.(?P<size>\w+)$"
)
#: Reasons a cached card cannot answer yet: fetch the ref (as ``deploy_jobs.UNCACHED``).
UNCACHED = frozenset({"no_sku", "region_missing"})

Key = tuple[str, str, str]


def key(ref: PriceRef, region: str) -> Key:
    return ref_key(ref, region)


def _component(option: str, driver: str) -> PriceRef:
    for term in load_catalogue().options[option].cost:
        if term.driver == driver and term.price_ref is not None:
            return term.price_ref
    raise KeyError(f"{option}.{driver}")


def nat_hours() -> PriceRef:
    return _component("nat_gateway", "nat_hours")


def nat_bytes() -> PriceRef:
    return _component("nat_gateway", "nat_gb_processed")


def alb_hours() -> PriceRef:
    """An Application Load Balancer hour (M9): the option catalogue's own reference
    (``options/alb.yaml``, ``AWSELB`` ``LoadBalancerUsage``; eu-west-2 SKU 6AP766DZF74JPTE2,
    "$0.02646 per Application LoadBalancer-hour (or partial hour)")."""
    return _component("alb", "alb_hours")


def alb_lcu_hours() -> PriceRef:
    """An Application Load Balancer capacity unit hour (M9's added rule evaluations): the option
    catalogue's own reference (``options/alb.yaml``, ``AWSELB`` ``LCUUsage``; eu-west-2 SKU
    D4JRRS3AFPHRV7RF, "$0.0084 per used Application load balancer capacity unit-hour (or
    partial hour)")."""
    return _component("alb", "lcu_hours")


def inter_az() -> PriceRef:
    return PriceRef(
        service="AWSDataTransfer",
        filters={"transferType": "IntraRegion", "usagetype__bare": "DataTransfer-Regional-Bytes"},
    )


def lambda_duration(arch: str) -> PriceRef:
    filled = concrete(_component("lambda_event", "gb_seconds"), arch, None)
    if isinstance(filled, CouldntPrice):
        raise KeyError(arch)
    return filled


def rds_instance(engine: str, klass: str, *, multi_az: bool) -> PriceRef:
    usage = "Multi-AZUsage" if multi_az else "InstanceUsage"
    return PriceRef(
        service="AmazonRDS",
        filters={
            "productFamily": "Database Instance",
            "databaseEngine": RDS_ENGINES[engine],
            "deploymentOption": "Multi-AZ" if multi_az else "Single-AZ",
            "licenseModel": "No license required",
            "instanceType": klass,
            "usagetype__bare": f"{usage}:{klass}",
        },
    )


def rds_storage(engine: str, storage: str, *, multi_az: bool) -> PriceRef:
    kind = RDS_STORAGE[storage]
    return PriceRef(
        service="AmazonRDS",
        filters={
            "productFamily": "Database Storage",
            "databaseEngine": RDS_ENGINES[engine],
            "deploymentOption": "Multi-AZ" if multi_az else "Single-AZ",
            "usagetype__bare": f"RDS:Multi-AZ-{kind}-Storage"
            if multi_az
            else f"RDS:{kind}-Storage",
        },
    )


def cache_node(engine: str, node_type: str) -> PriceRef:
    return PriceRef(
        service="AmazonElastiCache",
        filters={
            "productFamily": "Cache Instance",
            "cacheEngine": CACHE_ENGINES[engine],
            "instanceType": node_type,
            "usagetype__bare": f"NodeUsage:{node_type}",
        },
    )


def graviton_twins(klass: str) -> tuple[str, ...] | None:
    """The Graviton classes of the same size (newest first); None when ``klass`` is already
    Graviton, () when it has none."""
    m = _CLASS.match(klass)
    if m is None:
        return ()
    if "g" in m["suffix"]:
        return None
    return tuple(f"{m['prefix']}{f}.{m['size']}" for f in GRAVITON.get(m["family"], ()))


@dataclass
class Pricer:
    """Reads the cached rate card. A ref the cache cannot answer is collected in ``missing``
    (for the price job) unless AWS was asked and listed none (``misses``)."""

    card: RateCard
    misses: Collection[Key] = frozenset()
    missing: dict[Key, tuple[PriceRef, str]] = field(default_factory=dict)

    def rate(self, ref: PriceRef, region: str) -> Rate | CouldntPrice:
        got = self.card.resolve(ref, region, None)
        if isinstance(got, CouldntPrice) and got.reason in UNCACHED:
            k = key(ref, region)
            if k in self.misses:
                return CouldntPrice("no_sku", "not listed")
            self.missing[k] = (ref, region)
        return got

    def known_absent(self, got: Rate | CouldntPrice) -> bool:
        return isinstance(got, CouldntPrice) and got.detail == "not listed"


def used(name: str, rate: Rate) -> PriceUsed:
    return PriceUsed(
        name=name,
        sku=rate.sku,
        usd=rate.usd,
        unit=rate.unit,
        version=rate.version,
        publication_date=rate.publication_date.isoformat(),
    )
