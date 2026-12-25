"""PRD v2 4c-RULES (ADR-031): savings rules read from the bill alone, on recorded bills.

R14 S3 storage class (``R14_s3_ia_reads``, ``R14_s3_int_frequent``), R3b RDS Provisioned
IOPS to gp3 (``R3b_rds_piops_gp3``) and R15 idle VPC interface endpoints
(``R15_idle_vpc_endpoint``).

Each bill is a CUR 2.0 export made by tools/cur-fixture with the usage types, units and
resource IDs AWS documents (the S3 usage-type table, the Amazon VPC billing codes, the RDS,
S3 and VPC Price List offers; ADR-031 Sources), read through the real ingestion path: FOCUS
``normalise`` -> ``DailyAggregator`` -> ``cost_resource_daily`` rows -> the rules.
"""

import dataclasses
import json
import re
import shlex
import uuid
from collections.abc import Iterable
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pyarrow as pa
import pytest
from httpx import AsyncClient
from test_billing_rules import as_billed, resource_rows
from test_ingestion import connected
from test_recommendations import LIST

from cloudoptics.analysis import billing, engine, rules, storage
from cloudoptics.analysis.pricing import HOURS_PER_MONTH, PriceBook
from cloudoptics.analysis.settings import RULE_IDS, RuleSettings
from cloudoptics.platform.db import get_sessionmaker, scope
from cur_fixture import BillingPeriod, generate
from cur_fixture import Resource as Line
from cur_fixture.generator import DEV, PROD

AUG = BillingPeriod(2026, 8)
SEPT = BillingPeriod(2026, 9)
OCT = BillingPeriod(2026, 10)
NOW = datetime(2026, 10, 2, 12, tzinfo=UTC)
GB_MONTH = 1 / SEPT.days  # storage, IOPS and the monitoring fee are prorated per day
PRICES = json.loads(
    (Path(__file__).parent / "fixtures/pricing/rules_4c_prices.json").read_text("utf-8")
)

BUCKET = "media-archive"
DB = "orders"
DB_ARN = f"arn:aws:rds:eu-west-1:{PROD[0]}:db:{DB}"
VPCE = "vpce-0a1b2c3d4e5f60718"
VPCE_ARN = f"arn:aws:ec2:us-east-1:{PROD[0]}:vpc-endpoint/{VPCE}"
IA = "R14_s3_ia_reads"
INT = "R14_s3_int_frequent"
PIOPS = "R3b_rds_piops_gp3"
VPCE_RULE = "R15_idle_vpc_endpoint"
NEW_RULES = (IA, INT, PIOPS, VPCE_RULE)


# --- recorded bills ---------------------------------------------------------------------


def s3(
    scenario: str,
    usage_type: str,
    unit: str,
    rate: float,
    daily: float,
    bucket: str = BUCKET,
    account: tuple[str, str] = PROD,
    region: str = "eu-west-1",
) -> Line:
    """One S3 usage line a day. eu-west-1 usage types start ``EU-``; us-east-1 has none."""
    prefix = {"eu-west-1": "EU-", "us-east-1": "", "af-south-1": "AFS1-"}[region]
    return Line(scenario, account, region, "", "AmazonS3", prefix + usage_type, "", bucket, unit,
                rate, daily)  # fmt: skip


def rds(
    scenario: str,
    usage_type: str,
    unit: str,
    rate: float,
    daily: float,
    arn: str = DB_ARN,
    account: tuple[str, str] = PROD,
    region: str = "eu-west-1",
) -> Line:
    prefix = {"eu-west-1": "EU-", "us-east-1": "", "af-south-1": "AFS1-"}[region]
    return Line(scenario, account, region, f"{region}a", "AmazonRDS", prefix + usage_type,
                "CreateDBInstance:0014", arn, unit, rate, daily)  # fmt: skip


def vpce(scenario: str, usage_type: str, unit: str, rate: float, daily: float, rid: str) -> Line:
    return Line(scenario, PROD, "us-east-1", "", "AmazonVPC", f"USE1-{usage_type}",
                "VpcEndpoint", rid, unit, rate, daily)  # fmt: skip


def standard(gb: float = 1000, bucket: str = "web-assets", rate: float = 0.023, **kw: Any) -> Line:
    """The account's S3 Standard storage, which prices the move back to Standard."""
    return s3(f"std-{bucket}", "TimedStorage-ByteHrs", "GB-Mo", rate, gb * GB_MONTH, bucket, **kw)


def ia_bucket(retrieval_gb_day: float = 300, gb: float = 2000, **kw: Any) -> list[Line]:
    """A bucket kept in S3 Standard-IA (EU prices: 0.0125 a GB-month, 0.01 a GB read)."""
    tag = kw.get("bucket", BUCKET)
    return [
        s3(f"sia-{tag}", "TimedStorage-SIA-ByteHrs", "GB-Mo", 0.0125, gb * GB_MONTH, **kw),
        s3(f"sia-small-{tag}", "TimedStorage-SIA-SmObjects", "GB-Mo", 0.0125, 40 * GB_MONTH, **kw),
        s3(f"sia-read-{tag}", "Retrieval-SIA", "GB", 0.01, retrieval_gb_day, **kw),
    ]


def int_bucket(objects: float = 8_000_000, gb: float = 5000, bucket: str = "app-uploads",
               **kw: Any) -> list[Line]:  # fmt: skip
    """A bucket in S3 Intelligent-Tiering where everything is in the Frequent Access tier."""
    return [
        s3(f"int-fa-{bucket}", "TimedStorage-INT-FA-ByteHrs", "GB-Mo", 0.023, gb * GB_MONTH,
           bucket, **kw),
        s3(f"int-fee-{bucket}", "Monitoring-Automation-INT", "Objects", 0.0000025,
           objects * GB_MONTH, bucket, **kw),
    ]  # fmt: skip


def io1(iops: float = 3000, gb: float = 200, **kw: Any) -> list[Line]:
    """An RDS instance on io1 (EU prices: 0.138 a GB-month, 0.11 an IOPS-month)."""
    return [
        rds("io1-gb", "RDS:PIOPS-Storage", "GB-Mo", 0.138, gb * GB_MONTH, **kw),
        rds("io1-iops", "RDS:PIOPS", "IOPS-Mo", 0.11, iops * GB_MONTH, **kw),
    ]


def endpoints(idle_rid: str = VPCE_ARN, azs: int = 2) -> list[Line]:
    """An idle interface endpoint and a busy one (us-east-1: 0.01 an endpoint-AZ hour)."""
    busy = "vpce-0busy0000000000001"
    return [
        vpce("idle-h", "VpcEndpoint-Hours", "Hrs", 0.01, 24 * azs, idle_rid),
        vpce("busy-h", "VpcEndpoint-Hours", "Hrs", 0.01, 48, busy),
        vpce("busy-b", "VpcEndpoint-Bytes", "GB", 0.01, 12.5, busy),
    ]


def table(*lines: Line | Iterable[Line], period: BillingPeriod = SEPT, **kw: Any) -> pa.Table:
    flat = [x for item in lines for x in ([item] if isinstance(item, Line) else item)]
    return generate(period, resources=flat, **kw).table


def bill(
    *lines: Line | Iterable[Line], tags: dict[str, str] | None = None, **kw: Any
) -> list[rules.BilledUsage]:
    """The bill's ``cost_resource_daily`` rows, as the rules read them (tags: env=dev)."""
    return as_billed(resource_rows(table(*lines, **kw)), {"env": "dev"} if tags is None else tags)


def run(
    lines: list[rules.BilledUsage],
    resources: Iterable[rules.Resource] = (),
    ctx: rules.Context | None = None,
) -> list[engine.Scored]:
    ctx = ctx or rules.Context(now=NOW, prices=PriceBook(list_prices=LIST))
    ctx.billing = lines
    return engine.evaluate(ctx, list(resources))


def found(scored: list[engine.Scored], rule_id: str) -> list[rules.Candidate]:
    return [s.candidate for s in scored if s.candidate.rule_id == rule_id]


def one(scored: list[engine.Scored], rule_id: str) -> rules.Candidate:
    [c] = found(scored, rule_id)
    return c


def evidence(c: rules.Candidate) -> dict[str, Any]:
    return {e["kind"]: e["value"] for e in c.evidence}


def until(lines: list[rules.BilledUsage], last: date) -> list[rules.BilledUsage]:
    return [x for x in lines if x.day <= last]


def since(lines: list[rules.BilledUsage], first: date) -> list[rules.BilledUsage]:
    return [x for x in lines if x.day >= first]


def in_august(*lines: Line | Iterable[Line]) -> list[Line]:
    """The same usage in August: a month's GB-months (or objects) over 31 days, not 30."""
    flat = [x for item in lines for x in ([item] if isinstance(item, Line) else item)]
    return [dataclasses.replace(x, daily_amount=x.daily_amount * SEPT.days / AUG.days)
            for x in flat]  # fmt: skip


def aug_sep(*lines: Line | Iterable[Line], **kw: Any) -> list[rules.BilledUsage]:
    """August and September billed alike: R14_s3_int_frequent needs data older than the
    30-day window (Frequent Access billed on 29 Aug, 32 days before 30 Sep)."""
    return bill(in_august(*lines), period=AUG, **kw) + bill(*lines, **kw)


def reads(
    by_day: dict[int, float], stored_gb: float = 100, bucket: str = "audit"
) -> list[rules.BilledUsage]:
    """A bucket in S3 Standard-IA all September, read (GB) on the given days only."""
    lines = bill(s3(f"sia-{bucket}", "TimedStorage-SIA-ByteHrs", "GB-Mo", 0.0125,
                    stored_gb * GB_MONTH, bucket))  # fmt: skip
    for day, gb in by_day.items():
        read = s3(f"read-{bucket}-{day}", "Retrieval-SIA", "GB", 0.01, gb, bucket)
        lines += [x for x in bill(read) if x.day.day == day]
    return lines


def batch_job(step: str) -> dict[str, Any]:
    """The S3 Batch Operations ``create-job`` command of a fix, its JSON options parsed."""
    args = shlex.split(step)
    assert args[:3] == ["aws", "s3control", "create-job"]
    options: dict[str, Any] = {}
    rest = args[3:]
    while rest:
        flag, rest = rest[0], rest[1:]
        if rest and not rest[0].startswith("--"):
            value, rest = rest[0], rest[1:]
            json_option = flag in ("--operation", "--manifest-generator", "--report")
            options[flag] = json.loads(value) if json_option else value
        else:
            options[flag] = True
    return options


# --- what the rules read ----------------------------------------------------------------


@pytest.mark.parametrize(
    ("usage_type", "service", "loaded"),
    [
        ("TimedStorage-SIA-ByteHrs", "AmazonS3", True),  # us-east-1 has no Region prefix
        ("EU-TimedStorage-GIR-SmObjects", "AmazonS3", True),
        ("AFS1-Retrieval-ZIA", "AmazonS3", True),
        ("APS3-EarlyDelete-SIA-SmObjects", "AmazonS3", True),
        ("EUW2-Monitoring-Automation-INT", "AmazonS3", True),
        ("USE1-TimedStorage-INT-DAA-ByteHrs", "AmazonS3", True),
        ("EU-TimedStorage-ByteHrs", "AmazonS3", True),
        # S3 Tables, Vectors and other services that also bill TimedStorage-ByteHrs.
        ("Tables-TimedStorage-INT-FA-ByteHrs", "AmazonS3", False),
        ("EU-TimedStorage-ByteHrs", "AmazonCloudWatch", False),
        ("EU-TimedStorage-ByteHrs", "AmazonEFS", False),
        ("EU-Requests-SIA-Tier2", "AmazonS3", False),
        ("EU-RDS:PIOPS", "AmazonRDS", True),
        ("RDS:Multi-AZ-IO2-PIOPS", "AmazonRDS", True),
        ("APS3-RDS:PIOPS-Storage-IO2", "AmazonRDS", True),
        ("EU-RDS:Multi-AZCluster-PIOPS", "AmazonRDS", False),  # Multi-AZ DB clusters
        ("EU-RDS:Mirror-PIOPS", "AmazonRDS", False),  # SQL Server Multi-AZ (mirroring)
        ("EU-RDS:GP3-Storage", "AmazonRDS", False),
        ("EU-EBS:VolumeP-IOPS.piops", "AmazonEC2", False),
        ("USE1-VpcEndpoint-Hours", "AmazonVPC", True),
        ("USE1-VpcEndpoint-Bytes", "AmazonVPC", True),
        ("USE1-VpcEndpoint-GWLBE-Hours", "AmazonVPC", False),
        ("USE1-VpcEndpoint-Resource-Hours", "AmazonVPC", False),
        ("AFS1-NatGateway-Hours", "AmazonEC2", True),
        ("AFS1-ExtendedSupport:Yr1-Yr2:PostgreSQL11", "AmazonRDS", True),
    ],
)
def test_the_bill_lines_the_rules_load(usage_type: str, service: str, loaded: bool) -> None:
    """``load_billing`` keeps a line when its usage type matches BILLED_USAGE_TYPES, or
    S3_USAGE_TYPES for an S3 line (PostgreSQL ``~*``; the same syntax in Python here)."""

    def match(pattern: str) -> bool:
        return re.search(pattern, usage_type, re.IGNORECASE) is not None

    s3_line = service == "AmazonS3" and match(billing.S3_USAGE_TYPES)
    assert (match(billing.BILLED_USAGE_TYPES) or s3_line) is loaded


@pytest.mark.parametrize(
    ("usage_type", "loaded"),
    [
        ("EU-TimedStorage-INT-FA-ByteHrs", True),
        ("TimedStorage-INT-IA-ByteHrs", True),  # us-east-1
        ("APS3-TimedStorage-INT-DAA-ByteHrs", True),
        ("EUW2-Monitoring-Automation-INT", True),
        ("EU-TimedStorage-SIA-ByteHrs", False),
        ("EU-TimedStorage-ByteHrs", False),
        ("EU-Retrieval-SIA", False),
        ("Tables-TimedStorage-INT-FA-ByteHrs", False),
    ],
)
def test_the_intelligent_tiering_lines_read_over_two_windows(usage_type: str, loaded: bool) -> None:
    """``load_billing`` reads S3 Intelligent-Tiering lines over HISTORY_DAYS (62), every
    other line over the 30-day window: AWS moves unread objects after 30 days, so the rule
    must see data billed 32 days before the bill's last day."""
    assert (re.search(billing.S3_INT_USAGE_TYPES, usage_type, re.IGNORECASE) is not None) is loaded
    assert billing.HISTORY_DAYS == 2 * billing.WINDOW_DAYS + billing.STILL_BILLED_DAYS == 62


def test_region_prefixes_come_off() -> None:
    assert billing.bare_usage_type("EU-TimedStorage-SIA-ByteHrs") == "TimedStorage-SIA-ByteHrs"
    assert billing.bare_usage_type("USE1-VpcEndpoint-Hours") == "VpcEndpoint-Hours"
    assert billing.bare_usage_type("RDS:PIOPS") == "RDS:PIOPS"
    assert billing.bare_usage_type("Tables-TimedStorage-ByteHrs") == "Tables-TimedStorage-ByteHrs"
    assert set(NEW_RULES) <= set(RULE_IDS)


def test_the_price_list_backs_each_formula() -> None:
    """Recorded Price List rows (every Region, 25 Dec 2026) behind the rules' assumptions:
    the infrequent-access classes store for less than Standard (so only reads and early
    deletes can make them dearer); Intelligent-Tiering Frequent Access stores and serves
    requests at the Standard price (so its monitoring fee is the whole difference); and gp3
    never costs more than GP3_GB_MARGIN above io1 or io2 per GB for the same engine and
    deployment."""
    assert PRICES["offers"]["AmazonS3"]["version"] == "20261214230727"
    assert PRICES["offers"]["AmazonRDS"]["version"] == "20261218175724"
    assert len(PRICES["s3"]) == len(PRICES["rds_storage_gb_month"]) == 37
    for p in PRICES["s3"].values():
        std = p["TimedStorage-ByteHrs"]
        for c in ("SIA", "ZIA", "GIR"):
            assert p[f"TimedStorage-{c}-ByteHrs"] < std
            assert p[f"TimedStorage-{c}-SmObjects"] == p[f"TimedStorage-{c}-ByteHrs"]
            assert p[f"Retrieval-{c}"] > 0
        assert p["TimedStorage-INT-FA-ByteHrs"] == std
        assert p["Requests-INT-Tier1"] == p["Requests-Tier1"]
        assert p["Requests-INT-Tier2"] == p["Requests-Tier2"]
        assert p["Monitoring-Automation-INT"] > 0
    # The one-off copy is priced at the dearest Region: every Region's price is at most the
    # constant, and the dearest one is the constant.
    bounds = {"Requests-Tier1": storage.COPY_REQUEST_USD,
              "BatchOperations-Objects": storage.BATCH_OBJECT_USD,
              "BatchOperations-Jobs": storage.BATCH_JOB_USD,
              **{f"Retrieval-{c}": usd for c, usd in storage.RETRIEVAL_USD_GB.items()}}  # fmt: skip
    for item, bound in bounds.items():
        assert max(p[item] for p in PRICES["s3"].values()) == pytest.approx(bound), item
    # Objects under 128 KiB are billed as 128 KiB: GB x 8,192 bounds the object count.
    assert storage.OBJECTS_PER_GB_BOUND == 2**30 // storage.INT_MONITORED_FROM_BYTES == 8192
    assert storage.MIN_DURATION_MONTHS == {"SIA": 1.0, "ZIA": 1.0, "GIR": 3.0}
    worst = 0.0
    for by_engine in PRICES["rds_storage_gb_month"].values():
        for kinds in by_engine.values():
            for io in ("PIOPS-Storage", "PIOPS-Storage-IO2"):
                if io in kinds and "GP3-Storage" in kinds:
                    worst = max(worst, max(kinds["GP3-Storage"]) / min(kinds[io]))
    assert 1.0 < worst <= 1 + storage.GP3_GB_MARGIN


# --- R14_s3_ia_reads ----------------------------------------------------------------------


def copy_filter(c: rules.Candidate) -> dict[str, Any]:
    """The storage-class filter of the fix's S3 Batch Operations copy job."""
    job = batch_job(c.fix["steps"][-1])
    return dict(job["--manifest-generator"]["S3JobManifestGenerator"]["Filter"])


def test_s3_data_read_too_often_for_standard_ia() -> None:
    scored = run(bill(standard(), ia_bucket()))
    c = one(scored, IA)
    assert c.resource.resource_type == "s3_bucket" and c.resource.resource_id == BUCKET
    assert not c.resource.in_inventory
    # Now: 2,040 GB-months in Standard-IA (25.50) + 9,000 GB read (90.00).
    # After: the same 2,040 GB-months at the account's own Standard rate (0.023).
    assert c.cost_now == pytest.approx(25.5 + 90.0, abs=0.01)
    assert c.cost_after == pytest.approx(2040 * 0.023, abs=0.01)
    assert c.savings == pytest.approx(68.58, abs=0.01)
    # Read on all 30 days: high confidence.
    assert c.basis == "effective_rate" and c.confidence == "high"
    assert c.confidence_notes == ["one_off_copy_cost"]
    assert c.recommended_config == {"storageClass": "STANDARD"}
    assert c.current_config == {
        "storageClass": "S3 Standard-IA",
        "averageGb": pytest.approx(2040),
        "retrievalUsd": pytest.approx(90.0),
        "earlyDeleteUsd": 0,
    }
    e = evidence(c)
    assert e["storageClass"] == "S3 Standard-IA"
    assert e["retrievalUsd"] == pytest.approx(90.0) and e["earlyDeleteUsd"] == 0
    assert e["storedGb"] == pytest.approx(2040, abs=0.1) and e["feeDays"] == 30
    assert e["standardUsdGbMonth"] == pytest.approx(0.023, abs=1e-5)
    # One-off, at most: the job (0.25) + 2,040 GB x (0.01 to read it + 0.0125 for the rest
    # of the 30-day minimum + 8,192 objects x (0.000007 COPY + 0.000001 Batch)) = 179.84,
    # paid back in 2.6 months.
    assert e["oneOffUsd"] == pytest.approx(0.25 + 2040 * (0.01 + 0.0125 + 8192 * 0.000008))
    assert e["paybackMonths"] == 2.6
    assert e["usageType"] == (
        "EU-Retrieval-SIA, EU-TimedStorage-SIA-ByteHrs, EU-TimedStorage-SIA-SmObjects"
    )
    assert "Standard-IA" in c.title and BUCKET in c.title
    assert c.fix["steps"][0] == (
        f"aws s3api get-bucket-lifecycle-configuration --bucket {BUCKET} > {BUCKET}-lifecycle.json"
    )
    # The copy is an S3 Batch Operations job over the Standard-IA objects only.
    job = batch_job(c.fix["steps"][-1])
    assert (job["--account-id"], job["--region"]) == (PROD[0], "eu-west-1")
    assert job["--operation"] == {
        "S3PutObjectCopy": {"TargetResource": f"arn:aws:s3:::{BUCKET}", "StorageClass": "STANDARD"}
    }
    assert job["--manifest-generator"] == {
        "S3JobManifestGenerator": {
            "SourceBucket": f"arn:aws:s3:::{BUCKET}",
            "ExpectedBucketOwner": PROD[0],
            "EnableManifestOutput": False,
            "Filter": {"MatchAnyStorageClass": ["STANDARD_IA"]},
        }
    }
    assert job["--report"]["ReportScope"] == "FailedTasksOnly"
    assert job["--no-confirmation-required"] is True
    assert c.fix["rollback"] == [
        f"aws s3api put-bucket-lifecycle-configuration --bucket {BUCKET} "
        f"--lifecycle-configuration file://{BUCKET}-lifecycle.json"
    ]
    assert len(c.console_steps) >= 3 and "Batch Operations" in c.console_steps[-1]
    assert rules.console_url(c.resource) == (
        "https://eu-west-1.console.aws.amazon.com/s3/buckets/media-archive"
        "?region=eu-west-1&tab=management"
    )


def test_s3_ia_saving_must_hold_without_the_costliest_day() -> None:
    # 10 GB in Standard-IA (0.125) read r GB a day (0.30 r a month); 0.23 in Standard. The
    # saving is 0.3 r - 0.105, and without the costliest day (0.01 r) 0.29 r - 0.105: at
    # 3.8 GB a day that is 0.997 (nothing), at 3.9 GB 1.026 (recommended, saving 1.065).
    assert found(run(bill(standard(), ia_bucket(3.8, gb=10)[::2])), IA) == []
    c = one(run(bill(standard(), ia_bucket(3.9, gb=10)[::2])), IA)
    assert c.savings == pytest.approx(1.065, abs=0.001)
    assert storage.MIN_SAVING_USD == 1.0


def test_s3_reads_on_one_day_are_not_a_monthly_saving() -> None:
    """Reviewer scenario S2: 10,000 GB in Standard-IA (125.00 a month) and a yearly export
    that reads 12,000 GB on one day (120.00). Standard would cost 230.00 a month, so over a
    year Standard-IA is far cheaper: one day of reads is not a monthly cost."""
    assert found(run(bill(standard()) + reads({14: 12000}, stored_gb=10000)), IA) == []
    # Reads on four days, most of them on one: 100 GB stored (1.25), 10 GB read on three
    # days and 500 GB on one (5.30 in all), 2.30 in Standard. The saving (4.25) rests on
    # that one day (5.00): nothing.
    assert found(run(bill(standard()) + reads({2: 10, 9: 10, 16: 10, 23: 500})), IA) == []


@pytest.mark.parametrize(
    ("days", "confidence"), [(3, None), (4, "low"), (14, "medium"), (28, "high")]
)
def test_s3_reads_must_be_a_habit_and_set_the_confidence(days: int, confidence: str | None) -> None:
    # 100 GB in Standard-IA (1.25 a month) read 200 GB (2.00) on `days` days; 2.30 in
    # Standard. On three days the saving would be 4.95 (2.95 without the costliest day), but
    # three days of reads are not a habit: nothing. From four, the fee days set confidence.
    lines = bill(standard()) + reads({d: 200 for d in range(1, days + 1)})
    candidates = found(run(lines), IA)
    if confidence is None:
        assert candidates == [] and storage.MIN_FEE_DAYS == 4
        return
    [c] = candidates
    assert c.confidence == confidence and evidence(c)["feeDays"] == days
    assert c.savings == pytest.approx(1.25 + 2 * days - 2.3, abs=0.01)


def test_short_lived_objects_in_one_zone_ia_pay_early_delete_fees() -> None:
    # 100 GB kept on average, but 2,900 GB-months of early-delete fees: objects deleted a
    # day after upload still pay for 30 days. In Standard nothing is charged for that.
    lines = [
        s3("zia", "TimedStorage-ZIA-ByteHrs", "GB-Mo", 0.01, 100 * GB_MONTH, "tmp-exports"),
        s3("zia-del", "EarlyDelete-ZIA", "GB-Mo", 0.01, 2900 * GB_MONTH, "tmp-exports"),
    ]
    c = one(run(bill(standard(), lines)), IA)
    assert c.savings == pytest.approx(1.0 + 29.0 - 100 * 0.023, abs=0.01)
    e = evidence(c)
    assert e["earlyDeleteUsd"] == pytest.approx(29.0) and e["retrievalUsd"] == 0
    assert e["storageClass"] == "S3 One Zone-IA"
    # Each bill line's cost is rounded to 6 decimals: the bucket's own rate is 0.00999.
    assert e["oneOffUsd"] == pytest.approx(0.25 + 100 * (0.01 + 0.01 + 8192 * 0.000008), abs=1e-4)
    assert copy_filter(c) == {"MatchAnyStorageClass": ["ONEZONE_IA"]}


def test_glacier_instant_retrieval_read_a_little_stays() -> None:
    # 4.00 of storage + 9.00 of reads is still less than 23.00 in Standard.
    lines = [
        s3("gir", "TimedStorage-GIR-ByteHrs", "GB-Mo", 0.004, 1000 * GB_MONTH, "scans"),
        s3("gir-read", "Retrieval-GIR", "GB", 0.03, 10, "scans"),
    ]
    assert found(run(bill(standard(), lines)), IA) == []


def test_glacier_instant_retrieval_read_a_lot_counts_its_90_day_minimum() -> None:
    # 1,000 GB (4.00) read 100 GB a day (90.00): 23.00 in Standard saves 71.00 a month. The
    # one-off counts all of the 90-day minimum: 0.25 + 1,000 GB x (0.03 to read it +
    # 3 x 0.004 + 8,192 x 0.000008) = 107.79, paid back in 1.5 months.
    lines = [
        s3("gir", "TimedStorage-GIR-ByteHrs", "GB-Mo", 0.004, 1000 * GB_MONTH, "scans"),
        s3("gir-read", "Retrieval-GIR", "GB", 0.03, 100, "scans"),
    ]
    c = one(run(bill(standard(), lines)), IA)
    assert c.savings == pytest.approx(71.0, abs=0.01)
    e = evidence(c)
    assert e["oneOffUsd"] == pytest.approx(0.25 + 1000 * (0.03 + 3 * 0.004 + 8192 * 0.000008))
    assert e["paybackMonths"] == 1.5
    assert copy_filter(c) == {"MatchAnyStorageClass": ["GLACIER_IR"]}


def test_only_the_class_that_costs_more_is_priced_and_moved() -> None:
    """Reviewer scenarios S3 and S6: one bucket with Standard-IA data read every day, 50 TB
    of Glacier Instant Retrieval data read 1 GB a day, and Intelligent-Tiering data already
    in a cheaper tier. Only Standard-IA costs more than Standard would: it alone is priced,
    saved and copied (the Batch Operations job is filtered on its storage class). Moving the
    Glacier data too would cost about 970 a month more."""
    lines = [
        *ia_bucket(),
        s3("gir", "TimedStorage-GIR-ByteHrs", "GB-Mo", 0.004, 51200 * GB_MONTH),
        s3("gir-read", "Retrieval-GIR", "GB", 0.03, 1),
        s3("int-ia", "TimedStorage-INT-IA-ByteHrs", "GB-Mo", 0.0125, 50000 * GB_MONTH),
        s3("int-fee", "Monitoring-Automation-INT", "Objects", 0.0000025, 1e6 * GB_MONTH),
    ]
    scored = run(aug_sep(standard(), lines))
    assert found(scored, INT) == []
    c = one(scored, IA)
    assert c.savings == pytest.approx(68.58, abs=0.01)
    e = evidence(c)
    assert e["storageClass"] == "S3 Standard-IA" and "GIR" not in e["usageType"]
    assert e["oneOffUsd"] == pytest.approx(0.25 + 2040 * (0.01 + 0.0125 + 8192 * 0.000008))
    assert copy_filter(c) == {"MatchAnyStorageClass": ["STANDARD_IA"]}


def test_two_classes_that_both_cost_more_are_moved_together() -> None:
    gir = [
        s3("gir", "TimedStorage-GIR-ByteHrs", "GB-Mo", 0.004, 1000 * GB_MONTH),
        s3("gir-read", "Retrieval-GIR", "GB", 0.03, 100),
    ]
    c = one(run(bill(standard(), ia_bucket(), gir)), IA)
    assert c.savings == pytest.approx(68.58 + 71.0, abs=0.02)
    assert evidence(c)["storageClass"] == "S3 Glacier Instant Retrieval, S3 Standard-IA"
    assert copy_filter(c) == {"MatchAnyStorageClass": ["GLACIER_IR", "STANDARD_IA"]}
    one_off = 0.25 + 2040 * (0.01 + 0.0125 + 8192 * 0.000008)
    one_off += 1000 * (0.03 + 3 * 0.004 + 8192 * 0.000008)
    assert evidence(c)["oneOffUsd"] == pytest.approx(one_off)


def test_s3_ia_already_handled_by_aws_or_already_moved() -> None:
    # Intelligent-Tiering moves read objects back to Frequent Access with no retrieval fee:
    # AWS already does what this rule would ask, so it is never flagged for reads.
    tiered = [
        s3("int-fa", "TimedStorage-INT-FA-ByteHrs", "GB-Mo", 0.023, 100 * GB_MONTH),
        s3("int-ia", "TimedStorage-INT-IA-ByteHrs", "GB-Mo", 0.0125, 2000 * GB_MONTH),
        s3("int-get", "Requests-INT-Tier2", "Requests", 0.0000004, 5_000_000),
    ]
    assert found(run(bill(standard(), tiered)), IA) == []
    # Moved to Standard on 25 Sep: no Standard-IA storage billed in the last days.
    moved = until(bill(ia_bucket()), date(2026, 9, 25)) + bill(standard())
    assert found(run(moved), IA) == []


def test_s3_ia_partial_month_is_not_scaled_up() -> None:
    # In Standard-IA since 19 Sep and read 600 GB a day: 12 days of 30 billed. The saving is
    # what those 12 days cost (0.4 of a full month's 158.58), not scaled up to a month, at
    # low confidence (reads on 12 days); the move pays back in 2.8 months.
    lines = since(bill(ia_bucket(600)), date(2026, 9, 19)) + bill(standard())
    c = one(run(lines), IA)
    assert c.savings == pytest.approx((25.5 + 180.0 - 2040 * 0.023) * 12 / 30, abs=0.01)
    assert c.confidence == "low" and "short_billing_history" in c.confidence_notes
    e = evidence(c)
    assert (e["billedDays"], e["feeDays"], e["paybackMonths"]) == (12, 12, 2.8)


def test_s3_ia_move_must_pay_back_within_six_months() -> None:
    # Read 300 GB a day since 19 Sep: 27.43 saved in 12 days. Moving its 2,040 GB costs up
    # to 179.84 once, 6.6 months of that saving: nothing.
    lines = since(bill(ia_bucket()), date(2026, 9, 19)) + bill(standard())
    assert found(run(lines), IA) == []
    assert storage.MAX_PAYBACK_MONTHS == 6.0


def test_s3_ia_needs_the_accounts_own_standard_price() -> None:
    # No S3 Standard storage in this account and Region: the price of the move is unknown,
    # so nothing is recommended (fail closed).
    assert found(run(bill(ia_bucket())), IA) == []
    # Standard storage in another account or Region does not count.
    other = standard(account=DEV, region="af-south-1")
    assert found(run(bill(other, ia_bucket())), IA) == []


def test_s3_ia_across_accounts_and_regions_uses_each_ones_rate() -> None:
    lines = bill(
        standard(),
        ia_bucket(),
        # A discounted Standard rate in the dev account's us-east-1 (0.021 a GB-month).
        standard(bucket="dev-assets", rate=0.021, account=DEV, region="us-east-1"),
        ia_bucket(bucket="dev-archive", account=DEV, region="us-east-1"),
    )
    by_bucket = {c.resource.resource_id: c for c in found(run(lines), IA)}
    assert set(by_bucket) == {BUCKET, "dev-archive"}
    assert by_bucket["dev-archive"].resource.account_id == DEV[0]
    assert by_bucket["dev-archive"].resource.region_id == "us-east-1"
    assert by_bucket["dev-archive"].cost_after == pytest.approx(2040 * 0.021, abs=0.01)
    assert by_bucket[BUCKET].cost_after == pytest.approx(2040 * 0.023, abs=0.01)
    assert by_bucket[BUCKET].resource.id != by_bucket["dev-archive"].resource.id
    dev_job = batch_job(by_bucket["dev-archive"].fix["steps"][-1])
    assert (dev_job["--account-id"], dev_job["--region"]) == (DEV[0], "us-east-1")


# --- R14_s3_int_frequent ------------------------------------------------------------------


def test_intelligent_tiering_with_nothing_leaving_frequent_access() -> None:
    c = one(run(aug_sep(standard(), int_bucket())), INT)
    assert c.resource.resource_type == "s3_bucket" and c.resource.resource_id == "app-uploads"
    # 8 million objects x 0.0000025 = 20.00 a month of monitoring; storage costs the same.
    assert c.savings == pytest.approx(20.0, abs=0.01)
    assert c.cost_now == pytest.approx(115.0 + 20.0, abs=0.01)
    assert c.cost_after == pytest.approx(115.0, abs=0.01)
    assert c.confidence == "medium"
    assert c.confidence_notes == ["access_pattern_may_change", "one_off_copy_cost"]
    assert "in 32 days" in c.title
    e = evidence(c)
    assert e["monitoringUsd"] == pytest.approx(20.0)
    assert e["lowerTierGb"] == 0
    assert [x["days"] for x in c.evidence if x["kind"] == "lowerTierGb"] == [32]
    assert e["storedGb"] == pytest.approx(5000, abs=0.1)
    assert e["monitoredObjects"] == 8_000_000
    # One-off: a COPY request and a Batch Operations object for each monitored object, and
    # the job: 0.25 + 8,000,000 x 0.000008 = 64.25, paid back in 3.2 months.
    assert e["oneOffUsd"] == pytest.approx(64.25)
    assert e["paybackMonths"] == 3.2
    assert c.recommended_config == {"storageClass": "STANDARD"}
    # Only the monitored objects (128 KiB and larger) in Intelligent-Tiering are copied.
    assert copy_filter(c) == {
        "MatchAnyStorageClass": ["INTELLIGENT_TIERING"],
        "ObjectSizeGreaterThanBytes": 128 * 1024 - 1,
    }
    assert {f["factor"] for f in c.risk_factors} >= {"loses_automatic_tiering"}


def test_intelligent_tiering_needs_data_older_than_30_days() -> None:
    """Reviewer scenario S1: a bucket filled on 1 Sep with data nobody reads. AWS moves an
    object to Infrequent Access after 30 days without access: on 1 Oct, after this bill. On
    a September-only bill nothing could have moved yet, so nothing is recommended."""
    assert found(run(bill(standard(), int_bucket())), INT) == []
    # Billed from 29 Aug (32 days before the bill's last day): old enough. From 30 Aug: not.
    both = aug_sep(standard(), int_bucket())
    old_enough = one(run(since(both, date(2026, 8, 29))), INT)
    assert old_enough.savings == pytest.approx(20.0, abs=0.01)
    assert found(run(since(both, date(2026, 8, 30))), INT) == []


def test_intelligent_tiering_with_gaps_in_its_window_is_left_alone() -> None:
    """Old enough on 29 Aug, but Frequent Access billed on only some days of September: the
    data billed now may be newer than it looks."""
    both = aug_sep(int_bucket())

    def frequent_on(*skipped: int) -> list[rules.BilledUsage]:
        return [
            x
            for x in both
            if "INT-FA" not in x.usage_type or x.day.month == 8 or x.day.day not in skipped
        ]

    assert found(run(frequent_on(*range(1, 11))), INT) == []  # 20 days of 30
    assert found(run(frequent_on(4, 5, 6)), INT) == []  # 27 days
    assert one(run(frequent_on(5, 6)), INT).savings == pytest.approx(20.0, abs=0.01)  # 28


def test_intelligent_tiering_fee_threshold() -> None:
    # 390,000 objects: 0.975 a month. 410,000 objects: 1.025 a month.
    assert found(run(aug_sep(int_bucket(390_000))), INT) == []
    assert one(run(aug_sep(int_bucket(410_000))), INT).savings == pytest.approx(1.025, abs=0.001)


def test_intelligent_tiering_move_must_pay_back_within_six_months() -> None:
    # A private discount on the monitoring fee: at 0.0000012 an object, 8 million objects
    # cost 9.60 a month and 64.25 to copy once, 6.7 months: nothing. At 0.0000014 (11.20 a
    # month) it is 5.7 months: recommended.
    def discounted(rate: float) -> list[Line]:
        storage_line, fee = int_bucket()
        return [storage_line, dataclasses.replace(fee, rate=rate)]

    assert found(run(aug_sep(discounted(0.0000012))), INT) == []
    assert evidence(one(run(aug_sep(discounted(0.0000014))), INT))["paybackMonths"] == 5.7


def test_intelligent_tiering_that_is_working_or_too_new_is_left_alone() -> None:
    # AWS already moved some data to Infrequent Access: the fee is buying something.
    working = [*int_bucket(), s3("int-ia", "TimedStorage-INT-IA-ByteHrs", "GB-Mo", 0.0125,
                                 1 * GB_MONTH, "app-uploads")]  # fmt: skip
    assert found(run(aug_sep(working)), INT) == []
    # It moved some in August and that data was read back since: the 62 days show it works.
    assert found(run(bill(in_august(working), period=AUG) + bill(int_bucket())), INT) == []
    # The bucket is 20 days old: its data has not had 30 days to cool yet.
    young = since(aug_sep(int_bucket()), date(2026, 9, 11)) + bill(standard())
    assert found(run(young), INT) == []

    def grew(extra_gb: float) -> list[rules.BilledUsage]:
        """5,000 GB since August, and extra_gb more from 21 Sep."""
        new = s3("int-new", "TimedStorage-INT-FA-ByteHrs", "GB-Mo", 0.023,
                 extra_gb * GB_MONTH, "app-uploads")  # fmt: skip
        return aug_sep(int_bucket()) + since(bill(new), date(2026, 9, 21))

    # 20,000 GB arrived 10 days ago on top of 5,000 GB: it may still cool (growth guard).
    assert found(run(grew(20000)), INT) == []
    # INT_GROWTH_LIMIT is twice the data of 29 Aug: 1.9 times passes, 2.1 times does not.
    assert one(run(grew(4500)), INT).savings == pytest.approx(20.0, abs=0.01)
    assert found(run(grew(5500)), INT) == []
    assert storage.INT_GROWTH_LIMIT == 2.0


def test_intelligent_tiering_across_accounts_and_regions() -> None:
    # One bucket name in two accounts and Regions is two buckets, each with its own fee.
    # Lower-tier data under that name in a third place hides neither of them.
    lines = aug_sep(
        int_bucket(),
        int_bucket(4_000_000, account=DEV, region="af-south-1"),
        s3("int-ia-use1", "TimedStorage-INT-IA-ByteHrs", "GB-Mo", 0.0125, 1 * GB_MONTH,
           "app-uploads", region="us-east-1"),
    )  # fmt: skip
    by_place = {(c.resource.account_id, c.resource.region_id): c for c in found(run(lines), INT)}
    assert set(by_place) == {(PROD[0], "eu-west-1"), (DEV[0], "af-south-1")}
    assert by_place[(PROD[0], "eu-west-1")].savings == pytest.approx(20.0, abs=0.01)
    assert by_place[(DEV[0], "af-south-1")].savings == pytest.approx(10.0, abs=0.01)
    assert len({c.resource.id for c in by_place.values()}) == 2


def test_two_s3_rules_on_one_bucket_count_once() -> None:
    """Both S3 rules can fire on one bucket (different objects, disjoint usage types). They
    share the bucket's resource, so the store keeps the better one as primary and the other
    as its alternative (``primary_of``): totals count the bucket once."""
    lines = aug_sep(standard(), ia_bucket(), int_bucket(bucket=BUCKET))
    ia, it = one(run(lines), IA), one(run(lines), INT)
    assert ia.resource.id == it.resource.id
    assert not set(evidence(ia)["usageType"].split(", ")) & set(
        evidence(it)["usageType"].split(", ")
    )
    # Each copies only its own class.
    assert copy_filter(ia)["MatchAnyStorageClass"] == ["STANDARD_IA"]
    assert copy_filter(it)["MatchAnyStorageClass"] == ["INTELLIGENT_TIERING"]


# --- R3b_rds_piops_gp3 --------------------------------------------------------------------


def test_rds_io1_whose_iops_gp3_includes() -> None:
    c = one(run(bill(io1(), tags={"env": "prod"})), PIOPS)
    assert c.resource.resource_type == "rds_instance" and c.resource.resource_id == DB
    assert c.resource.arn == DB_ARN and not c.resource.in_inventory
    # Now: 3,000 IOPS x 0.11 = 330.00 + 200 GB x 0.138 = 27.60. After: the GB at most
    # GP3_GB_MARGIN (3%) dearer on gp3, and no IOPS charge (gp3 includes 3,000).
    assert c.cost_now == pytest.approx(330.0 + 27.6, abs=0.01)
    assert c.cost_after == pytest.approx(27.6 * 1.03, abs=0.01)
    assert c.savings == pytest.approx(330.0 - 0.03 * 27.6, abs=0.01)
    assert c.confidence == "high" and "throughput_not_on_bill" in c.confidence_notes
    assert c.current_config == {"storageType": "io1", "iops": 3000, "allocatedStorageGiB": 200,
                                "multiAz": False}  # fmt: skip
    assert c.recommended_config == {"storageType": "gp3"}
    assert c.title == (
        f"Move database {DB} from io1 to gp3 storage: its 3,000 provisioned IOPS are included "
        "in gp3"
    )
    e = evidence(c)
    assert (e["volumeType"], e["provisionedIops"], e["gp3IncludedIops"]) == ("io1", 3000, 3000)
    assert e["iopsUsdMonth"] == pytest.approx(330.0, abs=1e-9)
    factors = {f["factor"]: f["points"] for f in c.risk_factors}
    assert factors == {"production": 25, "throughput_unchecked": 15, "latency_less_steady": 5}
    assert c.fix["steps"] == [
        f"aws rds describe-valid-db-instance-modifications --db-instance-identifier {DB} "
        "--query 'ValidDBInstanceModificationsMessage.Storage[].StorageType' --region eu-west-1",
        f"aws rds modify-db-instance --db-instance-identifier {DB} --storage-type gp3 "
        "--apply-immediately --region eu-west-1",
    ]
    assert c.fix["rollback"] == [
        f"aws rds modify-db-instance --db-instance-identifier {DB} --storage-type io1 "
        "--iops 3000 --apply-immediately --region eu-west-1"
    ]
    assert "3,000 IOPS and 125 MiB/s" in c.fix["notes"]
    assert c.reversibility == "reversible" and not c.restart_required


def test_rds_iops_threshold_is_the_gp3_baseline() -> None:
    assert found(run(bill(io1(3001))), PIOPS) == []
    assert storage.GP3_BASELINE_IOPS == 3000


def test_rds_iops_lowered_in_the_window_is_judged_by_its_highest() -> None:
    # 5,000 IOPS until 15 Sep, 3,000 since: this month the database had more IOPS than gp3
    # includes. The highest IOPS of the window decides, not today's: nothing.
    lines = until(bill(io1(5000)), date(2026, 9, 15)) + since(bill(io1(3000)), date(2026, 9, 16))
    assert found(run(lines), PIOPS) == []


def test_rds_volume_type_is_the_newest_days() -> None:
    """Reviewer scenario S4: io1 until 20 Sep, then io2 with the same 2,000 IOPS. The
    database is on io2 now, in whatever order the bill lines come."""
    io2 = [
        rds("io2-gb", "RDS:PIOPS-Storage-IO2", "GB-Mo", 0.138, 200 * GB_MONTH),
        rds("io2-iops", "RDS:IO2-PIOPS", "IOPS-Mo", 0.11, 2000 * GB_MONTH),
    ]
    lines = until(bill(io1(2000)), date(2026, 9, 20)) + since(bill(io2), date(2026, 9, 21))
    for order in (lines, lines[::-1]):
        c = one(run(order), PIOPS)
        assert c.current_config["storageType"] == evidence(c)["volumeType"] == "io2"
        assert "--storage-type io2 --iops 2000" in c.fix["rollback"][0]


def test_rds_multi_az_io2() -> None:
    lines = [
        rds("io2-gb", "RDS:Multi-AZ-PIOPS-Storage-IO2", "GB-Mo", 0.276, 100 * GB_MONTH),
        rds("io2-iops", "RDS:Multi-AZ-IO2-PIOPS", "IOPS-Mo", 0.22, 2000 * GB_MONTH),
    ]
    c = one(run(bill(lines)), PIOPS)
    assert c.savings == pytest.approx(440.0 - 0.03 * 27.6, abs=0.01)
    assert c.current_config["storageType"] == "io2" and c.current_config["multiAz"] is True
    assert {f["factor"] for f in c.risk_factors} == {"throughput_unchecked", "lower_latency_lost"}


def database(engine_name: str, size: int, arn: str = DB_ARN) -> rules.Resource:
    old = NOW - timedelta(days=90)
    return rules.Resource(
        id=uuid.uuid4(), account_id=PROD[0], region_id="eu-west-1",
        resource_type="rds_instance", resource_id=DB, name=None, state="available",
        config={"instanceClass": "db.m5.large", "engine": engine_name, "multiAz": False,
                "storageType": "io1", "allocatedStorageGiB": size, "iops": 5000},
        tags={"env": "dev"}, state_since=old, first_seen_at=old, arn=arn,
    )  # fmt: skip


@pytest.mark.parametrize(
    ("engine_name", "size", "fires"),
    [
        ("postgres", 400, True),  # 12,000 IOPS included from 400 GiB
        ("postgres", 399, False),
        ("mysql", 400, True),
        ("oracle-se2", 200, True),  # from 200 GiB for Oracle
        ("oracle-se2", 199, False),
        ("sqlserver-se", 1000, False),  # always 3,000 for SQL Server
        ("custom-oracle-ee", 1000, False),  # unknown: the 3,000 every engine gets
    ],
)
def test_rds_larger_baseline_needs_the_engine_from_the_inventory(
    engine_name: str, size: int, fires: bool
) -> None:
    r = database(engine_name, size)
    candidates = found(run(bill(io1(5000, size)), [r]), PIOPS)
    assert bool(candidates) is fires
    if fires:
        assert candidates[0].resource is r  # the inventory resource, matched by its ARN
        assert evidence(candidates[0])["gp3IncludedIops"] == 12000
        assert "12,000 IOPS and 500 MiB/s" in candidates[0].fix["notes"]
    # From the bill alone 5,000 IOPS is over what every engine gets: nothing.
    assert found(run(bill(io1(5000, size))), PIOPS) == []


def test_rds_already_gp3_clusters_and_changed_ones_are_left_alone() -> None:
    gp3 = [rds("gp3", "RDS:GP3-Storage", "GB-Mo", 0.127, 200 * GB_MONTH)]
    assert found(run(bill(gp3)), PIOPS) == []
    cluster = f"arn:aws:rds:eu-west-1:{PROD[0]}:cluster:reports"
    clustered = [
        rds("c-gb", "RDS:Multi-AZCluster-PIOPS-Storage", "GB-Mo", 0.2, 200 * GB_MONTH, cluster),
        rds("c-iops", "RDS:Multi-AZCluster-PIOPS", "IOPS-Mo", 0.2, 1000 * GB_MONTH, cluster),
        # A cluster ARN on an instance usage type is still a cluster.
        rds("c-io1", "RDS:PIOPS", "IOPS-Mo", 0.11, 1000 * GB_MONTH, cluster),
    ]
    assert found(run(bill(clustered)), PIOPS) == []
    # Changed to gp3 on 25 Sep: the io1 charges stopped.
    changed = until(bill(io1()), date(2026, 9, 25)) + bill(standard())
    assert found(run(changed), PIOPS) == []


def test_rds_across_accounts_regions_and_a_month_boundary() -> None:
    dev_arn = f"arn:aws:rds:af-south-1:{DEV[0]}:db:billing"
    sept = bill(
        io1(),
        rds("d-gb", "RDS:PIOPS-Storage", "GB-Mo", 0.164, 100 * GB_MONTH, dev_arn, DEV,
            "af-south-1"),
        rds("d-iops", "RDS:PIOPS", "IOPS-Mo", 0.131, 1000 * GB_MONTH, dev_arn, DEV, "af-south-1"),
    )  # fmt: skip
    by_db = {c.resource.resource_id: c for c in found(run(sept), PIOPS)}
    assert by_db["billing"].resource.account_id == DEV[0]
    assert by_db["billing"].savings == pytest.approx(131.0 - 0.03 * 16.4, abs=0.01)
    assert by_db[DB].savings == pytest.approx(330.0 - 0.03 * 27.6, abs=0.01)
    # A month-to-date bill: 16-30 Sep (prorated over 30 days) and 1-10 Oct (over 31). The
    # IOPS read from either month is 3,000; 25 days billed is medium confidence.
    october = [
        *(rds(f"o-{x.scenario}", x.usage_type.removeprefix("EU-"), x.unit, x.rate,
              x.daily_amount * SEPT.days / OCT.days) for x in io1()),
    ]  # fmt: skip
    partial = since(bill(io1()), date(2026, 9, 16)) + until(
        bill(october, period=OCT), date(2026, 10, 10)
    )
    c = one(run(partial), PIOPS)
    assert evidence(c)["provisionedIops"] == 3000
    assert c.confidence == "medium" and "short_billing_history" in c.confidence_notes
    assert c.savings == pytest.approx(330.0 - 0.03 * 27.6, abs=0.05)


def test_rds_rule_and_idle_database_share_the_database() -> None:
    """R4 (remove an unused database) and R3b on the same database: the bill lines are
    matched to the scanned database by ARN, so both point at one resource and the store keeps
    one as primary: the totals count the database once."""
    r = database("postgres", 200)
    ctx = rules.Context(now=NOW, prices=PriceBook(list_prices={
        **LIST, ("*", "rds_postgres_m5_large_hour"): 0.178}))  # fmt: skip
    for metric, value in (("connections", 0.0), ("cpu", 1.5), ("read_iops", 0.2),
                          ("write_iops", 0.5)):  # fmt: skip
        series = ctx.usage.setdefault(r.id, {}).setdefault(metric, {})
        for i in range(34):
            series[NOW.date() - timedelta(days=i)] = [value] * 24
    scored = run(bill(io1()), [r], ctx)
    idle, gp3 = one(scored, "R4_idle_rds"), one(scored, PIOPS)
    assert idle.resource is gp3.resource is r


# --- R15_idle_vpc_endpoint ----------------------------------------------------------------


def test_idle_vpc_interface_endpoint() -> None:
    c = one(run(bill(endpoints(), tags={"env": "prod"})), VPCE_RULE)
    assert c.resource.resource_type == "vpc_endpoint" and c.resource.resource_id == VPCE
    # Two Availability Zones x 0.01 an hour, every hour of a month.
    assert c.savings == pytest.approx(2 * 0.01 * HOURS_PER_MONTH, abs=0.01)
    assert c.confidence == "high"
    e = evidence(c)
    assert (e["endpointBytes"], e["availabilityZones"]) == (0, 2)
    assert c.fix["steps"] == [
        f"aws ec2 describe-vpc-endpoints --vpc-endpoint-ids {VPCE} --region us-east-1 "
        f"> {VPCE}.json",
        f"aws ec2 delete-vpc-endpoints --vpc-endpoint-ids {VPCE} --region us-east-1",
    ]
    assert c.fix["rollback"][0].startswith("aws ec2 create-vpc-endpoint --vpc-id '<vpc-id>' ")
    # An endpoint an AWS service manages is removed from that service: the saved
    # description says so, and the console steps check it first.
    assert '"RequesterManaged": true, stop' in c.fix["notes"]
    assert "requester-managed" in c.console_steps[0]
    assert {f["factor"]: f["points"] for f in c.risk_factors} == {
        "production": 25,
        "rare_jobs_may_use_it": 10,
    }
    assert rules.console_url(c.resource) == (
        "https://us-east-1.console.aws.amazon.com/vpcconsole/home?region=us-east-1"
        f"#EndpointDetails:vpcEndpointId={VPCE}"
    )


def test_vpc_endpoint_with_any_traffic_or_no_attributed_traffic_is_left_alone() -> None:
    # 0.001 GB processed on one day in 30: it is used.
    used = bill(endpoints()) + [
        x
        for x in bill(vpce("idle-b", "VpcEndpoint-Bytes", "GB", 0.01, 0.001, VPCE))
        if x.day == date(2026, 9, 14)
    ]
    assert found(run(used), VPCE_RULE) == []
    # No VpcEndpoint-Bytes line with a resource ID anywhere on the bill: idle cannot be told
    # from traffic the export did not attribute to an endpoint (fail closed).
    assert found(run(bill(endpoints()[:2])), VPCE_RULE) == []
    # A Gateway Load Balancer endpoint is not an interface endpoint.
    gwlbe = [*endpoints()[1:], vpce("gw", "VpcEndpoint-GWLBE-Hours", "Hrs", 0.01, 24, VPCE)]
    assert found(run(bill(gwlbe)), VPCE_RULE) == []
    # Deleted on 25 Sep.
    gone = until(bill(endpoints()[:1]), date(2026, 9, 25)) + bill(endpoints()[1:])
    assert found(run(gone), VPCE_RULE) == []


def test_vpc_endpoint_billed_by_arn_and_by_id_is_one_endpoint() -> None:
    # Hours under the ARN and bytes under the bare ID: the same endpoint, and it is used.
    lines = [*endpoints(), vpce("idle-b", "VpcEndpoint-Bytes", "GB", 0.01, 1.0, VPCE)]
    assert found(run(bill(lines)), VPCE_RULE) == []
    # Billed on the window's first day and the last 10 only: low confidence, the hourly
    # charge for a month.
    gaps = [x for x in bill(endpoints(VPCE, azs=3)) if x.day.day == 1 or x.day.day > 20]
    c = one(run(gaps), VPCE_RULE)
    assert c.confidence == "low" and c.savings == pytest.approx(3 * 0.01 * HOURS_PER_MONTH)


def test_vpc_endpoint_newer_than_the_window_is_left_alone() -> None:
    """Reviewer scenario S7: an endpoint created on 28 Sep has not shown 30 days without
    traffic. It must be billed since the window's first day (1 Sep)."""
    assert found(run(since(bill(endpoints()), date(2026, 9, 28))), VPCE_RULE) == []
    assert found(run(since(bill(endpoints()), date(2026, 9, 2))), VPCE_RULE) == []
    assert one(run(since(bill(endpoints()), date(2026, 9, 1))), VPCE_RULE).confidence == "high"


def test_idle_endpoints_across_accounts_and_regions() -> None:
    # The same endpoint ID in another account and Region is another endpoint: its traffic
    # does not make this one used. Each is priced at its own hourly rate.
    same_id = f"arn:aws:ec2:eu-west-2:{DEV[0]}:vpc-endpoint/{VPCE}"
    dev_idle = "vpce-0dev0000000000001"
    dev = [
        Line("dev-h", DEV, "eu-west-2", "", "AmazonVPC", "EUW2-VpcEndpoint-Hours", "VpcEndpoint",
             same_id, "Hrs", 0.011, 24),
        Line("dev-b", DEV, "eu-west-2", "", "AmazonVPC", "EUW2-VpcEndpoint-Bytes", "VpcEndpoint",
             same_id, "GB", 0.01, 3.0),
        Line("dev-idle-h", DEV, "eu-west-2", "", "AmazonVPC", "EUW2-VpcEndpoint-Hours",
             "VpcEndpoint", dev_idle, "Hrs", 0.011, 72),
    ]  # fmt: skip
    by_place = {
        (c.resource.account_id, c.resource.region_id, c.resource.resource_id): c
        for c in found(run(bill(endpoints(), dev)), VPCE_RULE)
    }
    assert set(by_place) == {(PROD[0], "us-east-1", VPCE), (DEV[0], "eu-west-2", dev_idle)}
    assert by_place[(PROD[0], "us-east-1", VPCE)].savings == pytest.approx(
        2 * 0.01 * HOURS_PER_MONTH, abs=0.01
    )
    assert by_place[(DEV[0], "eu-west-2", dev_idle)].savings == pytest.approx(
        3 * 0.011 * HOURS_PER_MONTH, abs=0.01
    )


def test_idle_endpoint_and_idle_nat_gateway_are_counted_apart() -> None:
    """R10 reads NatGateway lines only and R15 VpcEndpoint lines only: each finds its own
    resource and neither counts the other's charge."""
    nat = Line("nat", PROD, "us-east-1", "", "AmazonEC2", "USE1-NatGateway-Hours", "NatGateway",
               "nat-0idle00000000009", "Hrs", 0.045, 24)  # fmt: skip
    scored = run(bill(endpoints(), nat))
    assert [c.resource.resource_id for c in found(scored, "R10_idle_nat")] == [
        "nat-0idle00000000009"
    ]
    c = one(scored, VPCE_RULE)
    assert c.resource.resource_id == VPCE
    assert c.savings == pytest.approx(2 * 0.01 * HOURS_PER_MONTH, abs=0.01)


# --- every new rule ------------------------------------------------------------------------


def everything() -> list[Line]:
    return [standard(), *ia_bucket(), *int_bucket(), *io1(), *endpoints()]


def august(*lines: Line | Iterable[Line]) -> pa.Table:
    """August's Intelligent-Tiering lines, which R14_s3_int_frequent reads as history."""
    return table(in_august(*lines), period=AUG)


def savings(lines: list[rules.BilledUsage]) -> dict[tuple[str, str], float]:
    return {
        (s.candidate.rule_id, s.candidate.resource.resource_id): round(s.candidate.savings, 4)
        for s in run(lines)
        if s.candidate.rule_id in NEW_RULES
    }


def test_credits_refunds_and_discounts_do_not_change_the_savings() -> None:
    """Credits, refunds and discounts are not usage (ChargeCategory Credit or Adjustment), so
    they never reach ``cost_resource_daily``: a saving is what the usage costs before them."""
    history = as_billed(resource_rows(august(int_bucket())), {"env": "dev"})
    base = table(everything())
    expected = savings(history + as_billed(resource_rows(base), {"env": "dev"}))
    assert {rule for rule, _ in expected} == set(NEW_RULES)
    rows = base.to_pylist()
    extra = []
    for rid in (BUCKET, "app-uploads", DB_ARN, VPCE_ARN):
        line = next(r for r in rows if r["line_item_resource_id"] == rid)
        for kind, cost in (("Credit", -40.0), ("Refund", -5.0), ("EdpDiscount", -3.0),
                           ("BundledDiscount", -1.0)):  # fmt: skip
            extra.append(line | {
                "identity_line_item_id": f"{kind}-{rid}",
                "line_item_line_item_type": kind,
                "line_item_unblended_cost": cost,
                "line_item_net_unblended_cost": cost,
                "line_item_usage_amount": 0.0,
            })  # fmt: skip
    restated = table(everything(), restate=True)  # adds AWS's own refund line
    adjusted = pa.Table.from_pylist(restated.to_pylist() + extra, schema=base.schema)
    assert savings(history + as_billed(resource_rows(adjusted), {"env": "dev"})) == expected


OPTIONAL = [
    "resource_tags",
    "product",
    "product_servicecode",
    "product_instance_type",
    "line_item_operation",
    "line_item_net_unblended_cost",
    "line_item_line_item_description",
    "line_item_availability_zone",
    "line_item_usage_account_name",
    "pricing_public_on_demand_cost",
    "pricing_unit",
    "savings_plan_savings_plan_a_r_n",
    "savings_plan_savings_plan_effective_cost",
]


def test_missing_optional_columns_change_nothing() -> None:
    def billed(*tables: pa.Table) -> list[rules.BilledUsage]:
        return [x for t in tables for x in as_billed(resource_rows(t), {"env": "dev"})]

    full, history = table(everything()), august(int_bucket())
    expected = savings(billed(history, full))
    assert {rule for rule, _ in expected} == set(NEW_RULES)

    def trim(t: pa.Table) -> pa.Table:
        return t.drop_columns([c for c in OPTIONAL if c in t.column_names])

    assert savings(billed(trim(history), trim(full))) == expected


def test_the_new_rules_respect_the_ignore_tag_and_switches() -> None:
    hidden = aug_sep(everything(), tags={"cloudoptics:ignore": "1"})
    assert savings(hidden) == {}
    assert {rule for rule, _ in savings(aug_sep(everything()))} == set(NEW_RULES)
    ctx = rules.Context(now=NOW, prices=PriceBook(list_prices=LIST))
    ctx.settings = RuleSettings(disabled_rules=frozenset(NEW_RULES))
    lines = aug_sep(everything())
    assert [s for s in run(lines, ctx=ctx) if s.candidate.rule_id in NEW_RULES] == []


# --- from the database to the API ---------------------------------------------------------

INSERT = (
    "INSERT INTO cost_resource_daily (tenant_id, connection_id, provider, usage_date, "
    "billing_period, provider_account_id, service_code, region_id, usage_type, resource_id, "
    "effective_cost_usd, usage_quantity) VALUES (%s, %s, 'aws', %s, %s, %s, %s, %s, %s, %s, "
    "%s, %s)"
)


async def test_from_the_stored_bill_to_the_api(
    client: AsyncClient,
    login,  # type: ignore[no-untyped-def]
    owner_sql,
) -> None:
    tenant, connection, headers = await connected(client, login, owner_sql)
    r = await client.put(
        f"/v1/tenants/{tenant}/rule-settings",
        json={"disabledRules": ["R8_savings_plan"]},
        headers=headers,
    )
    assert r.status_code == 200, r.text
    lines = bill([*everything(), *int_bucket(bucket=BUCKET)])
    # August: the Intelligent-Tiering history R14_s3_int_frequent reads, and other lines,
    # older than the 30-day window, that load_billing leaves out.
    history = bill(in_august(int_bucket(), int_bucket(bucket=BUCKET)), period=AUG)
    too_old = bill(in_august(ia_bucket(), io1(), endpoints()), period=AUG)
    # Look-alikes load_billing must not read as S3 storage.
    decoys = [
        ("AmazonCloudWatch", "EU-TimedStorage-ByteHrs", "/aws/lambda/x"),
        ("AmazonEFS", "EU-TimedStorage-ByteHrs", "fs-0123456789abcdef0"),
        ("AmazonS3", "EU-Tables-TimedStorage-ByteHrs", "tables-bucket"),
    ]
    for x in [*lines, *history, *too_old]:
        owner_sql(INSERT, tenant, connection, x.day, x.day.replace(day=1), x.account_id,
                  x.service_code, x.region_id, x.usage_type, x.resource_id, x.cost,
                  x.quantity)  # fmt: skip
    for service, usage_type, rid in decoys:
        owner_sql(INSERT, tenant, connection, date(2026, 9, 30), date(2026, 9, 1), PROD[0],
                  service, "eu-west-1", usage_type, rid, 5, 100)  # fmt: skip
    # The history reaches back 62 days from 30 Sep: 31 Jul is read, 30 Jul is not.
    for day in (date(2026, 7, 30), date(2026, 7, 31)):
        owner_sql(INSERT, tenant, connection, day, day.replace(day=1), PROD[0], "AmazonS3",
                  "eu-west-1", "EU-TimedStorage-INT-FA-ByteHrs", "app-uploads", 0.1,
                  5000 / 31)  # fmt: skip

    async with get_sessionmaker()() as session, session.begin():
        await scope(session, tenant_id=uuid.UUID(tenant))
        loaded = await billing.load_billing(session)
    # Every line of the bill and the history, none of the older lines or the look-alikes.
    assert len(loaded) == len(lines) + len(history) + 1
    assert min(x.day for x in loaded) == date(2026, 7, 31)
    assert {x.usage_type for x in loaded if x.day < date(2026, 9, 1)} == {
        "EU-TimedStorage-INT-FA-ByteHrs",
        "EU-Monitoring-Automation-INT",
    }
    assert not {x.resource_id for x in loaded} & {rid for _, _, rid in decoys}
    assert [x.day for x in loaded] == sorted(x.day for x in loaded)  # a fixed order

    await engine.run_analysis(uuid.UUID(tenant), now=NOW)
    base = f"/v1/tenants/{tenant}/recommendations"
    every = (await client.get(base, params={"alternatives": True}, headers=headers)).json()
    assert sorted((r["ruleId"], r["resourceId"]) for r in every) == sorted(
        [(INT, "app-uploads"), (INT, BUCKET), (IA, BUCKET), (PIOPS, DB), (VPCE_RULE, VPCE)]
    )
    # The bucket with both S3 rules: one is the other's alternative and counts once.
    on_bucket = [r for r in every if r["resourceId"] == BUCKET]
    assert sorted(r["primaryOf"] is None for r in on_bucket) == [False, True]
    summary = (await client.get(f"{base}/summary", headers=headers)).json()
    primary = [r for r in every if r["primaryOf"] is None]
    assert summary["openCount"] == len(primary) == 4
    assert summary["savingsUsdMonth"] == pytest.approx(
        sum(r["savingsUsdMonth"] for r in primary), abs=0.02
    )
    assert summary["savingsUsdMonth"] < sum(r["savingsUsdMonth"] for r in every)
    assert owner_sql(
        "SELECT count(*) FROM recommendation WHERE tenant_id = %s AND resource_ref IS NULL",
        tenant,
    ) == [(5,)]
    detail = (await client.get(f"{base}/{on_bucket[0]['id']}", headers=headers)).json()
    assert detail["fix"]["console"]["url"].startswith(
        "https://eu-west-1.console.aws.amazon.com/s3/buckets/media-archive"
    )
