"""Build a deterministic CUR 2.0 table for one billing period.

The fixture models a small African scale-up: a payer account, a prod and a dev member
account, resources in af-south-1, eu-west-1 and the Lagos Local Zone, Savings Plan
coverage, Activate credits, a tax line and (optionally) a restatement.

Prices are illustrative, not AWS list prices. Engines and ingestion tests must assert on
relationships (e.g. "NAT hours billed, zero bytes") rather than on exact AWS prices.
"""

from __future__ import annotations

import calendar
import hashlib
import random
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, get_args

import pyarrow as pa

from cur_fixture.schema import CAPACITY_RESERVATION_FIELDS, CUR2_SCHEMA, CUR2_SPLIT_SCHEMA

PAYER = ("111111111111", "cloudoptics-demo-payer")
PROD = ("222222222222", "demo-prod")
DEV = ("333333333333", "demo-dev")

SP_ARN = "arn:aws:savingsplans::111111111111:savingsplan/0f0e0d0c-demo-compute-sp"
SP_DISCOUNT = 0.28  # covered usage costs 72% of on-demand
SP_UTILISATION = 0.90  # 10% of the commitment is unused
TAX_RATE = 0.075  # illustrative VAT


@dataclass(frozen=True)
class BillingPeriod:
    year: int
    month: int

    @classmethod
    def parse(cls, value: str) -> BillingPeriod:
        year, month = value.split("-")
        return cls(int(year), int(month))

    @property
    def start(self) -> datetime:
        return datetime(self.year, self.month, 1, tzinfo=UTC)

    @property
    def days(self) -> int:
        return calendar.monthrange(self.year, self.month)[1]

    @property
    def end(self) -> datetime:
        return self.start + timedelta(days=self.days)

    @property
    def label(self) -> str:
        return f"{self.year:04d}-{self.month:02d}"


@dataclass(frozen=True)
class Resource:
    """One billed resource and the recommendation it should trigger (if any)."""

    scenario: str
    account: tuple[str, str]
    region: str
    az: str
    product_code: str
    usage_type: str
    operation: str
    resource_id: str
    unit: str
    rate: float  # USD per unit
    daily_amount: float  # units per day
    tags: dict[str, str] = field(default_factory=dict)
    instance_type: str = ""
    sp_covered: bool = False
    jitter: float = 0.0  # +/- fraction applied per day
    # A Capacity Reservation's line (UnusedBox, Reservation, ...): its status and type as the
    # capacity reservation columns give them; the ARN is the resource ID. Empty: not one.
    capacity_reservation_status: str = ""
    capacity_reservation_type: str = ""
    expected_rules: tuple[str, ...] = ()
    note: str = ""


def _resources(period: BillingPeriod) -> list[Resource]:
    gb_month = 1.0 / period.days  # storage is billed in GB-Mo, prorated per day
    return [
        Resource(
            "prod-web-sp-covered",
            PROD,
            "af-south-1",
            "af-south-1a",
            "AmazonEC2",
            "AFS1-BoxUsage:m5.xlarge",
            "RunInstances",
            "i-0prodweb000000001",
            "Hrs",
            0.252,
            24,
            {"env": "prod", "app": "web"},
            "m5.xlarge",
            sp_covered=True,
            note="Covered by the Compute Savings Plan; context for R8",
        ),
        Resource(
            "dev-api-24x7",
            DEV,
            "af-south-1",
            "af-south-1b",
            "AmazonEC2",
            "AFS1-BoxUsage:t3.large",
            "RunInstances",
            "i-0devapi0000000001",
            "Hrs",
            0.1092,
            24,
            {"env": "dev", "app": "api"},
            "t3.large",
            expected_rules=("R7",),
            note="Non-prod running 24/7",
        ),
        Resource(
            "prod-legacy-m4",
            PROD,
            "eu-west-1",
            "eu-west-1a",
            "AmazonEC2",
            "EU-BoxUsage:m4.large",
            "RunInstances",
            "i-0legacym400000001",
            "Hrs",
            0.111,
            24,
            {"env": "prod", "app": "reports"},
            "m4.large",
            expected_rules=("R6",),
            note="Previous generation",
        ),
        Resource(
            "lagos-lz-edge",
            PROD,
            "af-south-1",
            "af-south-1-los-1a",
            "AmazonEC2",
            "AFS1-LOS1-BoxUsage:c6i.large",
            "RunInstances",
            "i-0lagosedge0000001",
            "Hrs",
            0.11,
            24,
            {"env": "prod", "app": "edge"},
            "c6i.large",
            note="Local Zone usage; usage-type prefix to verify against a real export",
        ),
        Resource(
            "dev-unattached-gp2",
            DEV,
            "af-south-1",
            "af-south-1a",
            "AmazonEC2",
            "AFS1-EBS:VolumeUsage.gp2",
            "CreateVolume-Gp2",
            "vol-0devunattached01",
            "GB-Mo",
            0.1309,
            100 * gb_month,
            {"env": "dev"},
            expected_rules=("R1", "R3"),
            note="R1 needs inventory state 'available'; CUR alone cannot show attachment",
        ),
        Resource(
            "prod-db-gp2",
            PROD,
            "af-south-1",
            "af-south-1a",
            "AmazonEC2",
            "AFS1-EBS:VolumeUsage.gp2",
            "CreateVolume-Gp2",
            "vol-0proddata000001",
            "GB-Mo",
            0.1309,
            500 * gb_month,
            {"env": "prod", "app": "db"},
            expected_rules=("R3",),
        ),
        Resource(
            "old-snapshot",
            PROD,
            "af-south-1",
            "",
            "AmazonEC2",
            "AFS1-EBS:SnapshotUsage",
            "CreateSnapshot",
            "snap-0oldorphan0000001",
            "GB-Mo",
            0.0595,
            250 * gb_month,
            {"env": "prod"},
            expected_rules=("R1",),
            note="R1b/old snapshot needs inventory age and source",
        ),
        Resource(
            "idle-eip",
            PROD,
            "af-south-1",
            "",
            "AmazonVPC",
            "AFS1-PublicIPv4:IdleAddress",
            "IdleAddress",
            "eipalloc-0idle000000001",
            "Hrs",
            0.005,
            24,
            {},
            expected_rules=("R2",),
        ),
        Resource(
            "idle-nat-hours",
            DEV,
            "af-south-1",
            "",
            "AmazonEC2",
            "AFS1-NatGateway-Hours",
            "NatGateway",
            "nat-0idle00000000001",
            "Hrs",
            0.065,
            24,
            {"env": "dev"},
            expected_rules=("R10",),
            note="No NatGateway-Bytes rows for this gateway",
        ),
        Resource(
            "busy-nat-hours",
            PROD,
            "af-south-1",
            "",
            "AmazonEC2",
            "AFS1-NatGateway-Hours",
            "NatGateway",
            "nat-0busy00000000001",
            "Hrs",
            0.065,
            24,
            {"env": "prod"},
        ),
        Resource(
            "busy-nat-bytes",
            PROD,
            "af-south-1",
            "",
            "AmazonEC2",
            "AFS1-NatGateway-Bytes",
            "NatGateway",
            "nat-0busy00000000001",
            "GB",
            0.065,
            180,
            {"env": "prod"},
            jitter=0.25,
        ),
        Resource(
            "rds-pg11-instance",
            PROD,
            "af-south-1",
            "af-south-1a",
            "AmazonRDS",
            "AFS1-InstanceUsage:db.m5.large",
            "CreateDBInstance:0014",
            "arn:aws:rds:af-south-1:222222222222:db:ledger-pg11",
            "Hrs",
            0.233,
            24,
            {"env": "prod", "app": "ledger"},
            "db.m5.large",
        ),
        Resource(
            "rds-pg11-extended-support",
            PROD,
            "af-south-1",
            "",
            "AmazonRDS",
            "AFS1-ExtendedSupport:Yr1-Yr2:PostgreSQL11",
            "ExtendedSupport",
            "arn:aws:rds:af-south-1:222222222222:db:ledger-pg11",
            "vCPU-Hrs",
            0.1,
            48,
            {"env": "prod", "app": "ledger"},
            expected_rules=("R6b",),
            note="Usage-type naming to verify against a real export",
        ),
        Resource(
            "eks-cluster-hours",
            PROD,
            "af-south-1",
            "",
            "AmazonEKS",
            "AFS1-AmazonEKS-Hours:perCluster",
            "CreateOperation",
            "arn:aws:eks:af-south-1:222222222222:cluster/payments",
            "Hours",
            0.1,
            24,
            {"env": "prod", "app": "payments"},
        ),
        Resource(
            "eks-extended-support",
            PROD,
            "af-south-1",
            "",
            "AmazonEKS",
            "AFS1-AmazonEKS-Hours:extendedSupport",
            "ExtendedSupport",
            "arn:aws:eks:af-south-1:222222222222:cluster/payments",
            "Hours",
            0.5,
            24,
            {"env": "prod", "app": "payments"},
            expected_rules=("R6b",),
            note="Kubernetes version past standard support; usage-type naming to verify",
        ),
    ]


@dataclass(frozen=True)
class ContainerTask:
    """An ECS task (or EKS pod) on an EC2 instance, for split cost allocation rows.

    ``share`` is the part of the instance's daily cost the task reserved; AWS gives each task
    that part as ``split_line_item_split_cost`` and spreads the instance's unused cost over the
    tasks in proportion (``split_line_item_unused_cost``), so split + unused over the tasks is
    the instance's cost (example-split-cost-allocation-data, read 16 Dec 2026).
    """

    parent: str  # the instance id (split_line_item_parent_resource_id)
    cluster: str
    task_id: str
    share: float
    service: str = ""  # aws:ecs:serviceName (only with enableECSManagedTags)
    namespace: str = ""  # EKS pods: aws:eks:namespace
    eks: bool = False


@dataclass(frozen=True)
class NatAllocation:
    """One allocated row of a NAT gateway's traffic (networking flexible cost allocation).

    ``resource_id`` is the instance or ENI that sent the traffic; an empty one is the
    "(unattributed)" row (example-split-cost-allocation-data-networking, read 16 Dec 2026).
    """

    nat: str  # the NAT gateway id; the parent is its ARN, as on the example page
    resource_id: str
    share: float  # of the gateway's bytes cost that day


DEFAULT_TASKS = (
    ContainerTask("i-0devapi0000000001", "web", "0a1b2c3d4e5f60718293a4b5c6d7e8f9", 0.4, "api"),
    ContainerTask("i-0devapi0000000001", "web", "1a1b2c3d4e5f60718293a4b5c6d7e8f9", 0.2, "worker"),
)
DEFAULT_NAT = (
    NatAllocation("nat-0busy00000000001", "i-0prodweb000000001", 0.5),
    NatAllocation("nat-0busy00000000001", "eni-0prodapp00000001", 0.3),
    NatAllocation("nat-0busy00000000001", "", 0.2),
)


def _arn_nat(account: str, region: str, nat: str) -> str:
    return f"arn:aws:ec2:{region}:{account}:natgateway/{nat}"


def _split_rows(
    row: dict[str, Any],
    res: Resource,
    cost: float,
    tasks: tuple[ContainerTask, ...],
    nats: tuple[NatAllocation, ...],
    day_start: datetime,
) -> list[dict[str, Any]]:
    """Split rows for one parent line: extra rows, UnblendedCost 0, the parent keeps its cost
    ("Adding them to the unblended cost total counts that cost twice")."""
    out: list[dict[str, Any]] = []
    blank = {
        "line_item_unblended_cost": 0.0,
        "line_item_blended_cost": 0.0,
        "line_item_net_unblended_cost": 0.0,
        "pricing_public_on_demand_cost": 0.0,
        "savings_plan_savings_plan_a_r_n": "",
        "savings_plan_savings_plan_effective_cost": 0.0,
    }
    on_parent = [t for t in tasks if t.parent == res.resource_id]
    if on_parent and "BoxUsage" in res.usage_type:
        used = sum(t.share for t in on_parent)
        unused = max(cost * (1 - used), 0.0)
        prefix = res.usage_type.split("-", 1)[0] + "-" if "-" in res.usage_type else ""
        for t in on_parent:
            split_cost = round(cost * t.share, 6)
            task_unused = round(unused * t.share / used, 6) if used else 0.0
            service = "AmazonEKS" if t.eks else "AmazonECS"
            kind = "EKS" if t.eks else "ECS"
            if t.eks:
                arn = (
                    f"arn:aws:eks:{res.region}:{res.account[0]}:pod/"
                    f"{t.cluster}/{t.namespace}/{t.task_id}"
                )
                tags = [("aws_eks_cluster_name", t.cluster), ("aws_eks_namespace", t.namespace)]
            else:
                arn = f"arn:aws:ecs:{res.region}:{res.account[0]}:task/{t.cluster}/{t.task_id}"
                tags = [("aws_ecs_cluster_name", t.cluster)]
                if t.service:
                    tags.append(("aws_ecs_service_name", t.service))
            # vCPU and memory rows, weighted 9:1 as on the AWS example page.
            for dim, weight in (("vCPU-Hours", 0.9), ("GB-Hours", 0.1)):
                out.append(
                    row
                    | blank
                    | {
                        "identity_line_item_id": _line_id("split", t.task_id, dim, day_start),
                        "line_item_product_code": service,
                        "product_servicecode": service,
                        "line_item_usage_type": f"{prefix}{kind}-EC2-{dim}",
                        "line_item_operation": f"{kind}Task-EC2",
                        "line_item_resource_id": arn,
                        "line_item_line_item_description": f"{kind} task split",
                        "resource_tags": sorted(tags),
                        "split_line_item_parent_resource_id": res.resource_id,
                        "split_line_item_split_cost": round(split_cost * weight, 6),
                        "split_line_item_unused_cost": round(task_unused * weight, 6),
                        "split_line_item_split_usage": round(24 * t.share * weight, 6),
                    }
                )
    on_nat = [n for n in nats if n.nat == res.resource_id]
    if on_nat and res.usage_type.endswith("NatGateway-Bytes"):
        parent = _arn_nat(res.account[0], res.region, res.resource_id)
        for n in on_nat:
            tags = [
                (
                    "aws_networking_fca_allocated_account",
                    res.account[0] if n.resource_id else "(unattributed)",
                )
            ]
            out.append(
                row
                | blank
                | {
                    "identity_line_item_id": _line_id("nat-split", n.resource_id, day_start),
                    "line_item_resource_id": n.resource_id or parent,
                    "line_item_line_item_description": "NAT gateway traffic split",
                    "resource_tags": tags,
                    "split_line_item_parent_resource_id": parent,
                    "split_line_item_split_cost": round(cost * n.share, 6),
                    "split_line_item_unused_cost": 0.0,
                    "split_line_item_split_usage": round(res.daily_amount * n.share, 6),
                }
            )
    return out


def _line_id(*parts: object) -> str:
    return hashlib.sha256("|".join(map(str, parts)).encode()).hexdigest()[:32]


#: What a SavingsPlanNegation line is grouped by. AWS: "grouped at the hourly level by
#: SavingsPlanARN, Operation, Usage Type, and Availability Zone. Therefore, one
#: SavingsPlanNegation line item might correspond to multiple SavingsPlanCoveredUsage line
#: items" (cur-sp.html, read 26 Dec 2026). The fixture is daily, so per day; its example's
#: description ("SavingsPlanNegation used by AccountId : ... and UsageSku : ...") names one
#: account and one usage SKU, so per usage account, product and Region too.
NEGATION_GROUP = (
    "savings_plan_savings_plan_a_r_n",
    "line_item_operation",
    "line_item_usage_type",
    "line_item_availability_zone",
    "line_item_usage_account_id",
    "line_item_product_code",
    "product_region_code",
)
_NEGATED_COSTS = (
    "line_item_unblended_cost",
    "line_item_blended_cost",
    "line_item_net_unblended_cost",
)
#: Whether a SavingsPlanNegation line carries resource tags. AWS does not document it (cur-sp.html
#: and the CUR 2.0 line item and resource tag columns, read 30 Dec 2026); a third-party report,
#: Red Hat COST-5098, says real negation lines have no tags (COST-5148: no resource IDs).
#: ``shared``: the covered lines' tags when every covered line of the group has the same, else
#: none (the default). ``none``: an empty ``resource_tags`` map on every negation line.
NegationTags = Literal["shared", "none"]


def _negation(covered: dict[str, Any], line_id: str) -> dict[str, Any]:
    """The SavingsPlanNegation line for a group whose first covered line is ``covered``.

    The shape AWS documents (cur-sp.html and the CUR 2.0 line item columns, read 26 Dec 2026;
    the column table is in ``tests/test_negation_shape.py``, which guards it): the covered
    usage amount and unblended cost negated (UsageAmount 1 + 0.5 covered, -1.5 on the
    negation), the same Savings Plan ARN, usage type, operation, Availability Zone and hour, no
    SavingsPlanEffectiveCost (it applies to covered usage only), and no resource ID: the line is
    grouped by the columns above, not by resource. The unblended rate stays the covered rate,
    so UnblendedCost = UnblendedRate x UsageAmount holds. Not documented, so kept as before: no
    public on-demand cost, the covered line's pricing unit, product columns and tags (which
    ``generate(..., negation_tags="none")`` drops: ``NegationTags``).
    """
    cost = covered["line_item_unblended_cost"]
    sku = _line_id(
        "sku", covered["line_item_product_code"], covered["product_region_code"],
        covered["line_item_usage_type"], covered["line_item_operation"],
    )[:16].upper()  # fmt: skip
    return covered | {
        "identity_line_item_id": line_id,
        "line_item_line_item_type": "SavingsPlanNegation",
        "line_item_resource_id": "",
        "line_item_usage_amount": -covered["line_item_usage_amount"],
        **{c: -cost for c in _NEGATED_COSTS},
        "line_item_line_item_description": (
            f"SavingsPlanNegation used by AccountId : {covered['line_item_usage_account_id']} "
            f"and UsageSku : {sku}"
        ),
        "pricing_public_on_demand_cost": 0.0,
        "savings_plan_savings_plan_effective_cost": 0.0,
    }


def _join_negation(negation: dict[str, Any], covered: dict[str, Any]) -> None:
    """Add a further covered line of the group to its negation: usage and cost summed (to the
    fixture's 6 places), and tags only where every covered line of the group has the same."""
    negation["line_item_usage_amount"] = round(
        negation["line_item_usage_amount"] - covered["line_item_usage_amount"], 6
    )
    for c in _NEGATED_COSTS:
        negation[c] = round(negation[c] - covered["line_item_unblended_cost"], 6)
    if negation["resource_tags"] != covered["resource_tags"]:
        negation["resource_tags"] = []


def _base_row(period: BillingPeriod, day_start: datetime, day_end: datetime) -> dict[str, Any]:
    return {
        "identity_time_interval": f"{day_start:%Y-%m-%dT%H:%M:%SZ}/{day_end:%Y-%m-%dT%H:%M:%SZ}",
        "bill_bill_type": "Anniversary",
        "bill_billing_entity": "AWS",
        "bill_billing_period_start_date": period.start,
        "bill_billing_period_end_date": period.end,
        "bill_payer_account_id": PAYER[0],
        "bill_payer_account_name": PAYER[1],
        "line_item_usage_start_date": day_start,
        "line_item_usage_end_date": day_end,
        "line_item_currency_code": "USD",
        "line_item_availability_zone": "",
        "product_instance_type": "",
        "resource_tags": [],
        "savings_plan_savings_plan_a_r_n": "",
        "savings_plan_savings_plan_effective_cost": 0.0,
    }


def _days(period: BillingPeriod) -> Iterator[tuple[datetime, datetime]]:
    for d in range(period.days):
        start = period.start + timedelta(days=d)
        yield start, start + timedelta(days=1)


@dataclass(frozen=True)
class Fixture:
    period: BillingPeriod
    version: int
    table: pa.Table
    expectations: list[dict[str, Any]]


def _with_capacity_reservation(row: dict[str, Any], by_line: dict[str, Resource]) -> dict[str, Any]:
    """The row with the capacity reservation columns: set on a reservation's usage lines
    (Usage, SavingsPlanCoveredUsage, DiscountedUsage), empty on every other row."""
    res = by_line.get(row["identity_line_item_id"])
    usage = row["line_item_line_item_type"] in ("Usage", "SavingsPlanCoveredUsage",
                                                "DiscountedUsage")  # fmt: skip
    if res is None or not usage:
        return row | {
            "capacity_reservation_capacity_reservation_arn": res.resource_id if res else "",
            "capacity_reservation_capacity_reservation_status": "",
            "capacity_reservation_capacity_reservation_type": "",
        }
    return row | {
        "capacity_reservation_capacity_reservation_arn": res.resource_id,
        "capacity_reservation_capacity_reservation_status": res.capacity_reservation_status,
        "capacity_reservation_capacity_reservation_type": res.capacity_reservation_type,
    }


def generate(
    period: BillingPeriod,
    seed: int = 7,
    restate: bool = False,
    *,
    split: bool = False,
    resources: list[Resource] | None = None,
    tasks: tuple[ContainerTask, ...] = DEFAULT_TASKS,
    nats: tuple[NatAllocation, ...] = DEFAULT_NAT,
    split_from_day: int = 1,
    negation_tags: NegationTags = "shared",
    capacity_reservation: bool = False,
) -> Fixture:
    """Generate one billing period. ``restate=True`` produces version 2 with a refund added.

    ``split=True``: the export includes split cost allocation data. Every row gets the
    ``split_line_item_*`` columns (empty on ordinary rows) and the container and NAT split
    rows are added from ``split_from_day`` on (AWS prepares them from the opt-in onward; it
    never backfills). The ordinary rows are exactly those of ``split=False``.
    ``resources``: bill these instead of the default scale-up's resources.
    ``negation_tags``: the tags on SavingsPlanNegation lines (``NegationTags``). ``"none"``
    writes the same rows with every negation line's ``resource_tags`` empty; nothing else
    changes. The default, ``"shared"``, is the bill as before.
    ``capacity_reservation=True``: the export includes capacity reservation data: every row
    gets the ``capacity_reservation_*`` columns, set from the resource's status and type.
    """
    if negation_tags not in get_args(NegationTags):
        raise ValueError(f"negation_tags must be one of {get_args(NegationTags)}")
    rng = random.Random(seed)  # noqa: S311 - test data, not security
    rows: list[dict[str, Any]] = []
    sp_effective_by_day: dict[datetime, float] = {}
    negations: dict[tuple[Any, ...], dict[str, Any]] = {}
    usage_by_account: dict[str, float] = {}

    resource_list = resources if resources is not None else _resources(period)
    split_extra: list[dict[str, Any]] = []
    for res in resource_list:
        for day_start, day_end in _days(period):
            amount = res.daily_amount
            if res.jitter:
                amount *= 1 + rng.uniform(-res.jitter, res.jitter)
            amount = round(amount, 6)
            cost = round(amount * res.rate, 6)
            line_type = "SavingsPlanCoveredUsage" if res.sp_covered else "Usage"
            row = _base_row(period, day_start, day_end) | {
                "identity_line_item_id": _line_id(res.scenario, res.usage_type, day_start),
                "line_item_usage_account_id": res.account[0],
                "line_item_usage_account_name": res.account[1],
                "line_item_line_item_type": line_type,
                "line_item_product_code": res.product_code,
                "line_item_usage_type": res.usage_type,
                "line_item_operation": res.operation,
                "line_item_resource_id": res.resource_id,
                "line_item_availability_zone": res.az,
                "line_item_usage_amount": amount,
                "line_item_unblended_rate": f"{res.rate:.10f}",
                "line_item_unblended_cost": cost,
                "line_item_blended_cost": cost,
                "line_item_net_unblended_cost": cost,
                "line_item_line_item_description": res.note or res.usage_type,
                "pricing_public_on_demand_cost": cost,
                "pricing_unit": res.unit,
                "product_region_code": res.region,
                "product_instance_type": res.instance_type,
                "product_servicecode": res.product_code,
                "product": [("region", res.region), ("servicecode", res.product_code)],
                # AWS-generated tags keep their aws_ key; user tags get the CUR 2.0 user_ prefix.
                "resource_tags": [
                    (k if k.startswith("aws_") else f"user_{k}", v)
                    for k, v in sorted(res.tags.items())
                ],
            }
            if res.sp_covered:
                effective = round(cost * (1 - SP_DISCOUNT), 6)
                row["savings_plan_savings_plan_a_r_n"] = SP_ARN
                row["savings_plan_savings_plan_effective_cost"] = effective
                sp_effective_by_day[day_start] = sp_effective_by_day.get(day_start, 0.0) + effective
                rows.append(row)
                # One negation per group, right after the group's first covered line; later
                # covered lines of the group add to it.
                group = (day_start, *(row[c] for c in NEGATION_GROUP))
                if group in negations:
                    _join_negation(negations[group], row)
                else:
                    negations[group] = _negation(row, _line_id(res.scenario, "negation", day_start))
                    if negation_tags == "none":
                        negations[group]["resource_tags"] = []
                    rows.append(negations[group])
                continue
            usage_by_account[res.account[0]] = usage_by_account.get(res.account[0], 0.0) + cost
            rows.append(row)
            if split and day_start.day >= split_from_day:
                split_extra.extend(_split_rows(row, res, cost, tasks, nats, day_start))

    # Savings Plan recurring fee, owned by the payer: commitment = covered effective / utilisation.
    for day_start, day_end in _days(period):
        fee = round(sp_effective_by_day.get(day_start, 0.0) / SP_UTILISATION, 6)
        rows.append(
            _base_row(period, day_start, day_end)
            | {
                "identity_line_item_id": _line_id("sp-fee", day_start),
                "line_item_usage_account_id": PAYER[0],
                "line_item_usage_account_name": PAYER[1],
                "line_item_line_item_type": "SavingsPlanRecurringFee",
                "line_item_product_code": "ComputeSavingsPlans",
                "line_item_usage_type": "ComputeSP:1yrNoUpfront",
                "line_item_operation": "",
                "line_item_resource_id": SP_ARN,
                "line_item_usage_amount": 24.0,
                "line_item_unblended_rate": f"{fee / 24:.10f}",
                "line_item_unblended_cost": fee,
                "line_item_blended_cost": fee,
                "line_item_net_unblended_cost": fee,
                "line_item_line_item_description": "1 year No Upfront Compute Savings Plan",
                "pricing_public_on_demand_cost": 0.0,
                "pricing_unit": "Hrs",
                "product_region_code": "",
                "product_servicecode": "ComputeSavingsPlans",
                "product": [],
                "savings_plan_savings_plan_a_r_n": SP_ARN,
            }
        )

    # Activate credits applied daily to the dev account's EC2 usage.
    for day_start, day_end in _days(period):
        rows.append(
            _base_row(period, day_start, day_end)
            | {
                "identity_line_item_id": _line_id("credit", day_start),
                "line_item_usage_account_id": DEV[0],
                "line_item_usage_account_name": DEV[1],
                "line_item_line_item_type": "Credit",
                "line_item_product_code": "AmazonEC2",
                "line_item_usage_type": "",
                "line_item_operation": "",
                "line_item_resource_id": "",
                "line_item_usage_amount": 0.0,
                "line_item_unblended_rate": "",
                "line_item_unblended_cost": -2.0,
                "line_item_blended_cost": -2.0,
                "line_item_net_unblended_cost": -2.0,
                "line_item_line_item_description": "AWS Activate credit",
                "pricing_public_on_demand_cost": 0.0,
                "pricing_unit": "",
                "product_region_code": "",
                "product_servicecode": "AmazonEC2",
                "product": [],
            }
        )

    # One tax line per account with usage, at the start of the period.
    first_day = next(_days(period))
    for account in (PROD, DEV):
        tax = round(usage_by_account.get(account[0], 0.0) * TAX_RATE, 6)
        rows.append(
            _base_row(period, *first_day)
            | {
                "identity_line_item_id": _line_id("tax", account[0], period.label),
                "line_item_usage_account_id": account[0],
                "line_item_usage_account_name": account[1],
                "line_item_line_item_type": "Tax",
                "line_item_product_code": "AmazonEC2",
                "line_item_usage_type": "",
                "line_item_operation": "",
                "line_item_resource_id": "",
                "line_item_usage_amount": 0.0,
                "line_item_unblended_rate": "",
                "line_item_unblended_cost": tax,
                "line_item_blended_cost": tax,
                "line_item_net_unblended_cost": tax,
                "line_item_line_item_description": "Illustrative tax",
                "pricing_public_on_demand_cost": 0.0,
                "pricing_unit": "",
                "product_region_code": "",
                "product_servicecode": "AmazonEC2",
                "product": [],
            }
        )

    if restate:
        rows.append(
            _base_row(period, *first_day)
            | {
                "identity_line_item_id": _line_id("refund", period.label),
                "line_item_usage_account_id": PROD[0],
                "line_item_usage_account_name": PROD[1],
                "line_item_line_item_type": "Refund",
                "line_item_product_code": "AmazonEC2",
                "line_item_usage_type": "",
                "line_item_operation": "",
                "line_item_resource_id": "",
                "line_item_usage_amount": 0.0,
                "line_item_unblended_rate": "",
                "line_item_unblended_cost": -25.0,
                "line_item_blended_cost": -25.0,
                "line_item_net_unblended_cost": -25.0,
                "line_item_line_item_description": "Restatement: service credit refund",
                "pricing_public_on_demand_cost": 0.0,
                "pricing_unit": "",
                "product_region_code": "",
                "product_servicecode": "AmazonEC2",
                "product": [],
            }
        )

    if split:
        empty = {
            "split_line_item_parent_resource_id": "",
            "split_line_item_split_cost": None,
            "split_line_item_unused_cost": None,
            "split_line_item_split_usage": None,
        }
        rows = [empty | r for r in rows] + split_extra
    schema = CUR2_SPLIT_SCHEMA if split else CUR2_SCHEMA
    if capacity_reservation:
        by_line = {
            _line_id(r.scenario, r.usage_type, day_start): r
            for r in resource_list
            if r.capacity_reservation_status
            for day_start, _ in _days(period)
        }
        rows = [_with_capacity_reservation(r, by_line) for r in rows]
        schema = pa.schema(list(schema) + CAPACITY_RESERVATION_FIELDS)
    table = pa.Table.from_pylist(rows, schema=schema)
    expectations = [
        {
            "scenario": r.scenario,
            "account_id": r.account[0],
            "resource_id": r.resource_id,
            "usage_type": r.usage_type,
            "expected_rules": list(r.expected_rules),
            "note": r.note,
        }
        for r in resource_list
    ]
    return Fixture(period, 2 if restate else 1, table, expectations)
