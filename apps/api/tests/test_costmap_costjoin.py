"""The per-resource cost join (cost map stage 3, Task 3; ADR-023 section 5, plan A5).

Nodes come from the fixture accounts run through the real collectors
(``costmap_accounts.load``); bill and split lines come from the CUR fixture run through real
ingestion (``costmap_bills``). Id forms: ADR-023 section 5 "Documented forms" and, for task and
split rows, the AWS split cost allocation pages (read 16 Dec 2026); forms not yet confirmed on a
real account (T4, T12) are accepted in every documented shape.
"""

from __future__ import annotations

import random
from dataclasses import replace
from datetime import date
from decimal import Decimal
from unittest import mock

import costmap_accounts
import pytest
from costmap_bills import ACCOUNT, bill, res, three_tier_resources

from cloudoptics.costmap import costjoin
from cloudoptics.costmap.costjoin import BillLine, JoinResult, NodeCost, join
from cloudoptics.costmap.model import MapNodeRecord
from cur_fixture import ContainerTask, NatAllocation

A = ACCOUNT[0]
NAT_A = f"{A}:us-east-1:nat-0a3t00000000000a"
WEB_1 = f"{A}:us-east-1:i-0a3tweb00000000001"
ADMIN_API = f"{A}:us-east-1:arn:aws:ecs:us-east-1:{A}:service/jobs/admin-api"


def costs(result: JoinResult) -> dict[tuple[str, str], Decimal]:
    out: dict[tuple[str, str], Decimal] = {}
    for c in result.node_costs:
        key = (c.node_id, c.usage_group)
        out[key] = out.get(key, Decimal(0)) + c.cost_usd
    return out


def node_total(result: JoinResult, node_id: str) -> Decimal:
    return sum((c.cost_usd for c in result.node_costs if c.node_id == node_id), Decimal(0))


@pytest.fixture(scope="module")
def three_tier() -> list[MapNodeRecord]:
    return costmap_accounts.load("three_tier")


@pytest.fixture(scope="module")
def messy() -> list[MapNodeRecord]:
    return costmap_accounts.load("messy")


@pytest.fixture(scope="module")
def serverless() -> list[MapNodeRecord]:
    return costmap_accounts.load("serverless")


def test_nat_arn_lands_hours_and_bytes_on_nat(three_tier: list[MapNodeRecord]) -> None:
    result = join(three_tier, bill(three_tier_resources()).lines(), [])
    c = costs(result)
    assert c[(NAT_A, "compute")] == Decimal("1.08") * 30
    assert c[(NAT_A, "data_processing")] == Decimal("0.5") * 30
    assert result.stats.by_rule["arn"] >= 2


def test_instance_id_by_native_id(three_tier: list[MapNodeRecord]) -> None:
    result = join(three_tier, bill(three_tier_resources()).lines(), [])
    assert costs(result)[(WEB_1, "compute")] == Decimal(30)
    assert result.stats.by_rule["native_id"] >= 1


def test_native_id_needs_same_account_and_region(three_tier: list[MapNodeRecord]) -> None:
    other_account = res(
        "x",
        "AmazonEC2",
        "USE1-BoxUsage:t3.micro",
        "i-0a3tweb00000000001",
        1.0,
        account=("999988887777", "other"),
    )
    other_region = res(
        "y", "AmazonEC2", "EUW1-BoxUsage:t3.micro", "i-0a3tweb00000000002", 1.0, region="eu-west-1"
    )
    result = join(three_tier, bill([other_account, other_region]).lines(), [])
    assert result.node_costs == ()
    assert {u.resource_id for u in result.unmatched} == {
        "i-0a3tweb00000000001",
        "i-0a3tweb00000000002",
    }


def test_global_node_matches_any_region(serverless: list[MapNodeRecord]) -> None:
    cf = f"{A}:global:arn:aws:cloudfront::{A}:distribution/E2ORDERS00001"
    lines = bill(
        [
            res(
                "cf",
                "AmazonCloudFront",
                "US-DataTransfer-Out-Bytes",
                "E2ORDERS00001",
                0.3,
                region="us-west-2",
            )
        ]
    ).lines()
    result = join(serverless, lines, [])
    assert costs(result) == {(cf, "data_transfer"): Decimal("9.0")}


def test_s3_prefix_lines_land_on_bucket(three_tier: list[MapNodeRecord]) -> None:
    result = join(three_tier, bill(three_tier_resources()).lines(), [])
    bucket = f"{A}:us-east-1:shop-prod-flowlogs"
    assert costs(result)[(bucket, "requests")] == Decimal("1.5")
    assert costs(result)[(bucket, "storage")] == Decimal("3.0")
    assert result.stats.by_rule["s3_prefix"] == 1


def test_qualified_lambda_arn_normalised(serverless: list[MapNodeRecord]) -> None:
    fn = f"arn:aws:lambda:us-east-1:{A}:function:orders-create"
    lines = bill(
        [
            res("l1", "AWSLambda", "USE1-Lambda-GB-Second", f"{fn}:prod", 0.2),
            res("l2", "AWSLambda", "USE1-Request", f"{fn}:7", 0.1),
        ]
    ).lines()
    result = join(serverless, lines, [])
    assert costs(result) == {
        (f"{A}:us-east-1:{fn}", "compute"): Decimal("6.0"),
        (f"{A}:us-east-1:{fn}", "requests"): Decimal("3.0"),
    }


def test_elb_ebs_rds_dynamodb_cloudfront_accept_arn_and_native_forms(
    three_tier: list[MapNodeRecord], serverless: list[MapNodeRecord]
) -> None:
    alb_arn = (
        f"arn:aws:elasticloadbalancing:us-east-1:{A}:loadbalancer/app/shop-alb/50dc6c495c0c9188"
    )
    pairs = [
        ("alb", alb_arn, "app/shop-alb/50dc6c495c0c9188", "AWSELB", "USE1-LoadBalancerUsage"),
        (
            "ebs",
            f"arn:aws:ec2:us-east-1:{A}:volume/vol-0a3tweb0000000001",
            "vol-0a3tweb0000000001",
            "AmazonEC2",
            "USE1-EBS:VolumeUsage.gp3",
        ),
        (
            "rds",
            f"arn:aws:rds:us-east-1:{A}:db:shop-db",
            "shop-db",
            "AmazonRDS",
            "USE1-InstanceUsage:db.t3.medium",
        ),
        (
            "ddb",
            f"arn:aws:dynamodb:us-east-1:{A}:table/orders",
            "orders",
            "AmazonDynamoDB",
            "USE1-TimedStorage-ByteHrs",
        ),
        (
            "cf",
            f"arn:aws:cloudfront::{A}:distribution/E2ORDERS00001",
            "E2ORDERS00001",
            "AmazonCloudFront",
            "US-Requests-Tier1",
        ),
    ]
    nodes = three_tier + [n for n in serverless if n.kind in ("dynamodb_table", "cloudfront")]
    for scenario, arn, native, product, usage in pairs:
        for form in (arn, native):
            result = join(nodes, bill([res(scenario, product, usage, form, 1.0)]).lines(), [])
            assert result.unmatched == (), (scenario, form)
            assert len({c.node_id for c in result.node_costs}) == 1, (scenario, form)


def _fargate(task: str, service: str = "", cluster: str = "jobs") -> object:
    tags = {"aws_ecs_cluster_name": cluster}
    if service:
        tags["aws_ecs_service_name"] = service
    return res(
        f"fg-{task}",
        "AmazonECS",
        "USE1-Fargate-vCPU-Hours:perCPU",
        f"arn:aws:ecs:us-east-1:{A}:task/{cluster}/{task}",
        0.5,
        tags=tags,
    )


def test_fargate_task_lands_on_service_by_tag(messy: list[MapNodeRecord]) -> None:
    other = replace(
        _svc(messy),
        node_id=f"{A}:us-east-1:arn:aws:ecs:us-east-1:{A}:service/jobs/other",
        native_id=f"arn:aws:ecs:us-east-1:{A}:service/jobs/other",
        arn=f"arn:aws:ecs:us-east-1:{A}:service/jobs/other",
        name="other",
    )
    result = join([*messy, other], bill([_fargate("t1", "admin-api")]).lines(), [])
    assert costs(result) == {(ADMIN_API, "compute"): Decimal(15)}
    assert result.stats.by_rule["ecs_task"] == 1
    # The colon form of the ECS-managed tag works the same (T12 confirms which one AWS writes).
    colon = BillLine(
        A,
        "us-east-1",
        "AmazonECS",
        "USE1-Fargate-vCPU-Hours:perCPU",
        f"arn:aws:ecs:us-east-1:{A}:task/jobs/t9",
        Decimal(1),
        {"aws:ecs:serviceName": "admin-api"},
    )
    assert costs(join([*messy, other], [colon], [])) == {(ADMIN_API, "compute"): Decimal(1)}


def _svc(nodes: list[MapNodeRecord]) -> MapNodeRecord:
    [svc] = [n for n in nodes if n.kind == "ecs_service"]
    return svc


def test_fargate_task_without_tag_uses_only_service_in_cluster(messy: list[MapNodeRecord]) -> None:
    result = join(messy, bill([_fargate("t2")]).lines(), [])
    assert costs(result) == {(ADMIN_API, "compute"): Decimal(15)}


def test_fargate_task_unknown_service_is_unmatched_with_label(messy: list[MapNodeRecord]) -> None:
    lines = bill([_fargate("t3", cluster="batch"), _fargate("t4", cluster="batch")]).lines()
    result = join(messy, lines, [])
    assert result.node_costs == ()
    [u] = result.unmatched
    assert u.label == "Fargate tasks in cluster batch (service unknown)"
    assert u.cost_usd == Decimal(30)
    assert u.resource_id == f"arn:aws:ecs:us-east-1:{A}:cluster/batch"


def _container_bill(split_from_day: int = 1, shares: tuple[float, float] = (0.5, 0.25)):  # type: ignore[no-untyped-def]
    tasks = (
        ContainerTask("i-0c0mweb0000000001", "jobs", "aaa1", shares[0], "admin-api"),
        ContainerTask("i-0c0mweb0000000001", "jobs", "aaa2", shares[1], ""),
    )
    return bill(
        [
            res("web-1", "AmazonEC2", "USE1-BoxUsage:m5.large", "i-0c0mweb0000000001", 2.4),
            res("vol", "AmazonEC2", "USE1-EBS:VolumeUsage.gp3", "vol-0c0mweb00000001", 0.1),
        ],
        split=True,
        tasks=tasks,
        split_from_day=split_from_day,
    )


def test_container_split_moves_cost_to_services_and_conserves(messy: list[MapNodeRecord]) -> None:
    b = _container_bill()
    lines, splits = b.lines(), b.splits()
    web = f"{A}:us-east-1:i-0c0mweb0000000001"
    before = join(messy, lines, [])
    after = join(messy, lines, splits)
    # Both tasks are in cluster jobs, whose only service is admin-api: all of the reserved and
    # unused cost moves there (AWS spreads unused cost over the tasks).
    moved = node_total(after, ADMIN_API)
    assert moved == Decimal(72)
    assert node_total(after, web) == node_total(before, web) - moved
    total = sum((c.cost_usd for c in after.node_costs), Decimal(0))
    assert total == sum((c.cost_usd for c in before.node_costs), Decimal(0))
    landed = [c for c in after.node_costs if c.source == "aws_split"]
    assert landed and all(c.origin_resource_id == "i-0c0mweb0000000001" for c in landed)
    assert all(c.first_split_day == date(2026, 11, 1) for c in landed)
    # Storage on the instance's volume is untouched.
    assert costs(after)[(f"{A}:us-east-1:vol-0c0mweb00000001", "storage")] == Decimal(3)


def test_container_split_clamped_never_negative(messy: list[MapNodeRecord]) -> None:
    b = _container_bill()
    lines = b.lines(start=date(2026, 11, 20))  # the bill covers 11 days, the splits 30
    result = join(messy, lines, b.splits())
    web = f"{A}:us-east-1:i-0c0mweb0000000001"
    assert result.stats.clamped == 1
    assert all(c.cost_usd >= 0 for c in result.node_costs)
    assert costs(result).get((web, "compute"), Decimal(0)) == Decimal(0)
    assert node_total(result, ADMIN_API) == Decimal("2.4") * 11


def test_eks_split_lands_on_cluster_with_namespace_detail(messy: list[MapNodeRecord]) -> None:
    tasks = (
        ContainerTask("i-0c0mbatch000000001", "analytics", "p1", 0.5, namespace="etl", eks=True),
        ContainerTask("i-0c0mbatch000000001", "analytics", "p2", 0.5, namespace="x" * 80, eks=True),
    )
    b = bill(
        [res("batch", "AmazonEC2", "USE1-BoxUsage:m5.large", "i-0c0mbatch000000001", 1.0)],
        split=True,
        tasks=tasks,
    )
    result = join(messy, b.lines(), b.splits())
    eks = f"{A}:us-east-1:analytics"
    landed = sorted(c for c in result.node_costs if c.node_id == eks)
    assert {c.detail for c in landed} == {"etl", "x" * 64}
    assert sum((c.cost_usd for c in landed), Decimal(0)) == Decimal(30)


def test_networking_split_returned_per_nat(three_tier: list[MapNodeRecord]) -> None:
    nats = (
        NatAllocation("nat-0a3t00000000000a", "i-0a3tweb00000000001", 0.6),
        NatAllocation("nat-0a3t00000000000a", "", 0.4),
    )
    b = bill(
        [res("nat-b", "AmazonEC2", "USE1-NatGateway-Bytes", "nat-0a3t00000000000a", 1.0)],
        split=True,
        nats=nats,
    )
    result = join(three_tier, b.lines(), b.splits())
    assert set(result.networking) == {NAT_A}
    lines = result.networking[NAT_A]
    assert sum((s.cost_usd for s in lines), Decimal(0)) == Decimal(30)
    assert {s.resource_id for s in lines} == {
        "i-0a3tweb00000000001",
        f"arn:aws:ec2:us-east-1:{A}:natgateway/nat-0a3t00000000000a",
    }
    # Networking lines move nothing in the join: allocation.py uses them.
    assert costs(result) == {(NAT_A, "data_processing"): Decimal(30)}


def test_data_transfer_with_id_lands_as_data_transfer(three_tier: list[MapNodeRecord]) -> None:
    result = join(three_tier, bill(three_tier_resources()).lines(), [])
    assert costs(result)[(WEB_1, "data_transfer")] == Decimal("0.9")
    assert result.stats.data_transfer_with_id == 1


def test_ambiguous_native_id_is_deterministic_and_counted(three_tier: list[MapNodeRecord]) -> None:
    vol = next(n for n in three_tier if n.native_id == "vol-0a3tweb0000000001")
    # The same native id under a structural kind and under another member kind.
    twin_eni = replace(vol, node_id="aaa:twin-eni", kind="eni", arn=None)
    twin_member = replace(vol, node_id="zzz:twin-member", kind="ec2_instance", arn=None)
    lines = bill(
        [res("v", "AmazonEC2", "USE1-EBS:VolumeUsage.gp3", "vol-0a3tweb0000000001", 1.0)]
    ).lines()
    for nodes in ([*three_tier, twin_eni, twin_member], [twin_member, twin_eni, *three_tier]):
        result = join(nodes, lines, [])
        assert result.stats.ambiguous == 1
        assert [c.node_id for c in result.node_costs] == [vol.node_id]  # member kind, then node_id
    # An ARN match wins over native-id candidates.
    arn_line = replace(lines[0], resource_id=vol.arn or "")
    result = join([*three_tier, twin_eni, twin_member], [arn_line], [])
    assert result.stats.ambiguous == 0 and result.node_costs[0].node_id == vol.node_id


def test_unmatched_is_costed_not_discovered(three_tier: list[MapNodeRecord]) -> None:
    result = join(three_tier, bill(three_tier_resources()).lines(), [])
    [gone] = result.unmatched
    assert (gone.account_id, gone.region, gone.service_code, gone.resource_id) == (
        A,
        "us-east-1",
        "AmazonEC2",
        "i-0gone000000000001",
    )
    assert gone.cost_usd == Decimal(60) and gone.label is None
    assert result.stats.by_service_unmatched == {"AmazonEC2": 1}
    assert result.stats.by_rule["none"] == 1


def test_join_conserves_every_bill_line(three_tier: list[MapNodeRecord]) -> None:
    lines = bill(three_tier_resources()).lines()
    result = join(three_tier, lines, [])
    landed = sum((c.cost_usd for c in result.node_costs), Decimal(0))
    unmatched = sum((u.cost_usd for u in result.unmatched), Decimal(0))
    assert landed + unmatched == sum((ln.cost_usd for ln in lines), Decimal(0))


def test_join_is_deterministic_under_shuffle(messy: list[MapNodeRecord]) -> None:
    b = _container_bill()
    lines, splits = b.lines() + bill(three_tier_resources()).lines(), b.splits()
    expected = join(messy, lines, splits)
    rng = random.Random(20261216)  # noqa: S311 - shuffles test data, not security
    for _ in range(50):
        n, ln, sp = list(messy), list(lines), list(splits)
        rng.shuffle(n)
        rng.shuffle(ln)
        rng.shuffle(sp)
        got = join(n, ln, sp)
        assert repr(got) == repr(expected)


def test_cost_modules_make_no_aws_calls(three_tier: list[MapNodeRecord]) -> None:
    lines = bill(three_tier_resources()).lines()
    with (
        mock.patch("boto3.client", side_effect=AssertionError("no AWS")),
        mock.patch("boto3.session.Session.client", side_effect=AssertionError("no AWS")),
        mock.patch("boto3.Session", side_effect=AssertionError("no AWS")),
    ):
        result = costjoin.join(three_tier, lines, [])
    assert result.node_costs and isinstance(result.node_costs[0], NodeCost)
