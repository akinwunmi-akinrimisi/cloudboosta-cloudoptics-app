"""Builders shared by the S5b decision tests (plan Tasks 13-15): workloads, static facts and a rate
card made of fake Price List rows. Every rate here is made up for the test; none is an AWS price."""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from datetime import UTC, date, datetime
from decimal import Decimal

from cloudoptics.costmap.deploy.workloads import Workload, workload_id
from cloudoptics.costmap.options.rates import RateCard, RateRow
from cloudoptics.costmap.profile.features import StaticFacts

REGION = "us-east-1"
TODAY = date(2026, 12, 22)
FETCHED = datetime(2026, 12, 21, tzinfo=UTC)
GROUP = uuid.UUID("0190a000-0000-7000-8000-00000000a001")


def workload(
    kind: str = "asg",
    primary: str = "aws:111122223333:us-east-1:asg:web",
    nodes: tuple[str, ...] = (),
    front: tuple[str, ...] = (),
    cost: str = "100",
    listed: str | None = "100",
) -> Workload:
    return Workload(
        workload_id=workload_id(kind, primary),
        group_id=GROUP,
        kind=kind,  # type: ignore[arg-type]
        primary_node=primary,
        node_ids=nodes or (primary,),
        front_door_ids=front,
        data_store_ids=(),
        region=REGION,
        month_cost_usd=Decimal(cost),
        month_list_usd=None if listed is None else Decimal(listed),
    )


def static(**over: object) -> StaticFacts:
    base: dict[str, object] = {
        "vcpu": None,
        "memory_gib": None,
        "platform": None,
        "arch": None,
        "gpu_family": None,
        "nonroot_volumes": None,
        "single_instance": None,
        "in_asg": False,
        "ami_owner": None,
        "idle_timeout_s": None,
        "lb_scheme": None,
        "nlb_present": False,
        "apigw_websocket_on_bill": False,
        "region": REGION,
        "eks_version": None,
        "rds_proxy_attached": None,
    }
    base.update(over)
    return StaticFacts(**base)  # type: ignore[arg-type]


def row(
    service: str,
    sku: str,
    usd: str,
    attrs: Mapping[str, str],
    *,
    unit: str = "Hrs",
    begin: str = "0",
    end: str = "Inf",
    term: str = "OnDemand/T/R",
    version: str = "v-test",
    region: str = REGION,
) -> RateRow:
    return RateRow(
        service=service,
        region=region,
        sku=sku,
        term=f"{term}/{begin}",
        unit=unit,
        usd=Decimal(usd),
        attrs={**attrs, "begin_range": begin, "end_range": end},
        version=version,
        publication_date=FETCHED,
        effective_date=FETCHED,
        fetched_at=FETCHED,
    )


EC2_T3_LARGE = {
    "instanceType": "t3.large",
    "operatingSystem": "Linux",
    "tenancy": "Shared",
    "preInstalledSw": "NA",
    "capacitystatus": "Used",
    "usagetype": "BoxUsage:t3.large",
    "vcpu": "2",
    "memory": "8 GiB",
}
EC2_T3_MEDIUM = {**EC2_T3_LARGE, "instanceType": "t3.medium", "usagetype": "BoxUsage:t3.medium"}
EC2_T3_MEDIUM.update({"memory": "4 GiB"})
EBS_GP3 = {"productFamily": "Storage", "volumeApiName": "gp3", "usagetype": "EBS:VolumeUsage.gp3"}
# Real us-east-1 Price List attributes (AWSLambda bulk file, publication 10 Dec 2026, read
# 22 Dec 2026). Arm rows sit in their own "-ARM" groups; no Lambda row has a cpuArchitecture.
_LAMBDA_USE1 = {
    "servicecode": "AWSLambda",
    "location": "US East (N. Virginia)",
    "locationType": "AWS Region",
    "operation": "",
    "regionCode": "us-east-1",
    "servicename": "AWS Lambda",
}
LAMBDA_REQ = {
    **_LAMBDA_USE1,
    "group": "AWS-Lambda-Requests",
    "groupDescription": "Invocation call for a Lambda function",
    "usagetype": "Request",
}
LAMBDA_GBS = {
    **_LAMBDA_USE1,
    "group": "AWS-Lambda-Duration",
    "groupDescription": (
        "Invocation duration weighted by memory assigned to function, measured in GB-s"
    ),
    "usagetype": "Lambda-GB-Second",
}
LAMBDA_PC = {
    **_LAMBDA_USE1,
    "group": "AWS-Lambda-Provisioned-Concurrency",
    "groupDescription": (
        "Concurrency weighted by memory assigned to function over the period for which it"
        " is provisioned, measured in GB-s"
    ),
    "usagetype": "Lambda-Provisioned-Concurrency",
}
LAMBDA_PC_DUR = {
    **_LAMBDA_USE1,
    "group": "AWS-Lambda-Duration-Provisioned",
    "groupDescription": (
        "Invocation duration, during provisioned period, weighted by memory assigned to"
        " function, measured in GB-s"
    ),
    "usagetype": "Lambda-Provisioned-GB-Second",
}
# Real us-east-1 AmazonECS attributes (same publication). Arm rows carry cpuArchitecture "ARM"
# and an "-ARM-" usage type; x86 rows have neither.
_ECS_USE1 = {
    "servicecode": "AmazonECS",
    "location": "US East (N. Virginia)",
    "locationType": "AWS Region",
    "tenancy": "Shared",
    "operation": "",
    "regionCode": "us-east-1",
    "servicename": "Amazon Elastic Container Service",
}
FARGATE_VCPU = {**_ECS_USE1, "usagetype": "USE1-Fargate-vCPU-Hours:perCPU", "cputype": "perCPU"}
FARGATE_GB = {**_ECS_USE1, "usagetype": "USE1-Fargate-GB-Hours", "memorytype": "perGB"}
FARGATE_ARM_VCPU = {
    **_ECS_USE1,
    "usagetype": "USE1-Fargate-ARM-vCPU-Hours:perCPU",
    "cpuArchitecture": "ARM",
    "cputype": "perCPU",
    "resource": "per vCPU per hour",
}
FARGATE_ARM_GB = {
    **_ECS_USE1,
    "usagetype": "USE1-Fargate-ARM-GB-Hours",
    "cpuArchitecture": "ARM",
    "memorytype": "perGB",
    "resource": "per GB per hour",
}


def ec2_rows() -> list[RateRow]:
    return [
        row("AmazonEC2", "SKU-T3L", "0.0832", EC2_T3_LARGE),
        row("AmazonEC2", "SKU-T3M", "0.0416", EC2_T3_MEDIUM),
        row("AmazonEC2", "SKU-GP3", "0.08", EBS_GP3, unit="GB-Mo"),
    ]


def lambda_rows(*, tiered: bool = False, duration: bool = True) -> list[RateRow]:
    rows = [
        row("AWSLambda", "SKU-REQ", "0.0000002", LAMBDA_REQ, unit="Requests"),
        row("AWSLambda", "SKU-PC", "0.0000041667", LAMBDA_PC, unit="Lambda-GB-Second"),
        row("AWSLambda", "SKU-PCD", "0.0000097222", LAMBDA_PC_DUR, unit="Lambda-GB-Second"),
    ]
    if duration and tiered:
        rows += [
            row(
                "AWSLambda",
                "SKU-GBS",
                "0.0000166667",
                LAMBDA_GBS,
                unit="Lambda-GB-Second",
                begin="0",
                end="6000000000",
            ),
            row(
                "AWSLambda",
                "SKU-GBS",
                "0.0000150000",
                LAMBDA_GBS,
                unit="Lambda-GB-Second",
                begin="6000000000",
                end="15000000000",
            ),
            row(
                "AWSLambda",
                "SKU-GBS",
                "0.0000133334",
                LAMBDA_GBS,
                unit="Lambda-GB-Second",
                begin="15000000000",
            ),
        ]
    elif duration:
        rows.append(
            row("AWSLambda", "SKU-GBS", "0.0000166667", LAMBDA_GBS, unit="Lambda-GB-Second")
        )
    return rows


def card(*rows: RateRow) -> RateCard:
    return RateCard(rows=list(rows), spot=[], today=TODAY)
