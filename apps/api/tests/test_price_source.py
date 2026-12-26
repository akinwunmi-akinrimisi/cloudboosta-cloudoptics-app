"""Prices from our own identity: Price List and Spot history reads, the price cache and the
weekly check (ADR-024 §3.2, §3.6; plan Task 11, X3, X7, FQ9 = a).

AWS calls go through botocore ``Stubber`` with the ``"ours"`` role guard of ``costmap_stub``, so
only the four broker actions can run and request parameters are validated against the service
model. Database tests use the migrated test database (``app`` fixture).
"""

from __future__ import annotations

import ast
import importlib.util
import json
import re
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from botocore.exceptions import ClientError
from costmap_stub import stubbed

from cloudoptics.costmap import deploy_jobs, price_source
from cloudoptics.costmap.options.rates import CouldntPrice, Rate
from cloudoptics.costmap.options.schema import PriceRef
from cloudoptics.costmap.permissions import OURS_OPERATIONS, ROLE_OPERATIONS
from cloudoptics.notifications.email import Email, set_mailer

REPO = Path(__file__).resolve().parents[3]
SRC = REPO / "apps" / "api" / "src" / "cloudoptics"
FIXTURES = Path(__file__).parent / "fixtures" / "pricing"
NOW = datetime(2026, 12, 21, 5, 10, tzinfo=UTC)


def products(name: str) -> list[str]:
    docs: list[dict[str, Any]] = json.loads((FIXTURES / name).read_text(encoding="utf-8"))
    return [json.dumps(d) for d in docs]


EC2_LINUX = PriceRef(
    service="AmazonEC2",
    filters={"instanceType": "m7g.large", "operatingSystem": "Linux", "tenancy": "Shared"},
)
LAMBDA_ARM = PriceRef(
    service="AWSLambda",
    filters={"group": "AWS-Lambda-Duration-ARM", "usagetype__contains": "GB-Second-ARM"},
)


# --- the "ours" role and the broker policy ------------------------------------------------


def test_ours_role_only() -> None:
    assert set(ROLE_OPERATIONS["ours"]) == {
        ("pricing", "GetProducts"),
        ("ec2", "DescribeSpotPriceHistory"),
    }
    # Review #168 M6: nothing calls DescribeServices or GetAttributeValues, so they are not
    # allowed (tighter than the plan's list).
    client, _ = stubbed("pricing", role="ours")
    with pytest.raises(AssertionError, match="not a ours operation"):
        client.describe_services()
    with pytest.raises(AssertionError, match="not a ours operation"):
        client.get_attribute_values(ServiceCode="AmazonEC2", AttributeName="instanceType")
    # Nothing a customer role does is allowed, and no AssumeRole (never a customer session).
    cw, _ = stubbed("cloudwatch", role="ours")
    with pytest.raises(AssertionError, match="not a ours operation"):
        cw.get_metric_data(MetricDataQueries=[], StartTime=NOW, EndTime=NOW)
    sts, _ = stubbed("sts", role="ours")
    with pytest.raises(AssertionError):
        sts.assume_role(RoleArn="arn:aws:iam::111122223333:role/x", RoleSessionName="x")
    ec2, _ = stubbed("ec2", role="ours")
    with pytest.raises(AssertionError):
        ec2.describe_instances()
    # price_source never assumes a role: it only uses our broker session.
    source = (SRC / "costmap" / "price_source.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    called = {
        n.func.attr
        for n in ast.walk(tree)
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
    }
    assert "assume" not in called and "assume_role" not in called
    assert "role_arn" not in source


def _bootstrap() -> Any:
    path = REPO / "infra" / "aws" / "bootstrap.py"
    spec = importlib.util.spec_from_file_location("bootstrap_for_prices", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_broker_policy_has_price_reads_only() -> None:
    bootstrap = _bootstrap()
    statements = {s["Sid"]: s for s in bootstrap.broker_permissions()["Statement"]}
    assert set(statements) == {"AssumeCustomerReadOnlyRolesOnly", "PriceListReads"}
    prices = statements["PriceListReads"]
    assert prices["Effect"] == "Allow" and prices["Resource"] == "*"
    assert set(prices["Action"]) == set(OURS_OPERATIONS.values())
    assert sorted(prices["Action"]) == ["ec2:DescribeSpotPriceHistory", "pricing:GetProducts"]
    assume = statements["AssumeCustomerReadOnlyRolesOnly"]
    assert assume["Action"] == "sts:AssumeRole"
    assert assume["Resource"] == [f"arn:aws:iam::*:role/{r}" for r in bootstrap.CUSTOMER_ROLES]


# --- GetProducts paging, filters and pacing ------------------------------------------------------


def _get_products_params(ref: PriceRef, region: str, token: str | None = None) -> dict[str, Any]:
    params: dict[str, Any] = {
        "ServiceCode": ref.service,
        "Filters": price_source.api_filters(ref, region),
        "FormatVersion": "aws_v1",
        "MaxResults": 100,
    }
    if token:
        params["NextToken"] = token
    return params


def test_api_filters_follow_the_filter_types() -> None:
    filters = price_source.api_filters(LAMBDA_ARM, "eu-west-2")
    assert {"Type": "TERM_MATCH", "Field": "group", "Value": "AWS-Lambda-Duration-ARM"} in filters
    assert {"Type": "CONTAINS", "Field": "usagetype", "Value": "GB-Second-ARM"} in filters
    assert {"Type": "TERM_MATCH", "Field": "regionCode", "Value": "eu-west-2"} in filters


def test_data_transfer_is_fetched_by_the_region_it_leaves() -> None:
    """AWSDataTransfer rows carry ``fromRegionCode`` / ``toRegionCode`` and no ``regionCode``
    (public bulk file for eu-west-2, read 25 Dec 2026; ``fixtures/pricing/README.md``): a
    ``regionCode`` filter would match none of them."""
    rows = json.loads((FIXTURES / "price_list_eu_west_2_arch.json").read_text(encoding="utf-8"))
    transfer = [d["product"]["attributes"] for d in rows if d["serviceCode"] == "AWSDataTransfer"]
    assert transfer and all("regionCode" not in a and a["fromRegionCode"] for a in transfer)
    ref = PriceRef(service="AWSDataTransfer", filters={"transferType": "IntraRegion"})
    assert price_source.api_filters(ref, "eu-west-2") == [
        {"Type": "TERM_MATCH", "Field": "transferType", "Value": "IntraRegion"},
        {"Type": "TERM_MATCH", "Field": "fromRegionCode", "Value": "eu-west-2"},
    ]
    pinned = PriceRef(service="AWSDataTransfer", filters={"fromRegionCode": "us-east-1"})
    assert price_source.api_filters(pinned, "us-east-1") == [
        {"Type": "TERM_MATCH", "Field": "fromRegionCode", "Value": "us-east-1"},
    ]


FARGATE_VCPU = PriceRef(
    service="AmazonECS",
    by_variant={
        "x86_64": {"usagetype__bare": "Fargate-vCPU-Hours:perCPU"},
        "arm64": {"usagetype__bare": "Fargate-ARM-vCPU-Hours:perCPU", "cpuArchitecture": "ARM"},
    },
)


def test_api_filters_for_exact_usage_types_and_variants() -> None:
    """GetProducts has no "ends with": an exact usage type is fetched with CONTAINS and checked
    exactly by the rate card. A ref still holding its per-variant filters is never sent; the
    weekly job fetches each variant's own ref."""
    arm = PriceRef(service="AmazonECS", filters=FARGATE_VCPU.by_variant["arm64"])
    assert price_source.api_filters(arm, "eu-west-2") == [
        {"Type": "TERM_MATCH", "Field": "cpuArchitecture", "Value": "ARM"},
        {"Type": "CONTAINS", "Field": "usagetype", "Value": "Fargate-ARM-vCPU-Hours:perCPU"},
        {"Type": "TERM_MATCH", "Field": "regionCode", "Value": "eu-west-2"},
    ]
    # #181 review M2: a ref still holding its per-variant filters would fetch the whole
    # service (only regionCode): refused, never sent.
    with pytest.raises(ValueError, match="by_variant"):
        price_source.api_filters(FARGATE_VCPU, "eu-west-2")
    plain = PriceRef(service="AmazonECS", filters={})
    assert price_source.ref_key(FARGATE_VCPU, "eu-west-2") != price_source.ref_key(
        plain, "eu-west-2"
    )


def test_weekly_check_fetches_each_variants_own_ref() -> None:
    from cloudoptics.costmap.options.catalogue import load_catalogue

    option = load_catalogue().options["lambda_event"]
    refs = deploy_jobs.checkable_refs(option)
    groups = sorted(r.filters["group"] for r in refs)
    assert groups == sorted(
        [
            "AWS-Lambda-Requests",
            "AWS-Lambda-Requests-ARM",
            "AWS-Lambda-Duration",
            "AWS-Lambda-Duration-ARM",
            "AWS-Lambda-Provisioned-Concurrency",
            "AWS-Lambda-Provisioned-Concurrency-ARM",
            "AWS-Lambda-Duration-Provisioned",
            "AWS-Lambda-Duration-Provisioned-ARM",
        ]
    )
    assert all(not r.by_variant for r in refs)


async def test_get_products_pages_at_most_100() -> None:
    client, stub = stubbed("pricing", role="ours")
    docs = products("ec2_products.json")
    stub.add_response(
        "get_products",
        {"FormatVersion": "aws_v1", "PriceList": docs[:1], "NextToken": "page2"},
        _get_products_params(EC2_LINUX, "us-east-1"),
    )
    stub.add_response(
        "get_products",
        {"FormatVersion": "aws_v1", "PriceList": docs[1:]},
        _get_products_params(EC2_LINUX, "us-east-1", "page2"),
    )
    with stub:
        got = await price_source.get_products(client, EC2_LINUX, "us-east-1", FreeBucket())
    assert got == docs
    stub.assert_no_pending_responses()


async def test_get_products_stops_at_the_page_cap(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """Review #168 M7: a NextToken that never ends raises PageCapError instead of looping."""
    monkeypatch.setattr(price_source, "MAX_PAGES", 2)
    client, stub = stubbed("pricing", role="ours")
    docs = products("ec2_products.json")
    stub.add_response(
        "get_products",
        {"FormatVersion": "aws_v1", "PriceList": docs[:1], "NextToken": "page2"},
        _get_products_params(EC2_LINUX, "us-east-1"),
    )
    stub.add_response(
        "get_products",
        {"FormatVersion": "aws_v1", "PriceList": docs[1:], "NextToken": "page3"},
        _get_products_params(EC2_LINUX, "us-east-1", "page2"),
    )
    with stub, pytest.raises(price_source.PageCapError):
        await price_source.get_products(client, EC2_LINUX, "us-east-1", FreeBucket())
    stub.assert_no_pending_responses()


class FreeBucket(price_source.TokenBucket):
    def __init__(self) -> None:
        super().__init__(rate=1000.0, burst=1000)


async def test_token_bucket_paces_five_per_second_burst_ten() -> None:
    clock = [0.0]
    slept: list[float] = []

    async def sleep(seconds: float) -> None:
        slept.append(seconds)
        clock[0] += seconds

    bucket = price_source.TokenBucket(rate=5.0, burst=10, clock=lambda: clock[0], sleep=sleep)
    for _ in range(10):
        await bucket.take()
    assert slept == []  # the burst
    for _ in range(5):
        await bucket.take()
    assert sum(slept) == pytest.approx(1.0)  # then five a second
    assert price_source.GET_PRODUCTS_RATE == 5.0 and price_source.GET_PRODUCTS_BURST == 10


# --- the cache: complete versions or nothing ------------------------------------------------------


def _owner_reset(owner_sql: Any) -> None:
    owner_sql("TRUNCATE aws_price_rate, aws_spot_price, aws_spot_fetch, catalogue_price_check")


async def _refresh(refs: list[tuple[PriceRef, str]], fetch: Any) -> price_source.RefreshResult:
    from cloudoptics.platform.db import get_sessionmaker

    async with get_sessionmaker()() as db:
        return await price_source.refresh_prices(db, refs, fetch=fetch, now=NOW)


async def _card(regions: list[str], today: date) -> Any:
    from cloudoptics.platform.db import get_sessionmaker

    async with get_sessionmaker()() as db, db.begin():
        return await price_source.load_rate_card(db, regions, today)


async def test_refresh_writes_a_version_the_card_reads(app, owner_sql) -> None:  # type: ignore[no-untyped-def]
    _owner_reset(owner_sql)

    async def fetch(ref: PriceRef, region: str) -> list[str]:
        return products("ec2_products.json") if ref.service == "AmazonEC2" else []

    result = await _refresh([(EC2_LINUX, "us-east-1")], fetch)
    assert result.ok == [("AmazonEC2", "us-east-1")] and result.failed == []
    card = await _card(["us-east-1"], NOW.date())
    rate = card.resolve(EC2_LINUX, "us-east-1", None)
    assert isinstance(rate, Rate) and rate.usd == Decimal("0.1000000000")
    assert card.versions() == {"AmazonEC2": {"us-east-1": "20261211000000"}}
    # A second refresh of the same version only moves fetched_at.
    later = NOW + timedelta(days=7)

    async def again(ref: PriceRef, region: str) -> list[str]:
        return products("ec2_products.json")

    from cloudoptics.platform.db import get_sessionmaker

    async with get_sessionmaker()() as db:
        await price_source.refresh_prices(db, [(EC2_LINUX, "us-east-1")], fetch=again, now=later)
    rows = owner_sql("SELECT count(*), max(fetched_at) FROM aws_price_rate")
    assert rows[0][0] == 2 and rows[0][1] == later


async def test_failed_refresh_keeps_last_good_and_dates_it(app, owner_sql) -> None:  # type: ignore[no-untyped-def]
    _owner_reset(owner_sql)

    async def good(ref: PriceRef, region: str) -> list[str]:
        return products("ec2_products.json")

    await _refresh([(EC2_LINUX, "us-east-1")], good)
    before = owner_sql("SELECT sku, version, fetched_at FROM aws_price_rate ORDER BY sku")

    calls = {"n": 0}
    newer = [d.replace("20261211000000", "20261218000000") for d in products("ec2_products.json")]

    async def throttled(ref: PriceRef, region: str) -> list[str]:
        calls["n"] += 1
        if calls["n"] == 2:  # the second call of the run is throttled
            raise ClientError(
                {"Error": {"Code": "ThrottlingException", "Message": "Rate exceeded"}},
                "GetProducts",
            )
        return newer

    second = PriceRef(
        service="AmazonEC2", filters={"instanceType": "m7g.large", "tenancy": "Shared"}
    )
    from cloudoptics.platform.db import get_sessionmaker

    week = NOW + timedelta(days=7)
    async with get_sessionmaker()() as db:
        result = await price_source.refresh_prices(
            db, [(EC2_LINUX, "us-east-1"), (second, "us-east-1")], fetch=throttled, now=week
        )
    assert result.ok == [] and result.failed == [("AmazonEC2", "us-east-1", "ThrottlingException")]
    # No partial version: the table is exactly as before.
    assert owner_sql("SELECT sku, version, fetched_at FROM aws_price_rate ORDER BY sku") == before
    card = await _card(["us-east-1"], week.date())
    rate = card.resolve(EC2_LINUX, "us-east-1", None)
    assert isinstance(rate, Rate)
    assert rate.version == "20261211000000"
    assert rate.publication_date == datetime(2026, 12, 11, tzinfo=UTC)


async def test_stale_cache_couldnt_price_through_the_loader(app, owner_sql) -> None:  # type: ignore[no-untyped-def]
    _owner_reset(owner_sql)

    async def good(ref: PriceRef, region: str) -> list[str]:
        return products("ec2_products.json")

    await _refresh([(EC2_LINUX, "us-east-1")], good)
    card = await _card(["us-east-1"], NOW.date() + timedelta(days=36))
    result = card.resolve(EC2_LINUX, "us-east-1", None)
    assert isinstance(result, CouldntPrice) and result.reason == "stale"


async def test_mixed_versions_in_one_group_write_nothing(app, owner_sql) -> None:  # type: ignore[no-untyped-def]
    """Review #168 M2: two refs of one (service, Region) that come back in different Price List
    versions (a publication between the calls) fail the group; nothing is written."""
    _owner_reset(owner_sql)
    newer = [d.replace("20261211000000", "20261218000000") for d in products("ec2_products.json")]
    second = PriceRef(service="AmazonEC2", filters={"instanceType": "m7g.large"})

    async def fetch(ref: PriceRef, region: str) -> list[str]:
        return newer if ref == second else products("ec2_products.json")

    result = await _refresh([(EC2_LINUX, "us-east-1"), (second, "us-east-1")], fetch)
    assert result.ok == [] and result.failed == [("AmazonEC2", "us-east-1", "mixed_versions")]
    assert owner_sql("SELECT count(*) FROM aws_price_rate") == [(0,)]


def test_app_role_may_update_fetched_at_only(app, owner_sql) -> None:  # type: ignore[no-untyped-def]
    """Review #168 M2: the app role's UPDATE on the price tables is the fetched_at column only
    (a column grant), never the table, and it has no DELETE anywhere."""
    tables = (
        "aws_price_rate",
        "aws_spot_price",
        "aws_spot_fetch",
        "catalogue_price_check",
        "aws_price_miss",
        "aws_price_listed",
        "aws_price_attempt",
    )
    columns = owner_sql(
        "SELECT table_name, column_name FROM information_schema.column_privileges"
        " WHERE grantee = 'cloudoptics_app' AND privilege_type = 'UPDATE'"
        " AND table_name = ANY(%s) ORDER BY table_name, column_name",
        list(tables),
    )
    assert columns == [
        ("aws_price_attempt", "attempted_at"),
        ("aws_price_attempt", "outcome"),
        ("aws_price_listed", "fetched_at"),
        ("aws_price_listed", "version"),
        ("aws_price_miss", "looked_at"),
        ("aws_price_miss", "reason"),
        ("aws_price_rate", "fetched_at"),
        ("aws_spot_fetch", "fetched_at"),
    ]
    table_grants = owner_sql(
        "SELECT table_name, privilege_type FROM information_schema.table_privileges"
        " WHERE grantee = 'cloudoptics_app' AND table_name = ANY(%s)"
        " ORDER BY table_name, privilege_type",
        list(tables),
    )
    assert table_grants == [(t, p) for t in sorted(tables) for p in ("INSERT", "SELECT")]


async def test_a_partial_refresh_never_switches_the_version(app, owner_sql) -> None:  # type: ignore[no-untyped-def]
    """Review #168 M5: the card reads one version per (service, Region). A refresh that fetched
    only some of the cached SKUs in a new version must not make that version current (it would
    drop the others); a refresh that covers them all does."""
    _owner_reset(owner_sql)
    windows = PriceRef(
        service="AmazonEC2",
        filters={"instanceType": "m7g.large", "operatingSystem": "Windows", "tenancy": "Shared"},
    )

    def by_os(docs: list[str], ref: PriceRef) -> list[str]:
        want = ref.filters["operatingSystem"]
        attrs = (json.loads(d)["product"]["attributes"] for d in docs)
        return [d for d, a in zip(docs, attrs, strict=True) if a["operatingSystem"] == want]

    async def old(ref: PriceRef, region: str) -> list[str]:
        return by_os(products("ec2_products.json"), ref)

    both = [(EC2_LINUX, "us-east-1"), (windows, "us-east-1")]
    assert (await _refresh(both, old)).ok == [("AmazonEC2", "us-east-1")]
    newer = [d.replace("20261211000000", "20261218000000") for d in products("ec2_products.json")]

    async def new(ref: PriceRef, region: str) -> list[str]:
        return by_os(newer, ref)

    async def new_without_windows(ref: PriceRef, region: str) -> list[str]:
        return [] if ref is windows else by_os(newer, ref)

    # The Windows ref is still asked for, but the new fetch misses its SKU (#181 review I1: the
    # check covers the SKUs the refs being refreshed match).
    partial = await _refresh(both, new_without_windows)
    assert partial.ok == [] and partial.failed == [("AmazonEC2", "us-east-1", "partial_version")]
    card = await _card(["us-east-1"], NOW.date())
    assert card.versions() == {"AmazonEC2": {"us-east-1": "20261211000000"}}
    win = card.resolve(windows, "us-east-1", None)
    assert isinstance(win, Rate) and win.version == "20261211000000"
    full = await _refresh(both, new)
    assert full.ok == [("AmazonEC2", "us-east-1")]
    card = await _card(["us-east-1"], NOW.date())
    assert card.versions() == {"AmazonEC2": {"us-east-1": "20261218000000"}}


async def test_a_narrowed_ref_still_moves_to_the_new_version(app, owner_sql) -> None:  # type: ignore[no-untyped-def]
    """#181 review I1: a cache filled under a looser ref holds SKUs the current refs never
    fetch (S3 annotation requests under ``group: S3-API-Tier2``). The next version must still
    become current: only SKUs the refs being refreshed match must be covered, else every
    weekly refresh is "partial_version" and the prices go stale after 35 days."""
    _owner_reset(owner_sql)
    s3 = [d for d in products("price_list_eu_west_2_other.json") if '"AmazonS3"' in d]
    assert len(s3) == 2  # Requests-Tier2 and Requests-Annotation-Tier2
    loose = PriceRef(service="AmazonS3", filters={"group": "S3-API-Tier2"})
    exact = PriceRef(
        service="AmazonS3", filters={"group": "S3-API-Tier2", "usagetype__bare": "Requests-Tier2"}
    )

    async def old(ref: PriceRef, region: str) -> list[str]:
        return s3

    assert (await _refresh([(loose, "eu-west-2")], old)).ok == [("AmazonS3", "eu-west-2")]
    newer = [d.replace("20261214230727", "20261229000000") for d in s3]
    assert newer != s3

    async def new(ref: PriceRef, region: str) -> list[str]:
        # GetProducts CONTAINS "Requests-Tier2" returns both; the exact ref keeps one, and
        # the annotation SKU is not among the SKUs it matches.
        return [d for d in newer if "Annotation" not in d]

    got = await _refresh([(exact, "eu-west-2")], new)
    assert got.ok == [("AmazonS3", "eu-west-2")] and got.failed == []
    card = await _card(["eu-west-2"], NOW.date())
    assert card.versions() == {"AmazonS3": {"eu-west-2": "20261229000000"}}
    rate = card.resolve(exact, "eu-west-2", None)
    assert isinstance(rate, Rate) and rate.sku == "3D99223WSVTX96UP"


async def test_a_bad_price_fails_its_group_only(app, owner_sql) -> None:  # type: ignore[no-untyped-def]
    """Review #168 M1: a price that is not a number (Decimal raises InvalidOperation) fails that
    (service, Region) and the run goes on to the next group."""
    _owner_reset(owner_sql)
    bad = [d.replace('"0.1000000000"', '"not-a-price"') for d in products("ec2_products.json")]

    async def fetch(ref: PriceRef, region: str) -> list[str]:
        if ref.service == "AmazonEC2":
            return bad
        return products("lambda_duration_tiered.json")

    lambda_ref = PriceRef(service="AWSLambda", filters={"group": "AWS-Lambda-Duration-ARM"})
    result = await _refresh([(EC2_LINUX, "us-east-1"), (lambda_ref, "us-east-1")], fetch)
    assert result.failed == [("AmazonEC2", "us-east-1", "InvalidOperation")]
    assert result.ok == [("AWSLambda", "us-east-1")]
    assert owner_sql("SELECT DISTINCT service FROM aws_price_rate") == [("AWSLambda",)]


# --- Spot history ---------------------------------------------------------------------------------


async def test_refresh_spot_keys_by_az_id(app, owner_sql) -> None:  # type: ignore[no-untyped-def]
    _owner_reset(owner_sql)
    client, stub = stubbed("ec2", role="ours")
    start = NOW - timedelta(days=price_source.SPOT_FIRST_DAYS)
    stub.add_response(
        "describe_spot_price_history",
        {
            "SpotPriceHistory": [
                {
                    "AvailabilityZone": "us-east-1a",
                    "AvailabilityZoneId": "use1-az4",
                    "InstanceType": "m7g.large",
                    "ProductDescription": "Linux/UNIX",
                    "SpotPrice": "0.031200",
                    "Timestamp": NOW - timedelta(days=3),
                },
                {
                    # No AZ id in the response: skipped, never mapped by name.
                    "AvailabilityZone": "us-east-1b",
                    "InstanceType": "m7g.large",
                    "ProductDescription": "Linux/UNIX",
                    "SpotPrice": "0.029900",
                    "Timestamp": NOW - timedelta(days=2),
                },
            ],
        },
        {
            "StartTime": start,
            "EndTime": NOW,
            "ProductDescriptions": ["Linux/UNIX"],
            "MaxResults": 1000,
        },
    )
    from cloudoptics.platform.db import get_sessionmaker

    with stub:
        async with get_sessionmaker()() as db:
            spot = await price_source.refresh_spot(
                db, ["us-east-1"], client_for=lambda region: client, now=NOW
            )
    assert spot.written == {"us-east-1": 1} and spot.failed == {}
    rows = owner_sql("SELECT region, az_id, instance_type, usd FROM aws_spot_price")
    assert rows == [("us-east-1", "use1-az4", "m7g.large", Decimal("0.0312000000"))]
    assert owner_sql("SELECT region, fetched_at FROM aws_spot_fetch") == [("us-east-1", NOW)]
    card = await _card(["us-east-1"], NOW.date())
    assert card.spot_p50("us-east-1", ["use1-az4"], "m7g.large") == Decimal("0.0312000000")


async def test_spot_stale_when_the_job_last_ran_60_days_ago(app, owner_sql) -> None:  # type: ignore[no-untyped-def]
    """Review #168 I2: the last successful Spot fetch for the Region is 60 days old, so the
    loader's card says stale rather than a confident p50 from old points."""
    _owner_reset(owner_sql)
    ran = NOW - timedelta(days=60)
    owner_sql(
        "INSERT INTO aws_spot_price (region, az_id, instance_type, product_description, at, usd)"
        " VALUES ('us-east-1', 'use1-az4', 'm7g.large', 'Linux/UNIX', %s, 0.0312)",
        ran - timedelta(days=1),
    )
    owner_sql("INSERT INTO aws_spot_fetch (region, fetched_at) VALUES ('us-east-1', %s)", ran)
    card = await _card(["us-east-1"], NOW.date())
    got = card.spot_p50("us-east-1", ["use1-az4"], "m7g.large")
    assert isinstance(got, CouldntPrice) and got.reason == "stale"


def _spot_point(az_id: str = "use1-az4") -> dict[str, Any]:
    return {
        "AvailabilityZone": "us-east-1a",
        "AvailabilityZoneId": az_id,
        "InstanceType": "m7g.large",
        "ProductDescription": "Linux/UNIX",
        "SpotPrice": "0.031200",
        "Timestamp": NOW - timedelta(days=3),
    }


def _spot_params(token: str | None = None) -> dict[str, Any]:
    params: dict[str, Any] = {
        "StartTime": NOW - timedelta(days=price_source.SPOT_FIRST_DAYS),
        "EndTime": NOW,
        "ProductDescriptions": ["Linux/UNIX"],
        "MaxResults": 1000,
    }
    if token:
        params["NextToken"] = token
    return params


async def test_spot_region_not_enabled_is_couldnt_price(app, owner_sql) -> None:  # type: ignore[no-untyped-def]
    """Review #168 M7: a Region our account has not enabled answers with an auth error. That
    Region stores nothing and is reported failed; the other Regions are still refreshed."""
    _owner_reset(owner_sql)
    good, good_stub = stubbed("ec2", role="ours")
    good_stub.add_response(
        "describe_spot_price_history", {"SpotPriceHistory": [_spot_point()]}, _spot_params()
    )
    off, off_stub = stubbed("ec2", region="ap-east-2", role="ours")
    off_stub.add_client_error(
        "describe_spot_price_history",
        service_error_code="AuthFailure",
        service_message="AWS was not able to validate the provided access credentials",
        http_status_code=401,
        expected_params=_spot_params(),
    )
    clients = {"us-east-1": good, "ap-east-2": off}
    from cloudoptics.platform.db import get_sessionmaker

    with good_stub, off_stub:
        async with get_sessionmaker()() as db:
            spot = await price_source.refresh_spot(
                db, ["ap-east-2", "us-east-1"], client_for=clients.__getitem__, now=NOW
            )
    assert spot.written == {"us-east-1": 1}
    assert spot.failed == {"ap-east-2": "AuthFailure"}
    assert owner_sql("SELECT DISTINCT region FROM aws_spot_price") == [("us-east-1",)]
    assert owner_sql("SELECT region FROM aws_spot_fetch") == [("us-east-1",)]
    card = await _card(["ap-east-2"], NOW.date())
    got = card.spot_p50("ap-east-2", ["ape2-az1"], "m7g.large")
    assert isinstance(got, CouldntPrice) and got.reason == "region_missing"


async def test_spot_page_cap_stores_nothing_for_the_region(app, owner_sql, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """Review #168 M7: past SPOT_MAX_PAGES the Region fails with PageCapError, nothing kept."""
    _owner_reset(owner_sql)
    monkeypatch.setattr(price_source, "SPOT_MAX_PAGES", 1)
    client, stub = stubbed("ec2", role="ours")
    stub.add_response(
        "describe_spot_price_history",
        {"SpotPriceHistory": [_spot_point()], "NextToken": "more"},
        _spot_params(),
    )
    from cloudoptics.platform.db import get_sessionmaker

    with stub:
        async with get_sessionmaker()() as db:
            spot = await price_source.refresh_spot(
                db, ["us-east-1"], client_for=lambda region: client, now=NOW
            )
    assert spot.written == {} and spot.failed == {"us-east-1": "PageCapError"}
    assert owner_sql("SELECT count(*) FROM aws_spot_price") == [(0,)]
    assert owner_sql("SELECT count(*) FROM aws_spot_fetch") == [(0,)]


# --- Two writers of one (service, Region) (review #227 round 2 S2) -------------------------------
#
# PostgreSQL 16, 13.3.4 Deadlocks: "The best defense against deadlocks is generally to avoid them
# by being certain that all applications using a database acquire locks on multiple objects in a
# consistent order." 13.3.5: transaction-level advisory locks "are automatically released at the
# end of the transaction" (explicit-locking.html, read 25 Dec 2026).

LOCATION_DOCS: list[dict[str, Any]] = json.loads(
    (FIXTURES / "price_list_location_6a.json").read_text(encoding="utf-8")
)
CPT_EC2 = [
    json.dumps(d)
    for d in LOCATION_DOCS
    if d["product"]["attributes"]["regionCode"] == "af-south-1" and d["serviceCode"] == "AmazonEC2"
]
BY_USAGE = PriceRef(service="AmazonEC2", filters={"usagetype__bare": "BoxUsage:t3.medium"})
BY_TYPE = PriceRef(service="AmazonEC2", filters={"instanceType": "t3.medium"})


def _price_reset(owner_sql: Any) -> None:
    owner_sql("TRUNCATE aws_price_rate, aws_price_miss, aws_price_listed, aws_price_attempt")


async def test_two_writers_of_one_group_never_deadlock(app, owner_sql) -> None:  # type: ignore[no-untyped-def]
    """Probe P4 of the #227 round-2 review: S5b's and the planner's writers on one (service,
    Region) with overlapping SKUs fetched in opposite orders deadlocked (40P01) in 7 of 8
    rounds. Both now succeed every round."""
    import asyncio

    from cloudoptics.platform.db import get_sessionmaker

    async def fwd(ref: PriceRef, region: str) -> list[str]:
        return list(CPT_EC2)

    async def rev(ref: PriceRef, region: str) -> list[str]:
        return list(reversed(CPT_EC2))

    async def one(ref: PriceRef, fetch: Any) -> Any:
        async with get_sessionmaker()() as db:
            got = await price_source.refresh_prices(db, [(ref, "af-south-1")], fetch=fetch, now=NOW)
        return (got.ok, got.failed)

    for _ in range(8):
        _price_reset(owner_sql)
        # Both run to the end before anything is checked: no writer is left holding locks.
        pair = await asyncio.gather(one(BY_USAGE, fwd), one(BY_TYPE, rev), return_exceptions=True)
        assert pair == [([("AmazonEC2", "af-south-1")], [])] * 2, pair


async def test_a_writer_waits_for_the_groups_lock_and_inserts_in_order(  # type: ignore[no-untyped-def]
    app, owner_sql
) -> None:
    """Both defences, each on its own: the writer takes the (service, Region) advisory lock at
    the start of its transaction (a writer holding it makes the next one wait, seen in
    ``pg_locks``, not timed), and inserts in (sku, term, version) order whatever the fetch's."""
    import asyncio

    from cloudoptics.platform.db import get_sessionmaker

    _price_reset(owner_sql)

    async def rev(ref: PriceRef, region: str) -> list[str]:
        return list(reversed(CPT_EC2))

    waiting = "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND NOT granted"
    inserted: list[tuple[str, str, str]] = []

    async def writer() -> price_source.RefreshResult:
        async with get_sessionmaker()() as db:
            execute = db.execute

            async def recording(statement: Any, params: Any = None, **kw: Any) -> Any:
                if statement is price_source.INSERT_RATE:
                    inserted.append((params["sku"], params["term"], params["version"]))
                return await execute(statement, params, **kw)

            db.execute = recording  # type: ignore[method-assign]
            return await price_source.refresh_prices(
                db, [(BY_USAGE, "af-south-1")], fetch=rev, now=NOW
            )

    tasks: list[asyncio.Task[price_source.RefreshResult]] = []
    try:
        async with get_sessionmaker()() as holder, holder.begin():
            key = price_source.group_lock_key("AmazonEC2", "af-south-1")
            await holder.execute(price_source.LOCK_GROUP, {"k": key})
            tasks.append(asyncio.create_task(writer()))
            for _ in range(400):
                await asyncio.sleep(0.025)
                if owner_sql(waiting) == [(1,)]:
                    break
            assert owner_sql(waiting) == [(1,)], "the writer did not wait for the group's lock"
            assert not tasks[0].done() and inserted == []
    finally:
        # The holder's transaction is over (lock released): the writer always finishes.
        done = await asyncio.gather(*tasks, return_exceptions=True)
    [got] = done
    assert isinstance(got, price_source.RefreshResult), got
    assert got.ok == [("AmazonEC2", "af-south-1")] and owner_sql(waiting) == [(0,)]
    assert len(inserted) > 1 and inserted == sorted(inserted)
    # Another group's lock is another key: Cape Town's EC2 never waits for Ireland's S3.
    assert price_source.group_lock_key("AmazonEC2", "af-south-1") != price_source.group_lock_key(
        "AmazonS3", "af-south-1"
    )


async def test_verify_prices_survives_a_failed_fetch(  # type: ignore[no-untyped-def]
    app, owner_sql, monkeypatch, caplog, capsys
) -> None:
    """Review #227 round 2 S2: the weekly check handles a failure the way ``missing_refs_run``
    and ``location.prices`` do: it logs the exception's type only (public CI logs) and returns,
    instead of failing the job."""
    _owner_reset(owner_sql)
    monkeypatch.setattr(deploy_jobs, "_deploy_on", lambda: True)

    async def broken(ref: PriceRef, region: str) -> list[str]:
        raise RuntimeError("not for the logs")

    summary = await deploy_jobs.verify_prices_run(fetch=broken, now=NOW)
    assert summary == {"checked": 0, "failed": 0, "fetch_failed": 1}
    out = capsys.readouterr()
    logged = out.out + out.err + caplog.text
    assert "RuntimeError" in logged and "not for the logs" not in logged
    assert owner_sql("SELECT count(*) FROM catalogue_price_check") == [(0,)]


async def test_price_page_cap_fails_the_group(app, owner_sql) -> None:  # type: ignore[no-untyped-def]
    _owner_reset(owner_sql)

    async def endless(ref: PriceRef, region: str) -> list[str]:
        raise price_source.PageCapError("GetProducts: more than 200 pages")

    result = await _refresh([(EC2_LINUX, "us-east-1")], endless)
    assert result.failed == [("AmazonEC2", "us-east-1", "PageCapError")]


# --- the weekly check (X7) and the daily freshness check -----------------------------------------


class FakeMailer:
    def __init__(self) -> None:
        self.sent: list[Email] = []

    async def send(self, email: Email) -> None:
        self.sent.append(email)


async def test_verify_prices_marks_option_couldnt_price_and_emails_staff(
    app,  # type: ignore[no-untyped-def]
    owner_sql,
    monkeypatch,
) -> None:
    _owner_reset(owner_sql)
    mailer = FakeMailer()
    set_mailer(mailer)
    monkeypatch.setattr(deploy_jobs, "_deploy_on", lambda: True)
    monkeypatch.setenv("CLOUDOPTICS_PLATFORM_ADMIN_EMAILS", "staff@example.com")
    from cloudoptics.platform.settings import get_settings

    get_settings.cache_clear()
    lambda_docs = products("lambda_duration_tiered.json")

    async def fetch(ref: PriceRef, region: str) -> list[str]:
        # Only Lambda duration (Arm) resolves; every other ref finds no SKU.
        if ref.service == "AWSLambda" and ref.filters.get("group") == "AWS-Lambda-Duration-ARM":
            return lambda_docs
        return []

    try:
        summary = await deploy_jobs.verify_prices_run(fetch=fetch, now=NOW)
    finally:
        set_mailer(None)
        get_settings.cache_clear()
    assert summary["failed"] > 0
    rows = owner_sql(
        "SELECT option_id, region, ok, reason FROM catalogue_price_check WHERE run_at = %s", NOW
    )
    by_option = {(r[0], r[1]): (r[2], r[3]) for r in rows}
    assert by_option[("ecs_fargate", "us-east-1")][0] is False
    assert "no_sku" in by_option[("ecs_fargate", "us-east-1")][1]
    # One email to the platform admins, naming option ids only; no GitHub call (X7).
    assert len(mailer.sent) == 1
    email = mailer.sent[0]
    assert email.to == ["staff@example.com"]
    assert "ecs_fargate" in email.text
    assert "github" not in (email.text + email.html).lower()
    jobs_source = (SRC / "costmap" / "deploy_jobs.py").read_text(encoding="utf-8")
    assert "github" not in jobs_source.lower()


async def test_verify_prices_is_a_no_op_while_s5b_is_off(app, owner_sql, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    _owner_reset(owner_sql)
    monkeypatch.setattr(deploy_jobs, "_deploy_on", lambda: False)

    async def fetch(ref: PriceRef, region: str) -> list[str]:
        raise AssertionError("no call while S5b is off")

    assert await deploy_jobs.verify_prices_run(fetch=fetch, now=NOW) == {"skipped": 1}
    assert owner_sql("SELECT count(*) FROM catalogue_price_check") == [(0,)]


async def test_freshness_emails_staff_naming_stale_entries(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    mailer = FakeMailer()
    set_mailer(mailer)
    monkeypatch.setattr(deploy_jobs, "_deploy_on", lambda: True)
    monkeypatch.setattr(deploy_jobs, "_admins", lambda: ["staff@example.com"])
    try:
        assert await deploy_jobs.freshness_run(date(2026, 12, 21)) == []
        assert mailer.sent == []
        stale = await deploy_jobs.freshness_run(date(2027, 6, 1))
    finally:
        set_mailer(None)
    assert "ecs_fargate" in stale and len(mailer.sent) == 1
    assert "ecs_fargate" in mailer.sent[0].text


def test_pricing_jobs_registered(app) -> None:  # type: ignore[no-untyped-def]
    from cloudoptics.platform import jobs

    job_app = jobs.get_job_app()
    tasks = job_app.tasks
    crons = {p.task.name: p.cron for p in job_app.periodic_registry.periodic_tasks.values()}
    expected = {
        "catalogue.verify_prices": "10 5 * * 1",
        "catalogue.freshness": "20 5 * * *",
        "pricing.spot_history": "30 5 * * *",
    }
    for name, cron in expected.items():
        [(full, task)] = [(n, t) for n, t in tasks.items() if n.endswith(name)]
        assert task.queue == "costmap"
        assert [c for n, c in crons.items() if n.endswith(name)] == [cron], full
        # get_job_app() re-prefixes blueprint task names on every call (procrastinate's
        # add_tasks_from), so the full name depends on test order; the worker builds the app
        # once, under the "costmap" namespace.
        assert f"costmap:{name}" in jobs.TASK_TIMEOUTS


# --- only the worker writes the price tables ----------------------------------------------------

WRITE = re.compile(
    r"\b(INSERT\s+INTO|UPDATE|DELETE\s+FROM|TRUNCATE)\s+(aws_price_rate|aws_spot_price|aws_spot_fetch|catalogue_price_check|aws_price_miss|aws_price_listed|aws_price_attempt)\b",
    re.IGNORECASE,
)


def test_only_worker_modules_write_price_tables() -> None:
    writers = set()
    for path in sorted(SRC.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Constant)
                and isinstance(node.value, str)
                and WRITE.search(node.value)
            ):
                writers.add(path.relative_to(SRC).as_posix())
    assert writers == {"costmap/price_source.py", "costmap/deploy_jobs.py"}


def test_verify_checks_a_tiered_sku_through_its_tiers() -> None:
    """Review #168 I1: resolve() refuses a tiered SKU, so verify_prices must check it with
    tiered() rather than report it couldn't be priced (or, before the fix, pass it at tier 1)."""
    from cloudoptics.costmap.options.catalogue import load_catalogue
    from cloudoptics.costmap.options.rates import RateCard, rows_from_price_list

    option = load_catalogue().options["lambda_event"]
    rows = rows_from_price_list(
        "AWSLambda", "us-east-1", products("lambda_duration_tiered.json"), NOW
    )
    card = RateCard(rows, [], NOW.date())
    problems = deploy_jobs._check_option(option, "us-east-1", card, set(), set())
    assert not [p for p in problems if "tiered" in p], problems
