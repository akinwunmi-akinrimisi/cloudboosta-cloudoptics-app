"""PRD v2 4c-RULES, second set (ADR-031, candidates C1 to C4 and C6): savings rules read
from the bill, on recorded bills.

- R3c EBS io1 to gp3 (``R3c_ebs_io1_gp3``);
- R17 DynamoDB Standard to Standard-IA (``R17_dynamodb_standard_ia``);
- R19 idle Kinesis data streams (``R19_idle_kinesis_stream``);
- R20 idle Client VPN endpoints (``R20_idle_client_vpn``);
- R22 unused On-Demand Capacity Reservations (``R22_unused_capacity_reservation``);
- R16 Lambda provisioned concurrency that served no request (``R16_lambda_provisioned_idle``,
  candidate C7).

C5 (Route 53 Resolver endpoints) is not built: the bill does not show which endpoint a DNS
query went through (ADR-031). Each bill is a CUR 2.0 export made by tools/cur-fixture with
the usage types, units and resource IDs AWS documents (ADR-031 Sources), read through the
real ingestion path: FOCUS ``normalise`` -> ``DailyAggregator`` -> ``cost_resource_daily``
rows -> the rules.
"""

import ast
import dataclasses
import json
import re
import uuid
from collections.abc import Iterable
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pyarrow as pa
import pytest
from httpx import AsyncClient
from test_anomalies import cost
from test_bill_rules_4c import (
    EXPIRED,
    GB_MONTH,
    NOW,
    OCT,
    OPTIONAL,
    SEPT,
    billed_item,
    daily_verify,
    evidence,
    found,
    later,
    one,
    outcome,
    partial_newest,
    since,
    standard,
    until,
    without_r8,
)
from test_bill_rules_4c import table as export
from test_billing_rules import resource_rows
from test_budgets import workspace
from test_commitments import ACCOUNT, open_rec
from test_ingestion import bucket, connected, ingest  # noqa: F401 - fixture
from test_ingestion_split import _store as store_export
from test_ingestion_split import aggregate as aggregate_export
from test_recommendations import LIST
from test_reconcile import FakeCostExplorer, aws  # noqa: F401 - fixture
from test_reload import allow_again, reload_bills

from cloudoptics.analysis import billing, engine, rules, services
from cloudoptics.analysis.pricing import HOURS_PER_MONTH, PriceBook
from cloudoptics.analysis.settings import RULE_IDS, RuleSettings
from cloudoptics.commitments import service as commitments
from cloudoptics.ingestion import reload
from cloudoptics.ingestion.aggregate import DailyCost, ResourceDailyCost
from cloudoptics.ingestion.pipeline import LoadedExport
from cloudoptics.ingestion.source import Manifest
from cloudoptics.platform.db import get_sessionmaker, scope
from cloudoptics.recommendations import verification
from cur_fixture import Resource as Line
from cur_fixture import generate, write_export
from cur_fixture.generator import DEV, PROD

HERE = Path(__file__).parent
CATALOGUE = json.loads((HERE.parent / "migrations/data/price_list.json").read_text("utf-8"))
PRICES = json.loads((HERE / "fixtures/pricing/rules_4c2_prices.json").read_text("utf-8"))

IO1 = "R3c_ebs_io1_gp3"
DDB = "R17_dynamodb_standard_ia"
KDS = "R19_idle_kinesis_stream"
CVPN_RULE = "R20_idle_client_vpn"
ODCR = "R22_unused_capacity_reservation"
PC = "R16_lambda_provisioned_idle"
NEW_RULES = (IO1, DDB, KDS, CVPN_RULE, ODCR, PC)

VOL = "vol-0a1b2c3d4e5f60718"
TABLE = "orders"
TABLE_ARN = f"arn:aws:dynamodb:us-east-1:{PROD[0]}:table/{TABLE}"
STREAM = "clickstream"
STREAM_ARN = f"arn:aws:kinesis:us-east-1:{PROD[0]}:stream/{STREAM}"
BUSY_STREAM = f"arn:aws:kinesis:us-east-1:{PROD[0]}:stream/orders-events"
CVPN = "cvpn-endpoint-0a1b2c3d4e5f60718"
CVPN_ARN = f"arn:aws:ec2:us-east-1:{PROD[0]}:client-vpn-endpoint/{CVPN}"
CR = "cr-0a1b2c3d4e5f60718"
CR_ARN = f"arn:aws:ec2:us-east-1:{PROD[0]}:capacity-reservation/{CR}"
FN = "checkout-api"
FN_ARN = f"arn:aws:lambda:us-east-1:{PROD[0]}:function:{FN}"
BUSY_FN_ARN = f"arn:aws:lambda:us-east-1:{PROD[0]}:function:orders-api"
PREFIX = {"us-east-1": "", "eu-west-1": "EU-", "af-south-1": "AFS1-"}


# --- recorded bills ---------------------------------------------------------------------


def billed(
    rows: list[ResourceDailyCost], tags: dict[str, str] | None = None
) -> list[rules.BilledUsage]:
    """The rows as ``load_billing`` reads them (tags: env=dev), with the part of the cost a
    Savings Plan or reservation covered (``sp_effective_usd`` + ``ri_effective_usd``)."""
    return [
        rules.BilledUsage(
            day=r.usage_date, account_id=r.account_id, region_id=r.region_id or "global",
            service_code=r.service_code, usage_type=r.usage_type, resource_id=r.resource_id,
            cost=float(r.effective_cost), quantity=float(r.usage_quantity),
            tags={"env": "dev"} if tags is None else tags,
            covered_cost=float(r.sp_effective + r.ri_effective),
            capacity_reservation_status=r.capacity_reservation_status,
            capacity_reservation_type=r.capacity_reservation_type,
        )
        for r in rows
    ]  # fmt: skip


def table(*lines: Line | Iterable[Line], **kw: Any) -> pa.Table:
    """The CUR 2.0 export, with capacity reservation data (INCLUDE_CAPACITY_RESERVATION_DATA:
    R22 reads each line's status and type)."""
    return export(*lines, capacity_reservation=True, **kw)


def bill(
    *lines: Line | Iterable[Line], tags: dict[str, str] | None = None, **kw: Any
) -> list[rules.BilledUsage]:
    return billed(resource_rows(table(*lines, **kw)), tags)


def prices(*regions: str) -> PriceBook:
    """The recorded price catalogue (migrations/data/price_list.json) for these Regions;
    any other Region has only the ``*`` fallback prices, which R3c does not use."""
    own = {(r, item): usd for r in regions for item, usd in CATALOGUE[r].items()}
    return PriceBook(list_prices={**LIST, **own})


def run(
    lines: list[rules.BilledUsage],
    resources: Iterable[rules.Resource] = (),
    ctx: rules.Context | None = None,
) -> list[engine.Scored]:
    ctx = ctx or rules.Context(now=NOW, prices=prices("us-east-1", "eu-west-1"))
    ctx.billing = lines
    return engine.evaluate(ctx, list(resources))


def ebs(scenario: str, usage_type: str, unit: str, rate: float, daily: float, vol: str = VOL,
        account: tuple[str, str] = PROD, region: str = "us-east-1") -> Line:  # fmt: skip
    return Line(scenario, account, region, f"{region}a", "AmazonEC2", PREFIX[region] + usage_type,
                "CreateVolume-P-IOPS", vol, unit, rate, daily)  # fmt: skip


def io1(iops: float = 10_000, gb: float = 500, gb_rate: float = 0.125, iops_rate: float = 0.065,
        vol: str = VOL, **kw: Any) -> list[Line]:  # fmt: skip
    """An EBS io1 volume (us-east-1 list prices: 0.125 a GB-month, 0.065 an IOPS-month)."""
    return [
        ebs(f"io1-gb-{vol}", "EBS:VolumeUsage.piops", "GB-Mo", gb_rate, gb * GB_MONTH, vol, **kw),
        ebs(f"io1-iops-{vol}", "EBS:VolumeP-IOPS.piops", "IOPS-Mo", iops_rate, iops * GB_MONTH,
            vol, **kw),
    ]  # fmt: skip


def volume(
    vol: str = VOL,
    multi_attach: bool | None = False,
    volume_type: str = "io1",
    account: str = PROD[0],
    region: str = "us-east-1",
    state: str = "in-use",
    iops: int = 10_000,
    tags: dict[str, str] | None = None,
) -> rules.Resource:
    """The volume as the inventory scan records it (``multiAttachEnabled`` from 2026-12)."""
    old = NOW - timedelta(days=90)
    config: dict[str, Any] = {
        "volumeType": volume_type,
        "sizeGiB": 500,
        "iops": iops,
        "attachments": [{"instanceId": "i-0db", "state": "attached"}],
    }
    if multi_attach is not None:
        config["multiAttachEnabled"] = multi_attach
    return rules.Resource(
        id=uuid.uuid4(), account_id=account, region_id=region, resource_type="ebs_volume",
        resource_id=vol, name=None, state=state, config=config,
        tags={"env": "dev"} if tags is None else tags, state_since=old, first_seen_at=old,
    )  # fmt: skip


def ddb(scenario: str, usage_type: str, unit: str, rate: float, daily: float,
        arn: str = TABLE_ARN, account: tuple[str, str] = PROD,
        region: str = "us-east-1") -> Line:  # fmt: skip
    return Line(scenario, account, region, "", "AmazonDynamoDB", PREFIX[region] + usage_type, "",
                arn, unit, rate, daily)  # fmt: skip


def dynamodb(gb: float = 2000, writes: float = 10e6, reads: float = 50e6, arn: str = TABLE_ARN,
             tag: str = "t", **kw: Any) -> list[Line]:  # fmt: skip
    """An on-demand table in DynamoDB Standard (us-east-1: 0.25 a GB-month; 0.625 and 0.125
    per million write and read request units)."""
    lines = [ddb(f"ddb-gb-{tag}", "TimedStorage-ByteHrs", "GB-Mo", 0.25, gb * GB_MONTH, arn, **kw)]
    if writes:
        lines.append(ddb(f"ddb-w-{tag}", "WriteRequestUnits", "WriteRequestUnits", 6.25e-7,
                         writes, arn, **kw))  # fmt: skip
    if reads:
        lines.append(ddb(f"ddb-r-{tag}", "ReadRequestUnits", "ReadRequestUnits", 1.25e-7, reads,
                         arn, **kw))  # fmt: skip
    return lines


def kinesis(scenario: str, usage_type: str, unit: str, rate: float, daily: float,
            arn: str = STREAM_ARN, account: tuple[str, str] = PROD,
            region: str = "us-east-1") -> Line:  # fmt: skip
    return Line(scenario, account, region, "", "AmazonKinesis", PREFIX[region] + usage_type, "",
                arn, unit, rate, daily)  # fmt: skip


def streams(shards: int = 4, rate: float = 0.015) -> list[Line]:
    """An idle provisioned stream and a busy one (us-east-1: 0.015 a shard-hour, 0.014 per
    million PUT payload units)."""
    return [
        kinesis("idle-shards", "Storage-ShardHour", "ShardHour", rate, 24 * shards),
        kinesis("busy-shards", "Storage-ShardHour", "ShardHour", 0.015, 48, BUSY_STREAM),
        kinesis("busy-puts", "PutRequestPayloadUnits", "PutRequest", 1.4e-8, 5e6, BUSY_STREAM),
    ]


def busy_on_demand(account: tuple[str, str] = PROD, region: str = "us-east-1") -> list[Line]:
    """A busy on-demand stream (us-east-1: 0.04 a stream-hour, 0.08 a GB written): the bill
    names streams for the data written to them in this account and Region."""
    od = f"arn:aws:kinesis:{region}:{account[0]}:stream/od-busy"
    return [kinesis("od-busy", "OnDemand-StreamHour", "StreamHr", 0.04, 24, od, account, region),
            kinesis("od-busy-in", "OnDemand-BilledIncomingBytes", "GB", 0.08, 0.5, od, account,
                    region)]  # fmt: skip


def vpn(scenario: str, usage_type: str, rate: float, daily: float, rid: str,
        account: tuple[str, str] = PROD, region: str = "us-east-1") -> Line:  # fmt: skip
    prefix = {"us-east-1": "USE1-", "eu-west-2": "EUW2-"}[region]
    return Line(scenario, account, region, "", "AmazonVPC", prefix + usage_type, "ClientVPN",
                rid, "Hrs", rate, daily)  # fmt: skip


def vpn_endpoints(associations: int = 2, rate: float = 0.10) -> list[Line]:
    """An idle Client VPN endpoint and a busy one (us-east-1: 0.10 an association-hour,
    0.05 a connection-hour)."""
    busy = "cvpn-endpoint-0busy0000000000001"
    return [
        vpn("idle-ep", "ClientVPN-EndpointHours", rate, 24 * associations, CVPN_ARN),
        vpn("busy-ep", "ClientVPN-EndpointHours", 0.10, 24, busy),
        vpn("busy-conn", "ClientVPN-ConnectionHours", 0.05, 30, busy),
    ]


def odcr(count: int = 2, rate: float = 0.096, instance: str = "m5.large", arn: str = CR_ARN,
         account: tuple[str, str] = PROD, region: str = "us-east-1", dedicated: bool = False,
         tag: str = "cr", status: str = "", kind: str = "ODCR",
         **kw: Any) -> list[Line]:  # fmt: skip
    """An On-Demand Capacity Reservation nothing ran in: every reserved hour is billed as
    unused at the On-Demand rate (us-east-1 m5.large: 0.096 an hour); the reserved hours
    themselves are billed at zero. The capacity reservation columns: Reserved and Unused, type
    ODCR (``status`` and ``kind`` set both lines' instead)."""
    reserved, unused = ("DedicatedRes", "UnusedDed") if dedicated else ("Reservation", "UnusedBox")
    p = PREFIX[region]
    return [
        Line(f"{tag}-res", account, region, f"{region}a", "AmazonEC2",
             f"{p}{reserved}:{instance}", "RunInstances", arn, "Hrs", 0.0, 24 * count,
             instance_type=instance, capacity_reservation_status=status or "Reserved",
             capacity_reservation_type=kind),
        Line(f"{tag}-unused", account, region, f"{region}a", "AmazonEC2",
             f"{p}{unused}:{instance}", "RunInstances", arn, "Hrs", rate, 24 * count,
             instance_type=instance, capacity_reservation_status=status or "Unused",
             capacity_reservation_type=kind, **kw),
    ]  # fmt: skip


def lam(scenario: str, usage_type: str, rate: float, daily: float, rid: str = FN_ARN,
        account: tuple[str, str] = PROD, region: str = "us-east-1",
        sp_covered: bool = False) -> Line:  # fmt: skip
    """One AWSLambda line a day, in GB-seconds (us-east-1 usage types carry no Region code)."""
    return Line(scenario, account, region, "", "AWSLambda", PREFIX[region] + usage_type,
                "Invoke", rid, "Lambda-GB-Second", rate, daily, sp_covered=sp_covered)  # fmt: skip


def provisioned(concurrency: int = 10, memory_gb: float = 1.0, rid: str = FN_ARN,
                rate: float = 0.0000041667, arm: bool = False, **kw: Any) -> Line:  # fmt: skip
    """Provisioned concurrency all day: concurrency x memory x 86,400 GB-seconds (us-east-1
    x86: 0.0000041667 a GB-second, Lambda pricing)."""
    kind = "Lambda-Provisioned-Concurrency" + ("-ARM" if arm else "")
    return lam(f"pc-{rid}", kind, rate, concurrency * memory_gb * 86_400, rid, **kw)


def served(gb_seconds: float, rid: str = FN_ARN, arm: bool = False, **kw: Any) -> Line:
    """Requests run on provisioned concurrency (us-east-1 x86: 0.0000097222 a GB-second)."""
    kind = "Lambda-Provisioned-GB-Second" + ("-ARM" if arm else "")
    return lam(f"pd-{rid}", kind, 0.0000097222, gb_seconds, rid, **kw)


def busy_function(rid: str = BUSY_FN_ARN, **kw: Any) -> Line:
    """Another function's on-demand duration (us-east-1 x86: 0.0000166667 a GB-second): the
    bill names functions for their duration in this account and Region."""
    return lam(f"od-{rid}", "Lambda-GB-Second", 0.0000166667, 20_000.0, rid, **kw)


def on_day(
    lines: list[rules.BilledUsage], day: date, usage: str, **change: Any
) -> list[rules.BilledUsage]:
    """The bill with one day's line of this usage type changed."""
    return [
        dataclasses.replace(x, **change) if x.day == day and x.usage_type.endswith(usage) else x
        for x in lines
    ]


# --- what the rules read ----------------------------------------------------------------


def loaded(service: str, usage_type: str, resource_id: str = "") -> bool:
    """``load_billing`` keeps a line when its usage type matches BILLED_USAGE_TYPES, or the
    pattern for its service (PostgreSQL ``~*``; the same syntax in Python here), and every
    DynamoDB line billed to a table (``~``, case-sensitive)."""
    patterns = [billing.BILLED_USAGE_TYPES]
    if service in billing.SERVICE_USAGE_TYPES:
        patterns.append(billing.SERVICE_USAGE_TYPES[service])
    if service == "AmazonDynamoDB" and re.search(billing.DYNAMODB_TABLE, resource_id):
        return True
    return any(re.search(p, usage_type, re.IGNORECASE) for p in patterns)


@pytest.mark.parametrize(
    ("usage_type", "service", "loads"),
    [
        ("EBS:VolumeUsage.piops", "AmazonEC2", True),
        ("EU-EBS:VolumeP-IOPS.piops", "AmazonEC2", True),
        ("EU-EBS:VolumeUsage.io2", "AmazonEC2", False),  # io2 is not read (ADR-031)
        ("EBS:VolumeP-IOPS.io2.tier2", "AmazonEC2", False),
        ("EBS:VolumeUsage.gp3", "AmazonEC2", False),
        ("EBS:VolumeP-IOPS.MULTI_AZ_1.gp3", "AmazonEC2", False),
        ("UnusedBox:m5.large", "AmazonEC2", True),
        ("EU-Reservation:r6g.xlarge", "AmazonEC2", True),
        ("USW2-UnusedDed:c5.4xlarge", "AmazonEC2", True),
        ("APS3-DedicatedRes:c5.4xlarge", "AmazonEC2", True),
        ("BoxUsage:m5.large", "AmazonEC2", False),
        ("EU-HeavyUsage:m5.large", "AmazonEC2", False),
        ("TimedStorage-ByteHrs", "AmazonDynamoDB", True),
        ("EU-IA-TimedStorage-ByteHrs", "AmazonDynamoDB", True),
        ("USE2-WriteCapacityUnit-Hrs", "AmazonDynamoDB", True),
        ("APS1-ReplWriteRequestUnits", "AmazonDynamoDB", True),
        ("IA-ReadRequestUnits", "AmazonDynamoDB", True),
        ("TimedBackupStorage-ByteHrs", "AmazonDynamoDB", False),  # not billed to a table
        ("TimedStorage-ByteHrs", "AmazonCloudWatch", False),
        ("Storage-ShardHour", "AmazonKinesis", True),
        ("EU-Extended-ShardHour", "AmazonKinesis", True),
        ("PutRequestPayloadUnits", "AmazonKinesis", True),
        ("OnDemand-StreamHour", "AmazonKinesis", True),
        ("EU-OnDemand-BilledIncomingBytes", "AmazonKinesis", True),
        ("LongTermRetention-ByteHrs", "AmazonKinesis", True),
        ("OnDemand-LongTermRetention-ByteHrs", "AmazonKinesis", True),
        ("Advantage-BilledIncomingBytes", "AmazonKinesis", True),
        ("OnDemandAdvantage-QueueBytes", "AmazonKinesis", True),
        ("EU-On-demand-Advantage-Channel-ProcessedBytes-S3Destination", "AmazonKinesis", True),
        ("USE2-OnDemandAdvantage-WarmThroughputHrs", "AmazonKinesis", True),  # not listed yet
        ("EU-On-demand-advantage-Channel-ProcessedBytes", "AmazonKinesis", True),
        ("OnDemandStandard-QueueBytes", "AmazonKinesis", False),
        ("EnhancedFanoutHour", "AmazonKinesis", False),
        ("Storage-ShardHour", "AmazonKinesisFirehose", False),
        ("USE1-ClientVPN-EndpointHours", "AmazonVPC", True),
        ("EUW2-ClientVPN-ConnectionHours", "AmazonVPC", True),
        ("Lambda-Provisioned-Concurrency", "AWSLambda", True),
        ("EUW2-Lambda-Provisioned-Concurrency-ARM", "AWSLambda", True),
        ("Lambda-Provisioned-GB-Second", "AWSLambda", True),
        ("APS1-Lambda-Provisioned-GB-Second-ARM", "AWSLambda", True),
        ("Lambda-GB-Second", "AWSLambda", True),  # R16: the bill names functions' duration
        ("EUW2-Lambda-GB-Second-ARM", "AWSLambda", True),
        ("Lambda-Storage-GB-Second", "AWSLambda", False),
        ("Request", "AWSLambda", False),
        ("Lambda-Provisioned-Concurrency", "AmazonEC2", False),
        # Unchanged from the first set (#224).
        ("EU-TimedStorage-ByteHrs", "AmazonS3", True),
        ("USE1-VpcEndpoint-Hours", "AmazonVPC", True),
    ],
)
def test_the_bill_lines_the_new_rules_load(usage_type: str, service: str, loads: bool) -> None:
    assert loaded(service, usage_type) is loads


def test_every_line_billed_to_a_dynamodb_table_is_loaded() -> None:
    """Review of #235, B1: R17 must see every charge on the table, so the loader keeps every
    DynamoDB line whose resource is a table or its index, whatever its usage type."""
    for usage_type in ("VectorSearch", "USE1-StandardBulkPut-Bytes", "TimedBackupStorage-ByteHrs",
                       "EU-IA-VectorWriteRequest", "USE1-DataTransfer-Out-Bytes"):  # fmt: skip
        assert loaded("AmazonDynamoDB", usage_type, TABLE_ARN)
        assert loaded("AmazonDynamoDB", usage_type, f"{TABLE_ARN}/index/by-customer")
        assert not loaded("AmazonDynamoDB", usage_type, "")
        assert not loaded("AmazonS3", usage_type, TABLE_ARN)
    backup = f"arn:aws:dynamodb:us-east-1:{PROD[0]}:table/{TABLE}/backup/0170000000000-abc"
    assert loaded("AmazonDynamoDB", "TimedBackupStorage-ByteHrs", backup)  # the table's


def test_the_price_list_backs_each_formula() -> None:
    """Recorded Price List rows behind the assumptions. DynamoDB (every Region, version
    20261210175451): Standard-IA storage costs at most IA_STORAGE_RATIO of Standard's, and
    its reads and writes at most IA_THROUGHPUT_RATIO of Standard's, so the after-cost is never
    under-stated. EBS (the price catalogue, every Region): gp3 GB and IOPS cost less than
    io1's."""
    assert PRICES["offers"]["AmazonDynamoDB"]["version"] == "20261210175451"
    assert len(PRICES["dynamodb"]) == 36
    storage, throughput = [], []
    for p in PRICES["dynamodb"].values():
        storage.append(p["IA-TimedStorage-ByteHrs"] / p["TimedStorage-ByteHrs"])
        for kind in services.DYNAMODB_THROUGHPUT:
            throughput.append(p[f"IA-{kind}"] / p[kind])
    assert max(storage) <= services.IA_STORAGE_RATIO < max(storage) + 0.001
    assert max(throughput) <= services.IA_THROUGHPUT_RATIO < max(throughput) + 0.005
    assert len(CATALOGUE) == 36
    for items in CATALOGUE.values():
        assert items["ebs_gp3_gb_month"] < items["ebs_io1_gb_month"]
        assert items["ebs_gp3_iops_month"] < items["ebs_io1_iops_month"]
    assert set(NEW_RULES) <= set(RULE_IDS)


# --- R3c_ebs_io1_gp3 ----------------------------------------------------------------------


def test_ebs_io1_volume_to_gp3() -> None:
    r = volume()
    c = one(run(bill(io1()), [r]), IO1)
    assert c.resource is r  # the scanned volume, which says Multi-Attach is off
    # now   = 500 GB x 0.125 + 10,000 IOPS x 0.065 = 712.50
    # after = 500 x 0.08 + (10,000 - 3,000) x 0.005 + (500 - 125) MiB/s x 0.04 = 90.00
    assert c.cost_now == pytest.approx(712.5, abs=0.01)
    assert c.cost_after == pytest.approx(90.0, abs=0.01)
    assert c.confidence == "high" and c.basis == "effective_rate"
    assert c.recommended_config == {"volumeType": "gp3", "iops": 10_000, "throughput": 500}
    e = evidence(c)
    assert (e["volumeType"], e["volumeIops"], e["volumeGib"], e["gp3Throughput"]) == (
        "io1",
        10_000,
        500,
        500,
    )
    # Unrounded (the fixture rounds each day's cost to 6 decimals, so not exactly 650).
    assert e["iopsUsdMonth"] == pytest.approx(650.0, abs=1e-4)
    assert c.fix["steps"][-1] == (
        f"aws ec2 modify-volume --volume-id {VOL} --volume-type gp3 --iops 10000 "
        "--throughput 500 --region us-east-1"
    )
    assert c.fix["steps"][0].startswith(f"aws ec2 describe-volumes --volume-ids {VOL} ")
    assert c.fix["rollback"] == [
        f"aws ec2 modify-volume --volume-id {VOL} --volume-type io1 --iops 10000 --region us-east-1"
    ]
    assert {f["factor"]: f["points"] for f in c.risk_factors} == {"performance_99_percent": 10}
    assert "gp3_list_price" in c.confidence_notes
    assert "IOPS to 10,000 and Throughput to 500" in " ".join(c.console_steps)


def test_ebs_io1_above_32000_iops_keeps_its_throughput() -> None:
    """Above 32,000 IOPS io1 gives 16 KiB per IOPS: 40,000 IOPS is 625 MiB/s, which gp3 is
    set to (it allows 0.25 MiB/s per IOPS, up to 2,000)."""
    c = one(run(bill(io1(40_000, 1000)), [volume(iops=40_000)]), IO1)
    # after = 1,000 x 0.08 + 37,000 x 0.005 + (625 - 125) x 0.04 = 285
    assert c.cost_after == pytest.approx(285.0, abs=0.01)
    assert c.savings == pytest.approx(125 + 2600 - 285, abs=0.02)
    assert "--iops 40000 --throughput 625" in c.fix["steps"][-1]
    # Under 3,000 IOPS gp3 still gets its 3,000; throughput at least 125 MiB/s.
    low = one(run(bill(io1(400, 100)), [volume(iops=400)]), IO1)
    assert low.recommended_config == {"volumeType": "gp3", "iops": 3000, "throughput": 125}
    assert low.cost_after == pytest.approx(100 * 0.08, abs=0.01)


def test_ebs_io1_threshold_is_one_dollar_a_month() -> None:
    # 100 GB, 2,000 IOPS: after = 8 + 0 + (500 - 125) x 0.04 = 23; now = 12.5 + 2,000 x rate.
    fires = one(run(bill(io1(2000, 100, iops_rate=0.005755)), [volume(iops=2000)]), IO1)
    assert fires.savings == pytest.approx(1.01, abs=0.001)
    assert found(run(bill(io1(2000, 100, iops_rate=0.005745)), [volume(iops=2000)]), IO1) == []
    # A private rate under gp3's list price: no saving.
    private = bill(io1(3000, 500, gb_rate=0.07, iops_rate=0.0003))
    assert found(run(private, [volume(iops=3000)]), IO1) == []


def test_ebs_io1_needs_a_scan_that_shows_multi_attach_off() -> None:
    """Multi-Attach is only for io1, io2 and io2a, and such a volume cannot change to any
    other type (EBS Multi-Attach page): the rule needs the scan to say it is off."""
    lines = bill(io1())
    assert found(run(lines, [volume(multi_attach=True)]), IO1) == []
    assert found(run(lines, [volume(multi_attach=None)]), IO1) == []  # scanned before 2026-12
    assert found(run(lines), IO1) == []  # known only from the bill
    assert found(run(lines, [volume(volume_type="gp3")]), IO1) == []  # changed since the bill
    # The scan shows other IOPS than the bill's newest complete day: changed since, so the
    # bill's IOPS (and the rollback built from them) may be wrong. Raised since (12,000): gp3
    # would be set below what the volume has (review of #235: S4, mutant R3c-3).
    assert found(run(lines, [volume(iops=8_000)]), IO1) == []
    assert found(run(lines, [volume(iops=12_000)]), IO1) == []
    # The scanned volume carries the ignore tag (the bill's lines do not): the rule's own
    # check is the only one that sees it (S4, mutant R3c-1).
    assert found(run(lines, [volume(tags={"cloudoptics:ignore": "1"})]), IO1) == []
    other = volume(account=DEV[0])  # the same ID in another account is another volume
    assert found(run(lines, [other]), IO1) == []


def test_ebs_io1_reads_the_newest_complete_bill_day() -> None:
    """Review of #235, N1 (probe P6): CUR's newest day is still filling. Half a day of IOPS-
    months on 30 Sep read as 5,000 IOPS against the scan's 10,000 and silenced the rule; the
    volume's GB and IOPS come from 29 Sep, the newest complete day."""
    c = one(run(partial_newest(bill(io1()), 0.5), [volume()]), IO1)
    assert c.current_config["iops"] == 10_000 and c.current_config["sizeGiB"] == 500
    assert c.cost_now == pytest.approx(712.5, abs=0.01)
    # Nothing billed for the volume on 29 Sep: what it has now is not known.
    skipped = [x for x in bill(io1()) if x.day != date(2026, 9, 29)]
    assert found(run(skipped, [volume()]), IO1) == []


def test_ebs_io1_reads_its_own_account_s_complete_day() -> None:
    """Review of #235, round 2: S3 (probe p2). PROD's bill reaches 30 Sep (3 hours of 24) and
    DEV's 1 Oct. PROD's newest complete day is 29 Sep, not the workspace's 30 Sep: its IOPS
    there match the scan's 10,000, so R3c finds the volume as it does with PROD's bill alone
    (#224's ``complete_day`` on each account's own newest day)."""
    dev = [x for x in bill(standard(bucket="dev-assets", account=DEV), period=OCT)
           if x.day == date(2026, 10, 1)]  # fmt: skip
    prod = partial_newest(bill(io1()))
    alone = one(run(prod, [volume()]), IO1)
    both = one(run(prod + dev, [volume()]), IO1)
    assert both.current_config["iops"] == 10_000
    assert (both.savings, both.cost_now) == (alone.savings, alone.cost_now)
    assert evidence(both)["billedThrough"] == evidence(alone)["billedThrough"] == "2026-09-30"


def test_each_rule_reads_its_own_account_s_newest_day() -> None:
    """Review of #235, round 2: S3 for the other five rules. PROD's bill reaches 30 Sep;
    DEV's goes on to 3 Oct (S3 lines only). Each rule ends PROD's window on PROD's own newest
    day, so each still finds PROD's resource, with the same saving as on PROD's bill alone;
    on DEV's 3 Oct, PROD's resources would look deleted."""
    prod = bill(dynamodb(), streams(), vpn_endpoints(), odcr(), provisioned(), busy_function())
    dev = [x for x in bill(standard(bucket="dev-assets", account=DEV), period=OCT)
           if x.day <= date(2026, 10, 3)]  # fmt: skip
    alone = {c.rule_id: c.savings for s in run(prod) for c in [s.candidate]}
    both = {c.rule_id: c.savings for s in run(prod + dev) for c in [s.candidate]}
    new = {DDB, KDS, CVPN_RULE, ODCR, PC}
    assert new <= set(alone)
    assert {k: v for k, v in both.items() if k in new} == {k: alone[k] for k in new}


def test_ebs_io2_gp3_and_changed_volumes_are_left_alone() -> None:
    io2 = [
        ebs("io2-gb", "EBS:VolumeUsage.io2", "GB-Mo", 0.125, 500 * GB_MONTH),
        ebs("io2-iops", "EBS:VolumeP-IOPS.io2", "IOPS-Mo", 0.065, 10_000 * GB_MONTH),
    ]
    assert found(run(bill(io2), [volume(volume_type="io2")]), IO1) == []
    gp3 = [ebs("gp3-gb", "EBS:VolumeUsage.gp3", "GB-Mo", 0.08, 500 * GB_MONTH)]
    assert found(run(bill(gp3), [volume(volume_type="gp3")]), IO1) == []
    # Changed or deleted on 25 Sep: the io1 charges stopped while the bill runs to 30 Sep.
    gone = until(bill(io1()), date(2026, 9, 25)) + bill(gp3)
    assert max(x.day for x in gone) == date(2026, 9, 30)
    assert found(run(gone, [volume()]), IO1) == []


def test_ebs_io1_needs_the_regions_own_gp3_price() -> None:
    lines = bill(io1(region="af-south-1"))
    r = volume(region="af-south-1")
    assert found(run(lines, [r]), IO1) == []  # only us-east-1 fallback prices: fail closed
    ctx = rules.Context(now=NOW, prices=prices("af-south-1"))
    c = one(run(lines, [r], ctx), IO1)
    # af-south-1: gp3 0.1047 a GB, 0.0065 an IOPS, 0.0524 a MiB/s (catalogue).
    assert c.cost_after == pytest.approx(500 * 0.1047 + 7000 * 0.0065 + 375 * 0.0524, abs=0.01)


def test_ebs_io1_across_accounts_regions_and_a_partial_month() -> None:
    dev_vol = "vol-0dev00000000000001"
    lines = bill(io1(), io1(2000, 200, 0.138, 0.072, dev_vol, account=DEV, region="eu-west-1"))
    vols = [volume(), volume(dev_vol, account=DEV[0], region="eu-west-1", iops=2000)]
    by_vol = {c.resource.resource_id: c for c in found(run(lines, vols), IO1)}
    assert by_vol[VOL].savings == pytest.approx(712.5 - 90.0, abs=0.02)
    # eu-west-1 at its own io1 rates; gp3 at the Region's list (0.088, 0.0055, 0.044).
    dev = by_vol[dev_vol]
    assert dev.resource.account_id == DEV[0]
    assert dev.cost_now == pytest.approx(200 * 0.138 + 2000 * 0.072, abs=0.01)
    assert dev.cost_after == pytest.approx(200 * 0.088 + 375 * 0.044, abs=0.01)
    # A private IOPS rate: the evidence keeps every digit (rounded once, for display).
    odd = one(run(bill(io1(iops_rate=0.0651234)), [volume()]), IO1)
    assert evidence(odd)["iopsUsdMonth"] == pytest.approx(651.234, abs=1e-3)
    # Billed for the last 10 days only: low confidence, the same monthly saving.
    c = one(run(since(bill(io1()), date(2026, 9, 21)), [volume()]), IO1)
    assert c.confidence == "low" and "short_billing_history" in c.confidence_notes
    assert c.savings == pytest.approx(712.5 - 90.0, abs=0.02)


def test_ebs_rule_and_unattached_volume_share_the_volume() -> None:
    """R1 (delete an unattached volume) and R3c on one volume point at the scanned volume,
    so the store keeps one as primary and the totals count it once."""
    r = volume(state="available")
    scored = run(bill(io1()), [r])
    assert one(scored, "R1_unattached_ebs").resource is one(scored, IO1).resource is r


# --- R17_dynamodb_standard_ia ---------------------------------------------------------------


def test_dynamodb_table_whose_storage_costs_more_than_its_requests() -> None:
    index = f"{TABLE_ARN}/index/by-customer"  # an index's writes belong to its table
    lines = bill(dynamodb(), ddb("gsi-w", "WriteRequestUnits", "WriteRequestUnits", 6.25e-7,
                                 2e6, index))  # fmt: skip
    c = one(run(lines), DDB)
    assert (c.resource.resource_type, c.resource.resource_id) == ("dynamodb_table", TABLE)
    assert c.resource.arn == TABLE_ARN and not c.resource.in_inventory
    # now   = storage 500 + reads 187.50 + writes 187.50 + index writes 37.50 = 912.50
    # after = 500 x 0.401 + 412.50 x 1.26 = 720.25
    assert c.cost_now == pytest.approx(912.5, abs=0.01)
    assert c.cost_after == pytest.approx(720.25, abs=0.01)
    assert c.confidence == "high"
    e = evidence(c)
    assert (e["storageUsd"], e["throughputUsd"], e["storedGbMonth"]) == pytest.approx(
        (500.0, 412.5, 2000.0), abs=1e-4
    )
    assert c.recommended_config == {"tableClass": "STANDARD_INFREQUENT_ACCESS"}
    assert c.fix["steps"][-1] == (
        f"aws dynamodb update-table --table-name {TABLE} --table-class "
        "STANDARD_INFREQUENT_ACCESS --region us-east-1"
    )
    assert c.fix["rollback"] == [
        f"aws dynamodb update-table --table-name {TABLE} --table-class STANDARD --region us-east-1"
    ]
    assert {f["factor"] for f in c.risk_factors} == {"table_class_change_limit"}


def test_dynamodb_provisioned_capacity_table() -> None:
    # 100 WCU and 500 RCU all day: 1.56 a day each (0.00065 and 0.00013 an hour).
    lines = bill(
        dynamodb(1000, writes=0, reads=0),
        ddb("wcu", "WriteCapacityUnit-Hrs", "WriteCapacityUnit-Hrs", 0.00065, 2400),
        ddb("rcu", "ReadCapacityUnit-Hrs", "ReadCapacityUnit-Hrs", 0.00013, 12000),
    )
    c = one(run(lines), DDB)
    assert c.cost_now == pytest.approx(250 + 46.8 + 46.8, abs=0.01)
    assert c.cost_after == pytest.approx(250 * 0.401 + 93.6 * 1.26, abs=0.01)


def test_dynamodb_threshold_and_busy_tables() -> None:
    # Saving = 0.599 x storage - 0.26 x requests: 10 GB and 100,000 writes a day save 1.01.
    small = one(run(bill(dynamodb(10, writes=1e5, reads=0))), DDB)
    assert small.savings == pytest.approx(1.01, abs=0.001)
    # The dollars in the evidence are not rounded (1.875, not 1.88): rounded once, for display.
    assert evidence(small)["throughputUsd"] == pytest.approx(1.875, abs=1e-9)
    assert small.current_config["throughputUsd"] == pytest.approx(1.875, abs=1e-9)
    assert found(run(bill(dynamodb(9.8, writes=1e5, reads=0))), DDB) == []
    # Requests cost more than the storage: Standard-IA would cost more.
    assert found(run(bill(dynamodb(100))), DDB) == []


def test_dynamodb_free_tier_lowers_the_saving_never_raises_it() -> None:
    """Standard storage has 25 free GB-months and Standard-IA none: the after-cost prices
    every GB-month at the table's highest daily rate, so free days only lower the saving."""
    lines = bill(dynamodb())
    for day in (date(2026, 9, 1), date(2026, 9, 2), date(2026, 9, 3)):
        lines = on_day(lines, day, "TimedStorage-ByteHrs", cost=0.0)
    c = one(run(lines), DDB)
    # Without the free days: now 500 + 187.50 + 187.50 = 875; after 500 x 0.401 + 375 x 1.26
    # = 673; saving 202. The free days lower the cost now only.
    assert one(run(bill(dynamodb())), DDB).savings == pytest.approx(202.0, abs=0.01)
    assert c.savings == pytest.approx(202.0 - 3 * 500 / 30, abs=0.01)
    # Capacity used only inside the free tier: its price is not on the bill.
    free = bill(dynamodb(1000, writes=0, reads=0),
                ddb("wcu", "WriteCapacityUnit-Hrs", "WriteCapacityUnit-Hrs", 0.0, 600))  # fmt: skip
    assert found(run(free), DDB) == []


def reserved(t: pa.Table, usage_type: str, arn: str) -> pa.Table:
    """Mark the lines of this usage type and resource as covered by DynamoDB reserved
    capacity, as CUR 2.0 shows it: DiscountedUsage with the reservation's ARN and its
    effective cost."""
    hit = [
        u == usage_type and r == arn
        for u, r in zip(t["line_item_usage_type"].to_pylist(),
                        t["line_item_resource_id"].to_pylist(), strict=True)
    ]  # fmt: skip
    kinds = t["line_item_line_item_type"].to_pylist()
    costs = t["line_item_unblended_cost"].to_pylist()
    i = t.schema.get_field_index("line_item_line_item_type")
    t = t.set_column(
        i,
        "line_item_line_item_type",
        pa.array(["DiscountedUsage" if h else k for h, k in zip(hit, kinds, strict=True)]),
    )
    rc = f"arn:aws:dynamodb:us-east-1:{PROD[0]}:reserved-capacity/rc-0123456789"
    t = t.append_column("reservation_reservation_a_r_n",
                        pa.array([rc if h else None for h in hit], pa.string()))  # fmt: skip
    return t.append_column(
        "reservation_effective_cost",
        pa.array([c * 0.5 if h else None for h, c in zip(hit, costs, strict=True)], pa.float64()),
    )


def test_dynamodb_already_standard_ia_reserved_or_unattributed_is_left_alone() -> None:
    ia = [ddb("ia-gb", "IA-TimedStorage-ByteHrs", "GB-Mo", 0.10, 2000 * GB_MONTH),
          ddb("ia-w", "IA-WriteRequestUnits", "WriteRequestUnits", 7.8e-7, 1e6)]  # fmt: skip
    assert found(run(bill(ia)), DDB) == []
    # Reserved capacity in the account and Region (on another table) stops applying to
    # Standard-IA tables: fail closed for every table there.
    other = f"arn:aws:dynamodb:us-east-1:{PROD[0]}:table/ledger"
    capacity = ddb("wcu", "WriteCapacityUnit-Hrs", "WriteCapacityUnit-Hrs", 0.00065, 2400, other)
    plain = bill(dynamodb(), capacity)
    assert {c.resource.resource_id for c in found(run(plain), DDB)} == {TABLE}
    covered = billed(resource_rows(reserved(table(dynamodb(), capacity),
                                            "WriteCapacityUnit-Hrs", other)), None)  # fmt: skip
    assert any(x.covered_cost > 0 for x in covered)
    assert found(run(covered), DDB) == []
    # No read or write line names the table: its request cost is unknown.
    assert found(run(bill(dynamodb(writes=0, reads=0))), DDB) == []
    # Storage billed on fewer than 28 days, or deleted on 25 Sep.
    assert found(run(since(bill(dynamodb()), date(2026, 9, 10))), DDB) == []
    assert found(run(until(bill(dynamodb()), date(2026, 9, 25)) + bill(streams())), DDB) == []
    # Created on 2 Sep: 29 days billed, but a month's reads and writes are not shown yet.
    assert found(run(since(bill(dynamodb()), date(2026, 9, 2))), DDB) == []
    assert one(run(since(bill(dynamodb()), date(2026, 9, 1))), DDB).confidence == "high"
    # Billed on 1 Sep and every day from 4 Sep (28 days): the last unbroken run starts after
    # the window's first day, so a month of use is not shown (review of #235: N5, R17-2).
    gap = [x for x in bill(dynamodb()) if x.day.day == 1 or x.day.day > 3]
    assert len({x.day for x in gap}) == 28
    assert found(run(gap), DDB) == []
    # Changed to Standard-IA on 30 Sep: its Standard lines still cover the window, but an
    # IA- line shows it is in Standard-IA already (N5, R17-1).
    switched = bill(dynamodb()) + [
        x for x in bill(ddb("ia-gb", "IA-TimedStorage-ByteHrs", "GB-Mo", 0.10, 2000 * GB_MONTH))
        if x.day == date(2026, 9, 30)
    ]  # fmt: skip
    assert found(run(switched), DDB) == []


def test_dynamodb_charges_that_cost_more_in_standard_ia_leave_the_table_alone() -> None:
    """Review of #235, B1 (probe P3). AmazonDynamoDB Price List 20261210175451 (us-east-1):
    vector search 0.002 a GB, 0.0025 in Standard-IA (up to 1.27 times in ap-east-1); vector
    writes 0.52 and 0.65; bulk puts 1.25 times. A table with USD 500 of storage, 375 of reads
    and writes and 1,000 of vector search would save 202 a month on paper and lose 48: the
    rule prices none of these, so any of them leaves the table alone."""
    vectors = ddb("vs", "VectorSearch", "GB", 0.002, 500_000 / 30)
    assert found(run(bill(dynamodb(), vectors)), DDB) == []
    others = [
        ("VectorWriteRequest", "Requests", 5.2e-7),
        ("StandardBulkPut-Bytes", "GB", 0.10),
        ("AcceleratedBulkPut-Bytes", "GB", 0.15),
        ("VectorStandardBulkPut-Bytes", "GB", 0.10),
        ("DataTransfer-Out-Bytes", "GB", 0.09),  # not in the DynamoDB Price List
        ("NewFeature-Units", "Units", 0.01),  # a usage type AWS adds later
    ]
    for kind, unit, rate in others:
        one_day = [x for x in bill(ddb("x", kind, unit, rate, 100.0))
                   if x.day == date(2026, 9, 14)]  # fmt: skip
        assert found(run(bill(dynamodb()) + one_day), DDB) == [], kind
    # Charges with no Standard-IA price of their own (no IA- twin in the Price List) cost the
    # same in both classes: the saving is unchanged.
    same = [
        ddb("pitr", "TimedPITRStorage-ByteHrs", "GB-Mo", 0.20, 2000 * GB_MONTH),
        ddb("backup", "TimedBackupStorage-ByteHrs", "GB-Mo", 0.10, 500 * GB_MONTH),
        ddb("streams", "Streams-Requests", "Requests", 2e-7, 1e6),
        ddb("cdc", "ChangeDataCaptureUnits-Kinesis", "Units", 1e-7, 1e6),
        ddb("export", "ExportDataSize-Bytes", "GB", 0.10, 1.0),
    ]
    c = one(run(bill(dynamodb(), same)), DDB)
    assert c.savings == pytest.approx(202.0, abs=0.01)
    assert c.cost_now == pytest.approx(875.0, abs=0.01)  # storage, reads and writes only
    # The recorded offer: the same-price types have no IA- twin; every type that has one and
    # is in the known list is one the rule prices (storage, reads and writes).
    kinds = set(PRICES["dynamodb_usage_types"])
    assert kinds >= services.DYNAMODB_SAME_IN_BOTH
    assert not {f"IA-{k}" for k in services.DYNAMODB_SAME_IN_BOTH} & kinds
    twins = {k for k in kinds if f"IA-{k}" in kinds}
    assert twins & services.DYNAMODB_KNOWN == {
        "TimedStorage-ByteHrs",
        *services.DYNAMODB_THROUGHPUT,
    }
    assert {"VectorSearch", "VectorWriteRequest", "StandardBulkPut-Bytes"} <= twins
    assert not any(k.startswith(("IA-", "Vector", "Global-")) for k in services.DYNAMODB_KNOWN)


def test_dynamodb_across_accounts_and_regions() -> None:
    dev_arn = f"arn:aws:dynamodb:eu-west-1:{DEV[0]}:table/{TABLE}"
    # The same table name in another account and Region is another table, at its own rates
    # (eu-west-1: 0.283 a GB-month, 0.7075 per million writes).
    dev = [
        ddb("d-gb", "TimedStorage-ByteHrs", "GB-Mo", 0.283, 1000 * GB_MONTH, dev_arn, DEV,
            "eu-west-1"),
        ddb("d-w", "WriteRequestUnits", "WriteRequestUnits", 7.075e-7, 1e6, dev_arn, DEV,
            "eu-west-1"),
    ]  # fmt: skip
    by_place = {(c.resource.account_id, c.resource.region_id): c
                for c in found(run(bill(dynamodb(), dev)), DDB)}  # fmt: skip
    assert set(by_place) == {(PROD[0], "us-east-1"), (DEV[0], "eu-west-1")}
    d = by_place[(DEV[0], "eu-west-1")]
    assert d.cost_now == pytest.approx(283 + 21.225, abs=0.01)
    assert d.cost_after == pytest.approx(283 * 0.401 + 21.225 * 1.26, abs=0.01)


# --- R19_idle_kinesis_stream --------------------------------------------------------------


def test_idle_kinesis_stream() -> None:
    c = one(run(bill(streams(), tags={"env": "prod"})), KDS)
    assert (c.resource.resource_type, c.resource.resource_id) == ("kinesis_stream", STREAM)
    assert c.resource.arn == STREAM_ARN
    # Four shards x 0.015 an hour, every hour of a month.
    assert c.savings == pytest.approx(4 * 0.015 * HOURS_PER_MONTH, abs=0.01)
    assert c.confidence == "high"
    e = evidence(c)
    assert (e["dataWritten"], e["shards"], e["streamMode"]) == (0, 4, "PROVISIONED")
    assert c.fix["steps"] == [
        f"aws kinesis describe-stream-summary --stream-name {STREAM} --region us-east-1 "
        f"> {STREAM}.json",
        f"aws kinesis delete-stream --stream-name {STREAM} --region us-east-1",
    ]
    assert c.fix["rollback"] == [
        f"aws kinesis create-stream --stream-name {STREAM} --shard-count 4 --region us-east-1"
    ]
    assert {f["factor"]: f["points"] for f in c.risk_factors} == {
        "production": 25,
        "rare_jobs_may_use_it": 10,
    }


def test_idle_kinesis_stream_extended_retention_and_on_demand() -> None:
    extended = [*streams(), kinesis("idle-ext", "Extended-ShardHour", "ShardHour", 0.02, 96)]
    c = one(run(bill(extended)), KDS)
    assert c.savings == pytest.approx(4 * (0.015 + 0.02) * HOURS_PER_MONTH, abs=0.01)
    on_demand = [*streams()[1:], kinesis("od", "OnDemand-StreamHour", "StreamHr", 0.04, 24),
                 *busy_on_demand()]  # fmt: skip
    c = one(run(bill(on_demand)), KDS)
    assert c.savings == pytest.approx(0.04 * HOURS_PER_MONTH, abs=0.01)
    assert evidence(c)["streamMode"] == "ON_DEMAND"
    assert c.fix["rollback"] == [
        f"aws kinesis create-stream --stream-name {STREAM} --stream-mode-details "
        "StreamMode=ON_DEMAND --region us-east-1"
    ]


def test_kinesis_stream_written_to_or_unattributed_is_left_alone() -> None:
    # 1,000 PUT payload units on one day in 30: it is used.
    puts = [x for x in bill(kinesis("p", "PutRequestPayloadUnits", "PutRequest", 1.4e-8, 1000))
            if x.day == date(2026, 9, 14)]  # fmt: skip
    assert found(run(bill(streams()) + puts), KDS) == []
    on_demand = [*streams()[1:], kinesis("od", "OnDemand-StreamHour", "StreamHr", 0.04, 24),
                 kinesis("od-in", "OnDemand-BilledIncomingBytes", "GB", 0.08, 0.5)]  # fmt: skip
    assert found(run(bill(on_demand)), KDS) == []
    # No write line names any stream on the bill: idle cannot be told (fail closed).
    assert found(run(bill(streams()[:2])), KDS) == []
    # Deleted on 25 Sep.
    assert (
        found(run(until(bill(streams()[:1]), date(2026, 9, 25)) + bill(streams()[1:])), KDS) == []
    )


def test_kinesis_writes_must_be_named_for_the_streams_own_mode() -> None:
    """Review of #235, B3 (probe P1). Ingestion drops lines without a resource ID, and CUR
    leaves it blank for usage "such as data transfers and API requests": a stream's PUTs may
    be billed unnamed. An on-demand stream's named data-in lines say nothing about PUT units,
    so a shard-hour stream needs a PUT line naming a stream in its account and Region, and a
    stream-hour stream a data-in line."""
    lines = bill(
        kinesis("idle-shards", "Storage-ShardHour", "ShardHour", 0.015, 96),
        kinesis("puts-blank", "PutRequestPayloadUnits", "PutRequest", 1.4e-8, 5e6, ""),
        busy_on_demand(),
    )
    assert not any(x.usage_type.endswith("PutRequestPayloadUnits") for x in lines)  # dropped
    assert found(run(lines), KDS) == []
    # PUTs named in another account, or another Region: still unknown here.
    for account, region in ((DEV, "us-east-1"), (PROD, "eu-west-1")):
        arn = f"arn:aws:kinesis:{region}:{account[0]}:stream/other"
        elsewhere = bill(kinesis("o-sh", "Storage-ShardHour", "ShardHour", 0.015, 24, arn,
                                 account, region),
                         kinesis("o-put", "PutRequestPayloadUnits", "PutRequest", 1.4e-8, 1e6,
                                 arn, account, region))  # fmt: skip
        assert found(run(lines + elsewhere), KDS) == []
    # Named in its own account and Region (the busy provisioned stream): idle is known.
    assert [c.resource.resource_id for c in found(run(bill(streams())), KDS)] == [STREAM]
    # An idle on-demand stream next to busy provisioned ones only: data in is never named.
    od_idle = [*streams()[1:], kinesis("od", "OnDemand-StreamHour", "StreamHr", 0.04, 24)]
    assert found(run(bill(od_idle)), KDS) == []
    assert one(run(bill(od_idle, busy_on_demand())), KDS).resource.resource_id == STREAM


def test_kinesis_stream_that_switched_mode_needs_both_writes_named() -> None:
    """Review of #235, round 2: N3 (mutant B3-4). The stream ran with 4 shards to 15 Sep and
    on demand from 16 Sep: its writes were PUT payload units, then data in. The bill names
    streams for PUT payload units here (the busy stream) but not for data in, so no data in
    cannot be told from data in the bill did not name: nothing. With data in named too (a
    busy on-demand stream), it is found: (4 x 0.015 x 24 x 15 + 0.04 x 24 x 15) / 720 hours
    = 0.05 an hour, 36.50 a month."""
    shards = [x for x in bill(streams()) if x.resource_id != STREAM_ARN or x.day.day <= 15]
    od = [x for x in bill(kinesis("idle-od", "OnDemand-StreamHour", "StreamHr", 0.04, 24))
          if x.day.day > 15]  # fmt: skip
    assert found(run(shards + od), KDS) == []
    c = one(run(shards + od + bill(busy_on_demand())), KDS)
    assert c.savings == pytest.approx(36.5, abs=1e-6)
    assert c.current_config["streamMode"] == "ON_DEMAND"


def test_kinesis_long_term_retention_or_advantage_mode_is_left_alone() -> None:
    kept = [*streams(), kinesis("ltr", "LongTermRetention-ByteHrs", "GB-Mo", 0.023, 1.0)]
    assert found(run(bill(kept)), KDS) == []
    # On-demand Advantage bills the account a minimum: deleting a stream may not lower it.
    advantage = [*streams(), kinesis("adv", "Advantage-BilledIncomingBytes", "GB", 0.032, 1.0,
                                     BUSY_STREAM)]  # fmt: skip
    assert found(run(bill(advantage)), KDS) == []


def test_kinesis_threshold_partial_month_and_accounts() -> None:
    # One shard at 0.00138 an hour saves 1.007 a month; at 0.00136, 0.993.
    small = one(run(bill(streams(1, 0.00138))), KDS)
    assert small.savings == pytest.approx(1.0074, abs=0.001)
    assert small.current_config["hourlyUsd"] == pytest.approx(0.00138, abs=1e-9)  # not 0.0014
    assert found(run(bill(streams(1, 0.00136))), KDS) == []
    # Created on 2 Sep or 21 Sep: 30 days without a write are not shown yet.
    for first in (date(2026, 9, 2), date(2026, 9, 21)):
        assert found(run(since(bill(streams()), first)), KDS) == []
    # Billed on the window's first day and the last ten (deleted and made again under the
    # same name, or bills missing): ten days old, not idle for 30 (review of #235: S3, P5).
    gaps = [x for x in bill(streams()) if x.day.day == 1 or x.day.day > 20]
    assert found(run(gaps), KDS) == []
    # The same stream name written to in another account does not make this one used.
    dev = kinesis(
        "dev-puts",
        "PutRequestPayloadUnits",
        "PutRequest",
        1.4e-8,
        5e6,
        f"arn:aws:kinesis:eu-west-1:{DEV[0]}:stream/{STREAM}",
        DEV,
        "eu-west-1",
    )
    assert [c.resource.account_id for c in found(run(bill(streams(), dev)), KDS)] == [PROD[0]]


# --- R20_idle_client_vpn ------------------------------------------------------------------


def test_idle_client_vpn_endpoint() -> None:
    c = one(run(bill(vpn_endpoints())), CVPN_RULE)
    assert (c.resource.resource_type, c.resource.resource_id) == ("client_vpn_endpoint", CVPN)
    # Two subnet associations x 0.10 an hour, every hour of a month.
    assert c.savings == pytest.approx(2 * 0.10 * HOURS_PER_MONTH, abs=0.01)
    assert c.confidence == "high"
    e = evidence(c)
    assert (e["connectionHours"], e["subnetAssociations"]) == (0, 2)
    assert c.fix["steps"] == [
        f"aws ec2 describe-client-vpn-target-networks --client-vpn-endpoint-id {CVPN} "
        f"--region us-east-1 > {CVPN}.json",
        f"aws ec2 disassociate-client-vpn-target-network --client-vpn-endpoint-id {CVPN} "
        "--association-id '<association-id>' --region us-east-1",
    ]
    assert c.fix["rollback"] == [
        f"aws ec2 associate-client-vpn-target-network --client-vpn-endpoint-id {CVPN} "
        "--subnet-id '<subnet-id>' --region us-east-1"
    ]
    assert {f["factor"] for f in c.risk_factors} == {"emergency_access_stops"}
    assert "routes_removed_with_subnet" in c.confidence_notes


def test_client_vpn_with_any_connection_or_none_attributed_is_left_alone() -> None:
    one_hour = [x for x in bill(vpn("c", "ClientVPN-ConnectionHours", 0.05, 1, CVPN))
                if x.day == date(2026, 9, 3)]  # fmt: skip
    assert found(run(bill(vpn_endpoints()) + one_hour), CVPN_RULE) == []
    assert found(run(bill(vpn_endpoints()[:2])), CVPN_RULE) == []  # no connection attributed
    gone = until(bill(vpn_endpoints()[:1]), date(2026, 9, 25)) + bill(vpn_endpoints()[1:])
    assert found(run(gone), CVPN_RULE) == []


def test_client_vpn_threshold_partial_month_and_accounts() -> None:
    small = one(run(bill(vpn_endpoints(1, 0.00138))), CVPN_RULE)
    assert small.savings == pytest.approx(1.0074, abs=0.001)
    assert small.current_config["hourlyUsd"] == pytest.approx(0.00138, abs=1e-9)
    assert found(run(bill(vpn_endpoints(1, 0.00136))), CVPN_RULE) == []
    # Created on 2 Sep or 21 Sep: 30 days without a connection are not shown yet.
    for first in (date(2026, 9, 2), date(2026, 9, 21)):
        assert found(run(since(bill(vpn_endpoints(3)), first)), CVPN_RULE) == []
    # Billed on the window's first day and the last ten: no connection was possible in the
    # gap, so 30 days without one are not shown (the last unbroken run, as R10 and R15).
    gaps = [x for x in bill(vpn_endpoints(3)) if x.day.day == 1 or x.day.day > 20]
    assert found(run(gaps), CVPN_RULE) == []
    # The same endpoint ID in another account and Region is another endpoint.
    same_id = f"arn:aws:ec2:eu-west-2:{DEV[0]}:client-vpn-endpoint/{CVPN}"
    dev = [
        vpn("dev-ep", "ClientVPN-EndpointHours", 0.10, 24, same_id, DEV, "eu-west-2"),
        vpn("dev-conn", "ClientVPN-ConnectionHours", 0.05, 4, same_id, DEV, "eu-west-2"),
    ]
    assert [c.resource.account_id for c in found(run(bill(vpn_endpoints(), dev)), CVPN_RULE)] == [
        PROD[0]
    ]


# --- R22_unused_capacity_reservation -------------------------------------------------------


def test_unused_capacity_reservation() -> None:
    c = one(run(bill(odcr(), tags={"env": "prod"})), ODCR)
    assert (c.resource.resource_type, c.resource.resource_id) == ("capacity_reservation", CR)
    assert c.resource.arn == CR_ARN
    # Two m5.large x 0.096 an hour, every hour of a month.
    assert c.savings == pytest.approx(2 * 0.096 * HOURS_PER_MONTH, abs=0.01)
    assert c.confidence == "high" and "end_date_not_on_bill" in c.confidence_notes
    e = evidence(c)
    assert (e["instanceType"], e["reservedInstances"], e["usedHours"]) == ("m5.large", 2, 0)
    # The bill does not show a commitment: the fix checks it first and stops while one runs.
    # AWS: "Cancellation is irreversible."
    assert e["capacityCommitment"] == "unknown"
    assert c.reversibility == "irreversible"
    assert c.fix["steps"] == [
        f"aws ec2 describe-capacity-reservations --capacity-reservation-ids {CR} "
        f"--region us-east-1 > {CR}.json",
        f"aws ec2 describe-capacity-reservations --capacity-reservation-ids {CR} --query "
        "'CapacityReservations[0].[State,ReservationType,CommitmentInfo.CommitmentEndDate]' "
        "--region us-east-1",
        f"aws ec2 cancel-capacity-reservation --capacity-reservation-id {CR} --region us-east-1",
    ]
    assert "50% of the remaining commitment" in c.fix["notes"]
    assert "cannot be undone" in c.fix["notes"]
    assert any("commitment" in step for step in c.console_steps)
    assert c.fix["rollback"][0].startswith(
        "aws ec2 create-capacity-reservation --instance-type m5.large --instance-count 2 "
    )
    assert {f["factor"]: f["points"] for f in c.risk_factors} == {
        "production": 25,
        "capacity_may_not_come_back": 25,
    }


def test_capacity_reservation_used_once_or_not_proven_unused_is_left_alone() -> None:
    lines = bill(odcr())
    # One instance-hour used on 14 Sep: 47 of the 48 reserved hours were unused that day.
    used = on_day(lines, date(2026, 9, 14), "UnusedBox:m5.large", quantity=47.0, cost=47 * 0.096)
    assert found(run(used), ODCR) == []
    # Only the unused hours on the bill: the reserved hours are what proves "all unused".
    assert found(run([x for x in lines if "Reservation:" not in x.usage_type]), ODCR) == []
    # Fully used on 30 Sep: reserved hours and no unused line that day (S4, mutant R22-2).
    used_up = [x for x in lines if not (x.day == date(2026, 9, 30) and "Unused" in x.usage_type)]
    assert found(run(used_up), ODCR) == []
    # Cancelled on 25 Sep, while the bill runs to 30 Sep.
    gone = until(lines, date(2026, 9, 25)) + bill(streams())
    assert max(x.day for x in gone) == date(2026, 9, 30)
    assert found(run(gone), ODCR) == []


def test_capacity_reservation_cancelling_a_block_or_no_status_is_left_alone() -> None:
    """Review of #235, B2 (probe P4). CUR 2.0 capacity reservation columns: status Reserved,
    Cancelling, Used or Unused, type ODCR or "EC2 CapacityBlocks for ML". A future-dated
    reservation cancelled during its commitment bills the same lines as Cancelling until the
    commitment ends; a Capacity Block cannot be cancelled; without the columns (an export
    without capacity reservation data, or rows loaded before migration 0090) nothing shows
    which it is."""
    assert found(run(bill(odcr(status="Cancelling"))), ODCR) == []
    cancelled = [dataclasses.replace(x, capacity_reservation_status="Cancelling")
                 if x.day >= date(2026, 9, 20) else x for x in bill(odcr())]  # fmt: skip
    assert found(run(cancelled), ODCR) == []
    assert found(run(bill(odcr(kind="EC2 CapacityBlocks for ML"))), ODCR) == []
    assert found(run(bill(odcr(status="Used"))), ODCR) == []
    plain = billed(resource_rows(export(odcr())))  # no capacity reservation columns
    assert {(x.capacity_reservation_status, x.capacity_reservation_type) for x in plain} == {
        (None, None)}  # fmt: skip
    assert found(run(plain), ODCR) == []
    one_day = on_day(bill(odcr()), date(2026, 9, 14), "UnusedBox:m5.large",
                     capacity_reservation_type=None)  # fmt: skip
    assert found(run(one_day), ODCR) == []
    assert one(run(bill(odcr())), ODCR).resource.resource_id == CR


def test_capacity_reservation_columns_through_ingestion() -> None:
    """The aggregator keeps each row's statuses and types: sorted and comma-separated, or
    None when a line of the row has none."""
    rows = resource_rows(table(odcr()))
    assert {(r.usage_type, r.capacity_reservation_status, r.capacity_reservation_type)
            for r in rows} == {("Reservation:m5.large", "Reserved", "ODCR"),
                               ("UnusedBox:m5.large", "Unused", "ODCR")}  # fmt: skip
    # Two lines on one row (the reservation cancelled that day): both statuses.
    both = [*odcr(), *odcr(tag="cancel", status="Cancelling")]
    statuses = {r.capacity_reservation_status for r in resource_rows(table(both))}
    assert statuses == {"Cancelling,Reserved", "Cancelling,Unused"}
    # A row one of whose lines has no status: None (unknown), never the other line's.
    half = [*odcr(), *odcr(tag="blank", status="", kind="")]
    blank = [dataclasses.replace(x, capacity_reservation_status="") for x in half[2:]]
    mixed = resource_rows(table([*half[:2], *blank]))
    assert {r.capacity_reservation_status for r in mixed} == {None}
    # Every other line: None.
    other = resource_rows(table(streams()))
    assert {(r.capacity_reservation_status, r.capacity_reservation_type) for r in other} == {
        (None, None)}  # fmt: skip


async def test_ingestion_stores_the_capacity_reservation_columns(
    client: AsyncClient,
    login,  # type: ignore[no-untyped-def]
    owner_sql,
) -> None:
    """Review of #235, B2: ingestion writes each per-resource row's capacity reservation status
    and type to ``cost_resource_daily`` (migration 0090), where the loader reads them; rows
    without them stay null."""
    tenant, connection, _ = await connected(client, login, owner_sql)
    agg = aggregate_export(table(odcr(), streams()))
    manifest = Manifest(key="cloudoptics/metadata/2026-09/m.json", billing_period=date(2026, 9, 1),
                        export_version="v1", data_keys=(), num_rows=None)  # fmt: skip
    loaded = LoadedExport(manifest, files=[], checks=[], rows=agg.finish(),
                          resource_rows=agg.resource_rows(), split_rows=agg.split_rows(),
                          tag_sets=agg.tag_sets, accounts={})  # fmt: skip
    await store_export(tenant, connection, loaded)
    stored = owner_sql(
        "SELECT DISTINCT service_code, usage_type, capacity_reservation_status, "
        "capacity_reservation_type FROM cost_resource_daily WHERE connection_id = %s",
        connection,
    )
    assert {row for row in stored if row[0] == "AmazonEC2"} == {
        ("AmazonEC2", "Reservation:m5.large", "Reserved", "ODCR"),
        ("AmazonEC2", "UnusedBox:m5.large", "Unused", "ODCR"),
    }
    assert {row[2:] for row in stored if row[0] == "AmazonKinesis"} == {(None, None)}


async def test_a_month_loaded_before_the_capacity_reservation_columns_is_reloaded(
    client: AsyncClient,
    login,  # type: ignore[no-untyped-def]
    owner_sql,
    bucket,  # noqa: F811 - fixture
    aws,  # noqa: F811 - fixture
) -> None:
    """Review of #240, N4. A month loaded before migration 0090 has no capacity reservation
    status or type on its rows. Reloading it from an export that carries them stores the
    month again (``reloaded``, not ``unchanged``, though its totals are the same), so R22 can
    read it; a second reload finds nothing new. MAPPING_VERSION is not changed (no CUR
    mapping change 4 to 11 Jan 2027)."""
    aws.clients["ce"] = FakeCostExplorer({})
    tenant, connection, headers = await connected(client, login, owner_sql)
    write_export(generate(SEPT, resources=[*odcr(), *streams()], capacity_reservation=True),
                 bucket / "cloudoptics")  # fmt: skip
    await ingest(client, tenant, connection, headers)
    counted = (
        "SELECT count(capacity_reservation_status), count(capacity_reservation_type) "
        "FROM cost_resource_daily WHERE connection_id = %s"
    )
    [(status, kind)] = owner_sql(counted, connection)
    assert status == kind > 0
    owner_sql("UPDATE cost_resource_daily SET capacity_reservation_status = NULL, "
              "capacity_reservation_type = NULL WHERE connection_id = %s", connection)  # fmt: skip
    body = await reload_bills(client, tenant, connection, headers, "2026-09")
    assert [p["outcome"] for p in body["periods"]] == ["reloaded"]
    assert owner_sql(counted, connection) == [(status, kind)]
    allow_again(owner_sql, connection)
    body = await reload_bills(client, tenant, connection, headers, "2026-09")
    assert [p["outcome"] for p in body["periods"]] == ["unchanged"]


def test_reload_compares_the_capacity_reservation_figures() -> None:
    """Review of #240, N4, without the database: the export's rows with a status and with a
    type are counted, and either count differing from the stored month's reloads it."""
    agg = aggregate_export(table(odcr(), streams()))
    manifest = Manifest(key="cloudoptics/metadata/2026-09/m.json", billing_period=date(2026, 9, 1),
                        export_version="v1", data_keys=(), num_rows=None)  # fmt: skip
    loaded = LoadedExport(manifest, files=[], checks=[], rows=agg.finish(),
                          resource_rows=agg.resource_rows(), split_rows=agg.split_rows(),
                          tag_sets=agg.tag_sets, accounts={})  # fmt: skip
    figures = reload._loaded_figures(loaded)
    ec2 = [r for r in loaded.resource_rows if r.service_code == "AmazonEC2"]
    assert figures.reservation_status_rows == figures.reservation_type_rows == len(ec2) > 0
    assert figures.same_as(figures)
    for change in ({"reservation_status_rows": 0}, {"reservation_type_rows": 0}):
        assert not figures.same_as(dataclasses.replace(figures, **change)), change


def test_capacity_reservation_aws_already_discounts_is_left_alone() -> None:
    # A Savings Plan covers the unused hours: cancelling frees the commitment for other
    # usage, which is not a saving the bill can prove.
    covered = bill(odcr(sp_covered=True))
    assert any(x.covered_cost > 0 for x in covered)
    assert found(run(covered), ODCR) == []
    # A Capacity Block is paid up front: its unused hours bill nothing.
    assert found(run(bill(odcr(rate=0.0))), ODCR) == []
    # Covered on one day only: still a commitment the bill cannot price (N5, mutant R22-1).
    some = on_day(bill(odcr()), date(2026, 9, 14), "UnusedBox:m5.large", covered_cost=1.0)
    assert found(run(some), ODCR) == []


def test_capacity_reservation_status_of_the_reserved_hours_counts_too() -> None:
    """Review of #235, round 2: N3 (mutant B2-c). The statuses of the reserved-hours lines
    count, not only the unused lines': Cancelling, or no status, on the reserved hours alone
    leaves the reservation alone."""
    lines = bill(odcr())
    assert one(run(lines), ODCR).resource.resource_id == CR
    for status in ("Cancelling", "Used", None):
        changed = [dataclasses.replace(x, capacity_reservation_status=status)
                   if "Reservation:" in x.usage_type else x for x in lines]  # fmt: skip
        assert found(run(changed), ODCR) == [], status
    # The type too: a Capacity Block named on the reserved hours only.
    block = [dataclasses.replace(x, capacity_reservation_type="EC2 CapacityBlocks for ML")
             if "Reservation:" in x.usage_type else x for x in lines]  # fmt: skip
    assert found(run(block), ODCR) == []


def test_capacity_reservation_dedicated_threshold_partial_and_accounts() -> None:
    dedicated = one(run(bill(odcr(1, 0.106, "c5.large", dedicated=True))), ODCR)
    assert dedicated.savings == pytest.approx(0.106 * HOURS_PER_MONTH, abs=0.01)
    small = one(run(bill(odcr(1, 0.00138))), ODCR)
    assert small.savings == pytest.approx(1.0074, abs=0.001)
    assert small.current_config["hourlyUsd"] == pytest.approx(0.00138, abs=1e-9)
    assert found(run(bill(odcr(1, 0.00136))), ODCR) == []
    # Made on 2 Sep or 21 Sep: not unused for every hour of the 30 days yet.
    for first in (date(2026, 9, 2), date(2026, 9, 21)):
        assert found(run(since(bill(odcr()), first)), ODCR) == []
    # Billed on the window's first day and the last ten: for a reservation a gap can only be
    # missing bills, so 30 unused days are not shown (review of #235: S3).
    gaps = [x for x in bill(odcr()) if x.day.day == 1 or x.day.day > 20]
    assert found(run(gaps), ODCR) == []
    dev_arn = f"arn:aws:ec2:eu-west-1:{DEV[0]}:capacity-reservation/{CR}"
    lines = bill(odcr(), odcr(4, 0.107, arn=dev_arn, account=DEV, region="eu-west-1", tag="dev"))
    by_place = {(c.resource.account_id, c.resource.region_id): c.savings
                for c in found(run(lines), ODCR)}  # fmt: skip
    assert by_place == pytest.approx(
        {
            (PROD[0], "us-east-1"): 0.192 * HOURS_PER_MONTH,
            (DEV[0], "eu-west-1"): 0.428 * HOURS_PER_MONTH,
        },
        abs=0.01,
    )


async def test_savings_plan_sizing_never_counts_unused_reservations(
    client: AsyncClient,
    login,  # type: ignore[no-untyped-def]
    owner_sql,
) -> None:
    """R8 sizes a Savings Plan from instance hours (``BoxUsage``); unused reservation hours
    (``UnusedBox``) are not in that baseline, so R22's saving is never counted by R8 too."""
    tenant, _, connection = await workspace(client, login, owner_sql)
    day = date(2026, 9, 30)
    cost(owner_sql, tenant, connection, day, 10.0)
    cost(owner_sql, tenant, connection, day, 4.608, usage_type="EUW2-UnusedBox:m5.large")
    cost(owner_sql, tenant, connection, day, 0.0, usage_type="EUW2-Reservation:m5.large")
    async with get_sessionmaker()() as session, session.begin():
        await scope(session, tenant_id=uuid.UUID(tenant["id"]))
        series, last = await commitments.eligible_daily(session, uuid.UUID(connection))
    assert last == day and series == [(day, 10.0)]


# --- R16_lambda_provisioned_idle ----------------------------------------------------------


def test_lambda_provisioned_concurrency_never_used() -> None:
    c = one(run(bill(provisioned(), busy_function(), tags={"env": "prod"})), PC)
    # The resource is the bill's resource ID exactly: the fingerprint carries the ARN.
    assert (c.resource.resource_type, c.resource.resource_id) == ("lambda_function", FN_ARN)
    assert c.resource.arn == FN_ARN and not c.resource.in_inventory
    # 10 x 1 GB x 86,400 s = 864,000 GB-seconds a day x 0.0000041667 = 3.60 a day; a month
    # of 730 hours, as the other rules (review of #235: N3; 30 days would be 1.4% less).
    assert c.savings == pytest.approx(864_000 * 0.0000041667 * HOURS_PER_MONTH / 24, abs=0.01)
    assert c.cost_after == 0.0 and c.confidence == "high" and c.basis == "effective_rate"
    e = evidence(c)
    assert e["provisionedConcurrencyUsd"] == pytest.approx(864_000 * 0.0000041667 * 30, abs=1e-4)
    assert e["provisionedGbSeconds"] == pytest.approx(864_000 * 30)
    assert e["provisionedRequestGbSeconds"] == 0
    assert c.fix["steps"] == [
        f"aws lambda list-provisioned-concurrency-configs --function-name {FN} "
        f"--region us-east-1 > {FN}-provisioned-concurrency.json",
        f"aws lambda delete-provisioned-concurrency-config --function-name {FN} "
        "--qualifier '<qualifier>' --region us-east-1",
    ]
    assert c.fix["rollback"] == [
        f"aws lambda put-provisioned-concurrency-config --function-name {FN} --qualifier "
        "'<qualifier>' --provisioned-concurrent-executions '<count>' --region us-east-1"
    ]
    assert {f["factor"]: f["points"] for f in c.risk_factors} == {
        "production": 25, "cold_starts_return": 10}  # fmt: skip
    # Arm (Graviton) functions bill their own usage types, at their own rate.
    arm = one(run(bill(provisioned(arm=True, rate=0.0000033334), busy_function())), PC)
    assert arm.savings == pytest.approx(864_000 * 0.0000033334 * HOURS_PER_MONTH / 24, abs=0.01)


def test_lambda_no_request_is_believed_only_where_the_bill_names_functions() -> None:
    """Review of #235, B3 (probe P2). Provisioned concurrency billed under an alias and the
    requests it served billed with no resource ID (dropped at ingestion): without a duration
    line that names a function in the account and Region, "served no request" cannot be
    told from "served requests the bill did not name"."""
    alias = f"{FN_ARN}:live"
    lines = bill(provisioned(rid=alias), served(5000.0, rid=""))
    assert not any("GB-Second" in x.usage_type for x in lines)
    assert found(run(lines), PC) == []
    # Duration named in another account, or another Region: still unknown here.
    for account, region in ((DEV, "us-east-1"), (PROD, "eu-west-1")):
        arn = f"arn:aws:lambda:{region}:{account[0]}:function:orders-api"
        assert found(run(lines + bill(busy_function(arn, account=account, region=region))),
                     PC) == []  # fmt: skip
    # Named in its own account and Region, on-demand or provisioned duration: believed.
    assert one(run(lines + bill(busy_function())), PC).resource.resource_id == alias
    other = served(10.0, rid=f"arn:aws:lambda:us-east-1:{PROD[0]}:function:billing:live")
    assert one(run(lines + bill(other)), PC).resource.resource_id == alias


def test_lambda_provisioned_concurrency_that_served_requests_is_m21s() -> None:
    # Any provisioned duration in the window, even on one day: it is used, and right-sizing
    # or scheduling it from metrics is move M21's work.
    one_day = [x for x in bill(served(0.5)) if x.day == date(2026, 9, 14)]
    assert found(run(bill(provisioned()) + one_day), PC) == []
    arm_day = [x for x in bill(served(0.5, arm=True)) if x.day == date(2026, 9, 14)]
    assert found(run(bill(provisioned(arm=True)) + arm_day), PC) == []
    # Requests billed under the unqualified ARN while the concurrency is billed under an
    # alias: the same function, so used.
    alias = f"{FN_ARN}:live"
    assert found(run(bill(provisioned(rid=alias), served(100.0))), PC) == []
    # The same function name in another account or Region is another function.
    other_arn = f"arn:aws:lambda:eu-west-1:{DEV[0]}:function:{FN}"
    other = served(100.0, other_arn, account=DEV, region="eu-west-1")
    lines = bill(provisioned(), other, busy_function())
    assert [c.resource.account_id for c in found(run(lines), PC)] == [PROD[0]]


def test_lambda_provisioned_concurrency_needs_the_whole_window() -> None:
    # Enabled on 2 Sep or 28 Sep: 30 days without a request are not shown yet.
    for first in (date(2026, 9, 2), date(2026, 9, 28)):
        assert found(run(since(bill(provisioned(), busy_function()), first)), PC) == []
    whole = since(bill(provisioned(), busy_function()), date(2026, 9, 1))
    assert one(run(whole), PC).confidence == "high"
    # Billed on the window's first day and the last ten: enabled again on 21 Sep, so 30 days
    # without a request are not shown (the last unbroken run).
    gaps = [x for x in bill(provisioned(), busy_function()) if x.day.day == 1 or x.day.day > 20]
    assert found(run(gaps), PC) == []
    # Removed on 25 Sep while the bill runs to 30 Sep: nothing to do.
    removed = until(bill(provisioned()), date(2026, 9, 25)) + bill(streams(), busy_function())
    assert found(run(removed), PC) == []


def test_lambda_two_idle_aliases_are_two_recommendations() -> None:
    """Provisioned concurrency on two aliases, billed under each alias's ARN (the bill's
    resource ID kept exactly, qualifier included): one recommendation each, with its own
    charge and its own --qualifier. If either alias served a request, the function is left
    alone: provisioned duration under any ID of the function counts for all of them."""
    live, beta = f"{FN_ARN}:live", f"{FN_ARN}:beta"
    lines = bill(provisioned(10, rid=live), provisioned(2, rid=beta), busy_function())
    by_id = {c.resource.resource_id: c for c in found(run(lines), PC)}
    assert set(by_id) == {live, beta}
    assert by_id[live].savings == pytest.approx(5 * by_id[beta].savings, rel=1e-6)
    assert by_id[live].fix["steps"][-1] == (
        f"aws lambda delete-provisioned-concurrency-config --function-name {FN} "
        "--qualifier live --region us-east-1"
    )
    assert by_id[live].fix["rollback"] == [
        f"aws lambda put-provisioned-concurrency-config --function-name {FN} --qualifier live "
        "--provisioned-concurrent-executions '<count>' --region us-east-1"
    ]
    assert f"{FN}:live" in by_id[live].title
    assert by_id[live].resource.id != by_id[beta].resource.id
    assert found(run(lines + bill(served(10.0, rid=beta))), PC) == []


def test_lambda_threshold_and_bill_shapes_it_cannot_read() -> None:
    # 0.0000041667 x 7,945 GB-seconds a day x 730 / 24 = 1.007; 7,880 a day = 0.999.
    busy = busy_function()
    small = one(run(bill(provisioned(1, 7_945 / 86_400), busy)), PC)
    assert small.savings == pytest.approx(1.007, abs=0.001)
    assert found(run(bill(provisioned(1, 7_880 / 86_400), busy)), PC) == []
    # A line whose resource ID is not a Lambda function (fail closed: unattributed). The
    # layer ARN has a 12-digit account, so only its "layer" part keeps it out (N5, R16-1).
    assert found(run(bill(provisioned(rid=""), busy)), PC) == []
    layer = f"arn:aws:lambda:us-east-1:{PROD[0]}:layer:x:1"
    assert found(run(bill(provisioned(rid=layer), busy)), PC) == []
    # Billed by the function's name, as the CUR column page describes: kept as it is.
    named = one(run(bill(provisioned(rid=FN), busy)), PC)
    assert named.resource.resource_id == FN and named.resource.arn is None


def test_lambda_provisioned_concurrency_a_savings_plan_covers() -> None:
    """Compute Savings Plans apply to Lambda: covered provisioned concurrency bills its
    effective (discounted) cost, which is the saving, with a note; R8 nets it."""
    c = one(run(bill(provisioned(sp_covered=True), busy_function())), PC)
    assert "covered_by_savings_plan" in c.confidence_notes
    full = one(run(bill(provisioned(), busy_function())), PC).savings
    assert c.savings < full


async def test_savings_plan_sizing_nets_idle_provisioned_concurrency(
    client: AsyncClient,
    login,  # type: ignore[no-untyped-def]
    owner_sql,
) -> None:
    """R8 counts Lambda provisioned concurrency as Savings Plan eligible ("Compute Savings
    Plans apply to usage across Amazon EC2, AWS Lambda, and AWS Fargate"): an open R16
    saving is taken off its baseline, as R4 to R7's on servers are; R17 is not eligible."""
    tenant, _, _ = await workspace(client, login, owner_sql)
    alias = f"arn:aws:lambda:eu-west-2:{ACCOUNT}:function:{FN}:live"
    open_rec(owner_sql, tenant, PC, alias, 108.0)
    open_rec(owner_sql, tenant, PC, f"{alias}2", 7.0, status="dismissed")
    open_rec(owner_sql, tenant, "R4_idle_ec2", "i-idle", 43.0)
    open_rec(owner_sql, tenant, DDB, TABLE, 500.0)
    async with get_sessionmaker()() as session, session.begin():
        await scope(session, tenant_id=uuid.UUID(tenant["id"]))
        assert await commitments.netted_savings(session, [ACCOUNT]) == pytest.approx(151.0)


# --- every new rule ------------------------------------------------------------------------


def everything() -> list[Line]:
    return [
        *io1(),
        *dynamodb(),
        *streams(),
        *vpn_endpoints(),
        *odcr(),
        provisioned(),
        busy_function(),
    ]


def savings(lines: list[rules.BilledUsage]) -> dict[tuple[str, str], float]:
    return {
        (s.candidate.rule_id, s.candidate.resource.resource_id): round(s.candidate.savings, 4)
        for s in run(lines, [volume()])
        if s.candidate.rule_id in NEW_RULES
    }


def test_credits_refunds_and_discounts_do_not_change_the_savings() -> None:
    base = table(everything())
    expected = savings(billed(resource_rows(base)))
    assert {rule for rule, _ in expected} == set(NEW_RULES)
    rows = base.to_pylist()
    extra = []
    for rid in (VOL, TABLE_ARN, STREAM_ARN, CVPN_ARN, CR_ARN, FN_ARN):
        line = next(r for r in rows if r["line_item_resource_id"] == rid)
        for kind, usd in (("Credit", -40.0), ("Refund", -5.0), ("EdpDiscount", -3.0),
                          ("BundledDiscount", -1.0)):  # fmt: skip
            extra.append(line | {
                "identity_line_item_id": f"{kind}-{rid}",
                "line_item_line_item_type": kind,
                "line_item_unblended_cost": usd,
                "line_item_net_unblended_cost": usd,
                "line_item_usage_amount": 0.0,
            })  # fmt: skip
    restated = table(everything(), restate=True)  # adds AWS's own refund line
    adjusted = pa.Table.from_pylist(restated.to_pylist() + extra, schema=base.schema)
    assert savings(billed(resource_rows(adjusted))) == expected


def test_missing_optional_columns_change_nothing() -> None:
    full = table(everything())
    expected = savings(billed(resource_rows(full)))
    assert {rule for rule, _ in expected} == set(NEW_RULES)
    trimmed = full.drop_columns([c for c in OPTIONAL if c in full.column_names])
    assert savings(billed(resource_rows(trimmed))) == expected


def test_the_new_rules_respect_the_ignore_tag_and_switches() -> None:
    assert savings(bill(everything(), tags={"cloudoptics:ignore": "1"})) == {
        (IO1, VOL): pytest.approx(622.5, abs=0.02)  # the scanned volume's own tags (env=dev)
    }
    ctx = rules.Context(now=NOW, prices=prices("us-east-1"))
    ctx.settings = RuleSettings(disabled_rules=frozenset(NEW_RULES))
    assert [s for s in run(bill(everything()), [volume()], ctx)
            if s.candidate.rule_id in NEW_RULES] == []  # fmt: skip


# --- verification: done only when the charge stopped ---------------------------------------


def test_the_bill_shows_whether_each_fix_was_made() -> None:
    """Review of #235: as for the first set, a rule that stops finding a resource is not
    proof of a fix (busier, newer than the window, a status the rule cannot read). Done only
    when the bill of the newest complete day no longer shows the charge the rule found; while
    it shows it, the row expires (and opens again if the rule finds it again)."""
    assert {
        "R10_idle_nat", "R15_idle_vpc_endpoint", "R3b_rds_piops_gp3", "R14_s3_ia_reads",
        "R14_s3_int_frequent", "R6b_extended_support",  # R6b: OWN-CHECKS
        *NEW_RULES} == verification.BILLED_RULES  # fmt: skip
    cases: dict[str, tuple[str, list[dict[str, float]], list[dict[str, float]]]] = {
        IO1: ("ebs_gp3_billed",
              [{"EBS:VolumeUsage.gp3": 16.0}],
              [{"EBS:VolumeP-IOPS.piops": 333.0, "EBS:VolumeUsage.piops": 16.0}, {},
               {"EBS:VolumeUsage.gp3": 16.0, "EBS:VolumeP-IOPS.piops": 1.0}]),
        DDB: ("dynamodb_ia_billed",
              [{"IA-TimedStorage-ByteHrs": 66.0, "IA-ReadRequestUnits": 1e6}],
              [{"TimedStorage-ByteHrs": 66.0}, {},
               {"TimedStorage-ByteHrs": 1.0, "IA-TimedStorage-ByteHrs": 66.0}]),
        KDS: ("kinesis_stream_not_billed",
              [{}],
              [{"Storage-ShardHour": 96.0}, {"Extended-ShardHour": 96.0},
               {"OnDemand-StreamHour": 24.0}]),
        CVPN_RULE: ("client_vpn_not_billed",
                    [{}],
                    [{"ClientVPN-EndpointHours": 48.0}]),
        ODCR: ("capacity_reservation_not_billed",
               [{}],
               [{"UnusedBox:m5.large": 48.0, "Reservation:m5.large": 48.0},
                {"Reservation:m5.large": 48.0}, {"UnusedDed:c5.large": 24.0}]),
        PC: ("provisioned_concurrency_not_billed",
             [{}, {"Lambda-GB-Second": 100.0}],
             [{"Lambda-Provisioned-Concurrency": 864_000.0},
              {"Lambda-Provisioned-Concurrency-ARM": 1.0}]),
    }  # fmt: skip
    for rule_id, (code, done, billed_still) in cases.items():
        for bill_now in done:
            assert outcome(billed_item(rule_id, bill_now)) == ("implemented", code, "verified")
        for bill_now in billed_still:
            assert outcome(billed_item(rule_id, bill_now)) == EXPIRED, (rule_id, bill_now)
        assert outcome(billed_item(rule_id, None)) == EXPIRED  # no bill: unknown
        assert code in verification.SAID


def test_the_saving_is_per_hour_billed_for_a_resource_billed_28_or_29_days() -> None:
    """Review of #235, round 2: N3 (mutant ALL-1). Billed every day from the window's first
    day to 28 or 29 Sep, and not since (still billed within two days of 30 Sep, the bill's
    newest day): the hourly charge is the cost over the hours billed, so the saving is the
    same as for a resource billed all 30 days, not 28/30 or 29/30 of it."""
    cases = (
        (KDS, STREAM_ARN, bill(streams()), 4 * 0.015 * HOURS_PER_MONTH),
        (CVPN_RULE, CVPN_ARN, bill(vpn_endpoints()), 2 * 0.10 * HOURS_PER_MONTH),
        (ODCR, CR_ARN, bill(odcr(), streams()), 2 * 0.096 * HOURS_PER_MONTH),
        (PC, FN_ARN, bill(provisioned(), busy_function()),
         864_000 * 0.0000041667 / 24 * HOURS_PER_MONTH),
    )  # fmt: skip
    for rule_id, rid, lines, monthly in cases:
        whole = one(run(lines), rule_id).savings
        assert whole == pytest.approx(monthly, abs=1e-4), rule_id
        for last in (28, 29):
            short = [x for x in lines if x.resource_id != rid or x.day.day <= last]
            c = one(run(short), rule_id)
            assert c.savings == pytest.approx(whole, rel=1e-9), (rule_id, last)
            assert evidence(c)["billedDays"] == last, (rule_id, last)


# What each check of the second set reads on the bill as the fix (stopped) and as the charge
# still billed (round 2: B1).
STOPPED_AND_BILLED: dict[str, tuple[str, dict[str, float], dict[str, float]]] = {
    IO1: ("ebs_gp3_billed", {"EBS:VolumeUsage.gp3": 16.0},
          {"EBS:VolumeP-IOPS.piops": 333.0, "EBS:VolumeUsage.piops": 16.0}),
    DDB: ("dynamodb_ia_billed", {"IA-TimedStorage-ByteHrs": 66.0},
          {"TimedStorage-ByteHrs": 66.0}),
    KDS: ("kinesis_stream_not_billed", {}, {"Storage-ShardHour": 96.0}),
    CVPN_RULE: ("client_vpn_not_billed", {}, {"ClientVPN-EndpointHours": 48.0}),
    ODCR: ("capacity_reservation_not_billed", {},
           {"Reservation:m5.large": 48.0, "UnusedBox:m5.large": 48.0}),
    PC: ("provisioned_concurrency_not_billed", {}, {"Lambda-Provisioned-Concurrency": 864_000.0}),
}  # fmt: skip


@pytest.mark.parametrize("rule_id", NEW_RULES)
def test_a_missing_or_partial_bill_day_is_not_a_stop(rule_id: str) -> None:
    """Review of #235, round 2: B1, #224's rule for every check of the second set. "The
    charge is gone" needs both of the account's two newest complete days known (it has bill
    lines in the row's Region that day) with the charge absent on each, and no charge on the
    newest day, still filling. Probe Q11: no bill lines in the Region on the complete day, or
    on the day before, is a late bill, not a stop. A charge gone on one complete day only may
    be a late line: wait for the second day."""
    code, stopped, still = STOPPED_AND_BILLED[rule_id]
    done = ("implemented", code, "verified")
    assert outcome(billed_item(rule_id, stopped)) == done
    assert outcome(billed_item(rule_id, stopped, known=(True, False, True))) == EXPIRED
    assert outcome(billed_item(rule_id, stopped, known=(False, True, True))) == EXPIRED
    assert outcome(billed_item(rule_id, None)) == EXPIRED  # no bill at all
    # The newest day, still filling: no lines yet says nothing; the charge there says it
    # still runs.
    assert outcome(billed_item(rule_id, stopped, known=(True, True, False))) == done
    assert outcome(billed_item(rule_id, stopped, filling=still)) == EXPIRED
    # Gone on one complete day only, billed on the other.
    assert outcome(billed_item(rule_id, stopped, previous=still)) == EXPIRED
    assert outcome(billed_item(rule_id, still, previous=stopped)) == EXPIRED


# --- from the database to the API ---------------------------------------------------------

INSERT = (
    "INSERT INTO cost_resource_daily (tenant_id, connection_id, provider, usage_date, "
    "billing_period, provider_account_id, service_code, region_id, usage_type, resource_id, "
    "effective_cost_usd, usage_quantity, sp_effective_usd, ri_effective_usd, "
    "capacity_reservation_status, capacity_reservation_type) VALUES (%s, %s, "
    "'aws', %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)"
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
    # A reserved-capacity table in eu-west-1 (ri_effective_usd) and a reservation a Savings
    # Plan covers (sp_effective_usd): the loader must read both columns to leave them alone.
    eu_table = f"arn:aws:dynamodb:eu-west-1:{PROD[0]}:table/{TABLE}"
    eu = [
        ddb("eu-gb", "TimedStorage-ByteHrs", "GB-Mo", 0.283, 2000 * GB_MONTH, eu_table,
            region="eu-west-1"),
        ddb("eu-wcu", "WriteCapacityUnit-Hrs", "WriteCapacityUnit-Hrs", 0.000735, 240,
            eu_table, region="eu-west-1"),
    ]  # fmt: skip
    covered_cr = f"arn:aws:ec2:us-east-1:{PROD[0]}:capacity-reservation/cr-0covered000000001"
    # A table with vector search (25% more in Standard-IA): the loader must read the line,
    # which is billed to the table, for R17 to leave the table alone (review of #235: B1).
    ledger = f"arn:aws:dynamodb:us-east-1:{PROD[0]}:table/ledger"
    vectors = [*dynamodb(arn=ledger, tag="ledger"),
               ddb("ledger-vs", "VectorSearch", "GB", 0.002, 1000.0, ledger)]  # fmt: skip
    t = reserved(table(everything(), eu, vectors,
                       odcr(arn=covered_cr, tag="sp", sp_covered=True)),
                 "EU-WriteCapacityUnit-Hrs", eu_table)  # fmt: skip
    rows = resource_rows(t)
    assert any(x.ri_effective > 0 for x in rows) and any(x.sp_effective > 0 for x in rows)
    assert {x.capacity_reservation_status for x in rows if x.resource_id == CR_ARN} == {
        "Reserved", "Unused"}  # fmt: skip
    decoys = [
        ("AmazonDynamoDB", "TimedBackupStorage-ByteHrs", "orders-backup"),  # not a table
        ("AmazonCloudWatch", "TimedStorage-ByteHrs", "/aws/lambda/x"),
        ("AmazonKinesis", "EnhancedFanoutHour", f"{STREAM_ARN}/consumer/app:1"),
        ("AmazonEC2", "BoxUsage:m5.large", "i-0123456789abcdef0"),
        ("AmazonEC2", "EBS:VolumeUsage.gp3", "vol-0gp3000000000001"),
        ("AWSLambda", "Request", FN_ARN),
        ("AWSLambda", "Lambda-Storage-GB-Second", FN_ARN),
    ]
    for x in rows:
        owner_sql(INSERT, tenant, connection, x.usage_date, x.usage_date.replace(day=1),
                  x.account_id, x.service_code, x.region_id, x.usage_type, x.resource_id,
                  x.effective_cost, x.usage_quantity, x.sp_effective, x.ri_effective,
                  x.capacity_reservation_status, x.capacity_reservation_type)  # fmt: skip
    for service, usage_type, rid in decoys:
        owner_sql(INSERT, tenant, connection, date(2026, 9, 30), date(2026, 9, 1), PROD[0],
                  service, "us-east-1", usage_type, rid, 5, 100, 0, 0, None, None)  # fmt: skip

    async with get_sessionmaker()() as session, session.begin():
        await scope(session, tenant_id=uuid.UUID(tenant))
        loaded_lines = await billing.load_billing(session)
    assert len(loaded_lines) == len(rows)  # every line of the bill, none of the decoys
    assert sorted((x.day, x.usage_type, x.resource_id, x.covered_cost,
                   x.capacity_reservation_status or "", x.capacity_reservation_type or "")
                  for x in loaded_lines) == (
        sorted((x.usage_date, x.usage_type, x.resource_id, float(x.sp_effective + x.ri_effective),
                x.capacity_reservation_status or "", x.capacity_reservation_type or "")
               for x in rows)
    )  # fmt: skip
    assert any(x.usage_type == "VectorSearch" for x in loaded_lines)

    await engine.run_analysis(uuid.UUID(tenant), now=NOW)
    base = f"/v1/tenants/{tenant}/recommendations"
    every = (await client.get(base, params={"alternatives": True}, headers=headers)).json()
    # R3c needs a scan that shows Multi-Attach off: from the bill alone, nothing.
    assert sorted((r["ruleId"], r["resourceId"]) for r in every) == sorted(
        [(DDB, TABLE), (KDS, STREAM), (CVPN_RULE, CVPN), (ODCR, CR), (PC, FN_ARN)]
    )
    assert {r["regionId"] for r in every if r["ruleId"] == DDB} == {"us-east-1"}
    summary = (await client.get(f"{base}/summary", headers=headers)).json()
    assert summary["openCount"] == 5
    assert summary["savingsUsdMonth"] == pytest.approx(
        sum(r["savingsUsdMonth"] for r in every), abs=0.02
    )
    # R17 keeps the table's ARN as billed: the check reads that exact ID (round 2: S2).
    by_rule = {r["ruleId"]: r for r in every}
    assert by_rule[DDB]["currentConfig"]["tableArn"] == TABLE_ARN
    # The bill checks find each rule's resource on the stored bill, by its ID, name or ARN,
    # on the two newest complete days (28 and 29 Sep: the decoys make 30 Sep the newest).
    checks = (
        (IO1, VOL, "EBS:VolumeP-IOPS.piops"),
        (DDB, TABLE, "TimedStorage-ByteHrs"),
        (KDS, STREAM, "Storage-ShardHour"),
        (CVPN_RULE, CVPN, "ClientVPN-EndpointHours"),
        (ODCR, CR, "UnusedBox:m5.large"),
        (PC, FN_ARN, "Lambda-Provisioned-Concurrency"),
    )
    async with get_sessionmaker()() as session, session.begin():
        await scope(session, tenant_id=uuid.UUID(tenant))
        newest: dict[str, dict[str, date]] = {}
        for rule_id, rid, kind in checks:
            current = by_rule[rule_id]["currentConfig"] if rule_id in by_rule else {}
            item = dataclasses.replace(
                billed_item(rule_id, None, current=current), resource_id=rid,
                region_id="us-east-1",
            )  # fmt: skip
            got = await verification._with_bill(session, item, newest)
            assert got.bill is not None, rule_id
            before, complete, filling = got.bill
            assert [d.day for d in got.bill] == [date(2026, 9, d) for d in (28, 29, 30)]
            assert before.known and complete.known and filling.known, rule_id
            assert before.billed.get(kind, 0.0) > 0 and complete.billed.get(kind, 0.0) > 0, rule_id
            assert outcome(dataclasses.replace(got, stale=True)) == EXPIRED, rule_id  # fmt: skip


def insert(owner_sql: Any, tenant: str, connection: str, lines: list[rules.BilledUsage]) -> None:
    for x in lines:
        owner_sql(INSERT, tenant, connection, x.day, x.day.replace(day=1), x.account_id,
                  x.service_code, x.region_id, x.usage_type, x.resource_id, x.cost,
                  x.quantity, x.covered_cost, 0, x.capacity_reservation_status,
                  x.capacity_reservation_type)  # fmt: skip


def statuses(owner_sql: Any, tenant: str) -> dict[str, tuple[str, str | None]]:
    rows = owner_sql("SELECT rule_id, status, verification->>'check' FROM recommendation "
                     "WHERE tenant_id = %s", tenant)  # fmt: skip
    return {rule_id: (status, check) for rule_id, status, check in rows}


SEEN = (DDB, KDS, CVPN_RULE, ODCR, PC)


@pytest.mark.parametrize("case", ["missing_2_oct", "gone_since_1_oct", "gone_since_2_oct"])
async def test_a_bill_day_missing_in_the_region_verifies_none_of_the_new_rules(
    client: AsyncClient, login: Any, owner_sql: Any, case: str
) -> None:
    """Review of #235, round 2: B1 in the database (probe p1). September: R17, R19, R20, R22
    and R16 each find one resource (R3c needs a scan). October, read on 3 Oct (2 Oct is the
    newest complete day): Missing 2 Oct: every line billed on 1 and 3 Oct, and the account
    has no bill lines on 2 Oct: nothing is verified, by the daily job or by an analysis
    (the rules no longer find them, so they expire). Gone since 1 Oct: the five stop after
    30 Sep while the busy stream, endpoint and function go on: four are verified, and the
    deleted table expires (deleted is not Standard-IA). Gone since 2 Oct: billed on 1 Oct,
    so 2 Oct is the one complete day without them: nothing yet, and the rules still find
    them."""
    tenant, connection = await without_r8(client, login, owner_sql)
    sept = bill(dynamodb(), streams(), vpn_endpoints(), odcr(), provisioned(), busy_function())
    insert(owner_sql, tenant, connection, sept)
    await engine.run_analysis(uuid.UUID(tenant), now=datetime(2026, 10, 1, 6, tzinfo=UTC))
    new = {rule_id: ("new", None) for rule_id in SEEN}
    assert statuses(owner_sql, tenant) == new
    idle = {TABLE_ARN, STREAM_ARN, CVPN_ARN, CR_ARN, FN_ARN}
    busy = [x for x in sept if x.resource_id not in idle]
    if case == "missing_2_oct":
        more = later(sept, (1, 3))
    elif case == "gone_since_1_oct":
        more = later(busy, (1, 2, 3))
    else:
        more = later(busy, (1, 2, 3)) + later([x for x in sept if x.resource_id in idle], (1,))
    insert(owner_sql, tenant, connection, more)
    now = datetime(2026, 10, 3, 12, tzinfo=UTC)
    await daily_verify(tenant, now)
    gone = {
        DDB: ("new", None),
        KDS: ("verified", "kinesis_stream_not_billed"),
        CVPN_RULE: ("verified", "client_vpn_not_billed"),
        ODCR: ("verified", "capacity_reservation_not_billed"),
        PC: ("verified", "provisioned_concurrency_not_billed"),
    }
    assert statuses(owner_sql, tenant) == (gone if case == "gone_since_1_oct" else new)
    await engine.run_analysis(uuid.UUID(tenant), now=now)
    expected = {
        "missing_2_oct": {rule_id: ("expired", "unchanged") for rule_id in SEEN},
        "gone_since_1_oct": {**gone, DDB: ("expired", "unchanged")},
        "gone_since_2_oct": new,
    }[case]
    assert statuses(owner_sql, tenant) == expected


@pytest.mark.parametrize("case", ["moved_to_another_alias", "removed"])
async def test_provisioned_concurrency_moved_to_another_alias_is_not_a_fix(
    client: AsyncClient, login: Any, owner_sql: Any, case: str
) -> None:
    """Review of #235, round 2: S1 (probe p3b). September: R16 finds idle provisioned
    concurrency on checkout-api:live. October: moved to :blue (the alias the traffic uses),
    the same amount: the function pays the same, so it is not verified, and the row expires
    (the rule no longer finds :live). Removed: verified, even with provisioned concurrency
    on another function whose name starts the same (checkout-api-v2)."""
    tenant, connection = await without_r8(client, login, owner_sql)
    live, blue = f"{FN_ARN}:live", f"{FN_ARN}:blue"
    sept = bill(provisioned(rid=live), busy_function())
    insert(owner_sql, tenant, connection, sept)
    await engine.run_analysis(uuid.UUID(tenant), now=datetime(2026, 10, 1, 6, tzinfo=UTC))
    assert statuses(owner_sql, tenant) == {PC: ("new", None)}
    if case == "moved_to_another_alias":
        more = [dataclasses.replace(x, resource_id=blue) if x.resource_id == live else x
                for x in later(sept, (1, 2, 3))]  # fmt: skip
        want = ("expired", "unchanged")
    else:
        v2 = f"{FN_ARN}-v2:live"
        more = [dataclasses.replace(x, resource_id=v2) if x.resource_id == live else x
                for x in later(sept, (1, 2, 3))]  # fmt: skip
        want = ("verified", "provisioned_concurrency_not_billed")
    insert(owner_sql, tenant, connection, more)
    await engine.run_analysis(uuid.UUID(tenant), now=datetime(2026, 10, 3, 12, tzinfo=UTC))
    assert statuses(owner_sql, tenant) == {PC: want}


@pytest.mark.parametrize("case", ["deleted_beside_an_index_named_like_it", "moved"])
async def test_a_deleted_table_is_not_a_table_moved_to_standard_ia(
    client: AsyncClient, login: Any, owner_sql: Any, case: str
) -> None:
    """Review of #235, round 2: S2 (probe p3). September: R17 finds table orders. October:
    deleted (its lines stop), while another table, already Standard-IA, has an index named
    orders billed under .../table/customers/index/orders: the check reads only the table's
    own ARN, as the rule took it from the bill, so the row expires. Moved: the table's own
    ARN bills Standard-IA storage instead: verified."""
    tenant, connection = await without_r8(client, login, owner_sql)
    other = bill(streams())  # the account's other usage, every day
    insert(owner_sql, tenant, connection, bill(dynamodb()) + other)
    await engine.run_analysis(uuid.UUID(tenant), now=datetime(2026, 10, 1, 6, tzinfo=UTC))
    assert statuses(owner_sql, tenant)[DDB] == ("new", None)
    if case == "moved":
        arn, want = TABLE_ARN, ("verified", "dynamodb_ia_billed")
    else:
        arn = f"arn:aws:dynamodb:us-east-1:{PROD[0]}:table/customers/index/{TABLE}"
        want = ("expired", "unchanged")
    ia = bill(ddb("ia", "IA-TimedStorage-ByteHrs", "GB-Mo", 0.1, 2000 * GB_MONTH, arn))
    insert(owner_sql, tenant, connection, later(other + ia, (1, 2, 3)))
    await engine.run_analysis(uuid.UUID(tenant), now=datetime(2026, 10, 3, 12, tzinfo=UTC))
    assert statuses(owner_sql, tenant)[DDB] == want


# --- review round 3 -------------------------------------------------------------------------

# Every AmazonKinesis usage type in AWS's Price List (offer 20261210175517, the current one on
# 31 Dec 2026), us-east-1 without a Region prefix (the channel lines carry USE1- even there):
# the On-demand Advantage ones (group "OnDemand Advantage", the Advantage queue and channel
# lines), and the others.
KINESIS_PRICE_LIST = {
    "Advantage-BilledIncomingBytes": True,  # data in, and the ingest shortfall
    "Advantage-BilledOutgoingBytes": True,  # data out, enhanced fan-out, retrieval shortfall
    "Advantage-RetentionByteHrs": True,  # extended and long-term retention
    "OnDemandAdvantage-QueueBytes": True,
    "USE1-On-demand-Advantage-Channel-ProcessedBytes-S3Destination": True,
    "USE1-On-demand-Advantage-Channel-ProcessedBytes-S3TablesDestination": True,
    "EnhancedFanoutHour": False,
    "Extended-ShardHour": False,
    "LongTermRetention-ByteHrs": False,
    "LongTermRetention-ReadBytes": False,
    "OnDemand-BilledIncomingBytes": False,
    "OnDemand-BilledOutgoingBytes": False,
    "OnDemand-BilledOutgoingEFOBytes": False,
    "OnDemand-ExtendedRetention-ByteHrs": False,
    "OnDemand-LongTermRetention-ByteHrs": False,
    "OnDemand-StreamHour": False,
    "OnDemandStandard-QueueBytes": False,
    "PutRequestPayloadUnits": False,
    "ReadBytes": False,
    "Storage-ShardHour": False,
    "USE1-On-demand-Standard-Channel-ProcessedBytes-S3Destination": False,
    "USE1-On-demand-Standard-Channel-ProcessedBytes-S3TablesDestination": False,
}


def test_on_demand_advantage_usage_types_are_the_price_list_s() -> None:
    """Review of #235, round 2: S-r2-1. R19 and its bill check name On-demand Advantage by the
    usage types AWS bills it under, with any Region prefix (eu-west-1 ``EU-``, eu-central-1
    ``EUC1-``, the same offer), and nothing else: not any Kinesis line. The rule loads them."""
    for usage_type, advantage in KINESIS_PRICE_LIST.items():
        for prefix in ("", "EU-", "EUC1-", "USE1-"):
            name = prefix + billing.bare_usage_type(usage_type)
            assert services.on_demand_advantage(name) is advantage, name
            if advantage:
                assert loaded("AmazonKinesis", name), name
    assert len(services.ADVANTAGE_USAGE_TYPES) == sum(KINESIS_PRICE_LIST.values())
    channel = "USE1-On-demand-Advantage-Channel-ProcessedBytes-S3Destination"
    lines = [*streams(), kinesis("adv-ch", channel, "GB", 0.01, 1.0, BUSY_STREAM)]
    assert found(run(bill(lines)), KDS) == []


DAILY_INSERT = (
    "INSERT INTO cost_daily (tenant_id, connection_id, provider, usage_date, billing_period, "
    "provider_account_id, service_code, service_name, service_category, region_id, usage_type, "
    "charge_category, billed_cost_usd, effective_cost_usd, net_cost_usd, usage_quantity, "
    "data_version) VALUES (%s, %s, 'aws', %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, "
    "'v1')"
)


def shortfall(days: Iterable[int], account: tuple[str, str] = PROD,
              region: str = "us-east-1", service: str = "AmazonKinesis") -> list[Any]:  # fmt: skip
    """The On-demand Advantage ingest shortfall of an account (25 MiB/s committed, less
    written) on these days of October, as ingestion stores it: an account-level line, no
    resource ID, so only in ``cost_daily`` (``cost_resource_daily`` keeps lines with one)."""
    line = Line("adv-shortfall", account, region, "", service,
                PREFIX[region] + "Advantage-BilledIncomingBytes",
                "AdvantageDataIngestionShortfall", "", "GB", 0.032, 1000.0)  # fmt: skip
    agg = aggregate_export(table(line, period=OCT))
    assert agg.resource_rows() == []
    wanted = {date(2026, 10, d) for d in days}
    return [x for x in agg.finish() if x.usage_date in wanted and x.service_code == service]


def insert_daily(owner_sql: Any, tenant: str, connection: str, rows: Iterable[Any]) -> None:
    for x in rows:
        owner_sql(DAILY_INSERT, tenant, connection, x.usage_date, x.usage_date.replace(day=1),
                  x.account_id, x.service_code, x.service_name, x.service_category, x.region_id,
                  x.usage_type, x.charge_category, x.billed_cost, x.effective_cost, x.net_cost,
                  x.usage_quantity)  # fmt: skip


def background(account: tuple[str, str] = PROD,
               region: str = "us-east-1") -> list[rules.BilledUsage]:  # fmt: skip
    """Other usage in the account and Region every day of September (so each day is known)."""
    return bill(busy_function(rid=f"arn:aws:lambda:{region}:{account[0]}:function:bg",
                              account=account, region=region))  # fmt: skip


async def read_check(tenant: str, rule_id: str, rid: str, current: dict[str, Any] | None = None,
                     region: str = "us-east-1", account: str = PROD[0],
                     ) -> tuple[tuple[str, str, str | None], list[tuple[date, bool]]]:  # fmt: skip
    """An open row's check read through the real SQL (``_with_bill``), then ``check_for`` and
    ``decide``: (the outcome, each day read and whether it counts)."""
    item = dataclasses.replace(billed_item(rule_id, None, current=current or {}),
                               resource_id=rid, region_id=region, account_id=account)  # fmt: skip
    async with get_sessionmaker()() as session, session.begin():
        await scope(session, tenant_id=uuid.UUID(tenant))
        got = await verification._with_bill(session, item, {})
    days = [(d.day, d.known) for d in got.bill] if got.bill is not None else []
    return outcome(dataclasses.replace(got, stale=True)), days


def realised(owner_sql: Any, tenant: str, rule_id: str) -> tuple[Any, Any]:
    ((value, basis),) = owner_sql(
        "SELECT realised_savings_usd_month, realised_basis FROM recommendation "
        "WHERE tenant_id = %s AND rule_id = %s", tenant, rule_id)  # fmt: skip
    return value, basis


@pytest.mark.parametrize(
    "case",
    ["into_advantage", "provisioned_into_advantage", "advantage_without_resource_id", "deleted"],
)
async def test_an_idle_stream_under_on_demand_advantage_is_not_a_fix(
    client: AsyncClient, login: Any, owner_sql: Any, case: str
) -> None:
    """Review of #235, round 2: S-r2-1 (the reviewer's probe, shape 25). On-demand Advantage
    is "an account-level setting ... for all On-demand streams in the Region": with it "you
    no longer see fixed, per-stream charges" and the account commits to 25 MiB/s in and out
    (KDS developer guide, read 31 Dec 2026). September: R19 finds an idle stream (on-demand,
    or provisioned), beside a busy on-demand one. From 1 Oct the account is on Advantage:
    the idle stream still exists but bills no hours; the busy one bills Advantage data in
    (with its ARN), or the account bills only its shortfall (no resource ID: only in
    ``cost_daily``). The rule stops finding the stream (it says nothing under Advantage), and
    the check must too: the daily job leaves the row open and the analysis expires it, and
    nothing is credited when savings are measured. Deleted (the control): the idle stream's
    hours stop while the account stays on On-demand Standard: verified, and credited from
    the bill."""
    tenant, connection = await without_r8(client, login, owner_sql)
    idle, busy = STREAM_ARN, f"arn:aws:kinesis:us-east-1:{PROD[0]}:stream/od-busy"
    if case == "provisioned_into_advantage":
        sept = bill(streams(), busy_on_demand(), busy_function())  # idle shards, busy ones
    else:
        sept = bill(kinesis("od-idle", "OnDemand-StreamHour", "StreamHr", 0.04, 24, idle),
                    busy_on_demand(), busy_function())  # fmt: skip
    # Every line of the bill in cost_daily as well, as ingestion stores it: measure reads the
    # account's last bill day there.
    insert(owner_sql, tenant, connection, sept)
    insert_daily(owner_sql, tenant, connection, rows_of(sept))
    await engine.run_analysis(uuid.UUID(tenant), now=datetime(2026, 10, 1, 6, tzinfo=UTC))
    assert statuses(owner_sql, tenant) == {KDS: ("new", None)}

    def october(days: tuple[int, ...]) -> None:
        if case == "deleted":
            more = later([x for x in sept if x.resource_id != idle], days)
        elif case == "advantage_without_resource_id":
            more = later(bill(busy_function()), days)
            insert_daily(owner_sql, tenant, connection, shortfall(days))
        else:
            advantage = bill(kinesis("adv-in", "Advantage-BilledIncomingBytes", "GB", 0.032, 0.5,
                                     busy), busy_function())  # fmt: skip
            more = later(advantage, days)
        insert(owner_sql, tenant, connection, more)
        insert_daily(owner_sql, tenant, connection, rows_of(more))

    october((1, 2, 3))
    fixed = case == "deleted"
    verified = ("verified", "kinesis_stream_not_billed")
    # The daily job, on 3 Oct (2 Oct is the newest complete day), then an analysis.
    await daily_verify(tenant, datetime(2026, 10, 3, 12, tzinfo=UTC))
    assert statuses(owner_sql, tenant) == {KDS: verified if fixed else ("new", None)}
    await engine.run_analysis(uuid.UUID(tenant), now=datetime(2026, 10, 3, 12, tzinfo=UTC))
    expired = ("expired", "kinesis_on_demand_advantage")
    assert statuses(owner_sql, tenant) == {KDS: verified if fixed else expired}
    if not fixed:  # round 3, N-r3-1: the timeline says why, and names the Region
        assert notes(owner_sql, tenant, KDS)[-1] == ("expired", R19_EXPIRED.format(
            region="us-east-1"))  # fmt: skip
    # Eight days of bills after the change: realised savings are measured, from the bill.
    october(tuple(range(4, 12)))
    await daily_verify(tenant, datetime(2026, 10, 12, 12, tzinfo=UTC))
    value, basis = realised(owner_sql, tenant, KDS)
    if fixed:
        assert (float(value) > 0, basis) == (True, "cur")
    else:
        assert (value, basis) == (None, None)


def rows_of(lines: list[rules.BilledUsage]) -> list[DailyCost]:
    """Each line as a ``cost_daily`` row."""
    return [
        DailyCost(usage_date=x.day, account_id=x.account_id, service_code=x.service_code,
                  service_name=x.service_code, service_category="Other", region_id=x.region_id,
                  usage_type=x.usage_type, charge_category="Usage", tag_set_hash=None,
                  billed_cost=Decimal(str(x.cost)), effective_cost=Decimal(str(x.cost)),
                  net_cost=Decimal(str(x.cost)), list_cost=None,
                  usage_quantity=Decimal(str(x.quantity)))
        for x in lines
    ]  # fmt: skip


def advantage_in(days: Iterable[int], account: tuple[str, str] = PROD,
                 region: str = "us-east-1") -> list[rules.BilledUsage]:  # fmt: skip
    """A busy stream's On-demand Advantage data in (named by its ARN) on these days of
    October, with the account's other usage in the Region (so the day is known)."""
    busy = f"arn:aws:kinesis:{region}:{account[0]}:stream/od-busy"
    return later(bill(kinesis("adv-in", "Advantage-BilledIncomingBytes", "GB", 0.032, 0.5, busy,
                              account, region)) + background(account, region), days)  # fmt: skip


ADVANTAGE_CASES = {
    # case: (October's lines, the stream's stop verified, whether 1, 2 and 3 Oct count). Any
    # Advantage line in October makes every day of October count as Advantage (round 3).
    "standard": (lambda: [], True, (True, True, True)),
    "advantage_on_every_day": (lambda: advantage_in((1, 2, 3)), False, (False, False, False)),
    "shortfall_only": (lambda: [], False, (False, False, False)),
    "partial_newest_day": (lambda: advantage_in((1, 2)), False, (False, False, False)),
    "from_the_newest_day": (lambda: advantage_in((3,)), False, (False, False, False)),
    "from_the_newest_complete_day": (lambda: advantage_in((2, 3)), False, (False, False, False)),
    "on_the_day_before_only": (lambda: advantage_in((1,)), False, (False, False, False)),
    "another_account": (lambda: advantage_in((1, 2, 3), DEV), True, (True, True, True)),
    "another_region": (lambda: advantage_in((1, 2, 3), region="eu-west-1"), True,
                       (True, True, True)),
    "another_service": (lambda: [], True, (True, True, True)),
}  # fmt: skip


@pytest.mark.parametrize("case", list(ADVANTAGE_CASES))
async def test_on_demand_advantage_on_a_complete_day_says_nothing_of_the_stream(
    client: AsyncClient, login: Any, owner_sql: Any, case: str
) -> None:
    """Review of #235, round 2: S-r2-1, through the real SQL. An idle on-demand stream billed
    to 30 Sep; from 1 Oct no stream hours (bill to 3 Oct, still filling: 1 and 2 Oct are the
    complete days, #224's rule). A day on which the account bills any On-demand Advantage
    usage type in the stream's Region, named or not (the shortfall has no resource ID: only
    in ``cost_daily``), does not count: the stream may still be there, its hours replaced by
    the account's minimum. Both complete days must count. Since round 3 (the metering gap:
    AWS does not say how often the shortfall is metered), an Advantage line on any day of
    October, the newest included, makes every day of October count as Advantage, and the
    check says so (``kinesis_on_demand_advantage``). Another account's or Region's
    Advantage, or a line of another service named like it (a decoy, shape 29), says nothing
    of this stream."""
    lines, fixed, counts = ADVANTAGE_CASES[case]
    tenant, connection = await without_r8(client, login, owner_sql)
    sept = bill(kinesis("od-idle", "OnDemand-StreamHour", "StreamHr", 0.04, 24))
    bg = background() + background(DEV) + background(region="eu-west-1")
    october = later(bg, (1, 2, 3)) + lines()
    if case == "partial_newest_day":
        october = partial_newest(october)
    insert(owner_sql, tenant, connection, sept + bg + october)
    if case == "shortfall_only":
        insert_daily(owner_sql, tenant, connection, shortfall((1, 2, 3)))
    if case == "another_service":
        insert_daily(owner_sql, tenant, connection,
                     shortfall((1, 2, 3), service="AmazonKinesisFirehose"))  # fmt: skip
    got, days = await read_check(tenant, KDS, STREAM)
    assert days == [(date(2026, 10, d), c) for d, c in zip((1, 2, 3), counts, strict=True)]
    assert got == (
        ("implemented", "kinesis_stream_not_billed", "verified") if fixed else ADVANTAGE_EXPIRED
    )


@pytest.mark.parametrize("advantage", [True, False])
async def test_on_demand_advantage_is_read_on_the_account_s_own_days(
    client: AsyncClient, login: Any, owner_sql: Any, advantage: bool
) -> None:
    """Review of #235, round 2: S-r2-1 with an account behind another (shape 28). PROD's bill
    ends on 1 Oct, still filling (its complete days are 29 and 30 Sep); DEV's goes on to
    3 Oct. PROD's idle stream bills no hours from 29 Sep. With PROD on On-demand Advantage
    on 29 and 30 Sep (none yet on 1 Oct, which September's is carried into: no stream-hours
    in October), the stop says nothing: expired. Without it, the stream's stop is read on
    PROD's own days: verified."""
    tenant, connection = await without_r8(client, login, owner_sql)
    stream = [x for x in bill(kinesis("od-idle", "OnDemand-StreamHour", "StreamHr", 0.04, 24))
              if x.day.day <= 28]  # fmt: skip
    prod = background()
    dev = background(DEV)
    lines = stream + prod + partial_newest(later(prod, (1,))) + dev + later(dev, (1, 2, 3))
    if advantage:
        busy = f"arn:aws:kinesis:us-east-1:{PROD[0]}:stream/od-busy"
        adv = bill(kinesis("adv-in", "Advantage-BilledIncomingBytes", "GB", 0.032, 0.5, busy))
        lines += [x for x in adv if x.day.day >= 29]
    insert(owner_sql, tenant, connection, lines)
    got, days = await read_check(tenant, KDS, STREAM)
    read = (date(2026, 9, 29), date(2026, 9, 30), date(2026, 10, 1))
    assert days == list(zip(read, (not advantage,) * 3, strict=True))
    want = ADVANTAGE_EXPIRED if advantage else ("implemented", "kinesis_stream_not_billed",
                                                "verified")  # fmt: skip
    assert got == want


@pytest.mark.parametrize(
    ("october_rid", "fixed"),
    [
        (FN, False),  # the bare function name (reviewer's mutant X2)
        (FN_ARN, False),  # the unqualified ARN; the row was found on :live
        (f"{FN_ARN}:$LATEST", False),
        (f"{FN_ARN}-v2:live", True),  # another function whose name starts the same
    ],
)
async def test_provisioned_concurrency_under_any_id_of_the_function(
    client: AsyncClient, login: Any, owner_sql: Any, october_rid: str, fixed: bool
) -> None:
    """Review of #235, round 2: N-r2-3 (the reviewer's probe ``test_s1_function_ids``).
    September: R16 finds idle provisioned concurrency on checkout-api:live. October: the
    same provisioned concurrency billed under another ID of the function (its bare name,
    its unqualified ARN): still billed, the row expires. Under another function: verified."""
    tenant, connection = await without_r8(client, login, owner_sql)
    live = f"{FN_ARN}:live"
    bg = background()
    moved = bill(provisioned(rid=october_rid))
    insert(owner_sql, tenant, connection,
           bill(provisioned(rid=live)) + bg + later(bg + moved, (1, 2, 3)))  # fmt: skip
    got, _ = await read_check(tenant, PC, live)
    done = ("implemented", "provisioned_concurrency_not_billed", "verified")
    assert got == (done if fixed else EXPIRED), october_rid


async def test_an_underscore_in_the_function_name_is_not_a_wildcard(
    client: AsyncClient, login: Any, owner_sql: Any
) -> None:
    """Review of #235, round 2: N-r2-3 (the reviewer's mutant X1). The row's function is
    check_out; another function, checkXout, keeps its provisioned concurrency. ``_`` is
    escaped in the LIKE pattern, so checkXout:live is not read as an alias of check_out and
    the removal is verified."""
    tenant, connection = await without_r8(client, login, owner_sql)
    mine = f"arn:aws:lambda:us-east-1:{PROD[0]}:function:check_out"
    other = f"arn:aws:lambda:us-east-1:{PROD[0]}:function:checkXout:live"
    bg = background()
    insert(owner_sql, tenant, connection,
           bill(provisioned(rid=f"{mine}:live")) + bg
           + later(bg + bill(provisioned(rid=other)), (1, 2, 3)))  # fmt: skip
    got, _ = await read_check(tenant, PC, f"{mine}:live")
    assert got == ("implemented", "provisioned_concurrency_not_billed", "verified")


# --- review round 4 (verdict of round 3) ----------------------------------------------------

ADVANTAGE_EXPIRED = ("not_implemented", "kinesis_on_demand_advantage", "expired")
# The reviewer's words (verdict of round 3, N-r3-1), {region}: the row's Region.
GENERAL_EXPIRED = (
    "The rule no longer finds this, and the bill does not show the charge stopped on two full "
    "bill days, so it is not counted as done. It opens again if the rule finds it again."
)
# Round 6 (the coordinator's words): true both in the bill month that bills Advantage and in
# the month after, which carries it (round 5).
R19_SAID = (
    "This account was billed for Kinesis in {region} under On-demand Advantage this bill month "
    "or the month before. On-demand Advantage has no per-stream charge, so the bill cannot show "
    "whether the stream was deleted."
)
R19_EXPIRED = (
    "The rule no longer finds this stream. " + R19_SAID + " It is not counted as done, and "
    "opens again if the rule finds it again."
)
R19_NOT_VERIFIED = (
    "Marked done more than 72 hours ago. " + R19_SAID + " It is checked again after each "
    "scan, and verified once two full bill days without On-demand Advantage show no charge "
    "for the stream."
)
NEW_ADVANTAGE_TYPE = "OnDemandAdvantage-WarmThroughputHrs"  # not in the Price List (yet)


def notes(owner_sql: Any, tenant: str, rule_id: str) -> list[tuple[str, str]]:
    """The status changes on the row's timeline, oldest first: (to status, note)."""
    rows = owner_sql(
        "SELECT e.to_status, e.body FROM recommendation_event e JOIN recommendation r "
        "ON r.id = e.recommendation_id WHERE r.tenant_id = %s AND r.rule_id = %s "
        "AND e.kind = 'status_changed' ORDER BY e.id", tenant, rule_id)  # fmt: skip
    return [(status, body) for status, body in rows]


def test_a_new_on_demand_advantage_usage_type_counts_too() -> None:
    """Review of #235, round 3: S-r3-1 (coordinator's decision 1). AWS added Advantage usage
    types three times in 2026 (3 in the Nov 2025 and Jul 2026 offers, 5 in Sep, 6 in Dec).
    Beside the listed six, any Kinesis usage type with "advantage" in its name (any case,
    after the Region prefix) counts as On-demand Advantage, for the rule, its check and the
    loader: a misfire only keeps R19 quiet, it never credits. On today's Price List the
    fallback gives exactly the listed six."""
    for name in (NEW_ADVANTAGE_TYPE, "USE2-Advantage-BilledEFOBytes",
                 "EU-On-demand-advantage-Channel-ProcessedBytes-S3IcebergDestination"):  # fmt: skip
        assert services.on_demand_advantage(name), name
        assert loaded("AmazonKinesis", name), name
    assert not loaded("AmazonKinesisFirehose", NEW_ADVANTAGE_TYPE)
    for usage_type, advantage in KINESIS_PRICE_LIST.items():
        bare = billing.bare_usage_type(usage_type)
        assert ("advantage" in bare.lower()) is advantage, usage_type
        assert (bare in services.ADVANTAGE_USAGE_TYPES) is advantage, usage_type
    assert found(run(bill(streams())), KDS) != []
    lines = [*streams(), kinesis("adv-new", NEW_ADVANTAGE_TYPE, "Hrs", 0.01, 24.0, BUSY_STREAM)]
    assert found(run(bill(lines)), KDS) == []


def idle_on_demand_sept() -> list[rules.BilledUsage]:
    """The idle on-demand stream, billed stream-hours only, 1 to 30 Sep."""
    return bill(kinesis("od-idle", "OnDemand-StreamHour", "StreamHr", 0.04, 24))


def advantage_sept(usage_type: str = "Advantage-BilledIncomingBytes",
                   region: str = "us-east-1") -> list[rules.BilledUsage]:  # fmt: skip
    """A busy stream's On-demand Advantage line (named by its ARN), every day of September."""
    busy = f"arn:aws:kinesis:{region}:{PROD[0]}:stream/od-busy"
    return bill(kinesis("adv", usage_type, "GB", 0.032, 0.5, busy, PROD, region))


def on(lines: list[rules.BilledUsage], days: Iterable[date]) -> list[rules.BilledUsage]:
    """30 Sep's lines billed again on these days (any month)."""
    return [dataclasses.replace(x, day=d) for x in lines
            if x.day == date(2026, 9, 30) for d in days]  # fmt: skip


def span(first: date, last: date) -> list[date]:
    return [first + timedelta(days=n) for n in range((last - first).days + 1)]


@pytest.mark.parametrize("case", ["new_type_only", "no_line_on_the_days"])
async def test_an_advantage_day_with_no_listed_line_is_not_a_fix(
    client: AsyncClient, login: Any, owner_sql: Any, case: str
) -> None:
    """Review of #235, round 3: S-r3-1, the reviewer's two RISK probes (strict xfail at
    fb8248bd: the idle stream was verified), as repo tests, on the reviewer's dates. The idle
    on-demand stream bills no hours from 1 Oct (bill to 3 Oct). ``new_type_only``: the only
    Advantage line, 1 to 3 Oct, is of a type the list does not name (the fallback reads it).
    ``no_line_on_the_days``: the account bills Advantage on 25 to 30 Sep and no Advantage
    line on 1 and 2 Oct, as when every on-demand stream is idle and the shortfall is metered
    over more than a day: September's Advantage is carried into October, which bills no
    stream-hours (round 5)."""
    tenant, connection = await without_r8(client, login, owner_sql)
    bg = background()
    lines = idle_on_demand_sept() + bg + later(bg, (1, 2, 3))
    if case == "new_type_only":
        lines += later(advantage_sept(NEW_ADVANTAGE_TYPE), (1, 2, 3))
    else:
        lines += [x for x in advantage_sept() if x.day.day >= 25]
    insert(owner_sql, tenant, connection, lines)
    got, days = await read_check(tenant, KDS, STREAM)
    assert [known for _, known in days] == [False, False, False], days
    assert got == ADVANTAGE_EXPIRED


OCT_1, OCT_31, NOV_1 = date(2026, 10, 1), date(2026, 10, 31), date(2026, 11, 1)
SEP_1_10 = span(date(2026, 9, 1), date(2026, 9, 10))
STREAM_VERIFIED = ("implemented", "kinesis_stream_not_billed", "verified")
Days = list[date]
MONTH_CASES: dict[str, tuple[Days, Days, Days, Days, tuple[str, ...], tuple[bool, ...]]]
MONTH_CASES = {
    # case: (the stream's hours from 1 Oct (in September: every day without an Advantage
    # line), the account's Advantage line, another stream's hours (from 1 Oct), the account's
    # other lines (from 1 Oct; every day of September has some), the outcome, whether each
    # day read counts)
    "advantage_on_day_1_only": (
        [], [OCT_1], [], span(OCT_1, date(2026, 10, 4)), ADVANTAGE_EXPIRED,
        (False, False, False)),
    "advantage_last_month": (
        [], SEP_1_10, [], span(OCT_1, date(2026, 10, 3)), ADVANTAGE_EXPIRED,
        (False, False, False)),
    "advantage_last_month_another_stream_bills_hours": (
        [], SEP_1_10, span(OCT_1, date(2026, 10, 3)), span(OCT_1, date(2026, 10, 3)),
        STREAM_VERIFIED, (True, True, True)),
    "advantage_last_month_stream_still_billed": (
        span(OCT_1, date(2026, 10, 3)), SEP_1_10, [], span(OCT_1, date(2026, 10, 3)), EXPIRED,
        (True, True, True)),
    "advantage_two_months_back": (
        span(OCT_1, OCT_31), SEP_1_10, [], span(OCT_1, date(2026, 11, 3)), STREAM_VERIFIED,
        (True, True, True)),
    "advantage_on_the_partial_newest_day_only": (
        [], [date(2026, 10, 3)], [], span(OCT_1, date(2026, 10, 3)), ADVANTAGE_EXPIRED,
        (False, False, False)),
    "advantage_from_a_new_month_on_the_partial_newest_day": (
        span(OCT_1, date(2026, 10, 29)), [NOV_1], [], span(OCT_1, NOV_1), STREAM_VERIFIED,
        (True, True, False)),
    "advantage_earlier_in_the_month_of_the_day_before": (
        span(OCT_1, date(2026, 10, 4)), [date(2026, 10, 5)], [], span(OCT_1, date(2026, 11, 2)),
        ADVANTAGE_EXPIRED, (False, False, False)),
    "advantage_earlier_in_the_month_of_the_day_before_cleared_in_november": (
        span(OCT_1, date(2026, 10, 4)), [date(2026, 10, 5)], [NOV_1],
        span(OCT_1, date(2026, 11, 2)), ADVANTAGE_EXPIRED, (False, True, True)),
    "advantage_in_the_month_of_the_newest_complete_day": (
        span(OCT_1, date(2026, 10, 30)), [date(2026, 11, 2)], [], span(OCT_1, date(2026, 11, 2)),
        ADVANTAGE_EXPIRED, (True, False, False)),
    # 30 Oct missing (no line at all), Advantage only on the newest day, 1 Nov: the reason is
    # the missing day, not Advantage (mutant M4-10 of round 4).
    "a_missing_day_beside_advantage_on_the_newest_day_of_a_new_month": (
        span(OCT_1, date(2026, 10, 28)), [NOV_1], [],
        [*span(OCT_1, date(2026, 10, 29)), OCT_31, NOV_1], EXPIRED, (False, True, False)),
}  # fmt: skip


@pytest.mark.parametrize("case", list(MONTH_CASES))
async def test_on_demand_advantage_counts_for_its_whole_bill_month(
    client: AsyncClient, login: Any, owner_sql: Any, case: str
) -> None:
    """Review of #235, round 3: the metering gap (coordinator's decisions 2 and, in round 5,
    the month boundary). Neither AWS page says how often the Advantage shortfall is metered,
    so a day with no Advantage line may still be under Advantage. For R19's check a day is
    under Advantage when the account bills any Advantage line in the stream's Region in the
    day's bill month, or in the month before, unless the day's month bills
    ``OnDemand-StreamHour`` for any stream there (On-demand Standard is in effect). Two
    months back is not carried. We never credit a saving we cannot prove: a row may stay
    not verified for up to a month after the account leaves Advantage.

    - Advantage on 1 Oct only, then two clean complete days (2 and 3 Oct): not verified.
    - Advantage in September only (1 to 10 Sep), two clean days in October: not verified,
      unless another stream bills stream-hours in October: then verified once the stream's
      own hours are gone (and not while they are still billed).
    - Advantage two months back (September, read in November): verified.
    - The partial newest day: an Advantage line on it makes its month's complete days count
      as Advantage (3 Oct); in a new month (1 Nov), it says nothing of October's.
    - Complete days in two months (31 Oct and 1 Nov): each counts by its own month, and
      October's Advantage is carried into November unless November bills stream-hours.
    - A complete day missing beside Advantage on the newest day of a new month: the check
      says the day is missing (``unchanged``), not Advantage."""
    hours, advantage, busy, other, want, counts = MONTH_CASES[case]
    tenant, connection = await without_r8(client, login, owner_sql)
    sept = bill(kinesis("od-idle", "OnDemand-StreamHour", "StreamHr", 0.04, 24))
    sept_adv = advantage_sept()
    lines = [x for x in sept if x.day not in advantage]  # no stream-hours under Advantage
    lines += [x for x in sept_adv if x.day in advantage]
    lines += on(sept, hours) + on(sept_adv, [d for d in advantage if d >= OCT_1])
    lines += on(bill(busy_on_demand()), busy)
    bg = background()
    lines += bg + partial_newest(on(bg, other))
    insert(owner_sql, tenant, connection, lines)
    got, days = await read_check(tenant, KDS, STREAM)
    assert [known for _, known in days] == list(counts), days
    assert got == want


def test_on_demand_advantage_is_carried_into_the_next_bill_month_only() -> None:
    """Round 5 (the coordinator's month boundary): a line of the mode in the month, or in
    the month before unless the month bills ``OnDemand-StreamHour`` (with any Region prefix;
    a shard-hour, PUT or data-in line proves nothing: provisioned streams and data in are
    billed under Advantage too, or under its own type). Two months back is not carried."""
    mode = verification.ACCOUNT_MODE[KDS]
    aug, sept, octo, dec = (date(2026, m, 1) for m in (8, 9, 10, 12))
    adv = {"EU-Advantage-BilledIncomingBytes"}
    under = verification.under_account_mode
    assert under(mode, {octo: adv}, octo)
    assert under(mode, {octo: {NEW_ADVANTAGE_TYPE}}, octo)  # the fallback too
    assert under(mode, {sept: adv}, octo)  # carried
    assert not under(mode, {sept: adv, octo: {"EU-OnDemand-StreamHour"}}, octo)  # cleared
    assert under(mode, {octo: adv | {"OnDemand-StreamHour"}}, octo)  # the month's own
    others = {"Storage-ShardHour", "OnDemand-BilledIncomingBytes", "PutRequestPayloadUnits"}
    assert under(mode, {sept: adv, octo: others}, octo)
    assert not under(mode, {aug: adv}, octo)  # two months back: lapsed
    assert not under(mode, {aug: adv, sept: {"OnDemand-StreamHour"}}, octo)
    assert not under(mode, {sept: {"OnDemand-StreamHour"}, octo: set()}, octo)
    assert not under(mode, {}, octo)
    assert under(mode, {dec: adv}, date(2027, 1, 1))  # across the year end


def test_the_timeline_says_why_a_bill_checked_row_is_not_done() -> None:
    """Review of #235, round 3: N-r3-1, the reviewer's words. A bill-checked row that expires
    is no longer found and the bill does not show its charge stopped on two full bill days
    (a missing day, a lagging Region, or the charge still billed), not "the bill still shows
    the charge". R19 under On-demand Advantage has a check code of its own: its notes say
    why, naming the Region, and the check returns it only when a complete day is under
    Advantage and the stream bills no hours on the newest day."""
    nat = billed_item("R10_idle_nat", {"NatGateway-Hours": 24.0})
    assert verification._note(nat, verification.UNCHANGED, "expired") == GENERAL_EXPIRED
    for region in ("eu-west-1", "af-south-1"):
        stream = dataclasses.replace(billed_item(KDS, {}), region_id=region)
        code = verification.Check("not_implemented", "kinesis_on_demand_advantage")
        assert verification._note(stream, code, "expired") == R19_EXPIRED.format(region=region)
        assert verification._note(stream, code, "not_verified") == R19_NOT_VERIFIED.format(
            region=region)  # fmt: skip
    assert verification._note(nat, verification.UNCHANGED, "not_verified") == (
        "Marked done more than 72 hours ago, but the latest scan still shows no change. "
        "It is checked again after each scan."
    )
    assert verification.SAID["kinesis_on_demand_advantage"] == R19_SAID
    mode = verification.ACCOUNT_MODE[KDS]
    assert mode.code == "kinesis_on_demand_advantage"
    item = billed_item(KDS, {})
    assert item.bill is not None
    before, complete, newest = item.bill
    under = [dataclasses.replace(d, known=False, mode=mode.code) for d in item.bill]
    for days in ((under[0], complete, newest), (before, under[1], newest), tuple(under)):
        assert outcome(dataclasses.replace(item, bill=days)) == ADVANTAGE_EXPIRED
    missing = dataclasses.replace(complete, known=False)
    assert outcome(dataclasses.replace(item, bill=(under[0], missing, newest))) == (
        ADVANTAGE_EXPIRED)  # fmt: skip
    assert outcome(dataclasses.replace(item, bill=(before, missing, newest))) == EXPIRED
    running = dataclasses.replace(newest, billed={"OnDemand-StreamHour": 3.0})
    assert outcome(dataclasses.replace(item, bill=(under[0], under[1], running))) == EXPIRED


async def test_marked_done_under_on_demand_advantage_waits_for_a_month_without_it(
    client: AsyncClient, login: Any, owner_sql: Any
) -> None:
    """Review of #235, round 3 (the reviewer's probe of the marked-done path, under decision
    2). Marked done on 1 Oct 07:00; the stream is deleted that day and the account is on
    On-demand Advantage 1 to 6 Oct, back on On-demand Standard from 7 Oct. 6 Oct: not
    verified, and the note says why, naming the Region. 10 Oct: still not verified (October
    bills Advantage, so each of its days counts as Advantage). 3 Nov (1 and 2 Nov complete,
    no Advantage, no stream hours): verified."""
    tenant, connection = await without_r8(client, login, owner_sql)
    busy = f"arn:aws:kinesis:us-east-1:{PROD[0]}:stream/od-busy"
    sept = bill(kinesis("od-idle", "OnDemand-StreamHour", "StreamHr", 0.04, 24, STREAM_ARN),
                busy_on_demand(), busy_function())  # fmt: skip
    insert(owner_sql, tenant, connection, sept)
    insert_daily(owner_sql, tenant, connection, rows_of(sept))
    await engine.run_analysis(uuid.UUID(tenant), now=datetime(2026, 10, 1, 6, tzinfo=UTC))
    assert statuses(owner_sql, tenant) == {KDS: ("new", None)}
    owner_sql("UPDATE recommendation SET status = 'done', done_at = %s WHERE tenant_id = %s "
              "AND rule_id = %s", datetime(2026, 10, 1, 7, tzinfo=UTC), tenant, KDS)  # fmt: skip

    def add(lines: list[rules.BilledUsage]) -> None:
        insert(owner_sql, tenant, connection, lines)
        insert_daily(owner_sql, tenant, connection, rows_of(lines))

    add(later(bill(kinesis("adv", "Advantage-BilledIncomingBytes", "GB", 0.032, 0.5, busy),
                      busy_function()), range(1, 7)))  # fmt: skip
    await daily_verify(tenant, datetime(2026, 10, 6, 12, tzinfo=UTC))
    assert statuses(owner_sql, tenant)[KDS] == ("not_verified", "kinesis_on_demand_advantage")
    assert notes(owner_sql, tenant, KDS)[-1] == (
        "not_verified", R19_NOT_VERIFIED.format(region="us-east-1"))  # fmt: skip
    standard = bill(busy_on_demand(), busy_function())
    add(later(standard, range(7, 11)))
    await daily_verify(tenant, datetime(2026, 10, 10, 12, tzinfo=UTC))
    assert statuses(owner_sql, tenant)[KDS][0] == "not_verified"
    add(on(standard, span(date(2026, 10, 11), date(2026, 11, 3))))
    await daily_verify(tenant, datetime(2026, 11, 3, 12, tzinfo=UTC))
    assert statuses(owner_sql, tenant)[KDS] == ("verified", "kinesis_stream_not_billed")


async def test_marked_done_in_the_month_after_on_demand_advantage_says_why(
    client: AsyncClient, login: Any, owner_sql: Any
) -> None:
    """Round 5 (the month boundary): the carried case says why too. Marked done on 1 Oct
    07:00; the stream is deleted that day. The account bills On-demand Advantage on 1 to 6
    Oct, then no Kinesis line at all: no stream in the Region bills stream-hours, so nothing
    shows that On-demand Standard is in effect. 3 Nov (1 and 2 Nov complete, no Advantage
    line in November): October's Advantage is carried, so the row is not verified, and the
    note says why, naming the Region. 3 Dec: a whole bill month (November) without an
    Advantage line, so the carry has lapsed: verified. The trade: a row may stay not
    verified for up to a month after the account leaves Advantage."""
    tenant, connection = await without_r8(client, login, owner_sql)
    busy = f"arn:aws:kinesis:us-east-1:{PROD[0]}:stream/od-busy"
    sept = bill(kinesis("od-idle", "OnDemand-StreamHour", "StreamHr", 0.04, 24, STREAM_ARN),
                busy_on_demand(), busy_function())  # fmt: skip
    insert(owner_sql, tenant, connection, sept)
    insert_daily(owner_sql, tenant, connection, rows_of(sept))
    await engine.run_analysis(uuid.UUID(tenant), now=datetime(2026, 10, 1, 6, tzinfo=UTC))
    assert statuses(owner_sql, tenant) == {KDS: ("new", None)}
    owner_sql("UPDATE recommendation SET status = 'done', done_at = %s WHERE tenant_id = %s "
              "AND rule_id = %s", datetime(2026, 10, 1, 7, tzinfo=UTC), tenant, KDS)  # fmt: skip

    def add(lines: list[rules.BilledUsage]) -> None:
        insert(owner_sql, tenant, connection, lines)
        insert_daily(owner_sql, tenant, connection, rows_of(lines))

    add(later(bill(kinesis("adv", "Advantage-BilledIncomingBytes", "GB", 0.032, 0.5, busy),
                      busy_function()), range(1, 7)))  # fmt: skip
    quiet = bill(busy_function())  # the account's other usage: each day is known
    add(on(quiet, span(date(2026, 10, 7), date(2026, 11, 3))))
    await daily_verify(tenant, datetime(2026, 11, 3, 12, tzinfo=UTC))
    assert statuses(owner_sql, tenant)[KDS] == ("not_verified", "kinesis_on_demand_advantage")
    assert notes(owner_sql, tenant, KDS)[-1] == (
        "not_verified", R19_NOT_VERIFIED.format(region="us-east-1"))  # fmt: skip
    add(on(quiet, span(date(2026, 11, 4), date(2026, 12, 3))))
    await daily_verify(tenant, datetime(2026, 12, 3, 12, tzinfo=UTC))
    assert statuses(owner_sql, tenant)[KDS] == ("verified", "kinesis_stream_not_billed")


def test_every_check_code_has_words_in_the_api_and_the_web() -> None:
    """Review of #235, round 3: N-r3-1. Every check code the verification can return has its
    words (``SAID``), and the web shows the same words (``apps/web/src/lib/check-words.json``,
    which the recommendation page reads: ``said`` for what the last check saw, with the Region
    for ``{region}``; ``notVerified`` for a code whose not-verified note says why). A new code
    without words, or words changed on one side only, fails here."""
    tree = ast.parse(Path(verification.__file__).read_text("utf-8"))
    codes: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.args:
            args = node.args
            if node.func.id == "Check" and len(args) > 1 and isinstance(args[1], ast.Constant):
                codes.add(args[1].value)
            if node.func.id == "_deleted" and isinstance(args[0], ast.Constant):
                codes.add(args[0].value)
    codes |= {mode.code for mode in verification.ACCOUNT_MODE.values()}
    assert {"unchanged", "resource_gone", "volume_deleted", "kinesis_on_demand_advantage",
            "provisioned_concurrency_not_billed"} <= codes  # fmt: skip
    assert codes <= set(verification.SAID), sorted(codes - set(verification.SAID))
    assert set(verification.EXPIRED_SAID) | set(verification.NOT_VERIFIED_SAID) <= codes
    web = HERE.parents[2] / "apps/web/src/lib/check-words.json"
    words = json.loads(web.read_text("utf-8"))
    assert words == {"said": verification.SAID, "notVerified": verification.NOT_VERIFIED_SAID}
