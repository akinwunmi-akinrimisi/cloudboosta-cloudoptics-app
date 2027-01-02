"""PRICES-2: each catalogue price ref names exactly one SKU per variant, in every Region the
pilot uses, or says "couldn't price" with its reason (31 Dec 2026).

The rows are real: copied verbatim from the public Price List bulk files (no AWS credentials;
https://pricing.us-east-1.amazonaws.com/offers/v1.0/aws/<service>/current/<region>/index.json,
fetched 31 Dec 2026) into the ``GetProducts`` document shape (fixtures README, "PRICES-2").
They keep the decoys a loose filter would also catch: the capacity-reservation ``UnusedBox``
rows, Outposts engines, the ``Any``-engine rows, Multi-AZ DB cluster and SQL Server mirror
storage, Aurora Serverless v1 and Limitless capacity, the Limitless preview I/O row listed at
0.00, every RDS Proxy engine, and every API Gateway cache size.

Each check runs the ref the way the app does: ``rates.concrete`` fills the variant and context,
``price_source.api_filters`` is applied as ``GetProducts`` documents it (``TERM_MATCH`` equal,
``CONTAINS`` a substring, "Matching isn't case sensitive for any filter type"; Filter, AWS Price
List API reference, read 31 Dec 2026), and the rate card's own match then names the SKU, among
the call's rows and among every row of the Region.
"""

from __future__ import annotations

import json
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from cloudoptics.costmap import price_source
from cloudoptics.costmap.deploy.gate import Billed, PricedLine, billed_quantities
from cloudoptics.costmap.deploy.joined import _q, bill_facts
from cloudoptics.costmap.deploy.simulate import term_rate
from cloudoptics.costmap.options.catalogue import load_catalogue
from cloudoptics.costmap.options.rates import (
    CouldntPrice,
    RateCard,
    RateRow,
    concrete,
    rows_from_price_list,
)
from cloudoptics.costmap.options.schema import PriceRef

FIXTURES = Path(__file__).parent / "fixtures" / "pricing"
FETCHED = datetime(2026, 12, 31, 15, 10, tzinfo=UTC)
TODAY = date(2026, 12, 31)
REGIONS = ("eu-west-2", "eu-west-1", "us-east-1", "af-south-1")
CATALOGUE = load_catalogue()


def _docs(name: str) -> list[dict[str, Any]]:
    docs: list[dict[str, Any]] = json.loads((FIXTURES / name).read_text(encoding="utf-8"))
    return docs


RDS = _docs("price_list_rds_four_regions.json")
APIGW = _docs("price_list_apigw_four_regions.json")
CLOUDFRONT = _docs("price_list_cloudfront_edge.json")


def _get_products(docs: list[dict[str, Any]], ref: PriceRef, region: str) -> list[str]:
    """``GetProducts`` as documented: every filter of ``api_filters`` (Region included)."""
    out = []
    for doc in docs:
        attrs = {k.lower(): str(v).lower() for k, v in doc["product"]["attributes"].items()}
        attrs["productfamily"] = str(doc["product"]["productFamily"]).lower()
        hit = True
        for f in price_source.api_filters(ref, region):
            have, want = attrs.get(f["Field"].lower()), f["Value"].lower()
            hit = (
                hit
                and have is not None
                and (want in have if f["Type"] == "CONTAINS" else have == want)
            )
        if hit:
            out.append(json.dumps(doc))
    return out


def _region_rows(docs: list[dict[str, Any]], service: str, region: str) -> list[RateRow]:
    mine = [json.dumps(d) for d in docs if d["product"]["attributes"].get("regionCode") == region]
    return rows_from_price_list(service, region, mine, FETCHED)


def _term(option_id: str, driver: str) -> PriceRef:
    for term in CATALOGUE.options[option_id].cost:
        if term.driver == driver and term.price_ref is not None:
            return term.price_ref
    raise KeyError((option_id, driver))


def _named(
    docs: list[dict[str, Any]],
    option_id: str,
    driver: str,
    region: str,
    variant: str | None,
    context: dict[str, str] | None = None,
) -> set[str] | CouldntPrice:
    """The SKUs the term names in ``region``: through the call to AWS, and (the same) among every
    row of the Region in the fixture, decoys included."""
    ref = _term(option_id, driver)
    filled = concrete(ref, variant, context)
    if isinstance(filled, CouldntPrice):
        return filled
    whole = RateCard(_region_rows(docs, ref.service, region), [], TODAY)
    own = whole.sku_rows(ref, region, variant, context)
    fetched = _get_products(docs, filled, region)
    if not fetched:  # AWS lists no such product; the Region's other rows name none either
        assert isinstance(own, CouldntPrice)
        return own
    card = RateCard(rows_from_price_list(ref.service, region, fetched, FETCHED), [], TODAY)
    via_call = card.sku_rows(ref, region, variant, context)
    if isinstance(via_call, CouldntPrice) or isinstance(own, CouldntPrice):
        return via_call if isinstance(via_call, CouldntPrice) else own
    assert {r.sku for r in via_call} == {r.sku for r in own}
    return {r.sku for r in own}


# --- B1: API Gateway cache, one SKU per cache size --------------------------------------------
#
# ``cacheClusterSize``: "The stage's cache capacity in GB. ... Valid Values: 0.5 | 1.6 | 6.1 |
# 13.5 | 28.4 | 58.2 | 118 | 237" (API Gateway CreateStage, read 31 Dec 2026). The Price List
# lists one ``Amazon API Gateway Cache`` product per size (``cacheMemorySizeGb``; the usage type
# says 1.55GB and 6.05GB for 1.6 and 6.1).
CACHE_SIZES = {
    "cache_0_5gb": "0.5",
    "cache_1_6gb": "1.6",
    "cache_6_1gb": "6.1",
    "cache_13_5gb": "13.5",
    "cache_28_4gb": "28.4",
    "cache_58_2gb": "58.2",
    "cache_118gb": "118",
    "cache_237gb": "237",
}
APIGW_CACHE = {
    ("eu-west-2", "0.5"): "U9TEZ938XU4FEKFE",
    ("eu-west-2", "1.6"): "4YW7EQ9JRNYD7SGX",
    ("eu-west-2", "6.1"): "JH5Z3JRFJ2SVCYYT",
    ("eu-west-2", "13.5"): "QPSUEK8GD8PAKZSZ",
    ("eu-west-2", "28.4"): "RMSFGVHH65KMV2UQ",
    ("eu-west-2", "58.2"): "K5UP5MV7CDS92WYD",
    ("eu-west-2", "118"): "Q2DQZVEXAMHHRAQQ",
    ("eu-west-2", "237"): "43R4BMN9UGAUJNJP",
    ("eu-west-1", "0.5"): "FBBHCME98Q4JRXEF",
    ("eu-west-1", "1.6"): "HP9FJS7V8K2GDT3S",
    ("eu-west-1", "6.1"): "QQPN7AH3QPC6SCST",
    ("eu-west-1", "13.5"): "UU98W736E6AT9JG5",
    ("eu-west-1", "28.4"): "JVYA4D7WHQJTC475",
    ("eu-west-1", "58.2"): "U9826CC3X6NUMB7K",
    ("eu-west-1", "118"): "NNQEU3DYPUU46ADT",
    ("eu-west-1", "237"): "C7VGJVA93WSRQZG2",
    ("us-east-1", "0.5"): "CXYUE7KWK5ZR38DE",
    ("us-east-1", "1.6"): "HR8QBS8NGUVDR2ZB",
    ("us-east-1", "6.1"): "G64PE2ARES5K9G3A",
    ("us-east-1", "13.5"): "XC8EYNF27C969ZNB",
    ("us-east-1", "28.4"): "HVHJ6AS99ERSASY7",
    ("us-east-1", "58.2"): "VJ6SGAA4TFVXGQK8",
    ("us-east-1", "118"): "KZ8T3FFM6P4CHEZJ",
    ("us-east-1", "237"): "P5PA7D9G3SVJPMPX",
    ("af-south-1", "0.5"): "7AUB4223AUERWUQK",
    ("af-south-1", "1.6"): "GMK3KVDF97A2ADB9",
    ("af-south-1", "6.1"): "N3YKP3QEEEV59NEM",
    ("af-south-1", "13.5"): "5FJC4CPARCHMVNEK",
    ("af-south-1", "28.4"): "JP6YTVDPUFVHK6FP",
    ("af-south-1", "58.2"): "CU3BPYQZ5UC34AA3",
    ("af-south-1", "118"): "6DWNWP3HUWMYCYB3",
    ("af-south-1", "237"): "3YH86E53BCYB3TRU",
}


def test_b1_the_cache_variants_are_the_stages_cache_sizes() -> None:
    assert CATALOGUE.options["apigw_rest"].variants == list(CACHE_SIZES)


@pytest.mark.parametrize(("key", "sku"), sorted(APIGW_CACHE.items()), ids=str)
def test_b1_api_gateway_cache_names_one_sku_per_size(key: tuple[str, str], sku: str) -> None:
    region, size = key
    variant = next(v for v, s in CACHE_SIZES.items() if s == size)
    assert _named(APIGW, "apigw_rest", "cache_hours", region, variant) == {sku}


@pytest.mark.parametrize("region", REGIONS)
def test_b1_requests_stay_one_sku_and_a_cache_with_no_size_is_couldnt_price(region: str) -> None:
    named = _named(APIGW, "apigw_rest", "requests", region, None)
    assert isinstance(named, set) and len(named) == 1
    got = _named(APIGW, "apigw_rest", "cache_hours", region, None)
    assert isinstance(got, CouldntPrice) and got.reason == "no_sku"


# --- B2: Aurora provisioned and Serverless v2: engine and storage configuration ---------------
#
# Each engine has its own instance and ACU rows (the same price in all four Regions today, but
# separate products), Standard and I/O-Optimized have their own usage types. Storage and I/O are
# priced from the ``Any`` engine row: AWS lists no Aurora MySQL Standard storage or I/O row at
# all, and where it lists an engine row its price equals Any's (checked below).
AURORA_VARIANTS = {
    "mysql_standard": ("Aurora MySQL", "standard"),
    "mysql_io_optimized": ("Aurora MySQL", "io_optimized"),
    "postgresql_standard": ("Aurora PostgreSQL", "standard"),
    "postgresql_io_optimized": ("Aurora PostgreSQL", "io_optimized"),
}
AURORA_INSTANCE = {
    ("eu-west-2", "Aurora MySQL", "standard"): "GQ5EK4QH9EGB4KXG",
    ("eu-west-2", "Aurora MySQL", "io_optimized"): "7KH4EVCAET73E63R",
    ("eu-west-2", "Aurora PostgreSQL", "standard"): "9MY3ATPVTTEQT2YC",
    ("eu-west-2", "Aurora PostgreSQL", "io_optimized"): "C6FXHSE3ESPJHHMX",
    ("eu-west-1", "Aurora MySQL", "standard"): "44AZSRUPDZYKH672",
    ("eu-west-1", "Aurora MySQL", "io_optimized"): "NZSZBWFYW6H4J5XB",
    ("eu-west-1", "Aurora PostgreSQL", "standard"): "EQQGP475ZHNCR63P",
    ("eu-west-1", "Aurora PostgreSQL", "io_optimized"): "E4WZ2S9A9AVWRJNM",
    ("us-east-1", "Aurora MySQL", "standard"): "SVB4AAU3H83DPGMK",
    ("us-east-1", "Aurora MySQL", "io_optimized"): "WJD7AAF57MBUC6E6",
    ("us-east-1", "Aurora PostgreSQL", "standard"): "4U9P9G87PY8QVQH5",
    ("us-east-1", "Aurora PostgreSQL", "io_optimized"): "7CFEGM5J3GVAWQ6J",
    ("af-south-1", "Aurora MySQL", "standard"): "TP3Q9JHQV5BB82TH",
    ("af-south-1", "Aurora MySQL", "io_optimized"): "D7HCW9UXZ4AZEA8S",
    ("af-south-1", "Aurora PostgreSQL", "standard"): "X3C8JUPK9W6EVT4F",
    ("af-south-1", "Aurora PostgreSQL", "io_optimized"): "WUPAGBUHBVCBZECC",
}
AURORA_ACU = {
    ("eu-west-2", "Aurora MySQL", "standard"): "PFHKF2XYTEKGFNAH",
    ("eu-west-2", "Aurora MySQL", "io_optimized"): "9PWKKRJTK675Q92S",
    ("eu-west-2", "Aurora PostgreSQL", "standard"): "K3R62TQ7JY9MDCHN",
    ("eu-west-2", "Aurora PostgreSQL", "io_optimized"): "MVFVM2CCD9Y7E7Y3",
    ("eu-west-1", "Aurora MySQL", "standard"): "2RZPP2H5MABWMD2F",
    ("eu-west-1", "Aurora MySQL", "io_optimized"): "ZJDWAWAZ4FFCTHUE",
    ("eu-west-1", "Aurora PostgreSQL", "standard"): "2VM9F7TRVNRGECW6",
    ("eu-west-1", "Aurora PostgreSQL", "io_optimized"): "G8FDAE3S7D3AWCKY",
    ("us-east-1", "Aurora MySQL", "standard"): "TP8SQX8FAU6UNY5B",
    ("us-east-1", "Aurora MySQL", "io_optimized"): "MK5Y97VKQVCZA44G",
    ("us-east-1", "Aurora PostgreSQL", "standard"): "AVKW7ZJP8D72HNQC",
    ("us-east-1", "Aurora PostgreSQL", "io_optimized"): "KG668U3YXJQ6YH9Y",
    ("af-south-1", "Aurora MySQL", "standard"): "VQ8SG4ASEYR5P984",
    ("af-south-1", "Aurora MySQL", "io_optimized"): "TH2AD3XJ3EBTZFHC",
    ("af-south-1", "Aurora PostgreSQL", "standard"): "7Y5V2AQE6YY2WC22",
    ("af-south-1", "Aurora PostgreSQL", "io_optimized"): "NDCHZMAE44WCBR65",
}
#: (Region, storage configuration or "io") -> the ``Any`` engine row.
AURORA_STORAGE = {
    ("eu-west-2", "standard"): "G77YKTPWXSYEXGHR",
    ("eu-west-2", "io_optimized"): "UYDB2BG6WC2MYQNS",
    ("eu-west-2", "io"): "9ETXVJDSKPA678BQ",
    ("eu-west-1", "standard"): "2QP44WDMF92K36SF",
    ("eu-west-1", "io_optimized"): "CM5CF4AVSY5CUFYH",
    ("eu-west-1", "io"): "XCTJ3WPE3TSBCKNV",
    ("us-east-1", "standard"): "VCW4CP6PUZ5JN68T",
    ("us-east-1", "io_optimized"): "657RUPPEV3YQSGDA",
    ("us-east-1", "io"): "Z9GWDW2S5DY72YDV",
    ("af-south-1", "standard"): "7JBQSQ59ESDANZFC",
    ("af-south-1", "io_optimized"): "GTRXXYBSAV8E28SQ",
    ("af-south-1", "io"): "M2AUPQ457YE49X5E",
}
AURORA_CASES = [(r, v) for r in REGIONS for v in AURORA_VARIANTS]


def test_b2_aurora_variants_name_engine_and_storage() -> None:
    for option_id in ("aurora_provisioned", "aurora_serverless"):
        assert CATALOGUE.options[option_id].variants == list(AURORA_VARIANTS), option_id


@pytest.mark.parametrize(("region", "variant"), AURORA_CASES)
@pytest.mark.parametrize("klass", ["db.r6g.large"])
def test_b2_aurora_provisioned_names_one_sku_per_engine_and_storage(
    region: str, variant: str, klass: str
) -> None:
    engine, storage = AURORA_VARIANTS[variant]
    context = {"$db_class": klass}
    got = _named(RDS, "aurora_provisioned", "instance_hours", region, variant, context)
    assert got == {AURORA_INSTANCE[(region, engine, storage)]}
    got = _named(RDS, "aurora_provisioned", "storage_gb_months", region, variant, context)
    assert got == {AURORA_STORAGE[(region, storage)]}
    got = _named(RDS, "aurora_provisioned", "io_requests", region, variant, context)
    assert got == {AURORA_STORAGE[(region, "io")]}


@pytest.mark.parametrize(("region", "variant"), AURORA_CASES)
def test_b2_aurora_serverless_v2_names_one_sku_per_engine_and_storage(
    region: str, variant: str
) -> None:
    engine, storage = AURORA_VARIANTS[variant]
    got = _named(RDS, "aurora_serverless", "acu_hours", region, variant)
    assert got == {AURORA_ACU[(region, engine, storage)]}
    got = _named(RDS, "aurora_serverless", "storage_gb_months", region, variant)
    assert got == {AURORA_STORAGE[(region, storage)]}
    assert _named(RDS, "aurora_serverless", "io_requests", region, variant) == {
        AURORA_STORAGE[(region, "io")]
    }


@pytest.mark.parametrize("region", REGIONS)
def test_b2_aurora_storage_and_io_engine_rows_cost_what_any_costs(region: str) -> None:
    """Why the ``Any`` row prices both engines: every engine row AWS lists for Aurora storage and
    I/O has the ``Any`` row's price (and Aurora MySQL has no Standard row at all)."""
    rows = _region_rows(RDS, "AmazonRDS", region)
    for usage in (
        "Aurora:StorageUsage",
        "Aurora:IO-OptimizedStorageUsage",
        "Aurora:StorageIOUsage",
    ):
        same = [
            r
            for r in rows
            if r.attrs["usagetype"].endswith("-" + usage) or r.attrs["usagetype"] == usage
        ]
        by_engine = {r.attrs["databaseEngine"]: r.usd for r in same}
        assert "Any" in by_engine and len(set(by_engine.values())) == 1, (usage, by_engine)
    standard = [r for r in rows if r.attrs["usagetype"].endswith("Aurora:StorageUsage")]
    assert "Aurora MySQL" not in {r.attrs["databaseEngine"] for r in standard}


# --- B3: RDS DB instance: engine as read, licence by the ref, deployment by the variant --------
RDS_ENGINES = ("MySQL", "PostgreSQL", "MariaDB")
RDS_DEPLOYMENTS = {"single_az": "Single-AZ", "multi_az": "Multi-AZ"}
#: (Region, engine, deployment) -> (instance hours, GP3 storage, GP3 IOPS), db.m5.large.
_RDS_TABLE = """
eu-west-2 MySQL Single-AZ 26EAD3WJCBET4W2W 5KMCBP2FEHVVCWMQ GTE27XKXDM2K3J3Y
eu-west-2 MySQL Multi-AZ QXNBA63WR3YBVUYX UQH6HKXMH75J2EYA G9WXWJ36UWDKF85R
eu-west-2 PostgreSQL Single-AZ NBZCHFYGBKE9X4MZ GSPER49HB8KZCR7E M7BS2YJKJYV8H4YC
eu-west-2 PostgreSQL Multi-AZ 5YHF8G76XG9K867F W97UKG6D36R4UDJV DTRM7Q6CF38VSGNV
eu-west-2 MariaDB Single-AZ PX7QZQNEUDRWYA83 NTP5JPDXUYSRC8MX JNP7FQVKCGPGFJY7
eu-west-2 MariaDB Multi-AZ A2MCTSDDM2T2URAX N5RDFKTDVMBDD9JK APSX8FWJ385KUD9E
eu-west-1 MySQL Single-AZ 3QX5CT7T6GM9PH8R GJ49JRNN8XCT3XR7 TFCJXDRJ6J384856
eu-west-1 MySQL Multi-AZ CWX8VJJC7RHPGPN8 4PB3H8TY75PVB6PH V9N98N7WPJG6KE3K
eu-west-1 PostgreSQL Single-AZ DQYXUS3RESNC7PXF S32D6FQC3879C222 D5Y98VF5R9USR7EB
eu-west-1 PostgreSQL Multi-AZ 894Q7TT67F7PBCAY EAU4ZF82RTWHAEHF H9HNSTV76B4FJPUC
eu-west-1 MariaDB Single-AZ HMCDZN9Q2DJZ9Q5D WNTHZKKDJKR7VU3Y 6X3NX7JJEYGCHNCX
eu-west-1 MariaDB Multi-AZ NYAAF7ZYH2SNJMHF 6BKX6TVBHVS77JQN ADADGE5GW6NMQU38
us-east-1 MySQL Single-AZ C86H957YE4QF4727 H4R2WBBMX6VRJG4S B6JDPS5MNWAEETB8
us-east-1 MySQL Multi-AZ SF96G6SBN7X5NVXR BVC2XPZ4DHBCJX5Q VVCCA4ANYC4Z9HP9
us-east-1 PostgreSQL Single-AZ 6XDRYDRT6JADXXFD KYVYY29G957PKY3B B8T8RGQTMJBCQQY7
us-east-1 PostgreSQL Multi-AZ AFN964YW7U6U2DTQ J7S7KD4WFDNQWKNX G5WJFKG4RSD746YK
us-east-1 MariaDB Single-AZ UYZQJKG7FABX4RAQ ZCYAPBVPHTDQA69U TK7XPNWCP7KMN7RV
us-east-1 MariaDB Multi-AZ EG4CTNCM346KGRM5 3RC48B2S6UXRT9G5 9YSERWNZF36ZEXR4
af-south-1 MySQL Single-AZ 8N3XXXRXHBZ5U2N4 J8AKJCUCD26XKE7T 2FFRM7BDJPD4CJA4
af-south-1 MySQL Multi-AZ P58Y2785BSBM52ZN TZ7GAMCHQ73XKKPV 2DUHDYU6U7NC96HB
af-south-1 PostgreSQL Single-AZ 8EWG4NJYQMVBXMVU RCZXUW834TQ3FJ4D NCVJ37DNYMYXJBU7
af-south-1 PostgreSQL Multi-AZ UUE3EY5FYPETUWKF C5S8R9X7BDE3YMT6 TRG2XCJBPXYSS74R
af-south-1 MariaDB Single-AZ CVPX2JT7NUPEJX8N 7YG3A45ET8Q5UUYY RXSMXWEKF5XKYBD8
af-south-1 MariaDB Multi-AZ 9S69G6MGM56TQUFQ MP6YS9F3NXDF8QVC YJ55G6TAXDQAHAAV
"""
_RDS_LINES = _RDS_TABLE.strip().splitlines()
RDS_INSTANCE = {
    (region, engine, deployment): (hours, storage, iops)
    for region, engine, deployment, hours, storage, iops in map(str.split, _RDS_LINES)
}


def test_b3_rds_variants_are_the_deployment_options() -> None:
    assert CATALOGUE.options["rds_instance"].variants == list(RDS_DEPLOYMENTS)


@pytest.mark.parametrize(("key", "skus"), sorted(RDS_INSTANCE.items()), ids=str)
def test_b3_rds_instance_names_one_sku_per_engine_and_deployment(
    key: tuple[str, str, str], skus: tuple[str, str, str]
) -> None:
    region, engine, deployment = key
    variant = next(v for v, d in RDS_DEPLOYMENTS.items() if d == deployment)
    context = {"$db_class": "db.m5.large", "$db_engine": engine}
    drivers = ("instance_hours", "storage_gb_months", "provisioned_iops_months")
    for driver, sku in zip(drivers, skus, strict=True):
        assert _named(RDS, "rds_instance", driver, region, variant, context) == {sku}, driver


@pytest.mark.parametrize(
    ("engine", "name"),
    [
        ("mysql", "MySQL"),
        ("postgres", "PostgreSQL"),
        ("mariadb", "MariaDB"),
        (" MySQL ", "MySQL"),
        ("aurora-mysql", "no_sku"),
        ("aurora-postgresql", "no_sku"),
        ("oracle-ee", "licensed_engine"),
        ("sqlserver-se", "licensed_engine"),
        ("db2-se", "licensed_engine"),
        ("custom-oracle-ee", "licensed_engine"),
        ("custom-sqlserver-ee", "licensed_engine"),
        ("aurora", "no_sku"),
        ("", "no_sku"),
        (None, "no_sku"),
    ],
)
def test_b3_the_engine_read_maps_to_the_price_list_engine(engine: str | None, name: str) -> None:
    """DescribeDBInstances ``Engine`` (CreateDBInstance "Valid Values", read 31 Dec 2026) to the
    Price List ``databaseEngine`` of an RDS DB instance. Licensed engines (Oracle, SQL Server,
    Db2) and RDS Custom are not priced, with their own reason (review #262 N6). An Aurora engine
    is priced by the Aurora options, never as an RDS DB instance (review #262 S2)."""
    from cloudoptics.costmap.options.rates import rds_engine

    got = rds_engine(engine)
    if isinstance(got, CouldntPrice):
        assert got.reason == name, got
    else:
        assert got == name


def test_licensed_engines_have_their_own_words() -> None:
    """Review #262 N6: a licensed engine says why it isn't priced, in the report's words."""
    from cloudoptics.costmap.options.rates import rds_engine
    from cloudoptics.costmap.report.copy import REASON_TEXT

    got = rds_engine("sqlserver-ee")
    assert isinstance(got, CouldntPrice) and got.reason == "licensed_engine"
    words = REASON_TEXT["licensed_engine"]
    assert "Oracle" in words and "SQL Server" in words and "licen" in words


@pytest.mark.parametrize("region", REGIONS)
def test_b3_an_engine_not_read_is_couldnt_price_never_another_engine(region: str) -> None:
    for driver in ("instance_hours", "storage_gb_months", "provisioned_iops_months"):
        got = _named(RDS, "rds_instance", driver, region, "single_az", {"$db_class": "db.m5.large"})
        assert isinstance(got, CouldntPrice) and got.reason == "no_sku", driver


# --- B4: RDS Proxy: product family RDSProxy, the usage type and the target's engine ----------
#: (Region, engine) -> (``RDS:ProxyUsage`` per vCPU-hour, ``RDS:Proxy-ASv2-Usage`` per ACU-hour).
RDS_PROXY = {
    ("eu-west-2", "MySQL"): ("2BUCNNQ6V66WNTJS", None),
    ("eu-west-2", "PostgreSQL"): ("U68XNF6AK6CZ9TEH", None),
    ("eu-west-2", "MariaDB"): ("BYDWTFVWSZV75EEU", None),
    ("eu-west-2", "Aurora MySQL"): ("GW7CKS6ZPYWVZZHE", "AVGH84BRU9Y2Q7RJ"),
    ("eu-west-2", "Aurora PostgreSQL"): ("RCMGFJ5A795AXC9S", "4C7HEANN73TDRCH5"),
    ("eu-west-1", "MySQL"): ("MRDVYYXX8QBKHWKD", None),
    ("eu-west-1", "PostgreSQL"): ("FE9UWZZFBSVTKCVT", None),
    ("eu-west-1", "MariaDB"): ("3A3FR2AJMSBQ9SG2", None),
    ("eu-west-1", "Aurora MySQL"): ("SCS4NX448D2AYK6K", "BZ76QDHZWZ76APQ6"),
    ("eu-west-1", "Aurora PostgreSQL"): ("3UKM8N9KQC5QG7KS", "7HGTA8PJ5ZWX2RC2"),
    ("us-east-1", "MySQL"): ("WPQAFKY87PKPA7PX", None),
    ("us-east-1", "PostgreSQL"): ("AHVT2C6WP2BB5BXQ", None),
    ("us-east-1", "MariaDB"): ("746KK4645QA9UP4N", None),
    ("us-east-1", "Aurora MySQL"): ("96BNVCQMQ2NWA87N", "QT7646QRC2QTZDZV"),
    ("us-east-1", "Aurora PostgreSQL"): ("2ZHR9JHFG9TJUAZB", "6VA5UEK8VFCNBSTZ"),
    ("af-south-1", "MySQL"): ("X8HRCGYSNEWC42X9", None),
    ("af-south-1", "PostgreSQL"): ("NX3H9H2BSUAXUUZ7", None),
    ("af-south-1", "MariaDB"): ("KEYBNR5ZTWCYPD5F", None),
    ("af-south-1", "Aurora MySQL"): ("R5UH9V38YADTP8M4", "RXTURWU9D6D98MMB"),
    ("af-south-1", "Aurora PostgreSQL"): ("CYU5WPUFDF4627AM", "B5RA9MN7Q2AF7Q98"),
}


@pytest.mark.parametrize(("key", "skus"), sorted(RDS_PROXY.items()), ids=str)
def test_b4_rds_proxy_names_one_sku_per_target_engine(
    key: tuple[str, str], skus: tuple[str, str | None]
) -> None:
    region, engine = key
    vcpu, acu = skus
    context = {"$db_engine": engine}
    assert _named(RDS, "rds_proxy", "target_vcpu_hours", region, None, context) == {vcpu}
    got = _named(RDS, "rds_proxy", "target_acu_hours", region, None, context)
    if acu is None:  # AWS lists the Serverless v2 proxy charge for Aurora engines only
        assert isinstance(got, CouldntPrice) and got.reason == "no_sku"
    else:
        assert got == {acu}


# --- B5: CloudFront is charged by edge location, not by the customer's Region ----------------
#
# "You will only be charged fees specific to the edge locations from which the content was
# actually delivered" (CloudFront pay-as-you-go pricing, read 31 Dec 2026). The rows carry no
# ``regionCode``: ``fromLocation`` (transfer) or ``location`` (requests) is the edge area, and
# "South Africa, Kenya, Nigeria, Egypt, and Middle East" is priced apart from Europe. A UK app
# whose viewers are in Lagos pays that area's rate, not Europe's, so no Region names the row.


def test_b5_cloudfront_rows_are_per_edge_area_and_carry_no_region() -> None:
    attrs = [d["product"]["attributes"] for d in CLOUDFRONT]
    assert {a.get("regionCode", "") for a in attrs} == {""}  # request rows list it empty
    assert {a.get("fromRegionCode", "") for a in attrs} == {""}  # transfer rows too
    out = {
        a["fromLocation"]: d
        for d, a in zip(CLOUDFRONT, attrs, strict=True)
        if a.get("transferType") == "CloudFront Outbound" and a["fromLocation"] != "Any"
    }
    europe = rows_from_price_list("AmazonCloudFront", "", [json.dumps(out["Europe"])], FETCHED)
    africa = rows_from_price_list(
        "AmazonCloudFront", "", [json.dumps(out["South Africa"])], FETCHED
    )
    assert (_first_paid(europe), _first_paid(africa)) == (Decimal("0.085"), Decimal("0.110"))


def _first_paid(rows: list[RateRow]) -> Decimal:
    """The first tier priced above zero (the first 10 TB a month)."""
    paid = [r for r in rows if r.usd > 0]
    return min(paid, key=lambda r: Decimal(r.attrs["begin_range"])).usd


@pytest.mark.parametrize("region", REGIONS)
@pytest.mark.parametrize(
    ("option_id", "driver"),
    [
        ("cloudfront_payg", "gb_out"),
        ("cloudfront_payg", "requests"),
        ("s3_cloudfront", "cf_gb_out"),
        ("s3_cloudfront", "cf_requests"),
    ],
)
def test_b5_cloudfront_is_couldnt_price_with_the_edge_reason(
    region: str, option_id: str, driver: str
) -> None:
    got = _named(CLOUDFRONT, option_id, driver, region, None, {"$instance_type": "m5.large"})
    assert isinstance(got, CouldntPrice) and got.reason == "edge_location", got
    term = next(t for t in CATALOGUE.options[option_id].cost if t.driver == driver)
    card = RateCard(_region_rows(CLOUDFRONT, "AmazonCloudFront", region), [], TODAY)
    rate = term_rate(term, region, None, card, {})
    assert isinstance(rate, CouldntPrice) and rate.reason == "edge_location"


def test_b5_the_edge_reason_is_said_in_plain_words() -> None:
    from cloudoptics.costmap.deploy.tune import reason_text

    text = reason_text("edge_location")
    assert "viewers" in text and "CloudFront" in text


# --- The bill path: Aurora storage configuration and RDS engine from the bill's own rows ------


def _line(usage: str, qty: str, cost: str) -> PricedLine:
    return PricedLine("db-1", usage, Decimal(qty), Decimal(cost), True, "AmazonRDS")


def _rds_card(region: str) -> RateCard:
    return RateCard(_region_rows(RDS, "AmazonRDS", region), [], TODAY)


@pytest.mark.parametrize(
    ("lines", "on_io"),
    [
        (
            [
                _line("EUW2-InstanceUsage:db.r6g.large", "1440", "437.76"),
                _line("EUW2-Aurora:StorageUsage", "100", "10"),
                _line("EUW2-Aurora:StorageIOUsage", "1000000000", "200"),
            ],
            False,
        ),
        (
            [
                _line("EUW2-InstanceUsageIOOptimized:db.r6g.large", "1440", "568.8"),
                _line("EUW2-Aurora:IO-OptimizedStorageUsage", "100", "22.5"),
            ],
            True,
        ),
    ],
    ids=["standard", "io_optimized"],
)
def test_aurora_bill_names_its_storage_configuration(lines: list[PricedLine], on_io: bool) -> None:
    """A Standard cluster's bill holds I/O lines, which both configurations' terms name: they say
    nothing of the storage configuration. The instance and storage lines do."""
    option = CATALOGUE.options["aurora_provisioned"]
    billed = billed_quantities(lines, option, "eu-west-2", _rds_card("eu-west-2"))
    assert isinstance(billed, Billed), billed
    facts = bill_facts(lines, billed, 30)
    assert facts["aurora_io_optimized"] is on_io
    if not on_io:
        assert facts["io_share"] == _q(Decimal("200") / Decimal("647.76"))
        assert facts["qty:io_requests"] > 0


def test_rds_bill_is_counted_under_its_engine_and_deployment() -> None:
    option = CATALOGUE.options["rds_instance"]
    lines = [
        _line("EUW2-Multi-AZUsage:db.m5.large", "720", "296.64"),
        _line("EUW2-RDS:Multi-AZ-GP3-Storage", "100", "26.6"),
    ]
    card = _rds_card("eu-west-2")
    got = billed_quantities(lines, option, "eu-west-2", card, context={"$db_engine": "PostgreSQL"})
    assert isinstance(got, Billed), got
    assert dict(got.quantity) == {"instance_hours": Decimal(720), "storage_gb_months": Decimal(100)}
    # The engine not read: the line matches every open-source engine's row; nothing is counted.
    got = billed_quantities(lines, option, "eu-west-2", card)
    assert isinstance(got, CouldntPrice) and got.reason == "many_skus"


@pytest.mark.parametrize(
    ("engine", "read"),
    [("postgres", True), ("oracle-ee", False), ("aurora-postgresql", False), (None, False)],
)
def test_the_report_job_counts_an_rds_bill_under_the_engine_read(
    engine: str | None, read: bool
) -> None:
    """``deploy_jobs._bill`` fills ``$db_engine`` from the snapshot's ``node.db_engine``; an
    engine the Price List doesn't price, or none read, leaves the bill uncounted (never another
    engine's rows), also where one engine alone lists the class (review #262 S2: the card here
    then holds PostgreSQL's rows only, so nothing else would stop the line matching them)."""
    from dataclasses import replace

    from deploy_helpers import static, workload

    from cloudoptics.costmap.deploy.types import CouldntCheck
    from cloudoptics.costmap.deploy_jobs import _bill

    w = replace(workload("db", "aws:111122223333:eu-west-2:rds_instance:db-1"), region="eu-west-2")
    lines = [
        PricedLine(
            w.primary_node,
            "EUW2-Multi-AZUsage:db.m5.large",
            Decimal(720),
            Decimal("296.64"),
            True,
            "AmazonRDS",
        ),
        PricedLine(
            w.primary_node,
            "EUW2-RDS:Multi-AZ-GP3-Storage",
            Decimal(100),
            Decimal("26.6"),
            True,
            "AmazonRDS",
        ),
    ]
    joined = {"workload.kind": "rds", "node.db_engine": engine}
    full = _rds_card("eu-west-2")
    one = replace(full, rows=[r for r in full.rows if r.attrs.get("databaseEngine") in ONE_ENGINE])
    for card in (full, one):
        facts = _bill(w, CouldntCheck("x", "x"), static(), joined, {}, lines, card, CATALOGUE, 30)
        assert facts["read"] is read
        assert ("qty:instance_hours" in facts) is read


#: A card where PostgreSQL alone lists the class: its rows and the rows of no engine (the
#: other engines' rows and the Outpost decoys left out).
ONE_ENGINE = (None, "PostgreSQL")


def test_every_price_reason_has_words() -> None:
    from typing import get_args

    from cloudoptics.costmap.deploy.tune import _price_reason
    from cloudoptics.costmap.options.rates import Reason
    from cloudoptics.costmap.report.copy import PRICE_LOOKUP_KEYS

    assert set(get_args(Reason)) <= PRICE_LOOKUP_KEYS
    assert _price_reason(CouldntPrice("edge_location", "x")) == "edge_location"


def test_fixtures_are_the_named_real_files() -> None:
    """Each fixture is one Price List version, named in the README with its publication date;
    the RDS and API Gateway rows are of the four Regions only (what ``GetProducts`` returns with
    the ``regionCode`` filter)."""
    readme = (FIXTURES / "README.md").read_text(encoding="utf-8")
    for name, docs in (
        ("price_list_rds_four_regions.json", RDS),
        ("price_list_apigw_four_regions.json", APIGW),
        ("price_list_cloudfront_edge.json", CLOUDFRONT),
    ):
        versions = {(d["serviceCode"], d["version"], d["publicationDate"]) for d in docs}
        assert len(versions) == 1, name
        service, version, published = versions.pop()
        assert f"| `{name}` | {service} | {version} | {published} |" in readme, name
    for docs in (RDS, APIGW):
        assert {d["product"]["attributes"]["regionCode"] for d in docs} == set(REGIONS)
    assert (len(RDS), len(APIGW), len(CLOUDFRONT)) == (291, 36, 32)


# --- Review #262 (31 Dec 2026): M23 prices a cluster only as one class's bill; RDS engines only


def _m23(lines: list[PricedLine], region: str = "eu-west-2", **facts: object) -> Any:
    """M23 on the bill facts the report job reads from ``lines`` (a 30-day period)."""
    from test_deploy_tune import build, run

    card = _rds_card(region)
    billed = billed_quantities(lines, CATALOGUE.options["aurora_provisioned"], region, card)
    assert isinstance(billed, Billed), billed
    bill = {k: v for k, v in bill_facts(lines, billed, 30).items() if k != "read"}
    extra = {
        "node.db_class": "db.r6g.large",
        "node.db_engine": "aurora-mysql",
        "workload.kind": "aurora",
        **facts,
    }
    ctx = build("m23", rates=card, region=region, bill=bill, extra_facts=extra)
    return bill, run(ctx, ("M23",)).get("M23")


def test_m23_prices_a_one_class_cluster_from_its_own_bill() -> None:
    """A Standard Aurora MySQL cluster of two db.r6g.large instances, eu-west-2 (real rows:
    0.304 and 0.395 an instance-hour, storage 0.10 and 0.225 a GB-month, I/O 0.0000002). The
    switch saves the I/O and costs the instance and storage differences, on the bill's own
    quantities scaled to a 730-hour month."""
    lines = [
        _line("EUW2-InstanceUsage:db.r6g.large", "1440", "437.76"),
        _line("EUW2-Aurora:StorageUsage", "200", "20"),
        _line("EUW2-Aurora:StorageIOUsage", "2000000000", "400"),
    ]
    bill, got = _m23(lines)
    assert bill["aurora_mixed"] is False and bill["aurora_io_optimized"] is False
    hours, gb, ios = (
        bill[f"qty:{d}"] for d in ("instance_hours", "storage_gb_months", "io_requests")
    )
    assert hours == Decimal(1460)
    want = ios * Decimal("0.0000002") - hours * Decimal("0.091") - gb * Decimal("0.125")
    assert got.status == "recommended", got
    assert abs(Decimal(str(got.saving.p50)) - want) < Decimal("0.00001"), (got.saving, want)


def test_m23_a_cluster_of_two_instance_classes_is_couldnt_check() -> None:
    """Review #262 B1, probe P4b. A writer db.r6g.large and a reader db.r6g.4xlarge (real
    eu-west-2 rows: 2.434 and 3.164 an hour for the 4xlarge). Priced at one class the switch
    showed 551.52 a month; the cluster's own figure is about 85. M23 prices one class only, so a
    bill of two is couldn't check, with words that say why; never a saving."""
    lines = [
        _line("EUW2-InstanceUsage:db.r6g.large", "720", "218.88"),
        _line("EUW2-InstanceUsage:db.r6g.4xl", "720", "1752.48"),
        _line("EUW2-Aurora:StorageUsage", "200", "20"),
        _line("EUW2-Aurora:StorageIOUsage", "3500000000", "700"),
    ]
    bill, got = _m23(lines)
    assert bill["aurora_mixed"] is True
    assert (got.status, got.reason_key) == ("couldnt_check", "aurora_mixed")
    assert got.saving is None
    # A context that names one class (``$db_class``) leaves the other class's lines to no term:
    # they still make the bill mixed.
    option = CATALOGUE.options["aurora_provisioned"]
    card = _rds_card("eu-west-2")
    one = billed_quantities(lines, option, "eu-west-2", card, context={"$db_class": "db.r6g.large"})
    assert isinstance(one, Billed) and set(one.unnamed) == {"instanceusage:db.r6g.4xl"}
    assert bill_facts(lines, one, 30)["aurora_mixed"] is True


def test_m23_serverless_capacity_counts_in_the_share_and_is_never_priced_as_provisioned() -> None:
    """Review #262 B1, probe P4. A provisioned writer (db.r6g.large) and a Serverless v2 reader
    (12 ACU on average), eu-west-2. The ACU line is no provisioned term's, yet the switch
    reprices it (0.14 to 0.19 an ACU-hour): I/O is 300 of 1,768.32 a month, 17%, under AWS's
    25%, and the switch costs about 229 a month more. The share counts the ACU line, so M23 is
    not detected; and a mixed cluster M23 would detect is couldn't check, never a saving."""
    lines = [
        _line("EUW2-InstanceUsage:db.r6g.large", "730", "221.92"),
        _line("EUW2-Aurora:ServerlessV2Usage", "8760", "1226.40"),
        _line("EUW2-Aurora:StorageUsage", "200", "20"),
        _line("EUW2-Aurora:StorageIOUsage", "1500000000", "300"),
    ]
    bill, got = _m23(lines)
    assert bill["aurora_mixed"] is True
    assert bill["io_share"] == _q(Decimal("300") / Decimal("1768.32"))
    assert got is None or got.status != "recommended", got
    heavy = [*lines[:3], _line("EUW2-Aurora:StorageIOUsage", "15000000000", "3000")]
    bill, got = _m23(heavy)
    assert bill["io_share"] >= Decimal("0.25")
    assert (got.status, got.reason_key) == ("couldnt_check", "aurora_mixed")


def _cluster_m23(classes: tuple[str, ...], lines: list[PricedLine]) -> tuple[Any, ...]:
    """The snapshot facts of an Aurora MySQL cluster with instances of ``classes``, the report
    job's bill facts of ``lines`` (``deploy_jobs._bill``), M23 on both, and the refs the report
    asks for (``aurora_refs``), as the report job joins them (review #262 RN6: the reviewer's
    R1, R2 and R7)."""
    from dataclasses import replace

    from deploy_helpers import static, workload
    from test_deploy_tune import build, run

    from cloudoptics.costmap.deploy.joined import snapshot_facts
    from cloudoptics.costmap.deploy.types import CouldntCheck
    from cloudoptics.costmap.deploy_jobs import _bill, aurora_refs
    from cloudoptics.costmap.model import MapNodeRecord

    region, acct = "eu-west-2", "111122223333"

    def node(kind: str, native: str, **attrs: Any) -> MapNodeRecord:
        return MapNodeRecord(
            f"aws:{acct}:{region}:{native}", kind, native, acct, region, attrs=attrs
        )

    cluster = node("rds_cluster", "cluster:c1", Engine="aurora-mysql")
    members = [
        node("rds_instance", f"db:i{i}", DBInstanceClass=c, Engine="aurora-mysql")
        for i, c in enumerate(classes)
    ]
    nodes = {n.node_id: n for n in (cluster, *members)}
    w = replace(workload(kind="db", primary=cluster.node_id, nodes=tuple(nodes)), region=region)
    snap = snapshot_facts(w, nodes, [], {})
    card = _rds_card(region)
    facts = _bill(w, CouldntCheck("x", "x"), static(), snap, {}, lines, card, CATALOGUE, 30)
    bill = {k: v for k, v in facts.items() if k != "read"}
    got = run(build("m23", rates=card, region=region, bill=bill, extra_facts=dict(snap)), ("M23",))
    return snap, facts, got.get("M23"), aurora_refs([(region, snap)], CATALOGUE, card)


AURORA_STORAGE_LINE = _line("EUW2-Aurora:StorageUsage", "200", "20")
HEAVY_IO_LINE = _line("EUW2-Aurora:StorageIOUsage", "15000000000", "3000")


def test_m23_on_a_mixed_cluster_gives_the_bills_reason_before_the_snapshots() -> None:
    """Review #262 RN6, the reviewer's R1 (mutant K2): a writer db.r6g.large, a reader
    db.r6g.4xlarge and a Serverless v2 reader, I/O-heavy (real eu-west-2 rates). Its snapshot
    class is unknown too, so M23 must give the reason that says why (``aurora_mixed``), not the
    snapshot's; and the report asks for no price."""
    lines = [
        _line("EUW2-InstanceUsage:db.r6g.large", "720", "218.88"),
        _line("EUW2-InstanceUsage:db.r6g.4xl", "720", "1752.48"),
        _line("EUW2-Aurora:ServerlessV2Usage", "2920", "408.80"),
        AURORA_STORAGE_LINE,
        HEAVY_IO_LINE,
    ]
    classes = ("db.r6g.large", "db.r6g.4xlarge", "db.serverless")
    snap, facts, got, asked = _cluster_m23(classes, lines)
    assert snap["node.db_class"] is None and facts["aurora_mixed"] is True
    assert (got.status, got.reason_key) == ("couldnt_check", "aurora_mixed")
    assert asked == []


def test_m23_two_serverless_readers_both_count_in_the_share() -> None:
    """Review #262 RN6, the reviewer's R7 (mutant K3): two Serverless v2 readers bill the same
    usage type on two lines; both ACU costs count in the I/O share."""

    def acu(reader: str) -> PricedLine:
        usage = "EUW2-Aurora:ServerlessV2Usage"
        return PricedLine(reader, usage, Decimal(2920), Decimal("408.80"), True, "AmazonRDS")

    one = _line("EUW2-InstanceUsage:db.r6g.large", "720", "218.88")
    lines = [one, acu("db-2"), acu("db-3"), AURORA_STORAGE_LINE, HEAVY_IO_LINE]
    _, facts, got, _ = _cluster_m23(("db.r6g.large", "db.serverless", "db.serverless"), lines)
    whole = Decimal("218.88") + 2 * Decimal("408.80") + Decimal(20) + Decimal(3000)
    assert facts["aurora_mixed"] is True
    assert facts["io_share"] == _q(Decimal(3000) / whole)
    assert (got.status, got.reason_key) == ("couldnt_check", "aurora_mixed")


def test_m23_on_a_serverless_only_cluster_says_why_never_later() -> None:
    """Review #262 RN1, the reviewer's R2: a cluster whose only instances are Serverless v2
    bills no instance hours. M23 says why it can't price the switch (``aurora_mixed``), never
    that the bill fills in at the next daily cost update, which it never would."""
    lines = [_line("EUW2-Aurora:ServerlessV2Usage", "8760", "1226.40"), AURORA_STORAGE_LINE]
    lines.append(HEAVY_IO_LINE)
    _, facts, got, asked = _cluster_m23(("db.serverless", "db.serverless"), lines)
    assert facts["aurora_mixed"] is True and "qty:instance_hours" not in facts
    assert (got.status, got.reason_key) == ("couldnt_check", "aurora_mixed")
    assert asked == []


def test_m23_on_an_io_optimized_cluster_says_its_bill_counts_no_io() -> None:
    """Review #262 RN1: an I/O-Optimized cluster's bill has no I/O line (AWS charges no I/O
    there), so M23 can't price the way back to Standard storage. It says so, for good, never
    that the bill fills in at the next daily cost update (real eu-west-2 rates: 0.395 an
    instance-hour, 0.225 a GB-month)."""
    from cloudoptics.costmap.deploy.tune import reason_text

    lines = [
        _line("EUW2-InstanceUsageIOOptimized:db.r6g.large", "1440", "568.80"),
        _line("EUW2-Aurora:IO-OptimizedStorageUsage", "200", "45"),
    ]
    _, facts, got, _ = _cluster_m23(("db.r6g.large", "db.r6g.large"), lines)
    assert facts["aurora_io_optimized"] is True and facts["aurora_mixed"] is False
    assert "qty:io_requests" not in facts
    assert (got.status, got.reason_key) == ("couldnt_check", "aurora_io_not_billed")
    words = reason_text("aurora_io_not_billed")
    assert "I/O-Optimized" in words and "daily" not in words


def test_m23_couldnt_check_has_words() -> None:
    from cloudoptics.costmap.deploy.tune import reason_text

    words = reason_text("aurora_mixed")
    assert "Serverless" in words
    # Review #262 RN5: a cluster resized during the month runs one size now, yet its bill
    # holds two; the words say what the bill shows, not what the cluster runs.
    assert "was billed for more than one instance size" in words
    assert "runs more than one" not in words


# --- AURORA-IO-SHARE (review #280 S1, 1 Jan 2027): the I/O share is of the lines the switch prices

#: A one-class Standard Aurora MySQL cluster, eu-west-2 (real rates: 0.304 an instance-hour,
#: 0.10 a GB-month, 0.0000002 an I/O): I/O is 400 of the 857.76 the switch reprices, 46.6%.
IO_CORE = [
    _line("EUW2-InstanceUsage:db.r6g.large", "1440", "437.76"),
    _line("EUW2-Aurora:StorageUsage", "200", "20"),
    _line("EUW2-Aurora:StorageIOUsage", "2000000000", "400"),
]
#: Lines of the same cluster the switch does not reprice, with the usage types the AmazonRDS
#: bulk offer lists for eu-west-2 (20261218175724, in the reviews of #262 and #280): backup
#: storage beyond the free allowance, Backtrack's change records, Global Database's replicated
#: write I/O, snapshot export and RDS Extended Support. Each has one price, the same under
#: Standard and I/O-Optimized. Their amounts are the bill's list costs.
BACKUP = _line("EUW2-Aurora:BackupUsage", "22727", "500")
BACKTRACK = _line("EUW2-Aurora:BacktrackUsage", "25000000000", "300")
OTHER_AURORA = (
    "Aurora:BackupUsage",
    "Aurora:BacktrackUsage",
    "Aurora:ReplicatedWriteIO",
    "Aurora:SnapshotExportToS3",
    "ExtendedSupport:Yr1-Yr2:AuroraMySQL2",
)


def _m23_saving(bill: dict[str, Any]) -> Decimal:
    """M23's saving on a one-class cluster's quantities (``test_m23_prices_a_one_class_...``):
    the I/O saved less the instance and storage differences; no other line enters it."""
    hours, gb, ios = (
        bill[f"qty:{d}"] for d in ("instance_hours", "storage_gb_months", "io_requests")
    )
    return ios * Decimal("0.0000002") - hours * Decimal("0.091") - gb * Decimal("0.125")


def test_m23_lines_the_switch_does_not_reprice_never_screen_it_out() -> None:
    """Review #280 S1 (probe PQ3): the cluster's backup and Backtrack lines cost the same under
    both storage configurations, so they cannot change the switch's saving, and the 25% screen
    only chooses what M23 prices (ADR-024: "screening only"). AWS: "To find out whether it lowers
    costs for your workload, compare your instance, storage, and I/O costs under both
    configurations" (Amazon Aurora storage, read 1 Jan 2027). With 800 a month of backup and
    Backtrack, the switch is still priced and proposed at the same saving (247.35 a month), and
    a line of another service (data transfer) changes nothing either."""
    transfer = PricedLine(
        "db-1", "EUW2-DataTransfer-Out-Bytes", Decimal(5000), Decimal(450), True, "AWSDataTransfer"
    )
    bill, got = _m23([*IO_CORE, BACKUP, BACKTRACK, transfer])
    assert bill["aurora_mixed"] is False and bill["aurora_io_optimized"] is False
    assert bill["io_share"] == _q(Decimal(400) / Decimal("857.76"))
    assert got is not None and got.status == "recommended", got
    want = _m23_saving(bill)
    assert want > Decimal(200)
    assert abs(Decimal(str(got.saving.p50)) - want) < Decimal("0.00001"), (got.saving, want)
    _, alone = _m23(IO_CORE)
    assert alone is not None and alone.saving.p50 == got.saving.p50


@pytest.mark.parametrize("usage", OTHER_AURORA, ids=lambda u: u)
def test_no_line_the_switch_prices_the_same_counts_in_the_share(usage: str) -> None:
    """Backup, Backtrack, replicated write I/O, snapshot export and Extended Support are priced
    the same under both configurations (AmazonRDS bulk offer, eu-west-2, 20261218175724; Amazon
    Aurora pricing, read 1 Jan 2027): none of them is in the share's denominator."""
    bill, _ = _m23([*IO_CORE, _line(f"EUW2-{usage}", "1000", "100")])
    assert bill["io_share"] == _q(Decimal(400) / Decimal("857.76"))


#: A cluster whose I/O is exactly a quarter of what the switch reprices (real rates as above):
#: 1,500 instance-hours (456), 90 GB-months (9), 775 million I/Os (155): 155 of 620.
QUARTER = [
    _line("EUW2-InstanceUsage:db.r6g.large", "1500", "456"),
    _line("EUW2-Aurora:StorageUsage", "90", "9"),
    _line("EUW2-Aurora:StorageIOUsage", "775000000", "155"),
]


def test_m23_at_a_quarter_of_the_repriced_lines_is_priced() -> None:
    """At exactly 25% M23 is priced ("25% or more", Amazon Aurora storage), its saving worked out
    from the quantities; one I/O line a fifth lower and it is not (the screen)."""
    bill, got = _m23(QUARTER)
    assert bill["io_share"] == Decimal("0.25")
    assert got is not None, bill
    want = _m23_saving(bill)
    assert abs(Decimal(str(got.saving.p50)) - want) < Decimal("0.00001"), (got.saving, want)
    below = [*QUARTER[:2], _line("EUW2-Aurora:StorageIOUsage", "774000000", "154.8")]
    bill, got = _m23(below)
    assert bill["io_share"] < Decimal("0.25")
    assert got is None, got


@pytest.mark.parametrize("partial", [None, Decimal(1)])
@pytest.mark.parametrize("which", [0, 1, 2], ids=["instance", "storage", "io"])
def test_a_repriced_line_without_its_list_cost_leaves_the_share_unknown(
    which: int, partial: Decimal | None
) -> None:
    """A line the switch reprices whose list cost is missing, or only partly there (the report
    job sums the list cost of the lines that have one, with ``list_complete`` false when any
    lacks it), leaves the share unknown: never worked out on part of the base, which would
    read high or low. M23 is then not proposed."""
    lines = list(IO_CORE)
    x = lines[which]
    lines[which] = PricedLine(
        x.node_id, x.usage_type, x.usage_quantity, partial, False, x.service_code
    )
    bill, got = _m23(lines)
    assert "io_share" not in bill
    assert got is None or got.status != "recommended", got


def test_a_line_the_switch_does_not_reprice_never_makes_the_share_unknown() -> None:
    """A backup line without its list cost is not in the share's base, so the share stands."""
    backup = PricedLine("db-1", "EUW2-Aurora:BackupUsage", Decimal(22727), None, False, "AmazonRDS")
    bill, got = _m23([*IO_CORE, backup])
    assert bill["io_share"] == _q(Decimal(400) / Decimal("857.76"))
    assert got is not None and got.status == "recommended", got


def test_an_rds_bill_says_nothing_of_aurora_storage() -> None:
    """Review #262 N5 (mutant G2): an RDS DB instance's bill names its deployment option, not an
    Aurora storage configuration; the Aurora facts stay unset."""
    option = CATALOGUE.options["rds_instance"]
    lines = [
        _line("EUW2-Multi-AZUsage:db.m5.large", "720", "296.64"),
        _line("EUW2-RDS:Multi-AZ-GP3-Storage", "100", "26.6"),
    ]
    card = _rds_card("eu-west-2")
    billed = billed_quantities(
        lines, option, "eu-west-2", card, context={"$db_engine": "PostgreSQL"}
    )
    assert isinstance(billed, Billed) and billed.variants == {"multi_az"}
    facts = bill_facts(lines, billed, 30)
    assert facts["read"] is True
    assert not {"aurora_io_optimized", "aurora_mixed", "io_share"} & set(facts)


@pytest.mark.parametrize("engine", ["aurora-postgresql", "aurora-mysql"])
def test_an_aurora_engine_on_an_rds_workload_is_not_counted(engine: str) -> None:
    """Review #262 S2, probe P3. An Aurora instance reads as its own ``rds`` workload when its
    cluster was not read; ``rds_instance`` is the RDS DB instance option, so its bill is not
    counted under it (an Aurora engine's rows would name the Aurora instance SKU)."""
    from dataclasses import replace

    from deploy_helpers import static, workload

    from cloudoptics.costmap.deploy.types import CouldntCheck
    from cloudoptics.costmap.deploy_jobs import _bill

    w = replace(workload("db", "aws:111122223333:eu-west-2:rds_instance:db-1"), region="eu-west-2")
    node = w.primary_node
    lines = [
        PricedLine(
            node,
            "EUW2-InstanceUsage:db.r6g.large",
            Decimal(720),
            Decimal("218.88"),
            True,
            "AmazonRDS",
        ),
        PricedLine(node, "EUW2-Aurora:StorageUsage", Decimal(100), Decimal(10), True, "AmazonRDS"),
    ]
    joined = {"workload.kind": "rds", "node.db_engine": engine}
    card = _rds_card("eu-west-2")
    facts = _bill(w, CouldntCheck("x", "x"), static(), joined, {}, lines, card, CATALOGUE, 30)
    assert facts["read"] is False
    assert "qty:instance_hours" not in facts


#: Review #262 S4: the weekly check fetches and checks each ``$db_engine`` ref for every engine
#: it is listed for: (option, driver) -> the engines, and the SKUs in eu-west-2.
CHECKED_ENGINES = {
    ("rds_instance", "storage_gb_months"): ("MySQL", "PostgreSQL", "MariaDB"),
    ("rds_instance", "provisioned_iops_months"): ("MySQL", "PostgreSQL", "MariaDB"),
    ("rds_proxy", "target_vcpu_hours"): (
        "MySQL", "PostgreSQL", "MariaDB", "Aurora MySQL", "Aurora PostgreSQL",
    ),
    ("rds_proxy", "target_acu_hours"): ("Aurora MySQL", "Aurora PostgreSQL"),
}  # fmt: skip


@pytest.mark.parametrize("region", REGIONS)
def test_the_weekly_check_takes_each_engine_ref_once_per_engine(region: str) -> None:
    from cloudoptics.costmap.deploy_jobs import checkable_refs

    for (option_id, driver), engines in CHECKED_ENGINES.items():
        option = CATALOGUE.options[option_id]
        ref = _term(option_id, driver)
        got = [
            r
            for r in checkable_refs(option)
            if r.filters.get("usagetype__bare") == ref.filters.get("usagetype__bare")
            and r.filters.get("productFamily") == ref.filters.get("productFamily")
        ]
        variants = sorted(ref.by_variant) or [None]
        assert sorted(
            (r.filters["databaseEngine"], r.filters.get("deploymentOption")) for r in got
        ) == sorted(
            (e, ref.by_variant[v]["deploymentOption"] if v else None)
            for e in engines
            for v in variants
        ), (option_id, driver)
        card = RateCard(_region_rows(RDS, "AmazonRDS", region), [], TODAY)
        for filled in got:
            rows = card.sku_rows(filled, region, None, {})
            assert not isinstance(rows, CouldntPrice) and len({r.sku for r in rows}) == 1, filled


def test_a_db_engine_ref_lists_the_engines_it_is_checked_for() -> None:
    """Review #262 S4: the weekly check fetches a ``$db_engine`` ref once per engine it lists,
    so such a ref must list them, and a ref without ``$db_engine`` lists none."""
    filters = {"productFamily": "Database Storage", "databaseEngine": "$db_engine"}
    with pytest.raises(ValueError, match="engines"):
        PriceRef(service="AmazonRDS", filters=filters)
    with pytest.raises(ValueError, match="engines"):
        PriceRef(service="AmazonRDS", filters={"productFamily": "Database Storage"}, engines=["X"])
    assert PriceRef(service="AmazonRDS", filters=filters, engines=["MySQL"]).engines == ["MySQL"]


def test_the_report_asks_for_m23s_prices() -> None:
    """Review #262 S4: an Aurora cluster's M23 prices (its class under both storage
    configurations, and the storage and I/O rows) are recorded as missing when the cache has
    none, so the daily run fetches them and records them as asked."""
    from cloudoptics.costmap.deploy_jobs import aurora_refs

    extra = {
        "node.db_class": "db.r6g.large",
        "node.db_engine": "aurora-postgresql",
        "workload.kind": "aurora",
    }
    empty = RateCard([], [], TODAY)
    got = aurora_refs([("eu-west-2", extra)], CATALOGUE, empty)
    instance = sorted(
        r.filters["usagetype__contains"] for r, _ in got if "instanceType" in r.filters
    )
    assert instance == ["InstanceUsage:", "InstanceUsageIOOptimized:"]
    assert {r.filters.get("databaseEngine") for r, _ in got if "instanceType" in r.filters} == {
        "Aurora PostgreSQL"
    }
    assert {region for _, region in got} == {"eu-west-2"}
    assert len(got) == 5  # two instance, two storage, one I/O
    # Cached: nothing missing. Not one class, or not Aurora: nothing asked.
    assert aurora_refs([("eu-west-2", extra)], CATALOGUE, _rds_card("eu-west-2")) == []
    assert aurora_refs([("eu-west-2", {**extra, "node.db_class": None})], CATALOGUE, empty) == []
    assert aurora_refs([("eu-west-2", {**extra, "workload.kind": "rds"})], CATALOGUE, empty) == []
