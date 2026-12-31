"""The option catalogue against real Price List rows (review of 22 Dec 2026).

The rows in ``fixtures/pricing/price_list_eu_west_2_*.json`` are copied verbatim from the public
Price List bulk files for eu-west-2 (publication 10 Dec 2026, fetched 22 Dec 2026; see the
fixtures README). Every cost term below must name exactly one SKU there, for every variant:
zero or two SKUs is "couldn't price" in a customer's report.

Decoys are kept on purpose: the Arm and Windows Fargate rows, the Outposts and trust-store load
balancer rows, the Standard-IA DynamoDB rows, the annotation S3 requests, the Multi-AZ gp3
volume and the regional NAT gateway rows.
"""

from __future__ import annotations

import json
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from cloudoptics.costmap.deploy.simulate import price_vector, term_rate
from cloudoptics.costmap.options.catalogue import load_catalogue
from cloudoptics.costmap.options.rates import CouldntPrice, Rate, RateCard, rows_from_price_list

FIXTURES = Path(__file__).parent / "fixtures" / "pricing"
REGION = "eu-west-2"
FETCHED = datetime(2026, 12, 22, tzinfo=UTC)
TODAY = date(2026, 12, 22)
CATALOGUE = load_catalogue()


def _card() -> RateCard:
    rows = []
    for name in ("price_list_eu_west_2_compute.json", "price_list_eu_west_2_other.json"):
        docs: list[dict[str, Any]] = json.loads((FIXTURES / name).read_text(encoding="utf-8"))
        by_service: dict[str, list[str]] = {}
        for doc in docs:
            by_service.setdefault(doc["serviceCode"], []).append(json.dumps(doc))
        for service, strings in by_service.items():
            rows += rows_from_price_list(service, REGION, strings, FETCHED)
    return RateCard(rows, [], TODAY)


CARD = _card()

# (option, driver, variant, context) -> the one SKU the term must name in eu-west-2.
EXPECTED: dict[tuple[str, str, str | None], str] = {
    # Lambda: Arm rows sit in their own "-ARM" groups; no row has a cpuArchitecture attribute.
    ("lambda_event", "requests", "x86_64"): "NDYBVXT3KB548Z2A",
    ("lambda_event", "requests", "arm64"): "D4TPQYY66DKTZWX9",
    ("lambda_event", "gb_seconds", "x86_64"): "RP9RSZYUC96SQ4G2",
    ("lambda_event", "gb_seconds", "arm64"): "VGMFG9KJ58Z2FK83",
    ("lambda_event", "provisioned_gb_seconds", "x86_64"): "6DB7ZBYMK456XGDS",
    ("lambda_event", "provisioned_gb_seconds", "arm64"): "R3GWNF3BTY7YBVEK",
    ("lambda_event", "provisioned_duration_gb_seconds", "x86_64"): "W62XX94KDFQQKBSD",
    ("lambda_event", "provisioned_duration_gb_seconds", "arm64"): "PEJVYYJ4CHDCSJYJ",
    # Fargate: Arm rows carry cpuArchitecture "ARM" and an "-ARM-" usage type; x86 rows neither.
    ("ecs_fargate", "vcpu_seconds", "x86_64"): "G265XVYY5YDS48U6",
    ("ecs_fargate", "vcpu_seconds", "arm64"): "YEJBN6TMUWD8EV8P",
    ("ecs_fargate", "mem_gb_seconds", "x86_64"): "JPX9CCYJS97M953T",
    ("ecs_fargate", "mem_gb_seconds", "arm64"): "ZHQV69PSVX9PGWTQ",
    ("ecs_fargate", "eph_storage_gb_seconds_over_20", "x86_64"): "MNPE4XE52USH274T",
    ("ecs_fargate", "eph_storage_gb_seconds_over_20", "arm64"): "MNPE4XE52USH274T",
    ("ecs_express_mode", "vcpu_seconds", "x86_64"): "G265XVYY5YDS48U6",
    ("ecs_express_mode", "vcpu_seconds", "arm64"): "YEJBN6TMUWD8EV8P",
    ("ecs_express_mode", "mem_gb_seconds", "x86_64"): "JPX9CCYJS97M953T",
    ("ecs_express_mode", "mem_gb_seconds", "arm64"): "ZHQV69PSVX9PGWTQ",
    ("ecs_express_mode", "eph_storage_gb_seconds_over_20", "x86_64"): "MNPE4XE52USH274T",
    ("ecs_express_mode", "eph_storage_gb_seconds_over_20", "arm64"): "MNPE4XE52USH274T",
    ("ecs_express_mode", "alb_share", "x86_64"): "6AP766DZF74JPTE2",
    ("ecs_express_mode", "alb_share", "arm64"): "6AP766DZF74JPTE2",
    # The same class of bug elsewhere: a usage-type substring also caught other products.
    ("alb", "alb_hours", None): "6AP766DZF74JPTE2",
    ("alb", "lcu_hours", None): "D4JRRS3AFPHRV7RF",
    ("alb", "public_ipv4_hours", None): "CB3E2ZKHCN8Y7SYP",
    ("nlb", "nlb_hours", None): "QSWHNGUEGEPBSPC6",
    ("nlb", "nlcu_hours", None): "T9SXURTB56US7RTF",
    ("dynamodb_on_demand", "read_request_units", None): "C3KVQJC3P2UZ6DKW",
    ("dynamodb_on_demand", "write_request_units", None): "6PCERDN3NMDKW474",
    ("dynamodb_on_demand", "storage_gb_months", None): "8BMKSHZNW5CVQKKZ",
    ("dynamodb_provisioned", "rcu_hours", None): "VK9WXJVG792JCF2F",
    ("dynamodb_provisioned", "wcu_hours", None): "DMNA43P5TCVJGDWW",
    ("dynamodb_provisioned", "storage_gb_months", None): "8BMKSHZNW5CVQKKZ",
    ("s3_cloudfront", "s3_get_requests", None): "3D99223WSVTX96UP",
    ("ec2_on_demand", "ebs_gb_months", None): "MJ9PYUE89BCM5XDZ",
    ("ecs_ec2", "ebs_gb_months", None): "MJ9PYUE89BCM5XDZ",
    ("eks_ec2_nodes", "ebs_gb_months", None): "MJ9PYUE89BCM5XDZ",
    ("nat_gateway", "nat_hours", None): "D8BXG95NJW6MV3B3",
    ("nat_gateway", "nat_gb_processed", None): "ZECE57EY4F96YNAQ",
    ("ecs_managed_instances", "management_fee_instance_hours", None): "9MU76SP8U9HWJB99",
}
CONTEXT = {"$instance_type": "m5.large", "$operating_system": "Linux"}


def _term(option_id: str, driver: str) -> Any:
    [term] = [t for t in CATALOGUE.options[option_id].cost if t.driver == driver]
    return term


@pytest.mark.parametrize(("key", "sku"), sorted(EXPECTED.items(), key=str), ids=str)
def test_each_term_names_exactly_one_real_sku(key: tuple[str, str, str | None], sku: str) -> None:
    option_id, driver, variant = key
    ref = _term(option_id, driver).price_ref
    got = CARD.sku_rows(ref, REGION, variant, CONTEXT)
    assert not isinstance(got, CouldntPrice), got
    assert {r.sku for r in got} == {sku}


@pytest.mark.parametrize("option_id", ["lambda_event", "ecs_fargate", "ecs_express_mode"])
def test_every_term_and_variant_of_the_arm_options_is_covered(option_id: str) -> None:
    option = CATALOGUE.options[option_id]
    assert option.variants == ["x86_64", "arm64"]
    for term in option.cost:
        for variant in option.variants:
            assert (option_id, term.driver, variant) in EXPECTED


EXPECTED_RATES = {
    # USD per unit from the rows themselves; Fargate per hour → per second.
    ("lambda_event", "x86_64"): {
        "requests": Decimal("0.0000002000"),
        # Tiered: the list rate is the highest priced tier (the first, 0 to 6 billion GB-s).
        "gb_seconds": Decimal("0.0000166667"),
        "provisioned_gb_seconds": Decimal("0.0000048304"),
        "provisioned_duration_gb_seconds": Decimal("0.0000112709"),
    },
    ("lambda_event", "arm64"): {
        "requests": Decimal("0.0000002000"),
        "gb_seconds": Decimal("0.0000133334"),
        "provisioned_gb_seconds": Decimal("0.0000038643"),
        "provisioned_duration_gb_seconds": Decimal("0.0000090167"),
    },
    ("ecs_fargate", "x86_64"): {
        "vcpu_seconds": Decimal("0.0465600000") / 3600,
        "mem_gb_seconds": Decimal("0.0051100000") / 3600,
        "eph_storage_gb_seconds_over_20": Decimal("0.0001290000") / 3600,
    },
    ("ecs_fargate", "arm64"): {
        "vcpu_seconds": Decimal("0.0372500000") / 3600,
        "mem_gb_seconds": Decimal("0.0040900000") / 3600,
        "eph_storage_gb_seconds_over_20": Decimal("0.0001290000") / 3600,
    },
}


@pytest.mark.parametrize(("key", "rates"), sorted(EXPECTED_RATES.items()), ids=str)
def test_moves_m24_and_m25_price_for_both_architectures(
    key: tuple[str, str], rates: dict[str, Decimal]
) -> None:
    option_id, variant = key
    option = CATALOGUE.options[option_id]
    for driver, usd in rates.items():
        assert term_rate(_term(option_id, driver), REGION, variant, CARD) == usd, driver
    pv = price_vector(option, variant, REGION, CARD)
    assert not isinstance(pv, CouldntPrice), pv
    assert dict(pv.terms) == {d: float(u) for d, u in rates.items()}


@pytest.mark.parametrize("variant", ["x86_64", "arm64"])
def test_express_mode_prices_for_both_architectures(variant: str) -> None:
    pv = price_vector(CATALOGUE.options["ecs_express_mode"], variant, REGION, CARD)
    assert not isinstance(pv, CouldntPrice), pv
    assert dict(pv.terms)["alb_share"] == float(Decimal("0.0264600000"))


# --- #181 review B1: Windows on Fargate is not priced at Linux rates -----------------------


def _fargate_present(option_id: str, platform: str | None) -> Any:
    from cloudoptics.costmap.deploy.simulate import OptionConfig, ScalingRule
    from cloudoptics.costmap.deploy.types import UnitSize

    return OptionConfig(
        option_id=option_id,
        variant="x86_64",
        unit=UnitSize(1.0, 2.0, "task"),
        floor_how=(1,) * 168,
        ceiling=2,
        rule=ScalingRule("fixed", None, 1),
        min_units=1,
        mem_gb=None,
        provisioned_concurrency=0,
        front_door="none",
        platform=platform,
    )


@pytest.mark.parametrize("option_id", ["ecs_fargate", "ecs_express_mode"])
def test_windows_fargate_is_couldnt_price_never_linux_rates(option_id: str) -> None:
    """Windows tasks bill their own vCPU, memory and OS-licence rows (all in the fixture);
    they are not modelled, so a Windows workload on Fargate or Express Mode is "couldn't
    price", never the x86 Linux rates."""
    from deploy_helpers import workload

    from cloudoptics.costmap.deploy.simulate import price
    from cloudoptics.costmap.deploy_jobs import present_row

    option = CATALOGUE.options[option_id]
    windows = price_vector(option, "x86_64", REGION, CARD, platform="windows")
    assert isinstance(windows, CouldntPrice) and "Windows" in windows.detail
    linux = price_vector(option, "x86_64", REGION, CARD, platform="linux")
    assert not isinstance(linux, CouldntPrice)
    q = {"vcpu_seconds": 3600.0, "mem_gb_seconds": 7200.0}
    assert isinstance(price(q, option, "x86_64", REGION, CARD, platform="windows"), CouldntPrice)
    from dataclasses import replace

    w = replace(workload("ecs_service"), region=REGION)
    row = present_row(w, _fargate_present(option_id, "windows"), option, q, CARD)
    assert row.status == "couldnt_price"
    assert row.list_month_usd is None
    assert present_row(w, _fargate_present(option_id, "linux"), option, q, CARD).status == (
        "listed"
    )


# --- #181 review I2: the load balancer terms in us-east-1 and eu-west-1 --------------------


def _elb_card() -> RateCard:
    docs: list[dict[str, Any]] = json.loads(
        (FIXTURES / "price_list_elb_us_east_1_eu_west_1.json").read_text(encoding="utf-8")
    )
    rows = []
    for region in ("us-east-1", "eu-west-1"):
        mine = [json.dumps(d) for d in docs if d["product"]["attributes"]["regionCode"] == region]
        rows += rows_from_price_list("AWSELB", region, mine, FETCHED)
    return RateCard(rows, [], TODAY)


# us-east-1 has no Region prefix; eu-west-1's is "EU-". Both keep the Outposts, trust-store
# and reserved-LCU decoys (real rows, publication 10 Dec 2026).
ELB_EXPECTED = {
    ("us-east-1", "alb", "alb_hours"): "37CUWUT8GSNQEPUV",
    ("us-east-1", "alb", "lcu_hours"): "P2XGEJ8N3KU52WA8",
    ("us-east-1", "nlb", "nlb_hours"): "YKBGGP5EBGDU9T5W",
    ("us-east-1", "nlb", "nlcu_hours"): "XZ2DR556MD28P9WJ",
    ("us-east-1", "ecs_express_mode", "alb_share"): "37CUWUT8GSNQEPUV",
    ("eu-west-1", "alb", "alb_hours"): "T29JAP5UEZ7HXAM7",
    ("eu-west-1", "alb", "lcu_hours"): "YE8QE7GMG9794PDX",
    ("eu-west-1", "nlb", "nlb_hours"): "ZEBJ6Q6SEUWPQG9R",
    ("eu-west-1", "nlb", "nlcu_hours"): "HWQC4ZB5JT7D9CQC",
    ("eu-west-1", "ecs_express_mode", "alb_share"): "T29JAP5UEZ7HXAM7",
}


@pytest.mark.parametrize(("key", "sku"), sorted(ELB_EXPECTED.items()), ids=str)
def test_load_balancer_terms_name_one_sku_in_other_regions(
    key: tuple[str, str, str], sku: str
) -> None:
    region, option_id, driver = key
    ref = _term(option_id, driver).price_ref
    got = _elb_card().sku_rows(ref, region, "x86_64", None)
    assert not isinstance(got, CouldntPrice), got
    assert {r.sku for r in got} == {sku}


# --- T17: data transfer between Availability Zones (DC21, 26 Dec 2026) ----------------------
#
# Copied verbatim from the public AWSDataTransfer bulk files (version 20261216201215, fetched
# 26 Dec 2026; fixtures README). Each Region lists one charged product for traffic between its
# zones (``transferType`` "IntraRegion", ``<prefix>-DataTransfer-Regional-Bytes``, 0.01 USD a GB;
# us-east-1 has no prefix) beside the ``xAZ-In`` / ``xAZ-Out`` rows at 0.00. The decoys: those,
# the internet outbound row and two London-Ireland rows, all with ``fromRegionCode`` eu-west-2.
DT_DOCS: list[dict[str, Any]] = json.loads(
    (FIXTURES / "price_list_data_transfer_intra_region.json").read_text(encoding="utf-8")
)
INTRA_REGION = {
    "af-south-1": "BSKNS9ERBM7JPTQY",
    "eu-west-1": "F8E5RBBTWDY6X6HP",
    "eu-west-2": "AZWZGVDMDUNKBDTF",
    "us-east-1": "PNUBVW4CPC8XA46W",
}


def _get_products(ref: Any, region: str) -> list[str]:
    """``GetProducts`` as documented: every filter of ``price_source.api_filters`` (TERM_MATCH
    equal, CONTAINS a substring; names and values case-insensitive), the Region included."""
    from cloudoptics.costmap import price_source

    out = []
    for doc in DT_DOCS:
        attrs = {k.lower(): str(v).lower() for k, v in doc["product"]["attributes"].items()}
        attrs["productfamily"] = doc["product"]["productFamily"].lower()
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


@pytest.mark.parametrize("driver", ["gb_out_of_az", "gb_into_az"])
@pytest.mark.parametrize(("region", "sku"), sorted(INTRA_REGION.items()))
def test_t17_cross_az_terms_name_the_regional_bytes_product(
    region: str, sku: str, driver: str
) -> None:
    """The bill records cross-zone traffic as ``DataTransfer-Regional-Bytes``, one line for each
    side, each at the same rate (CUR guide; EC2 pricing "$0.01/GB in each direction"). So both
    drivers name that one product, and the call to AWS returns it alone: the 0.00 ``xAZ`` rows
    never reach the card."""
    ref = _term("cross_az_transfer", driver).price_ref
    docs = _get_products(ref, region)
    assert [json.loads(d)["product"]["sku"] for d in docs] == [sku]
    card = RateCard(rows_from_price_list(ref.service, region, docs, FETCHED), [], TODAY)
    rate = card.resolve(ref, region, None)
    assert isinstance(rate, Rate), rate
    assert (rate.sku, rate.usd, rate.unit) == (sku, Decimal("0.0100000000"), "GB")
    # The card's own exact match names it among every row the Region lists in the fixture
    # (the decoys too), whatever the API filter returned.
    own = [json.dumps(d) for d in DT_DOCS if d["product"]["attributes"]["fromRegionCode"] == region]
    whole = RateCard(rows_from_price_list(ref.service, region, own, FETCHED), [], TODAY)
    named = whole.sku_rows(ref, region)
    assert not isinstance(named, CouldntPrice) and {r.sku for r in named} == {sku}


def test_t17_a_gb_between_zones_is_billed_on_both_sides_once() -> None:
    """One GB that leaves one zone and enters another is one GB out (the sender's line) and one
    GB in (the receiver's line): 0.02 USD in eu-west-2, never 0.01 (one side missed) or 0.04."""
    option = CATALOGUE.options["cross_az_transfer"]
    region = "eu-west-2"
    card = RateCard(
        rows_from_price_list("AWSDataTransfer", region, _get_products(_xaz(), region), FETCHED),
        [],
        TODAY,
    )
    assert [t.driver for t in option.cost] == ["gb_out_of_az", "gb_into_az"]
    rates = [card.resolve(t.price_ref, region, None) for t in option.cost]
    assert all(isinstance(r, Rate) for r in rates), rates
    assert sum(r.usd * 1 for r in rates if isinstance(r, Rate)) == Decimal("0.0200000000")
    # DC21 is settled (usage type, product and both directions pinned): no medium cap is left.
    assert option.confidence_rules == []


def test_t17_one_gb_from_the_bill_prices_at_two_cents_through_the_pricing_sum() -> None:
    """Review #239 N4, the test that must hold before any path fills the cross-AZ drivers. CUR
    shows one GB moved between zones as two ``{Region}-DataTransfer-Regional-Bytes`` line items
    of 1 GB, one for each side ("you'll see two `DataTransfer-Regional-Bytes` line items for
    each data transfer"). Through the pricing sum (``simulate.price``: quantity x rate over the
    cost terms) that GB costs what the bill charges for the two lines, 0.02 USD: one line per
    driver. Both drivers filled from both lines is 0.04; one side only is 0.01.

    The usage type is regional transfer, not cross-AZ only: the Price List describes the product
    as "regional data transfer - in/out/between EC2 AZs or using elastic IPs or ELB", and the EC2
    page charges public or Elastic IPv4 and other-VPC IPv6 traffic at the same rate (ADR-024
    §3.3). A driver filled from it carries all of that."""
    from cloudoptics.costmap.deploy.simulate import price

    option = CATALOGUE.options["cross_az_transfer"]
    region = "eu-west-2"
    card = RateCard(
        rows_from_price_list("AWSDataTransfer", region, _get_products(_xaz(), region), FETCHED),
        [],
        TODAY,
    )
    [product] = _get_products(_xaz(), region)
    [term] = json.loads(product)["terms"]["OnDemand"].values()
    [dim] = term["priceDimensions"].values()
    assert "in/out/between EC2 AZs or using elastic IPs" in dim["description"]
    lines = [  # CUR's shape: one line per side, each 1 GB at the listed rate
        {"line_item_usage_type": "EUW2-DataTransfer-Regional-Bytes", "usage": Decimal(1)},
        {"line_item_usage_type": "EUW2-DataTransfer-Regional-Bytes", "usage": Decimal(1)},
    ]
    rate = Decimal(dim["pricePerUnit"]["USD"])
    billed = sum(line["usage"] * rate for line in lines)
    assert billed == Decimal("0.02")
    one_line_each = {"gb_out_of_az": 1.0, "gb_into_az": 1.0}
    assert price(one_line_each, option, None, region, card) == billed  # type: ignore[arg-type]
    both_from_both = {"gb_out_of_az": 2.0, "gb_into_az": 2.0}
    assert price(both_from_both, option, None, region, card) == Decimal("0.04")  # type: ignore[arg-type]
    one_side = {"gb_out_of_az": 1.0}
    assert price(one_side, option, None, region, card) == Decimal("0.01")  # type: ignore[arg-type]


def test_t17_the_moves_and_the_catalogue_share_one_cross_az_ref() -> None:
    """Architecture move M7 subtracts the same inter-AZ price: one ref, so one fetch and one
    ``aws_price_listed`` row serve both."""
    from cloudoptics.costmap.arch import prices
    from cloudoptics.costmap.price_source import ref_key

    for term in CATALOGUE.options["cross_az_transfer"].cost:
        assert term.price_ref == prices.inter_az() == _xaz()
        assert ref_key(term.price_ref, "eu-west-2") == ref_key(prices.inter_az(), "eu-west-2")


def _xaz() -> Any:
    from cloudoptics.costmap.options.schema import PriceRef

    return PriceRef(
        service="AWSDataTransfer",
        filters={"transferType": "IntraRegion", "usagetype__bare": "DataTransfer-Regional-Bytes"},
    )


def test_fixtures_readme_names_each_real_files_versions() -> None:
    """#181 review M3: each service's file has its own Price List version; the README lists
    every one exactly (service, version, publication date)."""
    readme = (FIXTURES / "README.md").read_text(encoding="utf-8")
    for name in (
        "price_list_eu_west_2_compute.json",
        "price_list_eu_west_2_other.json",
        "price_list_elb_us_east_1_eu_west_1.json",
        "price_list_data_transfer_intra_region.json",
    ):
        assert f"`{name}`" in readme, name
        docs = json.loads((FIXTURES / name).read_text(encoding="utf-8"))
        for service, version, published in {
            (d["serviceCode"], d["version"], d["publicationDate"]) for d in docs
        }:
            assert f"| {service} | {version} | {published} |" in readme, (name, service)
    assert "20261210235912 / `publicationDate`" not in readme  # the one-version claim
