"""Prices from our own identity: Price List and Spot history reads, the price cache and the
weekly check (ADR-024 §3.2, §3.6; plan Task 11, X3, X7, FQ9 = a).

AWS calls go through botocore ``Stubber`` with the ``"ours"`` role guard of ``costmap_stub``, so
only the four broker actions can run and request parameters are validated against the service
model. Database tests use the migrated test database (``app`` fixture).
"""

from __future__ import annotations

import ast
import asyncio
import importlib.util
import json
import re
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from botocore.exceptions import ClientError, EndpointConnectionError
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
    owner_sql(
        "TRUNCATE aws_price_rate, aws_spot_price, aws_spot_fetch, catalogue_price_check,"
        " aws_price_miss, aws_price_listed, aws_price_attempt"
    )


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
        ("aws_price_listed", "asked_at"),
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


# --- PRICE-GROUP: one Price List version for every caller of a group (26 Dec 2026) ---------------
#
# The card reads one version per (service, Region); S5b, the architecture moves and the region
# planner each fetch their own refs into it. A fetch that would switch the group to a new version
# first covers every ref fetched in full under the current one, fetched with no transaction or
# lock held (ADR-029 §8), or the switch is refused and the old version stays.

EUW2 = "eu-west-2"
EUW2_DOCS: list[dict[str, Any]] = [
    *json.loads((FIXTURES / "price_list_eu_west_2_other.json").read_text(encoding="utf-8")),
    *json.loads((FIXTURES / "price_list_eu_west_2_compute.json").read_text(encoding="utf-8")),
]
#: The fixture's own EC2 version (real rows) and later ones a fake publication moves to.
V1, V2, V3, V4 = "20261222000154", "20261229000000", "20270105000000", "20270112000000"
NAT_HOURS = PriceRef(service="AmazonEC2", filters={"usagetype__bare": "NatGateway-Hours"})
NAT_BYTES = PriceRef(service="AmazonEC2", filters={"usagetype__bare": "NatGateway-Bytes"})
GP3 = PriceRef(service="AmazonEC2", filters={"usagetype__bare": "EBS:VolumeUsage.gp3"})
APP_IN_TRANSACTION = (
    "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() "
    "AND usename = 'cloudoptics_app' AND xact_start IS NOT NULL"
)
ADVISORY_LOCKS = (
    "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' "
    "AND database = (SELECT oid FROM pg_database WHERE datname = current_database())"
)


def _get_products(ref: PriceRef, region: str) -> list[dict[str, Any]]:
    """``GetProducts`` as documented over the fixture: every ``api_filters`` filter (TERM_MATCH
    equal, CONTAINS a substring; names and values case-insensitive), the Region included."""
    out = []
    for doc in EUW2_DOCS:
        if doc["serviceCode"] != ref.service:
            continue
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
            out.append(doc)
    return out


class PriceList:
    """A fake Price List publishing the fixture's products under ``version``. It records each
    call (service, filters) and, at each call, how many app transactions and advisory locks
    the database holds: the ADR-029 §8 hold rule says none."""

    def __init__(self, owner_sql: Any, version: str) -> None:
        self.owner_sql = owner_sql
        self.version = version
        self.calls: list[tuple[str, str]] = []
        self.held: list[int] = []
        #: filters key -> an exception to raise, or a version to answer with instead.
        self.odd: dict[str, Exception | str] = {}
        #: filters keys AWS no longer lists (an empty answer).
        self.gone: set[str] = set()
        self.on_call: Any = None
        #: The ``publicationDate`` to answer with (default: the fixture's own, whatever the
        #: version; AWS writes the version as the publication time, so a test that moves one
        #: without the other says so).
        self.published: str | None = None

    async def __call__(self, ref: PriceRef, region: str) -> list[str]:
        key = json.dumps(ref.filters, sort_keys=True)
        self.calls.append((ref.service, key))
        sql = self.owner_sql
        self.held.append(sql(APP_IN_TRANSACTION)[0][0] + sql(ADVISORY_LOCKS)[0][0])
        if self.on_call is not None:
            self.on_call(ref)
        odd = self.odd.get(key)
        if isinstance(odd, Exception):
            raise odd
        if key in self.gone:
            return []
        version = odd if isinstance(odd, str) else self.version
        dated = {"publicationDate": self.published} if self.published else {}
        return [json.dumps({**d, "version": version, **dated}) for d in _get_products(ref, region)]


def _key(ref: PriceRef) -> tuple[str, str]:
    return (ref.service, json.dumps(ref.filters, sort_keys=True))


async def _refresh_at(
    refs: list[PriceRef], fetch: PriceList, at: datetime
) -> price_source.RefreshResult:
    from cloudoptics.platform.db import get_sessionmaker

    async with get_sessionmaker()() as db:
        got = await price_source.refresh_prices(db, [(r, EUW2) for r in refs], fetch=fetch, now=at)
        assert not db.in_transaction()
    return got


def _listed(owner_sql: Any) -> dict[str, str]:
    rows = owner_sql(
        "SELECT filters_key, version FROM aws_price_listed WHERE service = 'AmazonEC2'"
    )
    return {str(k): str(v) for k, v in rows}


async def _versions_priced(refs: list[PriceRef], today: date) -> dict[str, str | None]:
    """Each ref's priced version in eu-west-2 (``None``: couldn't price), and the card's."""
    card = await _card([EUW2], today)
    out: dict[str, str | None] = {"card": card.versions().get("AmazonEC2", {}).get(EUW2)}
    for ref in refs:
        rate = card.resolve(ref, EUW2, None)
        out[ref.filters["usagetype__bare"]] = rate.version if isinstance(rate, Rate) else None
    return out


async def test_price_group_a_switch_covers_every_ref_fetched_in_full(app, owner_sql) -> None:  # type: ignore[no-untyped-def]
    """The acceptance case. A caches X and Y under v1; B then fetches only Z and AWS answers
    with v2. B's write finds X and Y recorded under the current version, ends its transaction,
    fetches them with nothing held, and switches the group: X, Y and Z all price under v2."""
    _owner_reset(owner_sql)
    a = PriceList(owner_sql, V1)
    assert (await _refresh_at([NAT_HOURS, NAT_BYTES], a, NOW)).ok == [("AmazonEC2", EUW2)]
    assert await _versions_priced([NAT_HOURS, NAT_BYTES, GP3], NOW.date()) == {
        "card": V1, "NatGateway-Hours": V1, "NatGateway-Bytes": V1, "EBS:VolumeUsage.gp3": None,
    }  # fmt: skip
    # The probe sees a transaction when one is open (so its zeros below mean something).
    from sqlalchemy import text

    from cloudoptics.platform.db import get_sessionmaker

    async with get_sessionmaker()() as s, s.begin():
        await s.execute(text("SELECT 1"))
        assert owner_sql(APP_IN_TRANSACTION) == [(1,)]
    b = PriceList(owner_sql, V2)
    later = NOW + timedelta(days=1)
    got = await _refresh_at([GP3], b, later)
    assert got.ok == [("AmazonEC2", EUW2)] and got.failed == [] and got.empty == set()
    # Z first, then the two refs it must cover, in key order; nothing held at any call.
    assert b.calls == [_key(GP3), _key(NAT_BYTES), _key(NAT_HOURS)]
    assert b.held == [0, 0, 0]
    assert await _versions_priced([NAT_HOURS, NAT_BYTES, GP3], later.date()) == {
        "card": V2, "NatGateway-Hours": V2, "NatGateway-Bytes": V2, "EBS:VolumeUsage.gp3": V2,
    }  # fmt: skip
    assert set(_listed(owner_sql).values()) == {V2} and len(_listed(owner_sql)) == 3
    # The same version again is no switch: only the asked ref is fetched.
    again = PriceList(owner_sql, V2)
    assert (await _refresh_at([GP3], again, later)).ok == [("AmazonEC2", EUW2)]
    assert again.calls == [_key(GP3)]


@pytest.mark.parametrize(
    ("odd", "code"),
    [
        (
            ClientError(
                {"Error": {"Code": "ThrottlingException", "Message": "Rate exceeded"}},
                "GetProducts",
            ),
            "ThrottlingException",
        ),
        (
            EndpointConnectionError(endpoint_url="https://api.pricing.us-east-1.amazonaws.com"),
            "EndpointConnectionError",
        ),
        (V3, "mixed_versions"),  # AWS published again between the calls
    ],
    ids=["throttled", "unreachable", "another_version"],
)
async def test_price_group_a_switch_that_cannot_cover_is_refused(  # type: ignore[no-untyped-def]
    app, owner_sql, odd: Exception | str, code: str
) -> None:
    """When a ref the new version must cover can't be fetched under it for a reason that passes
    (a throttle, AWS unreachable, AWS publishing between the calls), the switch is refused:
    nothing is written, and A's prices still read under v1 (Z waits for a later fetch). A
    failure that would come back every time does not hold the group (review #239 S2, below)."""
    _owner_reset(owner_sql)
    await _refresh_at([NAT_HOURS, NAT_BYTES], PriceList(owner_sql, V1), NOW)
    before = owner_sql("SELECT sku, term, version, fetched_at FROM aws_price_rate ORDER BY 1, 2, 3")
    listed = _listed(owner_sql)
    b = PriceList(owner_sql, V2)
    b.odd[_key(NAT_HOURS)[1]] = odd
    later = NOW + timedelta(days=1)
    got = await _refresh_at([GP3], b, later)
    assert got.ok == [] and got.failed == [("AmazonEC2", EUW2, code)]
    assert owner_sql(
        "SELECT sku, term, version, fetched_at FROM aws_price_rate ORDER BY 1, 2, 3"
    ) == (before)
    assert _listed(owner_sql) == listed
    assert await _versions_priced([NAT_HOURS, NAT_BYTES, GP3], later.date()) == {
        "card": V1, "NatGateway-Hours": V1, "NatGateway-Bytes": V1, "EBS:VolumeUsage.gp3": None,
    }  # fmt: skip
    # The callers' outcome: a refused group is a partial version or a failed fetch for Z.
    asked = {price_source.ref_key(GP3, EUW2)}
    assert price_source.outcomes_of(got, asked) == {price_source.ref_key(GP3, EUW2): code}


async def test_price_group_a_ref_aws_no_longer_lists_does_not_hold_the_group(  # type: ignore[no-untyped-def]
    app, owner_sql
) -> None:
    """Under v2 AWS lists nothing for Y. Its widened fetch comes back empty: that is AWS's answer
    under the new version, so the group still switches (holding it would leave every caller on
    v1 until it went stale) and Y reads as AWS listing nothing."""
    _owner_reset(owner_sql)
    await _refresh_at([NAT_HOURS, NAT_BYTES], PriceList(owner_sql, V1), NOW)
    b = PriceList(owner_sql, V2)
    b.gone.add(_key(NAT_BYTES)[1])
    later = NOW + timedelta(days=1)
    got = await _refresh_at([GP3], b, later)
    assert got.ok == [("AmazonEC2", EUW2)]
    assert got.empty == {price_source.ref_key(NAT_BYTES, EUW2)}
    assert price_source.misses_of(got, {price_source.ref_key(GP3, EUW2)}) == {
        price_source.ref_key(NAT_BYTES, EUW2): "no_product"
    }
    assert await _versions_priced([NAT_HOURS, NAT_BYTES, GP3], later.date()) == {
        "card": V2, "NatGateway-Hours": V2, "NatGateway-Bytes": None, "EBS:VolumeUsage.gp3": V2,
    }  # fmt: skip
    # Y keeps its v1 record: it was not fetched in full under v2.
    assert _listed(owner_sql)[_key(NAT_BYTES)[1]] == V1


async def test_price_group_covers_only_refs_listed_under_the_current_version(  # type: ignore[no-untyped-def]
    app, owner_sql
) -> None:
    """Only refs recorded under the current version are fetched again: one recorded under an
    older version, or a row that is no ref (it does not come back to its own key), is not."""
    _owner_reset(owner_sql)
    await _refresh_at([NAT_HOURS], PriceList(owner_sql, V1), NOW)
    insert = (
        "INSERT INTO aws_price_listed (service, region, filters_key, version, fetched_at)"
        " VALUES ('AmazonEC2', %s, %s, %s, %s)"
    )
    owner_sql(insert, EUW2, _key(NAT_BYTES)[1], "20261101000000", NOW)  # an older version
    owner_sql(insert, EUW2, '{"usagetype__bare":"EBS:VolumeUsage.gp3"}', V1, NOW)  # not a ref_key
    owner_sql(insert, EUW2, "not json", V1, NOW)
    b = PriceList(owner_sql, V2)
    got = await _refresh_at([GP3], b, NOW + timedelta(days=1))
    assert got.ok == [("AmazonEC2", EUW2)]
    assert b.calls == [_key(GP3), _key(NAT_HOURS)]


async def test_price_group_gives_up_after_bounded_rounds(app, owner_sql) -> None:  # type: ignore[no-untyped-def]
    """Another writer records a new ref under the current version each time this one widens.
    After ``MAX_WIDEN_ROUNDS`` rounds of fetching, the switch is refused and nothing is written;
    every round's fetch ran with nothing held.

    Review #239 N2: the rounds run out because our own writers contend, not because AWS is
    publishing, so the code is ``group_busy``: no miss (the report says "price not cached
    yet", and the ref is asked for again at the next run, not a week later), and the region
    planner's ask is remembered with that outcome (its one-hour cooldown)."""
    _owner_reset(owner_sql)
    await _refresh_at([NAT_HOURS], PriceList(owner_sql, V1), NOW)
    before = owner_sql("SELECT count(*) FROM aws_price_rate")
    rounds = {"n": 0}

    def racing(ref: PriceRef) -> None:
        if ref.filters.get("usagetype__bare") == "EBS:VolumeUsage.gp3":
            return  # the asked ref itself
        rounds["n"] += 1
        racer = PriceRef(service="AmazonEC2", filters={"usagetype__bare": f"Racer-{rounds['n']}"})
        owner_sql(
            "INSERT INTO aws_price_listed (service, region, filters_key, version, fetched_at)"
            " VALUES ('AmazonEC2', %s, %s, %s, %s)",
            EUW2,
            price_source.ref_key(racer, EUW2)[2],
            V1,
            NOW,
        )

    b = PriceList(owner_sql, V2)
    b.on_call = racing
    got = await _refresh_at([GP3], b, NOW + timedelta(days=1))
    assert got.ok == [] and got.failed == [("AmazonEC2", EUW2, "group_busy")]
    asked = {price_source.ref_key(GP3, EUW2)}
    assert price_source.misses_of(got, asked) == {}
    assert price_source.outcomes_of(got, asked) == {price_source.ref_key(GP3, EUW2): "group_busy"}
    assert rounds["n"] == price_source.MAX_WIDEN_ROUNDS == 3
    assert len(b.calls) == 1 + price_source.MAX_WIDEN_ROUNDS and set(b.held) == {0}
    assert owner_sql("SELECT count(*) FROM aws_price_rate") == before
    assert await _versions_priced([NAT_HOURS], NOW.date()) == {"card": V1, "NatGateway-Hours": V1}


async def test_price_group_still_refuses_a_partial_switch_of_the_asked_refs(  # type: ignore[no-untyped-def]
    app, owner_sql
) -> None:
    """#168 M5 is kept: the asked ref's own SKU missing under the new version still refuses the
    switch, the widened rows counting as fetched (the widened ref covers its own)."""
    _owner_reset(owner_sql)
    await _refresh_at([NAT_HOURS, GP3], PriceList(owner_sql, V1), NOW)
    b = PriceList(owner_sql, V2)
    b.gone.add(_key(GP3)[1])
    got = await _refresh_at([GP3, NAT_BYTES], b, NOW + timedelta(days=1))
    assert got.failed == [("AmazonEC2", EUW2, "partial_version")]
    assert await _versions_priced([NAT_HOURS, GP3], NOW.date()) == {
        "card": V1, "NatGateway-Hours": V1, "EBS:VolumeUsage.gp3": V1,
    }  # fmt: skip


def test_price_group_listed_refs_are_rebuilt_from_their_key() -> None:
    """``filters_key`` holds a fetched ref's filters exactly (``ref_key``), so every caller's
    ref shape comes back; anything else is no ref."""
    from cloudoptics.costmap import deploy_jobs as dj
    from cloudoptics.costmap.arch import prices
    from cloudoptics.costmap.options.catalogue import load_catalogue
    from cloudoptics.location import jobs as location_jobs

    shapes = [
        location_jobs.price_ref("AmazonEC2", "BoxUsage:t3.medium"),
        prices.nat_hours(),
        prices.inter_az(),
        prices.rds_instance("postgres", "db.m5.large", multi_az=True),
        *[r for o in load_catalogue().options.values() for r in dj.checkable_refs(o)],
    ]
    assert len(shapes) > 40
    for ref in shapes:
        service, region, filters_key = price_source.ref_key(ref, EUW2)
        back = price_source.listed_ref(service, region, filters_key)
        assert back is not None and (back.service, back.filters) == (ref.service, ref.filters)
        assert price_source.ref_key(back, EUW2) == (service, region, filters_key)
    fargate = PriceRef(
        service="AmazonECS",
        by_variant={"x86_64": {"usagetype__bare": "Fargate-GB-Hours"}},
    )
    for odd in (
        '{"usagetype__bare":"BoxUsage:t3.medium"}',  # not the key json.dumps writes
        "not json",
        '["usagetype__bare"]',
        '{"usagetype__ends": "x"}',  # not a filter
        '{"n": 1}',
        price_source.ref_key(fargate, EUW2)[2],  # a by_variant key is never fetched
    ):
        assert price_source.listed_ref("AmazonEC2", EUW2, odd) is None, odd


async def test_price_group_s5b_arch_and_location_share_one_version(  # type: ignore[no-untyped-def]
    app, owner_sql, monkeypatch
) -> None:
    """The acceptance case through the real callers of the (AmazonEC2, eu-west-2) group: the
    region planner's job (``location.prices``), the architecture moves' job
    (``costmap.arch_prices``) and S5b's weekly price check (``catalogue.verify_prices``). Each
    sees a newer version than the one before; after each, every ref the others fetched still
    prices, under the one version the card reads."""
    from cloudoptics.costmap import arch_jobs
    from cloudoptics.costmap.arch import prices
    from cloudoptics.costmap.options.catalogue import load_catalogue
    from cloudoptics.location import jobs as location_jobs
    from cloudoptics.location import planner
    from cloudoptics.platform.db import get_sessionmaker
    from cloudoptics.platform.settings import get_settings

    _owner_reset(owner_sql)
    monkeypatch.setattr(get_settings(), "data_location", True)
    monkeypatch.setattr(get_settings(), "costmap_moves", True)
    monkeypatch.setattr(deploy_jobs, "_deploy_on", lambda: True)
    monkeypatch.setattr(deploy_jobs, "_admins", lambda: [])
    s5b_ebs = deploy_jobs.checkable_refs(load_catalogue().options["ec2_on_demand"])
    [s5b_gp3] = [r for r in s5b_ebs if r.service == "AmazonEC2"]
    planner_gp3 = planner.ref_for("AmazonEC2", "EUW2-EBS:VolumeUsage.gp3")
    planner_nat = planner.ref_for("AmazonEC2", "EUW2-NatGateway-Hours")
    every = [planner_gp3, planner_nat, prices.nat_hours(), prices.nat_bytes(), s5b_gp3]

    async def state(at: datetime) -> tuple[str | None, dict[str, str | None], dict[str, bool]]:
        async with get_sessionmaker()() as db, db.begin():
            card = await price_source.load_rate_card(db, [EUW2], at.date())
            listed = await price_source.load_listed(db, [EUW2])
        version = card.versions().get("AmazonEC2", {}).get(EUW2)
        rates = {}
        for ref in every:
            rate = card.resolve(ref, EUW2, None)
            rates[json.dumps(ref.filters, sort_keys=True)] = (
                rate.version if isinstance(rate, Rate) else None
            )
        whole = {  # the planner reads a usage type only when its own ref is listed at the card's
            ref.filters["usagetype__bare"]: listed.get(price_source.ref_key(ref, EUW2)) == version
            for ref in (planner_gp3, planner_nat)
        }
        return version, rates, whole

    def key(ref: PriceRef) -> str:
        return json.dumps(ref.filters, sort_keys=True)

    # 1. The planner fetches gp3 storage by usage type (v1).
    at = NOW
    fetch = PriceList(owner_sql, V1)
    assert (
        await location_jobs.prices_run(
            [["AmazonEC2", "EBS:VolumeUsage.gp3", EUW2]], fetch=fetch, now=at
        )
        == 1
    )
    version, rates, whole = await state(at)
    assert version == V1 and rates[key(planner_gp3)] == V1 and whole["EBS:VolumeUsage.gp3"]

    # 2. The architecture moves fetch the NAT gateway refs and AWS answers v2.
    at = NOW + timedelta(days=1)
    fetch = PriceList(owner_sql, V2)
    payload = arch_jobs.encode([(prices.nat_hours(), EUW2), (prices.nat_bytes(), EUW2)])
    assert await arch_jobs.arch_prices_run(payload, fetch=fetch, now=at) == 2
    assert (planner_gp3.service, key(planner_gp3)) in fetch.calls  # covered
    assert set(fetch.held) == {0}
    version, rates, whole = await state(at)
    assert version == V2
    assert rates[key(planner_gp3)] == rates[key(prices.nat_hours())] == V2
    assert rates[key(prices.nat_bytes())] == V2 and whole["EBS:VolumeUsage.gp3"]

    # 3. S5b's weekly check fetches every catalogue ref (its gp3 ref is not the planner's) at v3.
    at = NOW + timedelta(days=2)
    fetch = PriceList(owner_sql, V3)
    summary = await deploy_jobs.verify_prices_run(fetch=fetch, now=at)
    assert "fetch_failed" not in summary
    assert (planner_gp3.service, key(planner_gp3)) in fetch.calls and set(fetch.held) == {0}
    version, rates, whole = await state(at)
    assert version == V3 and whole["EBS:VolumeUsage.gp3"]
    assert {
        rates[key(r)] for r in (planner_gp3, prices.nat_hours(), prices.nat_bytes(), s5b_gp3)
    } == {V3}

    # 4. The planner asks for the NAT hours by usage type at v4: S5b's, the moves' and its own
    # gp3 ref are covered.
    at = NOW + timedelta(days=3)
    fetch = PriceList(owner_sql, V4)
    assert (
        await location_jobs.prices_run(
            [["AmazonEC2", "NatGateway-Hours", EUW2]], fetch=fetch, now=at
        )
        == 1
    )
    for ref in (planner_gp3, prices.nat_hours(), prices.nat_bytes(), s5b_gp3):
        assert (ref.service, key(ref)) in fetch.calls, ref
    version, rates, whole = await state(at)
    assert version == V4 and set(rates.values()) == {V4} and all(whole.values())
    assert set(_listed(owner_sql).values()) == {V4}


# --- Review #239 round 1 (31 Dec 2026): the version order, a widened ref that keeps failing ------
#
# S1: the card's version and the listed records must name the same version, or the next switch
# covers nothing. The card reads the newest version AWS published (publicationDate, then the
# version), never the run that started last; a fetch of an older version than the card's writes
# nothing ("stale_version"); a listed record never moves back. S2: a widened ref whose fetch
# fails the same way every time (a malformed document, the page cap) does not hold the group.

#: A fourth EC2 ref in the eu-west-2 fixture (the Multi-AZ gp3 volume), asked for by nobody else.
MULTI_GP3 = PriceRef(
    service="AmazonEC2", filters={"usagetype__bare": "EBS:VolumeUsage.MULTI_AZ_1.gp3"}
)
NAT_AND_GP3 = [NAT_HOURS, NAT_BYTES, GP3]


async def test_price_group_the_card_reads_the_newest_version_not_the_newest_run(  # type: ignore[no-untyped-def]
    app, owner_sql
) -> None:
    """Probe P1 of the #239 review. ``fetched_at`` is a run's start: the weekly check (a 30-minute
    job) starts at T+5 min and reaches the EC2 group after AWS published v2, while a planner run
    started at T+15 min wrote v1 meanwhile. The card reads v2, the newest version, as every
    listed record says; so the next narrow switch (v3) covers all three refs."""
    _owner_reset(owner_sql)
    assert (await _refresh_at([NAT_HOURS], PriceList(owner_sql, V1), NOW)).ok
    planner_at = NOW + timedelta(minutes=15)
    assert (await _refresh_at([NAT_BYTES], PriceList(owner_sql, V1), planner_at)).ok
    weekly = PriceList(owner_sql, V2)
    got = await _refresh_at([GP3], weekly, NOW + timedelta(minutes=5))
    assert got.ok == [("AmazonEC2", EUW2)]
    assert weekly.calls == [_key(GP3), _key(NAT_BYTES), _key(NAT_HOURS)]
    assert (await _versions_priced([], planner_at.date()))["card"] == V2
    assert set(_listed(owner_sql).values()) == {V2} and len(_listed(owner_sql)) == 3
    later = NOW + timedelta(days=2)
    moves = PriceList(owner_sql, V3)
    assert (await _refresh_at([MULTI_GP3], moves, later)).ok == [("AmazonEC2", EUW2)]
    assert sorted(moves.calls[1:]) == sorted(_key(r) for r in NAT_AND_GP3)
    assert await _versions_priced(NAT_AND_GP3, later.date()) == {
        "card": V3, "NatGateway-Hours": V3, "NatGateway-Bytes": V3, "EBS:VolumeUsage.gp3": V3,
    }  # fmt: skip


class _Gated(PriceList):
    """A fake Price List whose widened calls (any ref but ``own``) wait on ``gate``."""

    def __init__(self, owner_sql: Any, version: str, own: PriceRef) -> None:
        super().__init__(owner_sql, version)
        self.own = _key(own)[1]
        self.gate = asyncio.Event()
        self.waiting = asyncio.Event()

    async def __call__(self, ref: PriceRef, region: str) -> list[str]:
        if json.dumps(ref.filters, sort_keys=True) != self.own:
            self.waiting.set()
            await self.gate.wait()
        return await super().__call__(ref, region)


async def test_price_group_a_switch_between_rounds_never_moves_listed_back(  # type: ignore[no-untyped-def]
    app, owner_sql
) -> None:
    """Probe P2 of the #239 review: two writers, real Postgres, real concurrency. B asks gp3 at v2
    and must widen to the NAT refs (listed at v1). While B's widened fetch is in flight (nothing
    held, as designed), C, which started later, switches the group to v3 covering all three.
    B's next round finds v3 current: its v2 fetch is older, so it writes nothing
    ("stale_version") and the listed records stay at v3. The next narrow switch (v4) covers
    every ref."""
    _owner_reset(owner_sql)
    assert (await _refresh_at([NAT_HOURS, NAT_BYTES], PriceList(owner_sql, V1), NOW)).ok
    b = _Gated(owner_sql, V2, GP3)
    t_b = NOW + timedelta(days=1)
    t_c = t_b + timedelta(minutes=1)

    async def writer_b() -> price_source.RefreshResult:
        return await _refresh_at([GP3], b, t_b)

    async def writer_c() -> price_source.RefreshResult:
        await b.waiting.wait()  # B is between rounds, its widened fetch in flight
        got = await _refresh_at(NAT_AND_GP3, PriceList(owner_sql, V3), t_c)
        b.gate.set()
        return got

    got_b, got_c = await asyncio.gather(writer_b(), writer_c())
    assert got_c.ok == [("AmazonEC2", EUW2)]
    assert got_b.ok == [] and got_b.failed == [("AmazonEC2", EUW2, "stale_version")]
    assert set(b.held) == {0}  # the hold rule holds
    # Not a miss: B's callers ask again and find v3 (no week-long skip).
    assert price_source.misses_of(got_b, {price_source.ref_key(GP3, EUW2)}) == {}
    assert (await _versions_priced([], t_c.date()))["card"] == V3
    assert set(_listed(owner_sql).values()) == {V3} and len(_listed(owner_sql)) == 3
    at_d = t_c + timedelta(days=1)
    d = PriceList(owner_sql, V4)
    assert (await _refresh_at([MULTI_GP3], d, at_d)).ok == [("AmazonEC2", EUW2)]
    assert await _versions_priced(NAT_AND_GP3, at_d.date()) == {
        "card": V4, "NatGateway-Hours": V4, "NatGateway-Bytes": V4, "EBS:VolumeUsage.gp3": V4,
    }  # fmt: skip


#: The fixture's own publication time of the EC2 eu-west-2 rows (V1 is the same, as digits).
PUBLISHED = "2026-12-22T00:01:54Z"


async def test_price_group_an_older_version_never_switches_the_group(  # type: ignore[no-untyped-def]
    app, owner_sql
) -> None:
    """AWS's ``current`` is "the latest version of the price list files" (bulk API docs), and the
    card reads the newest version. A fetch that answers with an older one than the card's (a
    run that started before AWS published) writes nothing and widens nothing: "stale_version",
    no miss, the region planner's ask remembered with that outcome."""
    _owner_reset(owner_sql)
    await _refresh_at([NAT_HOURS, NAT_BYTES], PriceList(owner_sql, V2), NOW)
    rates = "SELECT sku, term, version, fetched_at FROM aws_price_rate ORDER BY 1, 2, 3"
    before, listed = owner_sql(rates), _listed(owner_sql)
    old = PriceList(owner_sql, V1)
    got = await _refresh_at([GP3], old, NOW + timedelta(days=1))
    assert got.ok == [] and got.failed == [("AmazonEC2", EUW2, "stale_version")]
    assert old.calls == [_key(GP3)]
    assert owner_sql(rates) == before and _listed(owner_sql) == listed
    asked = {price_source.ref_key(GP3, EUW2)}
    assert price_source.misses_of(got, asked) == {}
    assert price_source.outcomes_of(got, asked) == {
        price_source.ref_key(GP3, EUW2): "stale_version"
    }


async def test_price_group_versions_order_by_publication_date_then_version(  # type: ignore[no-untyped-def]
    app, owner_sql
) -> None:
    """``publicationDate`` is "The date and time in UTC format when a service price list file was
    published"; each new file "contains a new version number", written as that time in digits
    (the docs' examples, and every file read). So the newest is the latest publicationDate, then
    the greatest version (AWS publishing the same publicationDate under a new version string),
    and a fetch that is older by either is never written: the card and the listed records
    could not then agree."""
    _owner_reset(owner_sql)
    await _refresh_at([NAT_HOURS], PriceList(owner_sql, V2), NOW)
    # The same publicationDate under a new version string: newer, it switches.
    same_date = PriceList(owner_sql, V3)
    same_date.published = PUBLISHED
    assert (await _refresh_at([NAT_HOURS], same_date, NOW + timedelta(days=1))).ok
    assert (await _versions_priced([NAT_HOURS], NOW.date()))["card"] == V3
    # A greater version string published earlier, or a smaller one published later: refused.
    older = [("20270201000000", "2026-12-01T00:00:00Z"), (V1, "2027-02-01T00:00:00Z")]
    for version, published in older:
        odd = PriceList(owner_sql, version)
        odd.published = published
        got = await _refresh_at([NAT_HOURS], odd, NOW + timedelta(days=2))
        assert got.failed == [("AmazonEC2", EUW2, "stale_version")], (version, published)
    assert (await _versions_priced([NAT_HOURS], NOW.date()))["card"] == V3
    # The card reads by publicationDate first, whatever wrote the rows: a row with a greater
    # version string but an earlier publicationDate is never the current one.
    owner_sql(
        "INSERT INTO aws_price_rate (service, region, sku, term, unit, usd, attrs, version,"
        " publication_date, effective_date, fetched_at)"
        " SELECT service, region, sku, term, unit, usd, attrs, '20270301000000',"
        " publication_date - interval '1 day', effective_date, fetched_at + interval '9 days'"
        " FROM aws_price_rate WHERE version = %s",
        V3,
    )
    assert (await _versions_priced([NAT_HOURS], NOW.date()))["card"] == V3


async def test_price_group_a_listed_record_never_moves_back(app, owner_sql) -> None:  # type: ignore[no-untyped-def]
    """``RECORD_LISTED`` moves a record forward only: a write recording an older version than the
    record's (a writer that lost the race to a newer version) leaves it, so the record keeps
    naming the version the card reads."""
    from cloudoptics.platform.db import get_sessionmaker

    _owner_reset(owner_sql)
    gp3 = _key(GP3)[1]

    async def record(version: str) -> None:
        params = {"service": "AmazonEC2", "region": EUW2, "filters_key": gp3, "fetched_at": NOW}
        async with get_sessionmaker()() as db, db.begin():
            await db.execute(price_source.RECORD_LISTED, {**params, "version": version})

    await record(V3)
    await record(V2)
    assert _listed(owner_sql) == {gp3: V3}
    await record(V4)
    assert _listed(owner_sql) == {gp3: V4}


class _Broken(PriceList):
    """A fake whose answer for one ref fails the same way every time: the page cap, or a
    document the parser refuses (no SKU; a price that is not a number)."""

    def __init__(self, owner_sql: Any, version: str, broken: PriceRef, how: str) -> None:
        super().__init__(owner_sql, version)
        self.broken = _key(broken)[1]
        self.how = how

    async def __call__(self, ref: PriceRef, region: str) -> list[str]:
        docs = await super().__call__(ref, region)
        if _key(ref)[1] != self.broken:
            return docs
        if self.how == "page_cap":
            raise price_source.PageCapError("GetProducts: more than 200 pages")
        out = []
        for raw in docs:
            doc = json.loads(raw)
            if self.how == "no_sku":
                del doc["product"]["sku"]
            for term in doc["terms"]["OnDemand"].values():
                for dim in term["priceDimensions"].values():
                    if self.how == "price_not_a_number":
                        dim["pricePerUnit"]["USD"] = "n/a"
            out.append(json.dumps(doc))
        return out


@pytest.mark.parametrize(
    ("how", "code"),
    [
        ("page_cap", "PageCapError"),
        ("no_sku", "KeyError"),
        ("price_not_a_number", "InvalidOperation"),
    ],
)
async def test_price_group_a_widened_ref_that_keeps_failing_does_not_hold_the_group(  # type: ignore[no-untyped-def]
    app, owner_sql, how: str, code: str
) -> None:
    """Probe P3 of the #239 review. The NAT hours were fetched in full under v1; under v2 their
    fetch fails the same way every time. Other callers' switches no longer wait for it (it
    would hold the group until every price went stale): it is logged and reported
    (``RefreshResult.unfetched``), it keeps its v1 record, and it reads as couldn't price,
    unknown, never zero. Its own caller asking again still fails its own group; a later switch
    does not fetch it again."""
    _owner_reset(owner_sql)
    assert (await _refresh_at(NAT_AND_GP3, PriceList(owner_sql, V1), NOW)).ok
    nat_hours = price_source.ref_key(NAT_HOURS, EUW2)
    asked = {price_source.ref_key(r, EUW2) for r in (GP3, NAT_BYTES)}
    for day in (1, 8, 15, 22, 29, 36):
        aws = _Broken(owner_sql, V2, NAT_HOURS, how)
        got = await _refresh_at([GP3, NAT_BYTES], aws, NOW + timedelta(days=day))
        assert got.ok == [("AmazonEC2", EUW2)] and got.failed == [], (day, got)
        if day == 1:  # the switch: the NAT hours are widened, and fail
            assert aws.calls == [_key(GP3), _key(NAT_BYTES), _key(NAT_HOURS)]
            assert got.unfetched == {nat_hours: code}
            assert price_source.misses_of(got, asked) == {}
        else:  # v2 is current: no switch, nothing widened
            assert aws.calls == [_key(GP3), _key(NAT_BYTES)] and got.unfetched == {}
    day36 = NOW + timedelta(days=36)
    assert await _versions_priced(NAT_AND_GP3, day36.date()) == {
        "card": V2, "NatGateway-Hours": None, "NatGateway-Bytes": V2, "EBS:VolumeUsage.gp3": V2,
    }  # fmt: skip
    assert _listed(owner_sql)[_key(NAT_HOURS)[1]] == V1
    # Its own caller: its own group fails (couldn't price), the others' prices stay.
    got = await _refresh_at([NAT_HOURS], _Broken(owner_sql, V2, NAT_HOURS, how), day36)
    assert got.failed == [("AmazonEC2", EUW2, code)]
    # A later switch does not cover it again: it was never fetched in full under v2.
    v3 = PriceList(owner_sql, V3)
    assert (await _refresh_at([GP3], v3, day36 + timedelta(days=1))).ok
    assert v3.calls == [_key(GP3), _key(NAT_BYTES)]


async def test_price_group_a_widened_ref_that_keeps_failing_is_a_failed_attempt(  # type: ignore[no-untyped-def]
    app, owner_sql
) -> None:
    """PRICES-2, #239 follow-up n3: the widened ref that could not be read is recorded in
    ``aws_price_attempt`` with its error code and the run's time, in the switch's transaction,
    so the planner's cooldown and the page see the failure (never a silent ``ok``)."""
    from cloudoptics.platform.db import get_sessionmaker

    _owner_reset(owner_sql)
    assert (await _refresh_at(NAT_AND_GP3, PriceList(owner_sql, V1), NOW)).ok
    later = NOW + timedelta(days=1)
    got = await _refresh_at([GP3], _Broken(owner_sql, V2, NAT_HOURS, "page_cap"), later)
    nat_hours = price_source.ref_key(NAT_HOURS, EUW2)
    assert got.ok == [("AmazonEC2", EUW2)] and got.unfetched == {nat_hours: "PageCapError"}
    assert owner_sql(
        "SELECT service, region, filters_key, attempted_at, outcome FROM aws_price_attempt"
    ) == [(*nat_hours, later, "PageCapError")]
    async with get_sessionmaker()() as db, db.begin():
        soon = later + timedelta(minutes=30)
        assert await price_source.recent_attempts(db, [EUW2], soon) == {nat_hours}
    # A switch that widens nothing records no attempt.
    _owner_reset(owner_sql)
    assert (await _refresh_at(NAT_AND_GP3, PriceList(owner_sql, V1), NOW)).ok
    assert owner_sql("SELECT count(*) FROM aws_price_attempt") == [(0,)]


def _asked(owner_sql: Any) -> dict[str, datetime]:
    rows = owner_sql("SELECT filters_key, asked_at FROM aws_price_listed")
    return {str(k): v for k, v in rows}  # type: ignore[misc]


async def test_price_group_a_switch_widens_only_refs_asked_for_lately(  # type: ignore[no-untyped-def]
    app, owner_sql
) -> None:
    """PRICES-2, #239 follow-up n2: a switch fetches again only the listed refs a caller asked
    for in the last ``LISTED_ASKED_DAYS`` (60) days. Widening one moves its version, never its
    ``asked_at``. A ref no one asked for keeps its old record and reads as couldn't price, and
    heals the next time its own caller asks."""
    assert (price_source.LISTED_ASKED_DAYS, price_source.MAX_WIDEN_REFS) == (60, 400)
    _owner_reset(owner_sql)
    assert (await _refresh_at([NAT_HOURS, NAT_BYTES], PriceList(owner_sql, V1), NOW)).ok
    assert _asked(owner_sql) == {_key(NAT_HOURS)[1]: NOW, _key(NAT_BYTES)[1]: NOW}
    later = NOW + timedelta(days=1)
    asked = "UPDATE aws_price_listed SET asked_at = %s WHERE filters_key = %s"
    owner_sql(asked, later - timedelta(days=61), _key(NAT_BYTES)[1])
    owner_sql(asked, later - timedelta(days=59), _key(NAT_HOURS)[1])
    b = PriceList(owner_sql, V2)
    got = await _refresh_at([GP3], b, later)
    assert got.ok == [("AmazonEC2", EUW2)] and got.deferred == set() and got.failed == []
    assert b.calls == [_key(GP3), _key(NAT_HOURS)]
    assert _listed(owner_sql) == {
        _key(NAT_HOURS)[1]: V2, _key(NAT_BYTES)[1]: V1, _key(GP3)[1]: V2,
    }  # fmt: skip
    assert _asked(owner_sql) == {
        _key(NAT_HOURS)[1]: later - timedelta(days=59),  # widened: not asked
        _key(NAT_BYTES)[1]: later - timedelta(days=61),
        _key(GP3)[1]: later,
    }
    assert await _versions_priced([NAT_HOURS, NAT_BYTES, GP3], later.date()) == {
        "card": V2, "NatGateway-Hours": V2, "NatGateway-Bytes": None, "EBS:VolumeUsage.gp3": V2,
    }  # fmt: skip
    # Its own caller asks again: fetched under v2, asked now, priced.
    assert (await _refresh_at([NAT_BYTES], PriceList(owner_sql, V2), later)).ok
    assert _listed(owner_sql)[_key(NAT_BYTES)[1]] == V2
    assert _asked(owner_sql)[_key(NAT_BYTES)[1]] == later
    assert (await _versions_priced([NAT_BYTES], later.date()))["NatGateway-Bytes"] == V2


async def test_price_group_widens_at_most_max_widen_refs_most_recently_asked_first(  # type: ignore[no-untyped-def]
    app, owner_sql, monkeypatch
) -> None:
    """PRICES-2, #239 follow-up n2: one write widens at most ``MAX_WIDEN_REFS`` refs, the most
    recently asked first. The others are left out of the switch (``RefreshResult.deferred``,
    logged) and do not hold it: they keep their old record and read as couldn't price."""
    monkeypatch.setattr(price_source, "MAX_WIDEN_REFS", 1)
    _owner_reset(owner_sql)
    assert (await _refresh_at([NAT_HOURS], PriceList(owner_sql, V1), NOW)).ok
    assert (await _refresh_at([NAT_BYTES], PriceList(owner_sql, V1), NOW + timedelta(hours=1))).ok
    later = NOW + timedelta(days=1)
    b = PriceList(owner_sql, V2)
    got = await _refresh_at([GP3], b, later)
    assert got.ok == [("AmazonEC2", EUW2)] and got.failed == []
    assert got.deferred == {price_source.ref_key(NAT_HOURS, EUW2)}
    assert b.calls == [_key(GP3), _key(NAT_BYTES)]
    assert _listed(owner_sql) == {
        _key(NAT_HOURS)[1]: V1, _key(NAT_BYTES)[1]: V2, _key(GP3)[1]: V2,
    }  # fmt: skip
    assert await _versions_priced([NAT_HOURS, NAT_BYTES, GP3], later.date()) == {
        "card": V2, "NatGateway-Hours": None, "NatGateway-Bytes": V2, "EBS:VolumeUsage.gp3": V2,
    }  # fmt: skip
    # The asked refs' own partial-version rule still holds: the cap never drops an asked ref.
    assert price_source.misses_of(got, {price_source.ref_key(GP3, EUW2)}) == {}


async def test_price_group_counts_the_cap_across_its_rounds(  # type: ignore[no-untyped-def]
    app, owner_sql, monkeypatch
) -> None:
    """Review #262 N8: ``MAX_WIDEN_REFS`` bounds one write's widening across all its rounds, not
    each round. Another writer records two refs while the first round fetches; with a cap of 2
    and one ref already widened, the second round widens one (the most recently asked) and
    leaves the other out."""
    monkeypatch.setattr(price_source, "MAX_WIDEN_REFS", 2)
    _owner_reset(owner_sql)
    assert (await _refresh_at([NAT_HOURS], PriceList(owner_sql, V1), NOW)).ok
    racers = [
        PriceRef(service="AmazonEC2", filters={"usagetype__bare": f"Racer-{n}"}) for n in (1, 2)
    ]

    def racing(ref: PriceRef) -> None:
        if ref != NAT_HOURS:
            return
        for n, racer in enumerate(racers):
            owner_sql(
                "INSERT INTO aws_price_listed"
                " (service, region, filters_key, version, fetched_at, asked_at)"
                " VALUES ('AmazonEC2', %s, %s, %s, %s, %s)"
                " ON CONFLICT DO NOTHING",
                EUW2,
                price_source.ref_key(racer, EUW2)[2],
                V1,
                NOW,
                NOW + timedelta(hours=n),
            )

    b = PriceList(owner_sql, V2)
    b.on_call = racing
    got = await _refresh_at([GP3], b, NOW + timedelta(days=1))
    assert got.ok == [("AmazonEC2", EUW2)] and got.failed == []
    assert b.calls == [_key(GP3), _key(NAT_HOURS), _key(racers[1])]
    assert got.deferred == {price_source.ref_key(racers[0], EUW2)}


async def test_price_group_reads_the_current_version_after_taking_the_lock(  # type: ignore[no-untyped-def]
    app, owner_sql
) -> None:
    """Review #239 N5 (mutant M4). Under READ COMMITTED a statement sees what was committed when it
    began (PostgreSQL 16 §13.2.1), so a current version read before waiting for the group's
    lock is the state from before the writer it waited for. W (v3, a narrow ask) queues on the
    lock; the holder meanwhile switches the group to v2 with the NAT refs listed at v2. W must
    read v2 after the lock, and cover them (or be refused), never switch to v3 without them."""
    from cloudoptics.platform.db import get_sessionmaker

    _owner_reset(owner_sql)
    await _refresh_at([NAT_HOURS, NAT_BYTES], PriceList(owner_sql, V1), NOW)
    waiting = ADVISORY_LOCKS + " AND NOT granted"  # this test database's only
    w_fetch = PriceList(owner_sql, V3)
    w_at = NOW + timedelta(days=2)
    tasks: list[asyncio.Task[price_source.RefreshResult]] = []
    try:
        async with get_sessionmaker()() as holder, holder.begin():
            key = price_source.group_lock_key("AmazonEC2", EUW2)
            await holder.execute(price_source.LOCK_GROUP, {"k": key})
            tasks.append(asyncio.create_task(_refresh_at([GP3], w_fetch, w_at)))
            for _ in range(400):
                await asyncio.sleep(0.025)
                if owner_sql(waiting) == [(1,)]:
                    break
            assert owner_sql(waiting) == [(1,)], "W did not wait for the group's lock"
            # While W waits, the holder writes v2 for the NAT refs and records them at v2.
            v2_at = NOW + timedelta(days=1)
            members = {price_source.ref_key(r, EUW2): r for r in (NAT_HOURS, NAT_BYTES)}
            got = price_source._Fetched()
            await price_source._fetch_refs(PriceList(owner_sql, V2), EUW2, members, v2_at, got)
            written = await price_source._write_rows(
                holder, "AmazonEC2", EUW2, members, got, [], False, v2_at
            )
            assert written is None
    finally:
        done = await asyncio.gather(*tasks, return_exceptions=True)
    [w] = done
    assert isinstance(w, price_source.RefreshResult), w
    priced = await _versions_priced(NAT_AND_GP3, w_at.date())
    if w.ok:  # it covered the refs listed under v2
        assert sorted(w_fetch.calls[1:]) == sorted(_key(r) for r in (NAT_HOURS, NAT_BYTES))
        assert set(priced.values()) == {V3}, priced
    else:  # or it was refused, and v2 stays for every caller
        assert priced["card"] == V2 and priced["NatGateway-Hours"] == V2, (w, priced)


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
    r"\b(INSERT\s+INTO|UPDATE|DELETE\s+FROM|TRUNCATE)\s+(aws_price_rate|aws_spot_price|aws_spot_fetch|catalogue_price_check|aws_price_miss|aws_price_listed|aws_price_attempt|aws_price_quota)\b",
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
