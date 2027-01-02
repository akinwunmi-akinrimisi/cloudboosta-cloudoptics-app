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
import secrets
import shlex
import uuid
from collections.abc import Iterable
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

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
from cloudoptics.recommendations import verification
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


def job_step(c: rules.Candidate) -> str:
    """The fix's S3 Batch Operations ``create-job`` step."""
    [step] = [x for x in c.fix["steps"] if x.startswith("aws s3control create-job")]
    return step


def copy_filter(c: rules.Candidate) -> dict[str, Any]:
    """The storage-class filter of the fix's S3 Batch Operations copy job."""
    job = batch_job(job_step(c))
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
        # The bucket's own S3 Standard GB on the complete day (none here): the verification
        # checks that it grew by what moved (review round 3: S2).
        "standardGb": 0,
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
    # Review round 2 S4: the bill does not show versioning, so the fix checks it first and
    # stops for a versioned bucket; the evidence says it is not known.
    assert e["bucketVersioning"] == "unknown"
    assert c.fix["steps"][0] == f"aws s3api get-bucket-versioning --bucket {BUCKET}"
    assert "Enabled or Suspended, stop" in c.fix["notes"]
    assert "NoncurrentVersionExpiration" not in json.dumps(c.fix)
    # S5: the lifecycle backup is named per rule and bucket.
    saved = f"{BUCKET}-{IA}-lifecycle.json"
    assert c.fix["steps"][1] == (
        f"aws s3api get-bucket-lifecycle-configuration --bucket {BUCKET} > {saved}"
    )
    assert f"file://{BUCKET}-{IA}-lifecycle-new.json" in c.fix["steps"][2]
    # The copy is an S3 Batch Operations job over the Standard-IA objects only.
    job = batch_job(job_step(c))
    assert (job["--account-id"], job["--region"]) == (PROD[0], "eu-west-1")
    assert job["--operation"] == {
        "S3PutObjectCopy": {"TargetResource": f"arn:aws:s3:::{BUCKET}", "StorageClass": "STANDARD"}
    }
    # S4: the object list is written out and the job waits for a person to review it.
    assert job["--manifest-generator"] == {
        "S3JobManifestGenerator": {
            "SourceBucket": f"arn:aws:s3:::{BUCKET}",
            "ExpectedBucketOwner": PROD[0],
            "EnableManifestOutput": True,
            "ManifestOutputLocation": {
                "Bucket": f"arn:aws:s3:::{BUCKET}",
                "ManifestPrefix": "cloudoptics-batch-manifest",
                "ManifestFormat": "S3InventoryReport_CSV_20211130",
                "ExpectedManifestBucketOwner": PROD[0],
            },
            "Filter": {"MatchAnyStorageClass": ["STANDARD_IA"]},
        }
    }
    assert job["--report"]["ReportScope"] == "FailedTasksOnly"
    assert job["--confirmation-required"] is True and "--no-confirmation-required" not in job
    # Review round 3 N1: a job made by a manifest generator reports the object list it
    # wrote in GeneratedManifestDescriptor, not in Manifest (JobDescriptor, read 26 Dec 2026).
    assert c.fix["steps"][-2] == (
        f"aws s3control describe-job --account-id {PROD[0]} --job-id '<job-id>' --query "
        "'Job.[Status,ProgressSummary.TotalNumberOfTasks,"
        "GeneratedManifestDescriptor.Location.ObjectArn]' --region eu-west-1"
    )
    assert c.fix["steps"][-1] == (
        f"aws s3control update-job-status --account-id {PROD[0]} --job-id '<job-id>' "
        "--requested-job-status Ready --region eu-west-1"
    )
    assert c.fix["rollback"] == [
        f"aws s3api put-bucket-lifecycle-configuration --bucket {BUCKET} "
        f"--lifecycle-configuration file://{saved}"
    ]
    # N1: the role's permissions, as AWS's Copy example, the object list and KMS.
    for permission in (
        "s3:GetObject",
        "s3:GetObjectAcl",
        "s3:GetObjectTagging",
        "s3:ListBucket",
        "s3:PutObject",
        "s3:PutObjectAcl",
        "s3:PutObjectTagging",
        "s3:PutInventoryConfiguration",
        "kms:Decrypt",
        "kms:GenerateDataKey",
    ):
        assert permission in c.fix["notes"], permission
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


SPREAD = {3: (1, 8, 15), 4: (1, 8, 15, 22), 14: tuple(range(1, 29, 2)), 28: tuple(range(1, 29))}


@pytest.mark.parametrize(
    ("days", "confidence"), [(3, None), (4, "low"), (14, "medium"), (28, "high")]
)
def test_s3_reads_must_be_a_habit_and_set_the_confidence(days: int, confidence: str | None) -> None:
    # 100 GB in Standard-IA (1.25 a month) read 200 GB (2.00) on `days` days spread over the
    # weeks; 2.30 in Standard. On three days the saving would be 4.95 (2.95 without the
    # costliest day), but three days of reads are not a habit: nothing. From four, the fee
    # days set confidence.
    lines = bill(standard()) + reads({d: 200 for d in SPREAD[days]})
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
    # In Standard-IA since 9 Sep and read 600 GB a day: 22 days of 30 billed, in three of the
    # window's four weeks. The saving is what those 22 days cost (22/30 of a full month's
    # 158.58), not scaled up to a month, at medium confidence (reads on 22 days); the move
    # pays back in 1.5 months.
    lines = since(bill(ia_bucket(600)), date(2026, 9, 9)) + bill(standard())
    c = one(run(lines), IA)
    assert c.savings == pytest.approx((25.5 + 180.0 - 2040 * 0.023) * 22 / 30, abs=0.01)
    assert c.confidence == "medium" and "short_billing_history" in c.confidence_notes
    e = evidence(c)
    assert (e["billedDays"], e["feeDays"], e["paybackMonths"]) == (22, 22, 1.5)
    # Since 19 Sep: reads in two weeks of four only (review round 2, S2): nothing.
    assert found(run(since(bill(ia_bucket(600)), date(2026, 9, 19)) + bill(standard())), IA) == []


def slow_reads(gb_a_day: float) -> list[rules.BilledUsage]:
    """In Standard-IA since 9 Sep (22 days, three weeks of four), read gb_a_day a day."""
    return since(bill(ia_bucket(gb_a_day)), date(2026, 9, 9)) + bill(standard())


def test_s3_ia_move_must_pay_back_within_six_months() -> None:
    # Read 200 GB a day since 9 Sep: 28.29 saved in 22 days. Moving its 2,040 GB costs up to
    # 179.84 once, 6.4 months of that saving: nothing. At 230 GB a day (34.89) it is 5.2.
    assert found(run(slow_reads(200)), IA) == []
    assert evidence(one(run(slow_reads(230)), IA))["paybackMonths"] == 5.2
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
    dev_job = batch_job(job_step(by_bucket["dev-archive"]))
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
    # Review round 2 S5 (probe P3b): each saves the lifecycle to its own file, so applying
    # both keeps the original configuration, and each rollback puts back its own.
    saves = {c.rule_id: c.fix["steps"][1].rsplit("> ", 1)[1] for c in (ia, it)}
    assert saves == {IA: f"{BUCKET}-{IA}-lifecycle.json", INT: f"{BUCKET}-{INT}-lifecycle.json"}
    assert ia.fix["rollback"] != it.fix["rollback"]
    for c in (ia, it):
        assert c.fix["rollback"][0].endswith(f"file://{saves[c.rule_id]}")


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


def test_rds_type_or_deployment_changed_in_the_window_is_left_alone() -> None:
    """Review round 2 S3 (probe P4b): the rates are the window's, so a database whose volume
    type or deployment changed in it would be priced partly at rates it no longer pays.
    io1 until 20 Sep then io2, or Multi-AZ until 20 Sep then Single-AZ: nothing, in
    whatever order the bill lines come."""
    io2 = [
        rds("io2-gb", "RDS:PIOPS-Storage-IO2", "GB-Mo", 0.138, 200 * GB_MONTH),
        rds("io2-iops", "RDS:IO2-PIOPS", "IOPS-Mo", 0.11, 2000 * GB_MONTH),
    ]
    multi = [
        rds("m-gb", "RDS:Multi-AZ-PIOPS-Storage", "GB-Mo", 0.276, 200 * GB_MONTH),
        rds("m-iops", "RDS:Multi-AZ-PIOPS", "IOPS-Mo", 0.22, 3000 * GB_MONTH),
    ]
    for before, after in ((io1(2000), io2), (multi, io1())):
        lines = until(bill(before), date(2026, 9, 20)) + since(bill(after), date(2026, 9, 21))
        for order in (lines, lines[::-1]):
            assert found(run(order), PIOPS) == []
    # The IOPS line the same all month but the storage line changed: left alone too.
    storage_changed = bill(io1()[1]) + until(bill(io1()[0]), date(2026, 9, 20))
    storage_changed += since(bill(io2[0]), date(2026, 9, 21))
    assert found(run(storage_changed), PIOPS) == []
    # io2 all month: io2 now, priced at its own rates.
    c = one(run(bill(io2)), PIOPS)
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
    # Billed on the window's first day and the last 10 only (review round 2, N6): the
    # endpoint billed now is 10 days old as far as the bill shows: nothing.
    gaps = [x for x in bill(endpoints(VPCE, azs=3)) if x.day.day == 1 or x.day.day > 20]
    assert found(run(gaps), VPCE_RULE) == []
    c = one(run(bill(endpoints(VPCE, azs=3))), VPCE_RULE)
    assert c.confidence == "high" and c.savings == pytest.approx(3 * 0.01 * HOURS_PER_MONTH)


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


# --- review round 2 ------------------------------------------------------------------------


def partial_newest(
    lines: list[rules.BilledUsage], share: float = 3 / 24
) -> list[rules.BilledUsage]:
    """The newest bill day billed for part of the day only (3 hours of 24): CUR refreshes
    during the day, so the newest day is still filling (costmap/costs.py, cost_period)."""
    end = max(x.day for x in lines)
    return [
        dataclasses.replace(x, quantity=x.quantity * share, cost=x.cost * share)
        if x.day == end
        else x
        for x in lines
    ]


def test_now_quantities_come_from_the_newest_complete_day() -> None:
    """Review round 2 B1 (probes P1e, P2d, P4): GB, objects, IOPS and the rollback value are
    read from the day before the newest, which is complete; the newest is still filling."""
    assert billing.complete_day(date(2026, 9, 30)) == date(2026, 9, 29)
    # P1e: 1,000 GB since August, 9,000 GB more from 25 Sep. With a partial newest day the
    # 10,000 GB read as 1,250 GB and passed the growth test: it must not.
    base = aug_sep(int_bucket(objects=8_000_000, gb=1000))
    new = s3("new", "TimedStorage-INT-FA-ByteHrs", "GB-Mo", 0.023, 9000 * GB_MONTH, "app-uploads")
    young = base + since(bill(new), date(2026, 9, 25))
    assert found(run(young), INT) == []
    assert found(run(partial_newest(young)), INT) == []
    # The monitored objects behind the one-off are the complete day's 8 million, not the
    # partial day's 1 million; the fee is what was billed (29 days and 3 hours).
    c = one(run(partial_newest(aug_sep(int_bucket()))), INT)
    assert evidence(c)["monitoredObjects"] == 8_000_000
    assert c.savings == pytest.approx(20.0 * (29 + 3 / 24) / 30, abs=0.01)
    assert evidence(c)["paybackMonths"] == 3.3
    # The average over the days billed (the verification compares later bills with it).
    assert c.current_config["averageGb"] == pytest.approx((29 + 3 / 24) * 5000 / 30, abs=0.1)
    # P2d: 6.4 months to pay back (nothing). A partial newest day read 1/8 of the GB to move
    # and made it look like 0.8 months: it must stay nothing.
    assert found(run(slow_reads(200)), IA) == []
    assert found(run(partial_newest(slow_reads(200))), IA) == []
    c = one(run(partial_newest(slow_reads(230))), IA)
    assert evidence(c)["oneOffUsd"] == pytest.approx(
        0.25 + 2040 * (0.01 + 0.0125 + 8192 * 0.000008), abs=0.01
    )
    # P4: R3b's IOPS, GiB and rollback come from the complete day: 3,000 IOPS, never the
    # partial day's 375 (RDS io1 needs at least 1,000, CHAP_Storage).
    c = one(run(partial_newest(bill(io1()))), PIOPS)
    assert c.current_config["iops"] == 3000 and c.current_config["allocatedStorageGiB"] == 200
    assert "--storage-type io1 --iops 3000 " in c.fix["rollback"][0]
    assert c.cost_now == pytest.approx(330.0 + 27.6, abs=0.01)
    # Nothing billed on the complete day (only on the newest): the "now" is unknown.
    skipped = [x for x in bill(io1()) if x.day != date(2026, 9, 29)]
    assert found(run(skipped), PIOPS) == []
    no_fee_day = [
        x
        for x in aug_sep(int_bucket())
        if not (x.day == date(2026, 9, 29) and "Monitoring" in x.usage_type)
    ]
    assert found(run(no_fee_day), INT) == []
    no_class_day = [
        x
        for x in slow_reads(230)
        if not (x.day == date(2026, 9, 29) and "TimedStorage-SIA" in x.usage_type)
    ]
    assert found(run(no_class_day), IA) == []


def test_s3_reads_must_come_back_week_after_week() -> None:
    """Review round 2 S2 (probes P2b, P2c): a burst of reads on 4 to 6 days in a row passed
    the habit test. Reads must fall in at least 3 of the window's 4 weeks (days 1-7, 8-14,
    15-21 and 22-30), and the saving must still hold without the costliest day."""
    backfill = bill(standard()) + reads({d: 5000 for d in range(10, 16)}, stored_gb=10000)
    assert found(run(backfill), IA) == []
    burst = bill(standard()) + reads({d: 7500 for d in range(10, 14)}, stored_gb=10000)
    assert found(run(burst), IA) == []
    # 1,000 GB in Standard-IA (12.50) read 1,000 GB (10.00) on four days; 23.00 in Standard.

    def read_on(*days: int) -> list[rules.BilledUsage]:
        return bill(standard()) + reads({d: 1000 for d in days}, stored_gb=1000)

    assert one(run(read_on(3, 10, 17, 24)), IA).savings == pytest.approx(29.5, abs=0.01)
    assert one(run(read_on(3, 10, 17, 18)), IA).savings == pytest.approx(29.5, abs=0.01)
    assert found(run(read_on(3, 4, 10, 11)), IA) == []  # two weeks of four
    assert one(run(read_on(3, 4, 10, 30)), IA).savings == pytest.approx(29.5, abs=0.01)
    assert found(run(read_on(1, 2, 3, 4, 5, 6, 7)), IA) == []  # one week
    # Days 22 to 30 are one week (the fourth): reads on 22 and 29 count once.
    assert found(run(read_on(3, 4, 22, 29)), IA) == []
    # Week boundaries: days 7 | 8 and 14 | 15.
    assert one(run(read_on(7, 8, 14, 15)), IA).savings == pytest.approx(29.5, abs=0.01)
    assert storage.MIN_FEE_WEEKS == 3


def test_both_s3_rules_say_versioning_is_not_known() -> None:
    """Review round 2 S4: the bill does not show versioning and the scan does not record it,
    so each S3 fix starts with get-bucket-versioning and stops for a versioned bucket."""
    for c in (one(run(aug_sep(standard(), int_bucket())), INT),
              one(run(bill(standard(), ia_bucket())), IA)):  # fmt: skip
        assert evidence(c)["bucketVersioning"] == "unknown"
        assert c.fix["steps"][0].startswith("aws s3api get-bucket-versioning --bucket ")
        assert "Enabled or Suspended, stop" in c.fix["notes"]
        assert "Bucket Versioning" in c.console_steps[0]
        assert batch_job(job_step(c))["--confirmation-required"] is True
        assert c.fix["steps"][-1].startswith("aws s3control update-job-status ")


def test_evidence_dollars_keep_fractions_of_a_cent() -> None:
    """Review round 2 N2: values with fractions of a cent, so rounding them in the rule is
    caught (the store rounds once, the page formats)."""
    c = one(run(bill(standard(), ia_bucket(300.0007))), IA)
    assert evidence(c)["retrievalUsd"] == pytest.approx(90.00021, abs=1e-7)
    assert c.current_config["retrievalUsd"] == pytest.approx(90.00021, abs=1e-7)
    priced = [dataclasses.replace(x, rate=0.110037) if x.scenario == "io1-iops" else x
              for x in io1()]  # fmt: skip
    c = one(run(bill(priced)), PIOPS)
    assert evidence(c)["iopsUsdMonth"] == pytest.approx(330.111, abs=1e-7)


def test_idle_resources_need_an_unbroken_window() -> None:
    """Review round 2 N6: billed on the window's first day and again from day 21 is not 30
    days without use (deleted and made again under the same ID, or bills missing)."""
    nat = Line("nat", PROD, "us-east-1", "", "AmazonEC2", "USE1-NatGateway-Hours", "NatGateway",
               "nat-0idle00000000009", "Hrs", 0.045, 24)  # fmt: skip
    whole = bill(nat, endpoints())
    assert {c.rule_id for c in (s.candidate for s in run(whole))} >= {"R10_idle_nat", VPCE_RULE}
    busy = "vpce-0busy0000000000001"
    gaps = [x for x in whole if x.day.day == 1 or x.day.day > 20 or x.resource_id == busy]
    assert found(run(gaps), "R10_idle_nat") == [] and found(run(gaps), VPCE_RULE) == []
    # One day missing in the middle is a gap too; a run from the first day is whole.
    hole = [x for x in whole if x.day.day != 15]
    assert found(run(hole), VPCE_RULE) == []
    b = billing._Billed(PROD[0], "us-east-1", VPCE)
    b.days = {date(2026, 9, d) for d in range(1, 31)}
    assert billing._whole_window(b, date(2026, 9, 30))
    b.days.discard(date(2026, 9, 1))
    assert not billing._whole_window(b, date(2026, 9, 30))
    b.days = {date(2026, 9, 1), *(date(2026, 9, d) for d in range(3, 31))}
    assert not billing._whole_window(b, date(2026, 9, 30))
    assert not billing._whole_window(billing._Billed("a", "r", "x"), date(2026, 9, 30))


# --- verification from the bill (review round 2, S1) -----------------------------------------


def billed_item(rule_id: str, billed: dict[str, float] | None, *, stale: bool = True,
                current: dict[str, Any] | None = None, previous: dict[str, float] | None = None,
                filling: dict[str, float] | None = None, known: tuple[bool, bool, bool] = (
                    True, True, True)) -> verification.Item:  # fmt: skip
    """An open bill-only recommendation with its resource's bill on the two newest complete
    days, 30 Sep and 1 Oct (``billed`` on both, unless ``previous`` gives 30 Sep's), and on
    2 Oct, still filling (``filling``). ``known``: the account has bill lines in the Region
    on each of the three days. ``billed`` None: the account has no bill at all."""
    days = None
    if billed is not None:
        days = (
            verification.BillDay(date(2026, 9, 30), known[0],
                                 billed if previous is None else previous),
            verification.BillDay(date(2026, 10, 1), known[1], billed),
            verification.BillDay(date(2026, 10, 2), known[2], filling or {}),
        )  # fmt: skip
    return verification.Item(
        id=uuid.uuid4(), rule_id=rule_id, status="new", account_id=PROD[0], resource_id="x",
        current_config=current or {}, recommended_config={}, cost_now_usd_month=10.0,
        estimate_usd_month=10.0, fix={}, done_at=None, stale=stale, suppressed=False,
        resource=None, bill_only=True, region_id="eu-west-1", bill=days,
    )  # fmt: skip


def outcome(item: verification.Item) -> tuple[str, str, str | None]:
    result = verification.check_for(item.rule_id)(item)
    return result.outcome, result.code, verification.decide(item, result, NOW)


EXPIRED = ("not_implemented", "unchanged", "expired")


def test_the_bill_shows_whether_the_charge_stopped() -> None:
    """A rule that stops finding a resource is not proof of a fix: the resource may have
    got busier, become newer than the window, or had its IOPS raised. Done only when the
    bill of the newest complete day no longer shows the charge; otherwise the row expires
    (the next run reopens it if the rule finds it again)."""
    assert {"R10_idle_nat", VPCE_RULE, PIOPS, IA, INT} <= verification.BILLED_RULES
    nat = "R10_idle_nat"
    assert outcome(billed_item(nat, {"NatGateway-Hours": 24, "NatGateway-Bytes": 1})) == EXPIRED
    assert outcome(billed_item(nat, {})) == ("implemented", "nat_gateway_not_billed", "verified")
    assert outcome(billed_item(nat, None)) == EXPIRED  # no bill for the account: unknown
    # Still found by the rule and the charge stopped: verified, as for scanned rules.
    assert outcome(billed_item(nat, {}, stale=False))[2] == "verified"
    assert outcome(billed_item(nat, {"NatGateway-Hours": 24}, stale=False))[2] is None
    assert outcome(billed_item(VPCE_RULE, {"VpcEndpoint-Hours": 48})) == EXPIRED
    assert outcome(billed_item(VPCE_RULE, {"VpcEndpoint-Bytes": 0.5})) == (
        "implemented", "vpc_endpoint_not_billed", "verified")  # fmt: skip
    # R3b: no io1/io2 IOPS and gp3 storage billed, Single-AZ or Multi-AZ.
    assert outcome(billed_item(PIOPS, {"RDS:PIOPS": 100, "RDS:PIOPS-Storage": 6.7})) == EXPIRED
    assert outcome(billed_item(PIOPS, {"RDS:GP3-Storage": 6.7}))[:2] == (
        "implemented", "rds_storage_gp3_billed")  # fmt: skip
    assert outcome(billed_item(PIOPS, {"RDS:Multi-AZ-GP3-Storage": 6.7}))[0] == "implemented"
    assert outcome(billed_item(PIOPS, {"RDS:GP3-Storage": 6.7, "RDS:IO2-PIOPS": 1})) == EXPIRED
    assert outcome(billed_item(PIOPS, {})) == EXPIRED  # deleted, not moved to gp3
    assert outcome(billed_item(PIOPS, {"RDS:PIOPS-Storage": 6.7})) == EXPIRED
    # R6b reads its bill too (OWN-CHECKS; before, no longer found counted): the Extended
    # Support charge stopped on both complete days, or not.
    es = "R6b_extended_support"
    assert es in verification.BILLED_RULES
    assert outcome(billed_item(es, {})) == ("implemented", "extended_support_not_billed",
                                            "verified")  # fmt: skip
    assert outcome(billed_item(es, {"ExtendedSupport:Yr1-Yr2:MySQL5.7": 24})) == EXPIRED


def test_the_bill_shows_whether_the_bucket_moved() -> None:
    """R14: the data the rule saw (averageGb) is in S3 Standard now. Up to a tenth of it may
    stay in the old class (objects over 5 GB, Intelligent-Tiering objects under 128 KiB),
    and the bucket's S3 Standard data must have grown by the rest since the rule found it
    (standardGb), on both complete days: moved, not deleted (review round 3: S2). The same
    daily quantity is 30 days of GB-days on 30 Sep and 31 on 1 Oct."""
    ia = {"storageClass": "S3 Standard-IA", "averageGb": 2040, "standardGb": 0}
    std = {"TimedStorage-ByteHrs": 2000 / 30}  # 2,000 GB on 30 Sep, 2,067 GB on 1 Oct
    moved = ("implemented", "s3_class_not_billed", "verified")
    assert outcome(billed_item(IA, {"TimedStorage-SIA-ByteHrs": 2040 / 31, **std}, current=ia)
                   ) == EXPIRED  # fmt: skip
    assert outcome(billed_item(IA, {"TimedStorage-SIA-ByteHrs": 204 / 31, **std}, current=ia)
                   ) == moved  # fmt: skip
    assert outcome(billed_item(IA, {"TimedStorage-SIA-ByteHrs": 150 / 31,
                                    "TimedStorage-SIA-SmObjects": 60 / 31, **std},
                               current=ia)) == EXPIRED  # fmt: skip
    # Another class the rule did not flag stays: it does not count.
    assert outcome(billed_item(IA, {"TimedStorage-GIR-ByteHrs": 50000 / 31, **std}, current=ia)
                   ) == moved  # fmt: skip
    # Nothing in Standard (the bucket emptied or deleted), or the GB the rule saw unknown.
    assert outcome(billed_item(IA, {}, current=ia)) == EXPIRED
    assert outcome(billed_item(IA, std, current={"storageClass": "S3 Standard-IA",
                                                 "standardGb": 0})) == EXPIRED  # fmt: skip
    assert outcome(billed_item(IA, std, current={"averageGb": 2040, "standardGb": 0})) == EXPIRED
    two = {"storageClass": "S3 Glacier Instant Retrieval, S3 Standard-IA", "averageGb": 3040,
           "standardGb": 0}  # fmt: skip
    std_two = {"TimedStorage-ByteHrs": 3000 / 30}  # grew by more than 90% of 3,040 GB
    assert outcome(billed_item(IA, {"TimedStorage-GIR-ByteHrs": 400 / 31, **std_two},
                               current=two)) == EXPIRED  # fmt: skip
    assert outcome(billed_item(IA, {"TimedStorage-GIR-ByteHrs": 300 / 31, **std_two},
                               current=two)) == moved  # fmt: skip
    it = {"storageClass": "INTELLIGENT_TIERING", "averageGb": 5000, "standardGb": 0}
    std_it = {"TimedStorage-ByteHrs": 4600 / 30}
    assert outcome(billed_item(INT, {"TimedStorage-INT-FA-ByteHrs": 5000 / 31, **std_it},
                               current=it)) == EXPIRED  # fmt: skip
    assert outcome(billed_item(INT, {"TimedStorage-INT-FA-ByteHrs": 300 / 31,
                                    "TimedStorage-INT-IA-ByteHrs": 200 / 31, **std_it},
                               current=it)) == moved  # fmt: skip
    assert outcome(billed_item(INT, {"TimedStorage-INT-AA-ByteHrs": 600 / 31, **std_it},
                               current=it)) == EXPIRED  # fmt: skip
    assert verification.LEFT_BEHIND_SHARE == 0.1


def later(
    lines: list[rules.BilledUsage], days: Iterable[int], **change: Any
) -> list[rules.BilledUsage]:
    """30 Sep's lines billed again on these days of October, changed as given."""
    return [dataclasses.replace(x, day=date(2026, 10, d), **change)
            for x in lines if x.day == date(2026, 9, 30) for d in days]  # fmt: skip


async def test_a_rule_that_stops_finding_it_is_not_a_fix(
    client: AsyncClient,
    login,  # type: ignore[no-untyped-def]
    owner_sql,
) -> None:
    """Probe P6 of review round 2, and its other side. September: R10, R3b, R15 and R14
    find seven resources. To 3 Oct: three were not fixed, they just stopped being found (the
    NAT gateway carried traffic, the database's IOPS went up to 5,000, the endpoint carried
    1 GB): they expire, none is verified. Four were fixed (gateway and endpoint deleted,
    database on gp3, bucket in S3 Standard): the bill shows it, and they are verified.
    The bill is read on the newest complete day (2 Oct), in the row's own Region: the busy
    gateway's hours are not in the still-filling 3 Oct yet, and another database named
    ``ledger``, in us-east-1 and still on io1, says nothing about the eu-west-1 one."""
    tenant, connection, headers = await connected(client, login, owner_sql)
    r = await client.put(f"/v1/tenants/{tenant}/rule-settings",
                         json={"disabledRules": ["R8_savings_plan"]}, headers=headers)  # fmt: skip
    assert r.status_code == 200, r.text

    def nat(rid: str, usage: str = "USE1-NatGateway-Hours", qty: float = 24) -> Line:
        return Line(rid, PROD, "us-east-1", "", "AmazonEC2", usage, "NatGateway", rid, "Hrs",
                    0.045, qty)  # fmt: skip

    gone_vpce = "vpce-0gone0000000000002"
    ledger = f"arn:aws:rds:eu-west-1:{PROD[0]}:db:ledger"
    busy_nat, gone_nat = bill(nat("nat-0busy00000000008")), bill(nat("nat-0gone00000000009"))
    busy_vpce, gone_vpce_hours = bill(endpoints()), bill(vpce("g", "VpcEndpoint-Hours", "Hrs",
                                                              0.01, 48, gone_vpce))  # fmt: skip
    orders, ledger_io1 = bill(io1()), bill(io1(arn=ledger))
    bucket, std = bill(ia_bucket()), bill(standard())
    sept = busy_nat + gone_nat + busy_vpce + gone_vpce_hours + orders + ledger_io1 + bucket + std

    def insert(lines: list[rules.BilledUsage]) -> None:
        for x in lines:
            owner_sql(INSERT, tenant, connection, x.day, x.day.replace(day=1), x.account_id,
                      x.service_code, x.region_id, x.usage_type, x.resource_id, x.cost,
                      x.quantity)  # fmt: skip

    insert(sept)
    await engine.run_analysis(uuid.UUID(tenant), now=NOW)
    first = owner_sql("SELECT rule_id, resource_id, status FROM recommendation "
                      "WHERE tenant_id = %s", tenant)  # fmt: skip
    found_in_sept = {(rid, res) for rid, res, status in first if status == "new"}
    assert found_in_sept == {
        ("R10_idle_nat", "nat-0busy00000000008"), ("R10_idle_nat", "nat-0gone00000000009"),
        (VPCE_RULE, VPCE), (VPCE_RULE, gone_vpce), (PIOPS, DB), (PIOPS, "ledger"), (IA, BUCKET),
    }  # fmt: skip

    october = (1, 2, 3)
    traffic = bill(nat("nat-0busy00000000008", "USE1-NatGateway-Bytes", 0.5))
    more = later(busy_nat, (1, 2)) + later(traffic, (1,))  # 3 Oct still filling
    more += later(busy_vpce, october) + later(
        bill(vpce("b", "VpcEndpoint-Bytes", "GB", 0.01, 1.0, VPCE)), (1,))  # fmt: skip
    more += later(bill(io1(5000)), october)  # IOPS raised: no longer within gp3's 3,000
    gp3 = [x for x in ledger_io1 if "PIOPS-Storage" in x.usage_type]
    more += later(gp3, october, usage_type="EU-RDS:GP3-Storage")
    other_ledger = f"arn:aws:rds:us-east-1:{PROD[0]}:db:ledger"  # same name, another Region
    more += later(bill(io1(5000, arn=other_ledger, region="us-east-1")), (2,))
    stored = [x for x in bucket if x.usage_type.endswith("SIA-ByteHrs")]
    more += later(stored, october, usage_type="EU-TimedStorage-ByteHrs") + later(std, october)
    insert(more)
    await engine.run_analysis(uuid.UUID(tenant), now=NOW + timedelta(days=3))
    rows = owner_sql(
        "SELECT r.rule_id, r.resource_id, r.status, r.verification->>'check', e.body "
        "FROM recommendation r JOIN recommendation_event e ON e.recommendation_id = r.id "
        "AND e.to_status = r.status WHERE r.tenant_id = %s",
        tenant,
    )
    assert {(rid, res, status, check) for rid, res, status, check, _ in rows} == {
        ("R10_idle_nat", "nat-0busy00000000008", "expired", "unchanged"),
        (VPCE_RULE, VPCE, "expired", "unchanged"),
        (PIOPS, DB, "expired", "unchanged"),
        ("R10_idle_nat", "nat-0gone00000000009", "verified", "nat_gateway_not_billed"),
        (VPCE_RULE, gone_vpce, "verified", "vpc_endpoint_not_billed"),
        (PIOPS, "ledger", "verified", "rds_storage_gp3_billed"),
        (IA, BUCKET, "verified", "s3_class_not_billed"),
    }
    for _, _, status, _, body in rows:
        start = "The rule no longer finds this" if status == "expired" else "Cloudoptics found"
        assert body.startswith(start), body
    # Expired rows are never credited as realised savings.
    credited = owner_sql(
        "SELECT count(*) FROM recommendation WHERE tenant_id = %s AND status = 'expired' "
        "AND realised_savings_usd_month IS NOT NULL",
        tenant,
    )
    assert credited == [(0,)]


# --- review round 3 ------------------------------------------------------------------------


def dev_bill_to(last: int) -> list[rules.BilledUsage]:
    """DEV's own S3 Standard bill from 1 Oct to ``last`` Oct: an account whose bill is ahead
    of PROD's (another connection, or exports that arrive sooner)."""
    return [x for x in bill(standard(bucket="dev-assets", account=DEV), period=OCT)
            if x.day.day <= last]  # fmt: skip


def idle_nat(rid: str = "nat-0idle00000000007", account: tuple[str, str] = PROD) -> Line:
    return Line(rid, account, "us-east-1", "", "AmazonEC2", "USE1-NatGateway-Hours",
                "NatGateway", rid, "Hrs", 0.045, 24)  # fmt: skip


def scale_day(lines: list[rules.BilledUsage], day: date, share: float) -> list[rules.BilledUsage]:
    """One day billed for part of the day (``share`` of its hours)."""
    return [dataclasses.replace(x, quantity=x.quantity * share, cost=x.cost * share)
            if x.day == day else x for x in lines]  # fmt: skip


def test_each_account_reads_its_own_newest_and_complete_day() -> None:
    """Review round 3 B2 (probe Q9). PROD's bill reaches 30 Sep, still filling; DEV's reaches
    1 Oct. Each account's window ends on its own newest bill day and its "now" comes from
    the day before: PROD's database has 3,000 IOPS (29 Sep), not the 375 of its partial
    30 Sep, and the Standard-IA move that pays back in 6.4 months stays nothing."""
    dev = dev_bill_to(1)
    c = one(run(partial_newest(bill(io1())) + dev), PIOPS)
    assert c.current_config["iops"] == 3000 and c.current_config["allocatedStorageGiB"] == 200
    assert "--iops 3000 " in c.fix["rollback"][0]
    assert evidence(c)["billedThrough"] == "2026-09-30"
    assert found(run(slow_reads(200) + dev), IA) == []
    assert found(run(partial_newest(slow_reads(200)) + dev), IA) == []
    c = one(run(partial_newest(aug_sep(int_bucket())) + dev), INT)
    assert evidence(c)["monitoredObjects"] == 8_000_000
    assert evidence(c)["billedThrough"] == "2026-09-30"
    # R6b, R10 and R15: charged to PROD's own newest day, 30 Sep, three days behind DEV's
    # 3 Oct. That is not "stopped two days before the end", and PROD's window is 1-30 Sep.
    support = Line("es", PROD, "eu-west-1", "", "AmazonRDS",
                   "EU-ExtendedSupport:Yr1-Yr2:PostgreSQL11", "CreateDBInstance",
                   f"arn:aws:rds:eu-west-1:{PROD[0]}:db:legacy", "vCPU-Hours", 0.1, 48)  # fmt: skip
    lines = bill(idle_nat(), endpoints(), support) + dev_bill_to(3)
    expected = {"R6b_extended_support", "R10_idle_nat", VPCE_RULE}
    assert expected <= {s.candidate.rule_id for s in run(lines)}
    # An account's newest day is that of any of its bill lines (ctx.bill_ends, from
    # newest_bill_days), not only of the lines the rules read: PROD billed to 3 Oct for
    # other services means these charges stopped on 30 Sep.
    ctx = rules.Context(now=NOW, prices=PriceBook(list_prices=LIST),
                        bill_ends={PROD[0]: date(2026, 10, 3)})  # fmt: skip
    assert not expected & {s.candidate.rule_id for s in run(lines, ctx=ctx)}
    assert billing.newest_days(ctx) == {PROD[0]: date(2026, 10, 3), DEV[0]: date(2026, 10, 3)}
    # A line newer than the loaded day (a bill that came in between the two reads) counts.
    ctx.bill_ends = {PROD[0]: date(2026, 9, 20)}
    assert billing.newest_days(ctx)[PROD[0]] == date(2026, 9, 30)


def test_rds_setting_must_be_steady_on_the_complete_day() -> None:
    """Review round 3 S1 (probes Q10a, Q10b). The complete day's IOPS and GB must equal the
    day before's: a database made, or its IOPS or storage changed, during the complete day
    is billed for a blend of two settings that it never had."""
    day29 = date(2026, 9, 29)
    # Q10a: made with 10,000 IOPS at 18:00 on 29 Sep. 29 Sep reads 2,500, under gp3's 3,000.
    made = since(bill(io1(iops=10000)), day29)
    assert found(run(partial_newest(scale_day(made, day29, 6 / 24))), PIOPS) == []
    # Q10b: 1,000 IOPS all month, raised to 10,000 at 21:00 on 29 Sep: 29 Sep blends to 2,125.
    low, high = bill(io1(iops=1000)), bill(io1(iops=10000))

    def iops_on(lines: list[rules.BilledUsage], day: date) -> rules.BilledUsage:
        [x] = [x for x in lines if x.day == day and x.usage_type.endswith("RDS:PIOPS")]
        return x

    raised = [x for x in low if x.day < day29 or not x.usage_type.endswith("RDS:PIOPS")]
    before, after = iops_on(low, day29), iops_on(high, day29)
    raised += [
        dataclasses.replace(before, quantity=before.quantity * 21 / 24 + after.quantity * 3 / 24,
                            cost=before.cost * 21 / 24 + after.cost * 3 / 24),
        iops_on(high, date(2026, 9, 30)),
    ]  # fmt: skip
    assert found(run(raised), PIOPS) == []
    assert found(run(partial_newest(raised)), PIOPS) == []
    # The storage alone grown at noon on 29 Sep (200 to 300 GiB, storage autoscaling).
    small, big = bill(io1()), bill(io1(gb=300))

    def storage_on(lines: list[rules.BilledUsage], day: date) -> rules.BilledUsage:
        [x] = [x for x in lines if x.day == day and x.usage_type.endswith("PIOPS-Storage")]
        return x

    grown = [x for x in small if x.day < day29 or not x.usage_type.endswith("PIOPS-Storage")]
    half, full = storage_on(small, day29), storage_on(big, day29)
    grown += [
        dataclasses.replace(half, quantity=(half.quantity + full.quantity) / 2,
                            cost=(half.cost + full.cost) / 2),
        storage_on(big, date(2026, 9, 30)),
    ]  # fmt: skip
    assert found(run(grown), PIOPS) == []
    # A day later both complete days have the one setting: found, at the new size.
    steady = [x for x in small if not x.usage_type.endswith("PIOPS-Storage")]
    steady += [x for x in big if x.usage_type.endswith("PIOPS-Storage")]
    assert one(run(steady), PIOPS).current_config["allocatedStorageGiB"] == 300
    # Made at midnight on 28 Sep: 28 and 29 Sep are whole days with one setting.
    c = one(run(since(bill(io1()), date(2026, 9, 28))), PIOPS)
    assert c.current_config["iops"] == 3000 and c.confidence == "low"
    assert found(run(since(bill(io1()), day29)), PIOPS) == []  # no day before the complete day


def test_a_missing_or_partial_bill_day_is_not_a_stop() -> None:
    """Review round 3 B1. "The charge is gone" needs the two newest complete days known (the
    account has bill lines in the row's Region that day) with the charge absent on each, and
    no hours on the newest day, still filling: a missing day is a late bill, not a stop."""
    nat, hours = "R10_idle_nat", {"NatGateway-Hours": 24.0}
    stopped = ("implemented", "nat_gateway_not_billed", "verified")
    assert outcome(billed_item(nat, {})) == stopped
    # Probe Q11: no bill lines in the Region on the complete day, or on the day before.
    assert outcome(billed_item(nat, {}, known=(True, False, True))) == EXPIRED
    assert outcome(billed_item(nat, {}, known=(False, True, True))) == EXPIRED
    # The newest day is still filling: no lines there yet says nothing; hours there say it
    # still runs.
    assert outcome(billed_item(nat, {}, known=(True, True, False))) == stopped
    assert outcome(billed_item(nat, {}, filling={"NatGateway-Hours": 3.0})) == EXPIRED
    # Gone on one complete day only, billed on the other: wait for a second day.
    assert outcome(billed_item(nat, {}, previous=hours)) == EXPIRED
    assert outcome(billed_item(nat, hours, previous={})) == EXPIRED
    # The same for every check that reads the bill.
    endpoint = {"VpcEndpoint-Hours": 48.0}
    assert outcome(billed_item(VPCE_RULE, {}))[2] == "verified"
    assert outcome(billed_item(VPCE_RULE, {}, known=(True, False, True))) == EXPIRED
    assert outcome(billed_item(VPCE_RULE, {}, previous=endpoint)) == EXPIRED
    assert outcome(billed_item(VPCE_RULE, {}, filling=endpoint)) == EXPIRED
    gp3 = {"RDS:GP3-Storage": 6.7}
    assert outcome(billed_item(PIOPS, gp3))[2] == "verified"
    assert outcome(billed_item(PIOPS, gp3, known=(False, True, True))) == EXPIRED
    assert outcome(billed_item(PIOPS, gp3, previous={"RDS:PIOPS": 100.0, **gp3})) == EXPIRED
    assert outcome(billed_item(PIOPS, gp3, filling={"RDS:IO2-PIOPS": 12.5})) == EXPIRED
    ia = {"storageClass": "S3 Standard-IA", "averageGb": 2040, "standardGb": 0}
    std = {"TimedStorage-ByteHrs": 2000 / 30}
    assert outcome(billed_item(IA, std, current=ia))[2] == "verified"
    assert outcome(billed_item(IA, std, current=ia, known=(True, False, True))) == EXPIRED
    it = {"storageClass": "INTELLIGENT_TIERING", "averageGb": 2040, "standardGb": 0}
    assert outcome(billed_item(INT, std, current=it, known=(False, True, True))) == EXPIRED


def test_deleted_data_is_not_moved_data() -> None:
    """Review round 3 S2 (probe Q12). A bucket with 2,000 GB in Standard-IA and 1,000 GB in
    S3 Standard. The customer deletes the Standard-IA data instead of moving it: S3 Standard
    did not grow, so it is not the fix. Moved means Standard grew by at least 90% of the GB
    the rule saw (1,800 GB) on each of the two complete days."""
    mixed = {"storageClass": "S3 Standard-IA", "averageGb": 2000.0, "standardGb": 1000.0}
    stayed = {"TimedStorage-ByteHrs": 1000 / 30}
    moved = ("implemented", "s3_class_not_billed", "verified")
    assert outcome(billed_item(IA, stayed, current=mixed)) == EXPIRED
    assert outcome(billed_item(IA, {"TimedStorage-ByteHrs": 3000 / 30}, current=mixed)) == moved
    enough = {"TimedStorage-ByteHrs": 2801 / 30}
    assert outcome(billed_item(IA, {"TimedStorage-ByteHrs": 2801 / 31}, previous=enough,
                               current=mixed)) == moved  # fmt: skip
    assert outcome(billed_item(IA, {"TimedStorage-ByteHrs": 2799 / 31}, previous=enough,
                               current=mixed)) == EXPIRED  # fmt: skip
    # Moved on 1 Oct only: wait a day.
    assert outcome(billed_item(IA, {"TimedStorage-ByteHrs": 3000 / 31}, previous=stayed,
                               current=mixed)) == EXPIRED  # fmt: skip
    # The Standard GB when the rule found it unknown: not verified.
    unknown = {"storageClass": "S3 Standard-IA", "averageGb": 2000.0}
    assert outcome(billed_item(IA, {"TimedStorage-ByteHrs": 3000 / 30}, current=unknown)
                   ) == EXPIRED  # fmt: skip
    # The rules store the bucket's S3 Standard GB of the complete day (not of the newest).
    lines = bill(standard(), ia_bucket(), standard(bucket=BUCKET, gb=1000))
    assert one(run(partial_newest(lines)), IA).current_config["standardGb"] == pytest.approx(1000)
    lines = aug_sep(standard(), int_bucket()) + bill(standard(bucket="app-uploads", gb=700))
    assert one(run(partial_newest(lines)), INT).current_config["standardGb"] == pytest.approx(700)


def insert_lines(
    owner_sql: Any, tenant: str, connection: str, lines: list[rules.BilledUsage]
) -> None:
    for x in lines:
        owner_sql(INSERT, tenant, connection, x.day, x.day.replace(day=1), x.account_id,
                  x.service_code, x.region_id, x.usage_type, x.resource_id, x.cost,
                  x.quantity)  # fmt: skip


async def without_r8(client: AsyncClient, login: Any, owner_sql: Any) -> tuple[str, str]:
    tenant, connection, headers = await connected(client, login, owner_sql)
    r = await client.put(f"/v1/tenants/{tenant}/rule-settings",
                         json={"disabledRules": ["R8_savings_plan"]}, headers=headers)  # fmt: skip
    assert r.status_code == 200, r.text
    return tenant, connection


async def daily_verify(tenant: str, now: datetime) -> None:
    """The daily job's check, outside an analysis run."""
    async with get_sessionmaker()() as session, session.begin():
        await scope(session, tenant_id=uuid.UUID(tenant))
        await verification.verify(session, uuid.UUID(tenant), now)


@pytest.mark.parametrize("path", ["analysis", "daily_job"])
@pytest.mark.parametrize(
    "case", ["billed_around_the_gap", "deleted", "billed_on_the_newest_day", "gone_since_1_oct"]
)
async def test_a_bill_day_missing_in_the_region_is_not_a_stop(
    client: AsyncClient, login: Any, owner_sql: Any, path: str, case: str
) -> None:
    """Review round 3 B1 (probe Q11). September: an idle NAT gateway and an idle endpoint in
    us-east-1, found by R10 and R15. October, the newest bill day is 3 Oct, so 2 Oct is the
    newest complete day. Q11: both still billed on 1 and 3 Oct, and the account has no bill
    lines at all on 2 Oct. Deleted: neither billed in October, and on 2 Oct the account has
    lines in eu-west-1 only. Either way a day of the Region's bill is missing: nothing is
    verified, whether an analysis or the daily job checks. Billed on the newest day: neither
    billed on 1 or 2 Oct, both known (the busy endpoint's lines), and both billed again on
    3 Oct, still filling: they still run, so nothing is verified either. The analysis no
    longer finds them (no unbroken window, or not billed since 30 Sep), so they expire; the
    daily job leaves them open. Gone since 1 Oct: billed on 1 Oct, not on 2 or 3 Oct (both
    known). The one complete day without them is 2 Oct (3 Oct is still filling), so nothing
    is verified yet; the rules still find them (billed within two days of the end)."""
    tenant, connection = await without_r8(client, login, owner_sql)
    nat, vpces, other = bill(idle_nat("nat-0idle00000000001")), bill(endpoints()), bill(standard())
    insert_lines(owner_sql, tenant, connection, nat + vpces + other)
    await engine.run_analysis(uuid.UUID(tenant), now=datetime(2026, 10, 1, 6, tzinfo=UTC))
    query = ("SELECT rule_id, status, verification->>'check' FROM recommendation "
             "WHERE tenant_id = %s AND rule_id IN ('R10_idle_nat', %s)")  # fmt: skip
    assert set(owner_sql(query, tenant, VPCE_RULE)) == {
        ("R10_idle_nat", "new", None), (VPCE_RULE, "new", None)}  # fmt: skip
    if case == "billed_around_the_gap":
        more = later(nat + vpces + other, (1, 3))
    elif case == "deleted":
        busy = [x for x in vpces if "busy" in x.resource_id]
        more = later(busy, (1, 3)) + later(other, (1, 2, 3))
    else:
        busy = [x for x in vpces if "busy" in x.resource_id]
        idle = [x for x in vpces if "busy" not in x.resource_id]
        last = (3,) if case == "billed_on_the_newest_day" else (1,)
        more = later(busy + other, (1, 2, 3)) + later(nat + idle, last)
    insert_lines(owner_sql, tenant, connection, more)
    now = datetime(2026, 10, 3, 12, tzinfo=UTC)
    if path == "analysis":
        await engine.run_analysis(uuid.UUID(tenant), now=now)
        expected = ("new", None) if case == "gone_since_1_oct" else ("expired", "unchanged")
    else:
        await daily_verify(tenant, now)
        expected = ("new", None)
    assert set(owner_sql(query, tenant, VPCE_RULE)) == {
        ("R10_idle_nat", *expected), (VPCE_RULE, *expected)}  # fmt: skip


def box(account: tuple[str, str], rid: str) -> Line:
    """EC2 instance hours: bill lines of the account that the rules do not read."""
    return Line(rid, account, "us-east-1", "us-east-1a", "AmazonEC2", "USE1-BoxUsage:t3.micro",
                "RunInstances", rid, "Hrs", 0.0104, 24)  # fmt: skip


async def test_each_account_s_bill_ends_on_its_own_day(
    client: AsyncClient, login: Any, owner_sql: Any
) -> None:
    """Review round 3 B2 in the database. PROD's bill reaches 30 Sep and DEV's 5 Oct, each
    with EC2 instance hours too, which the rules do not read. newest_bill_days gives each
    account's newest day over all its lines; load_billing reads each account's 30 days up to
    it; R10 finds PROD's idle NAT gateway (billed to its account's last day) and not DEV's
    (DEV's bill went on to 5 Oct without it). Then PROD's bill reaches 3 Oct without the
    gateway: the daily job reads PROD's own 1 and 2 Oct, not 3 and 4 Oct (DEV's complete
    days, when PROD's 4 Oct is not in), and verifies it."""
    tenant, connection = await without_r8(client, login, owner_sql)
    prod_box, dev_box = bill(box(PROD, "i-0prod000000000001")), bill(box(DEV, "i-0dev00000000002"))
    lines = bill(idle_nat("nat-0prod00000000001"), idle_nat("nat-0dev000000000002", DEV))
    insert_lines(owner_sql, tenant, connection,
                 lines + prod_box + dev_box + later(dev_box, (1, 2, 3, 4, 5)))  # fmt: skip
    async with get_sessionmaker()() as session, session.begin():
        await scope(session, tenant_id=uuid.UUID(tenant))
        ends = await billing.newest_bill_days(session)
        loaded = await billing.load_billing(session)
    assert ends == {PROD[0]: date(2026, 9, 30), DEV[0]: date(2026, 10, 5)}
    assert min(x.day for x in loaded if x.account_id == PROD[0]) == date(2026, 9, 1)
    assert min(x.day for x in loaded if x.account_id == DEV[0]) == date(2026, 9, 6)
    assert not [x for x in loaded if "BoxUsage" in x.usage_type]
    await engine.run_analysis(uuid.UUID(tenant), now=datetime(2026, 10, 6, 6, tzinfo=UTC))
    query = ("SELECT resource_id, status, verification->>'check' FROM recommendation "
             "WHERE tenant_id = %s AND rule_id = 'R10_idle_nat'")  # fmt: skip
    assert owner_sql(query, tenant) == [("nat-0prod00000000001", "new", None)]
    insert_lines(owner_sql, tenant, connection, later(prod_box, (1, 2, 3)))
    await daily_verify(tenant, datetime(2026, 10, 6, 12, tzinfo=UTC))
    assert owner_sql(query, tenant) == [
        ("nat-0prod00000000001", "verified", "nat_gateway_not_billed")]  # fmt: skip


@pytest.mark.parametrize("billed_in_october", [False, True])
async def test_the_engine_ends_each_window_on_the_account_s_newest_day(
    client: AsyncClient, login: Any, owner_sql: Any, billed_in_october: bool
) -> None:
    """Review round 3 B2 in the engine. PROD's io1 database and an Extended Support charge
    are billed to 30 Sep. Alone, 30 Sep is PROD's newest day, and R3b and R6b find them.
    When PROD's EC2 instance hours (lines the rules do not read) go on to 3 Oct, PROD's
    newest day is 3 Oct: the database has nothing on the complete day (2 Oct) and the charge
    stopped three days before the end, so nothing is found. The engine gives the rules each
    account's newest day over all its lines, not the newest of the lines they read."""
    tenant, connection = await without_r8(client, login, owner_sql)
    support = Line("es", PROD, "eu-west-1", "", "AmazonRDS",
                   "EU-ExtendedSupport:Yr1-Yr2:PostgreSQL11", "CreateDBInstance",
                   f"arn:aws:rds:eu-west-1:{PROD[0]}:db:legacy", "vCPU-Hours", 0.1, 48)  # fmt: skip
    hours = bill(box(PROD, "i-0prod000000000001"))
    lines = bill(io1(), support) + hours
    if billed_in_october:
        lines += later(hours, (1, 2, 3))
    insert_lines(owner_sql, tenant, connection, lines)
    await engine.run_analysis(uuid.UUID(tenant), now=datetime(2026, 10, 4, 6, tzinfo=UTC))
    query = ("SELECT rule_id FROM recommendation WHERE tenant_id = %s AND status = 'new' "
             "AND rule_id IN (%s, 'R6b_extended_support')")  # fmt: skip
    found = {rule for (rule,) in owner_sql(query, tenant, PIOPS)}
    assert found == (set() if billed_in_october else {PIOPS, "R6b_extended_support"})


@pytest.mark.parametrize("log_group", [False, True])
async def test_a_deleted_bucket_is_not_moved_whatever_is_named_like_it(
    client: AsyncClient, login: Any, owner_sql: Any, log_group: bool
) -> None:
    """Review round 3 S2 (probe Q15). September: R14_s3_ia_reads finds media-archive.
    October: its lines are gone (the bucket deleted, nothing moved). In one case a
    CloudWatch Logs log group whose ID ends in /media-archive bills 3,000 GB of
    TimedStorage-ByteHrs, the usage type of S3 Standard storage. The bill check reads the
    rule's own service only (AmazonS3): the row expires either way."""
    tenant, connection = await without_r8(client, login, owner_sql)
    bucket, std = bill(ia_bucket()), bill(standard())
    insert_lines(owner_sql, tenant, connection, bucket + std)
    await engine.run_analysis(uuid.UUID(tenant), now=datetime(2026, 10, 1, 6, tzinfo=UTC))
    query = ("SELECT status, verification->>'check' FROM recommendation "
             "WHERE tenant_id = %s AND rule_id = %s")  # fmt: skip
    assert owner_sql(query, tenant, IA) == [("new", None)]
    more = later(std, (1, 2, 3))
    if log_group:
        logs = Line("logs", PROD, "eu-west-1", "", "AmazonCloudWatch", "EU-TimedStorage-ByteHrs",
                    "", f"arn:aws:logs:eu-west-1:{PROD[0]}:log-group:/aws/s3/{BUCKET}", "GB-Mo",
                    0.03, 3000 * GB_MONTH)  # fmt: skip
        more += later(bill(logs), (1, 2, 3))
    insert_lines(owner_sql, tenant, connection, more)
    await engine.run_analysis(uuid.UUID(tenant), now=datetime(2026, 10, 3, 12, tzinfo=UTC))
    assert owner_sql(query, tenant, IA) == [("expired", "unchanged")]


# --- review round 4 ------------------------------------------------------------------------


def test_a_move_counts_only_within_ten_days_of_being_marked_done() -> None:
    """Review round 4 S-r4-1 (probe r1). A row marked done is checked after every run until
    it is verified. The S3 rules' check needs S3 Standard to grow by the GB that left the
    class, and a bucket's Standard data also grows from other writes: after the Standard-IA
    data was deleted, not moved, enough days of uploads would pass for the move. So the
    growth counts only on bill days up to 10 days after the row was marked done (72 hours to
    not verified, then 7 more); after that the row stays not verified. 100 GB in the class,
    1,000 GB in Standard, then 1,092 and 1,095 GB in Standard on 30 Sep and 1 Oct."""
    ia = {"storageClass": "S3 Standard-IA", "averageGb": 100.0, "standardGb": 1000.0}
    it = {"storageClass": "INTELLIGENT_TIERING", "averageGb": 100.0, "standardGb": 1000.0}
    grown = {"TimedStorage-ByteHrs": 1095 / 31}
    before = {"TimedStorage-ByteHrs": 1092 / 30}

    def checked(rule: str, current: dict[str, Any], done_at: datetime) -> tuple[Any, ...]:
        item = billed_item(rule, grown, previous=before, current=current)
        return outcome(dataclasses.replace(item, status="not_verified", stale=False,
                                           done_at=done_at))  # fmt: skip

    moved = ("implemented", "s3_class_not_billed", "verified")
    stays = ("not_implemented", "unchanged", None)
    for rule, current in ((IA, ia), (INT, it)):
        # Probe r1: marked done on 1 Sep, a month of uploads before these two days.
        assert checked(rule, current, datetime(2026, 9, 1, tzinfo=UTC)) == stays
        # Marked done on 21 Sep: 1 Oct is the 10th day after, still read.
        assert checked(rule, current, datetime(2026, 9, 21, 10, tzinfo=UTC)) == moved
        # Late on 20 Sep: 1 Oct is the 11th day after.
        assert checked(rule, current, datetime(2026, 9, 20, 23, tzinfo=UTC)) == stays
        # Days are counted on the bill's UTC dates, whatever the zone done_at comes back in
        # (review of #224, round 5: N-r5-1, mutant D5). 00:30 on 21 Sep in Lagos (UTC+1) is
        # 23:30 on 20 Sep in UTC: the window ends on 30 Sep, not on 1 Oct.
        lagos = datetime(2026, 9, 21, 0, 30, tzinfo=ZoneInfo("Africa/Lagos"))
        assert checked(rule, current, lagos) == stays
        # 21:00 on 20 Sep in New York (UTC-4) is 01:00 on 21 Sep in UTC: it ends on 1 Oct.
        new_york = datetime(2026, 9, 20, 21, tzinfo=ZoneInfo("America/New_York"))
        assert checked(rule, current, new_york) == moved
    # An open row (never marked done) has no such limit: it is checked once, at the run after
    # the rule stops finding it (stale and not moved expires it).
    assert outcome(billed_item(IA, grown, previous=before, current=ia)) == moved
    # Only the growth check stops: the charge itself stopping still verifies any time.
    nat = dataclasses.replace(billed_item("R10_idle_nat", {}), status="not_verified",
                              stale=False, done_at=datetime(2026, 6, 1, tzinfo=UTC))  # fmt: skip
    assert outcome(nat) == ("implemented", "nat_gateway_not_billed", "verified")


def int_without_the_complete_day_fee(rate: float) -> list[rules.BilledUsage]:
    """app-uploads in Intelligent-Tiering, August and September, at ``rate`` times the list
    monitoring fee, with no fee line on the complete day (29 Sep; 30 Sep is still filling)."""
    lines = [dataclasses.replace(x, rate=x.rate * rate)
             if x.usage_type.endswith("Monitoring-Automation-INT") else x
             for x in int_bucket()]  # fmt: skip
    return [x for x in aug_sep(lines)
            if not (x.day == date(2026, 9, 29) and "Monitoring" in x.usage_type)]  # fmt: skip


def test_intelligent_tiering_without_a_fee_line_on_the_complete_day_is_left_alone() -> None:
    """Review round 4 N-r4-3 (probe r7b). Without a monitoring-fee line on the complete day
    the number of objects now is not known, so nothing is found, even at 20 times the list
    fee, where the move would pay back if the objects were counted over every fee day of the
    window. With the fee line there, the same bill at 20 times the fee is found."""
    for rate in (1.0, 20.0):
        assert found(run(int_without_the_complete_day_fee(rate)), INT) == [], rate
    pricey = [dataclasses.replace(x, rate=x.rate * 20)
              if x.usage_type.endswith("Monitoring-Automation-INT") else x
              for x in int_bucket()]  # fmt: skip
    assert evidence(one(run(aug_sep(pricey)), INT))["monitoredObjects"] == 8_000_000


async def test_an_analysis_reads_the_newest_bill_days_once(
    client: AsyncClient, login: Any, owner_sql: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review round 4 S-r4-2. The engine reads each account's newest bill day once and hands
    it to the rules and to the verification that follows; the daily job, which runs no
    analysis, reads it itself."""
    tenant, connection = await without_r8(client, login, owner_sql)
    insert_lines(owner_sql, tenant, connection, bill(idle_nat()))
    await engine.run_analysis(uuid.UUID(tenant), now=datetime(2026, 10, 1, 6, tzinfo=UTC))
    calls: list[str] = []
    real = billing.newest_bill_days

    async def counted(session: Any, provider: str = "aws") -> dict[str, date]:
        calls.append(provider)
        return await real(session, provider)

    monkeypatch.setattr(engine, "newest_bill_days", counted)
    monkeypatch.setattr(verification, "newest_bill_days", counted)
    await engine.run_analysis(uuid.UUID(tenant), now=datetime(2026, 10, 1, 7, tzinfo=UTC))
    query = "SELECT status FROM recommendation WHERE tenant_id = %s AND rule_id = 'R10_idle_nat'"
    assert owner_sql(query, tenant) == [("new",)]  # its bill was read: still billed
    assert calls == ["aws"]
    calls.clear()
    await daily_verify(tenant, datetime(2026, 10, 1, 12, tzinfo=UTC))
    assert calls == ["aws"]


async def test_a_disconnected_connection_s_bill_does_not_move_the_newest_day(
    client: AsyncClient, login: Any, owner_sql: Any
) -> None:
    """Review round 4 N-r4-4. PROD's NAT gateway is billed through three connections: A (to
    30 Sep), C (to 2 Oct) and B, disconnected (to 5 Oct). DEV only through B. As
    LOAD_BILLING, the newest bill days leave B out: PROD's is 2 Oct (the newest of its
    connected connections) and DEV has none. Before, B's 5 Oct made 4 Oct PROD's complete
    day, a day A and C had not billed yet."""
    tenant, a, headers = await connected(client, login, owner_sql)

    async def another(status: str) -> str:
        account = "".join(secrets.choice("0123456789") for _ in range(12))
        r = await client.post(f"/v1/tenants/{tenant}/connections",
                              json={"awsAccountId": account}, headers=headers)  # fmt: skip
        assert r.status_code == 201, r.text
        conn = str(r.json()["connection"]["id"])
        owner_sql("UPDATE cloud_connection SET status = %s WHERE id = %s", status, conn)
        return conn

    b, c = await another("disconnected"), await another("healthy")
    prod, dev = bill(idle_nat("nat-0prod00000000001")), bill(box(DEV, "i-0dev00000000002"))
    insert_lines(owner_sql, tenant, a, prod)
    insert_lines(owner_sql, tenant, c, later(prod, (1, 2)))
    insert_lines(owner_sql, tenant, b, prod + later(prod, (1, 2, 3, 4, 5)) + dev)
    async with get_sessionmaker()() as session, session.begin():
        await scope(session, tenant_id=uuid.UUID(tenant))
        ends = await billing.newest_bill_days(session)
        loaded = await billing.load_billing(session, {PROD[0]: date(2026, 10, 5)})
    assert ends == {PROD[0]: date(2026, 10, 2)}
    # The loader leaves B out too: none of B's NAT gateway hours of 3 to 5 Oct is read.
    assert max(x.day for x in loaded) <= date(2026, 10, 2)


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
