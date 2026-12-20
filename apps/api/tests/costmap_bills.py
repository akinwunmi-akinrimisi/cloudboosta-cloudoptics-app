"""Bills for the cost map's fixture accounts, made by the real CUR fixture and real ingestion.

``bill(resources, ...)`` runs ``cur_fixture.generate`` for the given resources (with split rows
when asked), normalises and aggregates it with ``ingestion.focus`` / ``ingestion.aggregate``
exactly as an export is ingested, and returns the aggregates. ``lines``/``splits`` turn them into
the join's ``BillLine``/``SplitLine`` over a period, as ``costs.compute_costs`` does in SQL.
Nothing here hand-writes a bill line.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any

from cloudoptics.costmap.costjoin import BillLine, SplitLine
from cloudoptics.ingestion.aggregate import DailyAggregator
from cloudoptics.ingestion.focus import normalise
from cur_fixture import BillingPeriod, ContainerTask, NatAllocation, Resource, generate

ACCOUNT = ("111122223333", "map-fixture")
REGION = "us-east-1"
NOV = BillingPeriod(2026, 11)


def res(
    scenario: str,
    product: str,
    usage_type: str,
    resource_id: str,
    daily_cost: float,
    *,
    tags: dict[str, str] | None = None,
    region: str = REGION,
    account: tuple[str, str] = ACCOUNT,
) -> Resource:
    """One billed resource: ``daily_cost`` USD a day (rate 1, amount = cost)."""
    return Resource(
        scenario,
        account,
        region,
        "",
        product,
        usage_type,
        "Op",
        resource_id,
        "Units",
        1.0,
        daily_cost,
        tags or {},
    )


@dataclass
class Bill:
    agg: DailyAggregator
    period: BillingPeriod

    def lines(self, start: date | None = None, through: date | None = None) -> list[BillLine]:
        sums: dict[tuple[Any, ...], Decimal] = defaultdict(Decimal)
        # As costs.BILL_LINES: a list cost is None unless every row has one (review I2).
        lists: dict[tuple[Any, ...], Decimal | None] = {}
        sps: dict[tuple[Any, ...], Decimal] = defaultdict(Decimal)
        ris: dict[tuple[Any, ...], Decimal] = defaultdict(Decimal)
        for r in self.agg.resource_rows():
            if (start and r.usage_date < start) or (through and r.usage_date > through):
                continue
            key = (r.account_id, r.region_id, r.service_code, r.usage_type, r.resource_id)
            full = (*key, r.tag_set_hash)
            sums[full] += r.effective_cost
            known = lists.get(full, Decimal(0))
            lists[full] = None if known is None or r.list_cost is None else known + r.list_cost
            sps[full] += r.sp_effective
            ris[full] += r.ri_effective
        return [
            BillLine(
                account_id=k[0],
                region=k[1],
                service_code=k[2],
                usage_type=k[3],
                resource_id=k[4],
                cost_usd=v,
                tags=dict(self.agg.tag_sets.get(k[5], {})) if k[5] else {},
                list_usd=lists.get(k),
                sp_usd=sps[k],
                ri_usd=ris[k],
            )
            for k, v in sorted(sums.items(), key=lambda kv: repr(kv[0]))
        ]

    def splits(self) -> list[SplitLine]:
        sums: dict[tuple[Any, ...], Decimal] = defaultdict(Decimal)
        first: dict[tuple[Any, ...], date] = {}
        for r in self.agg.split_rows():
            if r.kind not in ("container", "networking"):
                continue
            key = (
                r.kind,
                r.account_id,
                r.region_id,
                r.parent_resource_id,
                r.resource_id,
                r.usage_type,
                r.tag_set_hash,
            )
            cost = r.split_cost + r.unused_cost if r.kind == "container" else r.split_cost
            sums[key] += cost
            first[key] = min(first.get(key, r.usage_date), r.usage_date)
        return [
            SplitLine(
                kind=k[0],
                account_id=k[1],
                region=k[2],
                parent_resource_id=k[3],
                resource_id=k[4],
                usage_type=k[5],
                cost_usd=v,
                first_day=first[k],
                tags=dict(self.agg.tag_sets.get(k[6], {})) if k[6] else {},
            )
            for k, v in sorted(sums.items(), key=lambda kv: repr(kv[0]))
        ]


def bill(
    resources: list[Resource],
    *,
    period: BillingPeriod = NOV,
    split: bool = False,
    tasks: tuple[ContainerTask, ...] = (),
    nats: tuple[NatAllocation, ...] = (),
    split_from_day: int = 1,
) -> Bill:
    table = generate(
        period,
        resources=resources,
        split=split,
        tasks=tasks,
        nats=nats,
        split_from_day=split_from_day,
    ).table
    agg = DailyAggregator()
    for batch in table.to_batches(max_chunksize=5000):
        agg.update(normalise(batch))
    return Bill(agg, period)


def three_tier_resources() -> list[Resource]:
    """The three-tier account's bill: instances, volumes, a NAT gateway billed on its ARN (the
    ADR-023 section 5 documented form), the ALB, RDS, an S3 bucket and prefix, data transfer
    with and without a resource id, and one instance the map does not know."""
    nat = "arn:aws:ec2:us-east-1:111122223333:natgateway/nat-0a3t00000000000a"
    alb = (
        "arn:aws:elasticloadbalancing:us-east-1:111122223333:loadbalancer/app/shop-alb/"
        "50dc6c495c0c9188"
    )
    rds = "arn:aws:rds:us-east-1:111122223333:db:shop-db"
    prefix = "arn:aws:s3:::shop-prod-flowlogs/logs/"
    return [
        res("web-1", "AmazonEC2", "USE1-BoxUsage:t3.medium", "i-0a3tweb00000000001", 1.0),
        res("web-2", "AmazonEC2", "USE1-BoxUsage:t3.medium", "i-0a3tweb00000000002", 1.0),
        res("vol-1", "AmazonEC2", "USE1-EBS:VolumeUsage.gp3", "vol-0a3tweb0000000001", 0.25),
        res("vol-2", "AmazonEC2", "USE1-EBS:VolumeUsage.gp3", "vol-0a3tweb0000000002", 0.25),
        res("nat-h", "AmazonEC2", "USE1-NatGateway-Hours", nat, 1.08),
        res("nat-b", "AmazonEC2", "USE1-NatGateway-Bytes", nat, 0.5),
        res("alb-h", "AWSELB", "USE1-LoadBalancerUsage", alb, 0.54),
        res("alb-l", "AWSELB", "USE1-LCUUsage", alb, 0.2),
        res("db", "AmazonRDS", "USE1-InstanceUsage:db.t3.medium", rds, 1.6),
        res("s3", "AmazonS3", "USE1-TimedStorage-ByteHrs", "shop-prod-flowlogs", 0.1),
        res("s3-p", "AmazonS3", "USE1-Requests-Tier1", prefix, 0.05),
        res("dt-id", "AmazonEC2", "USE1-DataTransfer-Regional-Bytes", "i-0a3tweb00000000001", 0.03),
        res("dt-blank", "AWSDataTransfer", "USE1-DataTransfer-Out-Bytes", "", 0.4),
        res("gone", "AmazonEC2", "USE1-BoxUsage:t3.large", "i-0gone000000000001", 2.0),
    ]
