"""Count the Price List SKUs each catalogue price ref names, per variant and Region (PRICES-2 A).

Not app code: a check run by hand against the **public** Price List bulk files, which need no AWS
credentials ("Getting price list files manually", AWS Billing user guide, read 31 Dec 2026):

    https://pricing.us-east-1.amazonaws.com/offers/v1.0/aws/<serviceCode>/current/<region>/index.json

Usage (from ``apps/api``)::

    uv run python scripts/price_ref_inventory.py <bulk dir> [--download]

``<bulk dir>`` holds ``<serviceCode>/<region>.json`` (``--download`` fetches the missing ones over
HTTPS) and, for AmazonCloudFront, ``global.json`` (the offer's ``current/index.json``: the edge
rows carry no ``regionCode``).

For each ref it does what the app does: ``rates.concrete`` fills the variant and the sample
context, ``price_source.api_filters`` is applied as ``GetProducts`` documents it (``TERM_MATCH``
equal, ``CONTAINS`` a substring, "Matching isn't case sensitive for any filter type"; Filter,
AWS Price List API reference, read 31 Dec 2026), and the rate card's own ``matches`` then keeps
the rows the ref names. The count is the distinct SKUs left with an on-demand USD price: 1 is
the only good answer; 0 or more than 1 is "couldn't price" in a report.

Refs covered: every cost term of the S5b option catalogue (options and components), the
architecture moves' refs (``costmap/arch/prices.py``) with sample engines and classes, and the
region planner's refs for sample usage types (the planner fetches every product of a usage type
on purpose and tells them apart by the line's own billed rate, ``location/planner.py``).
"""

from __future__ import annotations

import argparse
import json
import sys
import urllib.request
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from cloudoptics.costmap.arch import prices as arch
from cloudoptics.costmap.options.catalogue import load_catalogue
from cloudoptics.costmap.options.rates import CouldntPrice, concrete, matches, rows_from_price_list
from cloudoptics.costmap.options.schema import PriceRef
from cloudoptics.costmap.price_source import api_filters

REGIONS = ("eu-west-2", "eu-west-1", "us-east-1", "af-south-1")
BULK = "https://pricing.us-east-1.amazonaws.com/offers/v1.0/aws"
#: Offers whose rows carry no Region at all (CloudFront edge locations): read from the offer's
#: whole file, ``current/index.json``.
GLOBAL_FILE = {"AmazonCloudFront": "global"}

#: Sample placeholder values per option (one row per named context). The engines are the Price
#: List ``databaseEngine`` names ``rates.price_list_engine`` gives; the deployment and the Aurora
#: storage configuration are the options' variants.
OPEN_ENGINES = ("MySQL", "PostgreSQL", "MariaDB")
CONTEXTS: dict[str, list[tuple[str, dict[str, str]]]] = {
    "_default": [
        ("m5.large Linux", {"$instance_type": "m5.large", "$operating_system": "Linux"}),
    ],
    "rds_instance": [
        (f"db.m5.large {e}", {"$db_class": "db.m5.large", "$db_engine": e}) for e in OPEN_ENGINES
    ],
    "rds_proxy": [
        (e, {"$db_engine": e}) for e in (*OPEN_ENGINES, "Aurora MySQL", "Aurora PostgreSQL")
    ],
    "aurora_provisioned": [
        (f"{c}", {"$db_class": c}) for c in ("db.r6g.large", "db.r5.large", "db.t4g.medium")
    ],
}


@dataclass(frozen=True)
class Ask:
    caller: str
    name: str
    variant: str | None
    context_name: str
    ref: PriceRef
    context: Mapping[str, str]
    expect_many: bool = False


def option_asks() -> list[Ask]:
    out: list[Ask] = []
    for option in sorted(load_catalogue().options.values(), key=lambda o: o.id):
        contexts = CONTEXTS.get(option.id, CONTEXTS["_default"])
        for term in option.cost:
            ref = term.price_ref
            if ref is None or ref.service == "EC2SpotHistory":
                continue
            for variant in option.variants or [None]:
                for cname, ctx in contexts:
                    out.append(Ask("S5b", f"{option.id}.{term.driver}", variant, cname, ref, ctx))
    return out


def move_asks() -> list[Ask]:
    out = [
        Ask("moves", "nat_hours", None, "", arch.nat_hours(), {}),
        Ask("moves", "nat_bytes", None, "", arch.nat_bytes(), {}),
        Ask("moves", "inter_az", None, "", arch.inter_az(), {}),
        *(
            Ask("moves", "lambda_duration", a, "", arch.lambda_duration(a), {})
            for a in ("x86_64", "arm64")
        ),
    ]
    for engine in ("mysql", "postgres", "mariadb"):
        for klass in ("db.t3.micro", "db.m5.large", "db.r6g.large"):
            for multi in (False, True):
                name = f"{engine} {klass} {'Multi-AZ' if multi else 'Single-AZ'}"
                out.append(
                    Ask(
                        "moves",
                        "rds_instance",
                        None,
                        name,
                        arch.rds_instance(engine, klass, multi_az=multi),
                        {},
                    )
                )
        for kind in ("gp2", "gp3"):
            for multi in (False, True):
                name = f"{engine} {kind} {'Multi-AZ' if multi else 'Single-AZ'}"
                out.append(
                    Ask(
                        "moves",
                        "rds_storage",
                        None,
                        name,
                        arch.rds_storage(engine, kind, multi_az=multi),
                        {},
                    )
                )
    for engine in ("redis", "valkey", "memcached"):
        for node in ("cache.t3.micro", "cache.r5.large", "cache.r7g.large"):
            out.append(
                Ask(
                    "moves",
                    "cache_node",
                    None,
                    f"{engine} {node}",
                    arch.cache_node(engine, node),
                    {},
                )
            )
    return out


def planner_asks() -> list[Ask]:
    samples = [
        ("AmazonEC2", "BoxUsage:t3.medium"),
        ("AmazonEC2", "EBS:VolumeUsage.gp2"),
        ("AmazonS3", "TimedStorage-ByteHrs"),
        ("AmazonS3", "Requests-Tier1"),
        ("AmazonRDS", "InstanceUsage:db.m5.large"),
    ]
    return [
        Ask(
            "planner",
            f"{service} {usage}",
            None,
            "",
            PriceRef(service=service, filters={"usagetype__bare": usage}),
            {},
            expect_many=True,
        )
        for service, usage in samples
    ]


def _path(root: Path, service: str, region: str) -> Path:
    return root / service / f"{GLOBAL_FILE.get(service, region)}.json"


def _download(root: Path, service: str, region: str) -> None:
    target = _path(root, service, region)
    if target.exists():
        return
    part = GLOBAL_FILE.get(service)
    url = (
        f"{BULK}/{service}/current/index.json"
        if part
        else f"{BULK}/{service}/current/{region}/index.json"
    )
    target.parent.mkdir(parents=True, exist_ok=True)
    with urllib.request.urlopen(url, timeout=600) as resp:  # noqa: S310 (a fixed https URL)
        target.write_bytes(resp.read())


def documents(offer: Mapping[str, Any]) -> Iterable[dict[str, Any]]:
    """Each product of a bulk offer file in the ``GetProducts`` document shape (``product``,
    ``serviceCode``, ``terms.OnDemand``, ``version``, ``publicationDate``)."""
    on_demand = offer.get("terms", {}).get("OnDemand", {})
    for sku, product in offer["products"].items():
        yield {
            "product": product,
            "serviceCode": offer["offerCode"],
            "terms": {"OnDemand": on_demand.get(sku, {})},
            "version": offer["version"],
            "publicationDate": offer["publicationDate"],
        }


def get_products(
    docs: Iterable[Mapping[str, Any]], filters: Sequence[Mapping[str, str]]
) -> list[Mapping[str, Any]]:
    """``GetProducts`` as documented: every filter must match; case-insensitive."""
    out = []
    for doc in docs:
        attrs = {k.lower(): str(v).lower() for k, v in doc["product"].get("attributes", {}).items()}
        attrs["productfamily"] = str(doc["product"].get("productFamily", "")).lower()
        ok = True
        for f in filters:
            have, want = attrs.get(f["Field"].lower()), f["Value"].lower()
            if have is None or (want not in have if f["Type"] == "CONTAINS" else have != want):
                ok = False
                break
        if ok:
            out.append(doc)
    return out


@dataclass
class Count:
    skus: tuple[str, ...] | None  # None: couldn't fill the ref (its reason in ``why``)
    why: str = ""
    version: str = ""
    published: str = ""


def count(ask: Ask, region: str, docs: Sequence[Mapping[str, Any]]) -> Count:
    filled = concrete(ask.ref, ask.variant, ask.context)
    if isinstance(filled, CouldntPrice):
        return Count(None, filled.detail)
    fetched = get_products(docs, api_filters(filled, region))
    rows = rows_from_price_list(
        filled.service, region, [json.dumps(d) for d in fetched], datetime.now(UTC)
    )
    skus = tuple(sorted({r.sku for r in rows if matches(r.attrs, filled.filters)}))
    version = fetched[0]["version"] if fetched else ""
    published = fetched[0]["publicationDate"] if fetched else ""
    return Count(skus, "", version, published)


def main(argv: Sequence[str]) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("bulk", type=Path)
    parser.add_argument("--download", action="store_true")
    parser.add_argument("--json", type=Path, help="write every count here")
    args = parser.parse_args(argv)
    asks = option_asks() + move_asks() + planner_asks()
    by_service: dict[str, list[Ask]] = {}
    for ask in asks:
        by_service.setdefault(ask.ref.service, []).append(ask)
    results: dict[tuple[int, str], Count] = {}
    versions: dict[tuple[str, str], tuple[str, str]] = {}
    for service, mine in sorted(by_service.items()):
        for region in REGIONS:
            if args.download:
                try:
                    _download(args.bulk, service, region)
                except OSError as exc:  # AWS publishes no file: the service isn't offered there
                    print(f"no file {service} {region}: {type(exc).__name__}", file=sys.stderr)
            path = _path(args.bulk, service, region)
            if not path.exists():
                for ask in mine:
                    results[(asks.index(ask), region)] = Count(
                        None, "no Price List file for this Region"
                    )
                continue
            offer = json.loads(path.read_text(encoding="utf-8"))
            versions[(service, region)] = (offer["version"], offer["publicationDate"])
            docs = list(documents(offer))
            del offer
            for ask in mine:
                results[(asks.index(ask), region)] = count(ask, region, docs)
            del docs
    print("| Caller | Ref | Variant | Context | " + " | ".join(REGIONS) + " |")
    print("|---|---|---|---|" + "---|" * len(REGIONS))
    dump = []
    for i, ask in enumerate(asks):
        cells = []
        for region in REGIONS:
            got = results[(i, region)]
            cells.append("n/a" if got.skus is None else str(len(got.skus)))
            dump.append(
                {
                    "caller": ask.caller,
                    "ref": ask.name,
                    "variant": ask.variant,
                    "context": ask.context_name,
                    "region": region,
                    "skus": None if got.skus is None else list(got.skus),
                    "why": got.why,
                    "version": got.version,
                    "published": got.published,
                    "expect_many": ask.expect_many,
                }
            )
        print(
            f"| {ask.caller} | {ask.name} | {ask.variant or ''} | {ask.context_name} | "
            + " | ".join(cells)
            + " |"
        )
    print()
    print("| Service | Region | Version | Publication date |")
    print("|---|---|---|---|")
    for (service, region), (version, published) in sorted(versions.items()):
        print(f"| {service} | {region} | {version} | {published} |")
    if args.json:
        args.json.write_text(json.dumps(dump, indent=1), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
