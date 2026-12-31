"""The rate card (ADR-024 §3.2, plan Task 11): pure resolution of catalogue price refs against
cached Price List rows and Spot history. No AWS call and no database here."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from cloudoptics.costmap.options.rates import (
    STALE_AFTER_DAYS,
    STALE_MESSAGE,
    CouldntPrice,
    Rate,
    RateCard,
    RateRow,
    SpotPoint,
    bare_usage_type,
    concrete,
    matches,
    rows_from_price_list,
)
from cloudoptics.costmap.options.schema import PriceRef

FIXTURES = Path(__file__).parent / "fixtures" / "pricing"
TODAY = date(2026, 12, 20)
FETCHED = datetime(2026, 12, 14, 5, 10, tzinfo=UTC)


def price_list(name: str) -> list[str]:
    docs: list[dict[str, Any]] = json.loads((FIXTURES / name).read_text(encoding="utf-8"))
    return [json.dumps(d) for d in docs]


def ec2_rows(fetched: datetime = FETCHED, region: str = "us-east-1") -> list[RateRow]:
    return rows_from_price_list("AmazonEC2", region, price_list("ec2_products.json"), fetched)


EC2_REF = PriceRef(
    service="AmazonEC2",
    filters={
        "instanceType": "$instance_type",
        "operatingSystem": "$operating_system",
        "tenancy": "Shared",
        "preInstalledSw": "NA",
        "capacitystatus": "Used",
    },
)
CTX = {"$instance_type": "m7g.large", "$operating_system": "Linux"}


def test_rows_follow_the_documented_shape() -> None:
    rows = ec2_rows()
    assert {r.sku for r in rows} == {"FAKESKUEC2LINUX", "FAKESKUEC2WIN"}
    linux = next(r for r in rows if r.sku == "FAKESKUEC2LINUX")
    assert linux.usd == Decimal("0.1000000000") and linux.unit == "Hrs"
    assert linux.version == "20261211000000"
    assert linux.publication_date == datetime(2026, 12, 11, tzinfo=UTC)
    assert linux.effective_date == datetime(2026, 12, 1, tzinfo=UTC)
    assert linux.attrs["instanceType"] == "m7g.large"
    assert linux.attrs["begin_range"] == "0" and linux.attrs["end_range"] == "Inf"
    assert linux.term.startswith("OnDemand/")


def test_resolver_one_sku() -> None:
    card = RateCard(ec2_rows(), [], TODAY)
    rate = card.resolve(EC2_REF, "us-east-1", None, CTX)
    assert isinstance(rate, Rate)
    assert rate.sku == "FAKESKUEC2LINUX"
    assert rate.usd == Decimal("0.1000000000")
    assert rate.version == "20261211000000"
    assert rate.publication_date == datetime(2026, 12, 11, tzinfo=UTC)
    # Matching is case-insensitive (the Filter docs: TERM_MATCH is not case sensitive).
    lower = card.resolve(EC2_REF, "us-east-1", None, {**CTX, "$operating_system": "linux"})
    assert isinstance(lower, Rate) and lower.sku == "FAKESKUEC2LINUX"
    # unit_convert: an hourly rate per second.
    per_second = PriceRef(
        service="AmazonEC2", filters=EC2_REF.filters, unit_convert="per_hour_to_per_second"
    )
    converted = card.resolve(per_second, "us-east-1", None, CTX)
    assert isinstance(converted, Rate)
    assert converted.usd == Decimal("0.1000000000") / 3600


def test_zero_or_many_skus_couldnt_price() -> None:
    card = RateCard(ec2_rows(), [], TODAY)
    none = card.resolve(EC2_REF, "us-east-1", None, {**CTX, "$instance_type": "m9z.huge"})
    assert isinstance(none, CouldntPrice) and none.reason == "no_sku"
    many_ref = PriceRef(service="AmazonEC2", filters={"instanceType": "m7g.large"})
    many = card.resolve(many_ref, "us-east-1", None, {})
    assert isinstance(many, CouldntPrice) and many.reason == "many_skus"
    assert "2" in many.detail
    # A placeholder the caller did not fill is not guessed.
    missing = card.resolve(EC2_REF, "us-east-1", None, {"$instance_type": "m7g.large"})
    assert isinstance(missing, CouldntPrice) and missing.reason == "no_sku"
    assert "$operating_system" in missing.detail


def test_region_missing_couldnt_price() -> None:
    card = RateCard(ec2_rows(), [], TODAY)
    result = card.resolve(EC2_REF, "us-gov-west-1", None, CTX)
    assert isinstance(result, CouldntPrice) and result.reason == "region_missing"
    failed = RateCard(ec2_rows(), [], TODAY, failed={("AmazonEC2", "eu-west-2")})
    result = failed.resolve(EC2_REF, "eu-west-2", None, CTX)
    assert isinstance(result, CouldntPrice) and result.reason == "refresh_failed"


def test_stale_rates_block_pricing() -> None:
    old = datetime.combine(TODAY - timedelta(days=STALE_AFTER_DAYS + 1), datetime.min.time(), UTC)
    card = RateCard(ec2_rows(old), [], TODAY)
    result = card.resolve(EC2_REF, "us-east-1", None, CTX)
    assert isinstance(result, CouldntPrice) and result.reason == "stale"
    assert result.detail == STALE_MESSAGE == "prices are out of date; we'll try again"
    edge = datetime.combine(TODAY - timedelta(days=STALE_AFTER_DAYS), datetime.min.time(), UTC)
    assert isinstance(
        RateCard(ec2_rows(edge), [], TODAY).resolve(EC2_REF, "us-east-1", None, CTX), Rate
    )


#: The last fetch at the 35-day edge, by UTC day: fresh at 00:30 UTC on the edge day, stale at
#: 23:30 UTC the day before. Read 10 hours behind UTC, the fresh one fell on the day before; read
#: 1 hour (Lagos) or 14 hours ahead, the stale one fell on the edge day.
EDGE_DAY = TODAY - timedelta(days=STALE_AFTER_DAYS)
FRESH_AT = datetime.combine(EDGE_DAY, datetime.min.time(), UTC) + timedelta(minutes=30)
STALE_AT = FRESH_AT - timedelta(hours=1)
SESSION_ZONES = pytest.mark.parametrize(
    "zone", [timezone(timedelta(hours=h)) for h in (-10, 1, 14)], ids=["-10", "+1", "+14"]
)


def _read_in(zone: timezone) -> tuple[datetime, datetime]:
    fresh, stale = FRESH_AT.astimezone(zone), STALE_AT.astimezone(zone)
    assert fresh.utcoffset() == stale.utcoffset() == zone.utcoffset(None)
    return fresh, stale


@SESSION_ZONES
def test_stale_counts_utc_days_whatever_zone_the_fetch_was_read_in(zone: timezone) -> None:
    """The database hands ``fetched_at`` over in its session's zone; the 35 days count UTC days,
    as ``today`` is a UTC day (``price_source.load_rate_card`` callers pass a UTC now's date)."""
    fresh, stale = _read_in(zone)
    ok = RateCard(ec2_rows(fresh), [], TODAY).resolve(EC2_REF, "us-east-1", None, CTX)
    assert isinstance(ok, Rate), ok
    old = RateCard(ec2_rows(stale), [], TODAY).resolve(EC2_REF, "us-east-1", None, CTX)
    assert old == CouldntPrice("stale", STALE_MESSAGE)


@SESSION_ZONES
def test_spot_stale_counts_utc_days_whatever_zone_the_fetch_was_read_in(zone: timezone) -> None:
    """The same rule on the Region's last Spot fetch (``aws_spot_fetch.fetched_at``)."""
    fresh, stale = _read_in(zone)
    points = [_spot("use1-az1", _day(40), "0.0100")]
    ok = RateCard([], points, TODAY, spot_fetched={"us-east-1": fresh})
    assert ok.spot_p50("us-east-1", ["use1-az1"], "m7g.large") == Decimal("0.0100")
    old = RateCard([], points, TODAY, spot_fetched={"us-east-1": stale})
    assert old.spot_p50("us-east-1", ["use1-az1"], "m7g.large") == CouldntPrice(
        "stale", STALE_MESSAGE
    )


def _with_version(rows: list[RateRow], version: str, usd: str, fetched: datetime) -> list[RateRow]:
    from dataclasses import replace

    return [replace(r, version=version, usd=Decimal(usd), fetched_at=fetched) for r in rows]


def test_versions_never_mixed_in_one_card() -> None:
    older = _with_version(ec2_rows(), "20261101000000", "0.0900000000", FETCHED - timedelta(7))
    newer = ec2_rows()
    # The newer fetch lacks the Windows SKU: the card still never borrows it from the older one.
    newer = [r for r in newer if r.sku != "FAKESKUEC2WIN"]
    card = RateCard(older + newer, [], TODAY)
    assert card.versions() == {"AmazonEC2": {"us-east-1": "20261211000000"}}
    linux = card.resolve(EC2_REF, "us-east-1", None, CTX)
    assert isinstance(linux, Rate) and linux.version == "20261211000000"
    windows = card.resolve(EC2_REF, "us-east-1", None, {**CTX, "$operating_system": "Windows"})
    assert isinstance(windows, CouldntPrice) and windows.reason == "no_sku"
    # Input order does not matter (S49).
    assert RateCard(newer + older, [], TODAY).versions() == card.versions()


def test_the_card_reads_the_newest_published_version_not_the_latest_write() -> None:
    """Review #239 S1: the newest version AWS published (``publicationDate``, then ``version``),
    as ``price_source.CURRENT_RATES`` reads it. A run that started later and wrote an older
    version never makes it current; the version breaks a tie of ``publicationDate``."""
    from dataclasses import replace

    newer = ec2_rows()  # 20261211000000, published 2026-12-11
    published = newer[0].publication_date
    older = [
        replace(
            r,
            version="20261101000000",
            publication_date=published - timedelta(days=40),
            fetched_at=FETCHED + timedelta(hours=1),
        )
        for r in ec2_rows()
    ]
    assert RateCard(older + newer, [], TODAY).versions() == {
        "AmazonEC2": {"us-east-1": "20261211000000"}
    }
    same_day = _with_version(ec2_rows(), "20261211000001", "0.0900000000", FETCHED - timedelta(1))
    assert RateCard(newer + same_day, [], TODAY).versions() == {
        "AmazonEC2": {"us-east-1": "20261211000001"}
    }


# The real shape: Arm duration has its own group; no Lambda row has a cpuArchitecture attribute.
LAMBDA_REF = PriceRef(
    service="AWSLambda",
    by_variant={
        "x86_64": {"group": "AWS-Lambda-Duration", "usagetype__bare": "Lambda-GB-Second"},
        "arm64": {"group": "AWS-Lambda-Duration-ARM", "usagetype__bare": "Lambda-GB-Second-ARM"},
    },
)


def test_tiers_applied_at_monthly_position() -> None:
    rows = rows_from_price_list(
        "AWSLambda", "us-east-1", price_list("lambda_duration_tiered.json"), FETCHED
    )
    card = RateCard(rows, [], TODAY)
    t1, t2, t3 = Decimal("0.00003"), Decimal("0.00002"), Decimal("0.00001")
    # Entirely inside tier 1.
    assert card.tiered(LAMBDA_REF, "us-east-1", Decimal(1000), Decimal(0), "arm64") == 1000 * t1
    # Straddles tiers 1 and 2: the account has already used 5.9 billion GB-s this month.
    got = card.tiered(LAMBDA_REF, "us-east-1", Decimal(2 * 10**8), Decimal("5.9e9"), "arm64")
    assert got == Decimal(10**8) * t1 + Decimal(10**8) * t2
    # From inside tier 2 into the open-ended tier 3.
    got = card.tiered(LAMBDA_REF, "us-east-1", Decimal(2 * 10**9), Decimal("14e9"), "arm64")
    assert got == Decimal(10**9) * t2 + Decimal(10**9) * t3
    assert card.tiered(LAMBDA_REF, "us-east-1", Decimal(0), Decimal(0), "arm64") == 0
    x86 = card.tiered(LAMBDA_REF, "us-east-1", Decimal(1), Decimal(0), "x86_64")
    assert isinstance(x86, CouldntPrice) and x86.reason == "no_sku"
    # resolve() never picks one tier: a SKU with several price dimensions goes through tiered().
    first = card.resolve(LAMBDA_REF, "us-east-1", "arm64")
    assert isinstance(first, CouldntPrice) and first.reason == "tiered"


DT_REF = PriceRef(
    service="AWSDataTransfer",
    filters={"transferType": "AWS Outbound", "fromRegionCode": "us-east-1"},
)


def test_free_first_tier_is_never_the_price() -> None:
    """Review #168 I1: a SKU whose first tier is a free allowance ("0.0000000000" from
    beginRange 0) must not resolve to $0; resolve() refuses and tiered() prices by position."""
    rows = rows_from_price_list(
        "AWSDataTransfer", "us-east-1", price_list("data_transfer_free_tier.json"), FETCHED
    )
    assert any(r.usd == 0 for r in rows)
    card = RateCard(rows, [], TODAY)
    got = card.resolve(DT_REF, "us-east-1", None)
    assert isinstance(got, CouldntPrice) and got.reason == "tiered"
    # Past the free allowance the paid tier applies; inside it nothing is charged.
    assert card.tiered(DT_REF, "us-east-1", Decimal(50), Decimal(0)) == 0
    assert card.tiered(DT_REF, "us-east-1", Decimal(100), Decimal(50)) == Decimal(50) * Decimal(
        "0.1"
    )
    assert card.tiered(DT_REF, "us-east-1", Decimal(10), Decimal(20000)) == Decimal("0.5")


def _spot(az: str, at: datetime, usd: str, itype: str = "m7g.large") -> SpotPoint:
    return SpotPoint("us-east-1", az, itype, "Linux/UNIX", at, Decimal(usd))


def _day(n: int) -> datetime:
    return datetime.combine(TODAY, datetime.min.time(), UTC) - timedelta(days=n)


#: The Spot job last ran for us-east-1 yesterday.
SPOT_OK = {"us-east-1": datetime.combine(TODAY, datetime.min.time(), UTC) - timedelta(days=1)}


def test_spot_stale_when_the_job_has_not_run_for_35_days() -> None:
    """Review #168 I2: the Spot price in force 60 days ago is still the latest point, but the job
    has not confirmed it since: stale, the same 35-day rule as Price List rates."""
    points = [_spot("use1-az1", _day(70), "0.0100")]
    ran = datetime.combine(TODAY, datetime.min.time(), UTC)
    old = RateCard([], points, TODAY, spot_fetched={"us-east-1": ran - timedelta(days=60)})
    got = old.spot_p50("us-east-1", ["use1-az1"], "m7g.large")
    assert got == CouldntPrice("stale", STALE_MESSAGE)
    edge = ran - timedelta(days=STALE_AFTER_DAYS)
    fresh = RateCard([], points, TODAY, spot_fetched={"us-east-1": edge})
    assert fresh.spot_p50("us-east-1", ["use1-az1"], "m7g.large") == Decimal("0.0100")
    never = RateCard([], points, TODAY)
    missing = never.spot_p50("us-east-1", ["use1-az1"], "m7g.large")
    assert isinstance(missing, CouldntPrice) and missing.reason == "region_missing"


def test_spot_by_az_id() -> None:
    points = [
        _spot("use1-az1", _day(40), "0.0100"),
        _spot("use1-az2", _day(40), "0.0300"),
        _spot("use1-az4", _day(40), "0.0900"),
    ]
    card = RateCard([], points, TODAY, spot_fetched=SPOT_OK)
    assert card.spot_p50("us-east-1", ["use1-az1"], "m7g.large") == Decimal("0.0100")
    assert card.spot_p50("us-east-1", ["use1-az4"], "m7g.large") == Decimal("0.0900")
    # The customer's AZ ids, never names: an id we have no history for couldn't be priced.
    missing = card.spot_p50("us-east-1", ["use1-az9"], "m7g.large")
    assert isinstance(missing, CouldntPrice) and missing.reason == "no_sku"
    other = card.spot_p50("us-east-1", ["use1-az1"], "c7g.large")
    assert isinstance(other, CouldntPrice)


def test_spot_p50_30_days() -> None:
    # 0.01 holds from before the window until day 10, then 0.05 for the last 10 days: the
    # time-weighted median over the 30-day window is 0.01 (20 of 30 days).
    points = [
        _spot("use1-az1", _day(45), "0.0100"),
        _spot("use1-az1", _day(10), "0.0500"),
        # Outside the window and superseded: ignored.
        _spot("use1-az1", _day(60), "0.9000"),
    ]
    card = RateCard([], points, TODAY, spot_fetched=SPOT_OK)
    assert card.spot_p50("us-east-1", ["use1-az1"], "m7g.large") == Decimal("0.0100")
    flipped = [
        _spot("use1-az1", _day(45), "0.0100"),
        _spot("use1-az1", _day(20), "0.0500"),
    ]
    flipped_card = RateCard([], flipped, TODAY, spot_fetched=SPOT_OK)
    assert flipped_card.spot_p50("us-east-1", ["use1-az1"], "m7g.large") == Decimal("0.0500")
    # Two AZs weigh equally.
    two = [_spot("use1-az1", _day(40), "0.0100"), _spot("use1-az2", _day(40), "0.0300")]
    two_card = RateCard([], two, TODAY, spot_fetched=SPOT_OK)
    p50 = two_card.spot_p50("us-east-1", ["use1-az1", "use1-az2"], "m7g.large")
    assert p50 in (Decimal("0.0100"), Decimal("0.0300"))


def test_spot_ref_routes_to_history() -> None:
    card = RateCard([], [_spot("use1-az1", _day(40), "0.0100")], TODAY, spot_fetched=SPOT_OK)
    ref = PriceRef(
        service="EC2SpotHistory",
        filters={"instanceType": "$instance_type", "productDescription": "$operating_system"},
    )
    rate = card.resolve(
        ref,
        "us-east-1",
        "spot",
        {"$instance_type": "m7g.large", "$operating_system": "Linux/UNIX", "az_ids": "use1-az1"},
    )
    assert isinstance(rate, Rate) and rate.usd == Decimal("0.0100") and rate.unit == "Hrs"


def test_every_catalogue_ref_is_resolvable_shape() -> None:
    """Each catalogue price_ref names a service and filters the card can match locally; a
    CloudFront ref waits for the viewers' edge location, never the Region (PRICES-2)."""
    from cloudoptics.costmap.options.catalogue import load_catalogue
    from cloudoptics.costmap.options.rates import concrete

    for option in load_catalogue().options.values():
        for term in option.cost:
            if term.price_ref is None:
                continue
            for variant in option.variants or [None]:
                ref = concrete(
                    term.price_ref,
                    variant,
                    {"$instance_type": "m7g.large", "$operating_system": "Linux",
                     "$db_class": "db.r7g.large", "$db_engine": "MySQL"},
                )  # fmt: skip
                if "$edge_location" in term.price_ref.filters.values():
                    assert isinstance(ref, CouldntPrice) and ref.reason == "edge_location"
                    continue
                assert isinstance(ref, PriceRef), (option.id, term.driver)
                assert not any(v.startswith("$") for v in ref.filters.values())


# --- the filter language: exact usage types and per-variant filters (review 22 Dec 2026) ---


@pytest.mark.parametrize(
    ("usagetype", "bare", "hit"),
    [
        ("EUW2-Fargate-GB-Hours", "Fargate-GB-Hours", True),
        ("EUW2-Fargate-ARM-GB-Hours", "Fargate-GB-Hours", False),
        ("EUW2-Fargate-Windows-GB-Hours", "Fargate-GB-Hours", False),
        ("USE1-Fargate-GB-Hours", "fargate-gb-hours", True),
        # eu-west-1 uses "EU-"; us-east-1 Lambda rows have no Region prefix at all.
        ("EU-Request", "Request", True),
        ("Request", "Request", True),
        ("Request-ARM", "Request", False),
        ("Global-Request", "Request", False),
        ("EUW2-Outposts-LoadBalancerUsage", "LoadBalancerUsage", False),
        ("EUW2-TS-LoadBalancerUsage", "LoadBalancerUsage", False),
    ],
)
def test_bare_usage_type_is_an_exact_match_without_the_region_prefix(
    usagetype: str, bare: str, hit: bool
) -> None:
    assert matches({"usagetype": usagetype}, {"usagetype__bare": bare}) is hit


BY_VARIANT = PriceRef(
    service="AWSLambda",
    by_variant={
        "x86_64": {"group": "AWS-Lambda-Duration", "usagetype__bare": "Lambda-GB-Second"},
        "arm64": {"group": "AWS-Lambda-Duration-ARM", "usagetype__bare": "Lambda-GB-Second-ARM"},
    },
)


def test_by_variant_names_each_variants_own_filters() -> None:
    arm = concrete(BY_VARIANT, "arm64", None)
    assert isinstance(arm, PriceRef) and not arm.by_variant
    assert arm.filters == {
        "group": "AWS-Lambda-Duration-ARM",
        "usagetype__bare": "Lambda-GB-Second-ARM",
    }
    for variant in (None, "graviton"):
        got = concrete(BY_VARIANT, variant, None)
        assert isinstance(got, CouldntPrice) and got.reason == "no_sku"


@pytest.mark.parametrize(
    "bad",
    [
        {"filters": {"usagetype__startswith": "x"}},
        {"filters": {"group__bare": "x"}},
        {"by_variant": {"arm64": {"group": "$variant"}}},
        {"filters": {"group": "a"}, "by_variant": {"arm64": {"group": "b"}}},
        {"by_variant": {"arm64": {"usagetype__regex": "x"}}},
    ],
)
def test_price_ref_refuses_unknown_operators_and_mixed_variant_filters(bad: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        PriceRef(service="AWSLambda", **bad)


def test_bare_usage_type_reads_the_attribute_case_insensitively() -> None:
    """#181 review M4: every filter reads attribute names case-insensitively (the Filter docs:
    matching is "not case sensitive"); the exact usage type does too."""
    attrs = {"UsageType": "EUW2-Fargate-GB-Hours"}
    assert matches(attrs, {"usagetype__contains": "Fargate-GB-Hours"})
    assert matches(attrs, {"usagetype__bare": "Fargate-GB-Hours"})
    assert not matches(attrs, {"usagetype__bare": "Fargate-ARM-GB-Hours"})


#: Every Region's usage-type prefix, read from the AmazonVPC Price List of each Region (22 Dec
#: 2026): eu-west-1's is "EU"; us-east-1 rows have "USE1" or, for some services, none.
REGION_PREFIXES = [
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


@pytest.mark.parametrize("prefix", REGION_PREFIXES)
def test_every_region_prefix_is_stripped(prefix: str) -> None:
    assert bare_usage_type(f"{prefix}-Fargate-GB-Hours") == "fargate-gb-hours"


@pytest.mark.parametrize(
    "usage_type",
    ["EC2-Fleet-Hours", "VPN-Usage-Hours:ipsec.1", "CW1-Thing", "AB12-X", "Global-Request"],
)
def test_a_prefix_that_is_not_a_region_is_kept(usage_type: str) -> None:
    """#181 review M5: only the Price List's Region prefixes are stripped, so "EC2-..." is never
    read as a Region."""
    assert bare_usage_type(usage_type) == usage_type.lower()
