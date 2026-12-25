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

import dataclasses
import json
import re
import uuid
from collections.abc import Iterable
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import pyarrow as pa
import pytest
from httpx import AsyncClient
from test_anomalies import cost
from test_bill_rules_4c import (
    GB_MONTH,
    NOW,
    OPTIONAL,
    evidence,
    found,
    one,
    since,
    table,
    until,
)
from test_billing_rules import resource_rows
from test_budgets import workspace
from test_commitments import ACCOUNT, open_rec
from test_ingestion import connected
from test_recommendations import LIST

from cloudoptics.analysis import billing, engine, rules, services
from cloudoptics.analysis.pricing import HOURS_PER_MONTH, PriceBook
from cloudoptics.analysis.settings import RULE_IDS, RuleSettings
from cloudoptics.commitments import service as commitments
from cloudoptics.ingestion.aggregate import ResourceDailyCost
from cloudoptics.platform.db import get_sessionmaker, scope
from cur_fixture import Resource as Line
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
        )
        for r in rows
    ]  # fmt: skip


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
        resource_id=vol, name=None, state=state, config=config, tags={"env": "dev"},
        state_since=old, first_seen_at=old,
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
         tag: str = "cr", **kw: Any) -> list[Line]:  # fmt: skip
    """An On-Demand Capacity Reservation nothing ran in: every reserved hour is billed as
    unused at the On-Demand rate (us-east-1 m5.large: 0.096 an hour); the reserved hours
    themselves are billed at zero."""
    reserved, unused = ("DedicatedRes", "UnusedDed") if dedicated else ("Reservation", "UnusedBox")
    p = PREFIX[region]
    return [
        Line(f"{tag}-res", account, region, f"{region}a", "AmazonEC2",
             f"{p}{reserved}:{instance}", "RunInstances", arn, "Hrs", 0.0, 24 * count,
             instance_type=instance),
        Line(f"{tag}-unused", account, region, f"{region}a", "AmazonEC2",
             f"{p}{unused}:{instance}", "RunInstances", arn, "Hrs", rate, 24 * count,
             instance_type=instance, **kw),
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


def on_day(
    lines: list[rules.BilledUsage], day: date, usage: str, **change: Any
) -> list[rules.BilledUsage]:
    """The bill with one day's line of this usage type changed."""
    return [
        dataclasses.replace(x, **change) if x.day == day and x.usage_type.endswith(usage) else x
        for x in lines
    ]


# --- what the rules read ----------------------------------------------------------------


def loaded(service: str, usage_type: str) -> bool:
    """``load_billing`` keeps a line when its usage type matches BILLED_USAGE_TYPES, or the
    pattern for its service (PostgreSQL ``~*``; the same syntax in Python here)."""
    patterns = [billing.BILLED_USAGE_TYPES]
    if service in billing.SERVICE_USAGE_TYPES:
        patterns.append(billing.SERVICE_USAGE_TYPES[service])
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
        ("TimedBackupStorage-ByteHrs", "AmazonDynamoDB", False),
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
        ("EnhancedFanoutHour", "AmazonKinesis", False),
        ("Storage-ShardHour", "AmazonKinesisFirehose", False),
        ("USE1-ClientVPN-EndpointHours", "AmazonVPC", True),
        ("EUW2-ClientVPN-ConnectionHours", "AmazonVPC", True),
        ("Lambda-Provisioned-Concurrency", "AWSLambda", True),
        ("EUW2-Lambda-Provisioned-Concurrency-ARM", "AWSLambda", True),
        ("Lambda-Provisioned-GB-Second", "AWSLambda", True),
        ("APS1-Lambda-Provisioned-GB-Second-ARM", "AWSLambda", True),
        ("Lambda-GB-Second", "AWSLambda", False),  # on-demand duration: not R16's
        ("Request", "AWSLambda", False),
        ("Lambda-Provisioned-Concurrency", "AmazonEC2", False),
        # Unchanged from the first set (#224).
        ("EU-TimedStorage-ByteHrs", "AmazonS3", True),
        ("USE1-VpcEndpoint-Hours", "AmazonVPC", True),
    ],
)
def test_the_bill_lines_the_new_rules_load(usage_type: str, service: str, loads: bool) -> None:
    assert loaded(service, usage_type) is loads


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
    # The scan shows other IOPS than the bill's newest day: changed since, so the bill's
    # IOPS (and the rollback built from them) may be wrong.
    assert found(run(lines, [volume(iops=8_000)]), IO1) == []
    other = volume(account=DEV[0])  # the same ID in another account is another volume
    assert found(run(lines, [other]), IO1) == []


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
    on_demand = [*streams()[1:], kinesis("od", "OnDemand-StreamHour", "StreamHr", 0.04, 24)]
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
    # Billed on the window's first day and the last ten (gaps): low confidence.
    gaps = [x for x in bill(streams()) if x.day.day == 1 or x.day.day > 20]
    c = one(run(gaps), KDS)
    assert c.confidence == "low" and c.savings == pytest.approx(43.8, abs=0.01)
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
    gaps = [x for x in bill(vpn_endpoints(3)) if x.day.day == 1 or x.day.day > 20]
    c = one(run(gaps), CVPN_RULE)
    assert c.confidence == "low" and c.savings == pytest.approx(3 * 0.10 * HOURS_PER_MONTH)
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
    assert c.fix["steps"] == [
        f"aws ec2 describe-capacity-reservations --capacity-reservation-ids {CR} "
        f"--region us-east-1 > {CR}.json",
        f"aws ec2 cancel-capacity-reservation --capacity-reservation-id {CR} --region us-east-1",
    ]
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
    # Cancelled on 25 Sep, while the bill runs to 30 Sep.
    gone = until(lines, date(2026, 9, 25)) + bill(streams())
    assert max(x.day for x in gone) == date(2026, 9, 30)
    assert found(run(gone), ODCR) == []


def test_capacity_reservation_aws_already_discounts_is_left_alone() -> None:
    # A Savings Plan covers the unused hours: cancelling frees the commitment for other
    # usage, which is not a saving the bill can prove.
    covered = bill(odcr(sp_covered=True))
    assert any(x.covered_cost > 0 for x in covered)
    assert found(run(covered), ODCR) == []
    # A Capacity Block is paid up front: its unused hours bill nothing.
    assert found(run(bill(odcr(rate=0.0))), ODCR) == []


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
    gaps = [x for x in bill(odcr()) if x.day.day == 1 or x.day.day > 20]
    c = one(run(gaps), ODCR)
    assert c.confidence == "low" and c.savings == pytest.approx(2 * 0.096 * HOURS_PER_MONTH)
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
    c = one(run(bill(provisioned(), tags={"env": "prod"})), PC)
    # The resource is the bill's resource ID exactly: the fingerprint carries the ARN.
    assert (c.resource.resource_type, c.resource.resource_id) == ("lambda_function", FN_ARN)
    assert c.resource.arn == FN_ARN and not c.resource.in_inventory
    # 10 x 1 GB x 86,400 s = 864,000 GB-seconds a day x 0.0000041667 = 3.60 a day, 30 days.
    assert c.savings == pytest.approx(864_000 * 0.0000041667 * 30, abs=0.01)
    assert c.cost_after == 0.0 and c.confidence == "high" and c.basis == "effective_rate"
    e = evidence(c)
    assert e["provisionedConcurrencyUsd"] == pytest.approx(c.savings, abs=1e-9)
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
    arm = one(run(bill(provisioned(arm=True, rate=0.0000033334))), PC)
    assert arm.savings == pytest.approx(864_000 * 0.0000033334 * 30, abs=0.01)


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
    assert [c.resource.account_id for c in found(run(bill(provisioned(), other)), PC)] == [PROD[0]]


def test_lambda_provisioned_concurrency_needs_the_whole_window() -> None:
    # Enabled on 2 Sep or 28 Sep: 30 days without a request are not shown yet.
    for first in (date(2026, 9, 2), date(2026, 9, 28)):
        assert found(run(since(bill(provisioned()), first)), PC) == []
    assert one(run(since(bill(provisioned()), date(2026, 9, 1))), PC).confidence == "high"
    # Billed on the window's first day and the last ten (gaps): low confidence, the charge
    # billed in the window.
    gaps = [x for x in bill(provisioned()) if x.day.day == 1 or x.day.day > 20]
    c = one(run(gaps), PC)
    assert c.confidence == "low"
    assert c.savings == pytest.approx(11 * 864_000 * 0.0000041667, abs=0.01)
    # Removed on 25 Sep while the bill runs to 30 Sep: nothing to do.
    assert found(run(until(bill(provisioned()), date(2026, 9, 25)) + bill(streams())), PC) == []


def test_lambda_two_idle_aliases_are_two_recommendations() -> None:
    """Provisioned concurrency on two aliases, billed under each alias's ARN (the bill's
    resource ID kept exactly, qualifier included): one recommendation each, with its own
    charge and its own --qualifier. If either alias served a request, the function is left
    alone: provisioned duration under any ID of the function counts for all of them."""
    live, beta = f"{FN_ARN}:live", f"{FN_ARN}:beta"
    lines = bill(provisioned(10, rid=live), provisioned(2, rid=beta))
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
    # 0.0000041667 x 8,064 GB-seconds a day x 30 = 1.008; 7,992 a day = 0.999.
    small = one(run(bill(provisioned(1, 8_064 / 86_400))), PC)
    assert small.savings == pytest.approx(1.008, abs=0.001)
    assert found(run(bill(provisioned(1, 7_992 / 86_400))), PC) == []
    # A line whose resource ID is not a Lambda function (fail closed: unattributed).
    assert found(run(bill(provisioned(rid=""))), PC) == []
    assert found(run(bill(provisioned(rid="arn:aws:lambda:us-east-1:111:layer:x:1"))), PC) == []
    # Billed by the function's name, as the CUR column page describes: kept as it is.
    named = one(run(bill(provisioned(rid=FN))), PC)
    assert named.resource.resource_id == FN and named.resource.arn is None


def test_lambda_provisioned_concurrency_a_savings_plan_covers() -> None:
    """Compute Savings Plans apply to Lambda: covered provisioned concurrency bills its
    effective (discounted) cost, which is the saving, with a note; R8 nets it."""
    c = one(run(bill(provisioned(sp_covered=True))), PC)
    assert "covered_by_savings_plan" in c.confidence_notes
    full = one(run(bill(provisioned())), PC).savings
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
    return [*io1(), *dynamodb(), *streams(), *vpn_endpoints(), *odcr(), provisioned()]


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


# --- from the database to the API ---------------------------------------------------------

INSERT = (
    "INSERT INTO cost_resource_daily (tenant_id, connection_id, provider, usage_date, "
    "billing_period, provider_account_id, service_code, region_id, usage_type, resource_id, "
    "effective_cost_usd, usage_quantity, sp_effective_usd, ri_effective_usd) VALUES (%s, %s, "
    "'aws', %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)"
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
    t = reserved(table(everything(), eu, odcr(arn=covered_cr, tag="sp", sp_covered=True)),
                 "EU-WriteCapacityUnit-Hrs", eu_table)  # fmt: skip
    rows = resource_rows(t)
    assert any(x.ri_effective > 0 for x in rows) and any(x.sp_effective > 0 for x in rows)
    decoys = [
        ("AmazonDynamoDB", "TimedBackupStorage-ByteHrs", TABLE_ARN),
        ("AmazonCloudWatch", "TimedStorage-ByteHrs", "/aws/lambda/x"),
        ("AmazonKinesis", "EnhancedFanoutHour", f"{STREAM_ARN}/consumer/app:1"),
        ("AmazonEC2", "BoxUsage:m5.large", "i-0123456789abcdef0"),
        ("AmazonEC2", "EBS:VolumeUsage.gp3", "vol-0gp3000000000001"),
        ("AWSLambda", "Lambda-GB-Second", FN_ARN),
    ]
    for x in rows:
        owner_sql(INSERT, tenant, connection, x.usage_date, x.usage_date.replace(day=1),
                  x.account_id, x.service_code, x.region_id, x.usage_type, x.resource_id,
                  x.effective_cost, x.usage_quantity, x.sp_effective, x.ri_effective)  # fmt: skip
    for service, usage_type, rid in decoys:
        owner_sql(INSERT, tenant, connection, date(2026, 9, 30), date(2026, 9, 1), PROD[0],
                  service, "us-east-1", usage_type, rid, 5, 100, 0, 0)  # fmt: skip

    async with get_sessionmaker()() as session, session.begin():
        await scope(session, tenant_id=uuid.UUID(tenant))
        loaded_lines = await billing.load_billing(session)
    assert len(loaded_lines) == len(rows)  # every line of the bill, none of the decoys
    assert sorted((x.day, x.usage_type, x.resource_id, x.covered_cost) for x in loaded_lines) == (
        sorted((x.usage_date, x.usage_type, x.resource_id, float(x.sp_effective + x.ri_effective))
               for x in rows)
    )  # fmt: skip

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
