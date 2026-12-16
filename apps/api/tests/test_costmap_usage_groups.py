"""Usage type -> cost group (cost map stage 3, Task 3; ADR-023 section 5 ``usage_type_group``).

Usage type names follow the CUR line item dictionary and the data transfer page
(cur-data-transfers-charges.html, read 16 Dec 2026); prices are not involved.
"""

from __future__ import annotations

import pytest

from cloudoptics.costmap.usage_groups import (
    GROUPS,
    USAGE_GROUP_VERSION,
    is_data_transfer,
    strip_region,
    usage_group,
)


@pytest.mark.parametrize(
    ("usage_type", "group"),
    [
        ("USE1-BoxUsage:t3.micro", "compute"),
        ("EBS:VolumeUsage.gp3", "storage"),
        ("AFS1-EBS:VolumeUsage.gp2", "storage"),
        ("USE1-NatGateway-Bytes", "data_processing"),
        ("USE1-NatGateway-Hours", "compute"),
        ("USE1-DataTransfer-Out-Bytes", "data_transfer"),
        ("USE1-DataTransfer-Regional-Bytes", "data_transfer"),
        ("USE1-EUW2-AWS-Out-Bytes", "data_transfer"),
        ("USE1-LCUUsage", "data_processing"),
        ("Requests-Tier1", "requests"),
        ("Lambda-GB-Second", "compute"),
        ("TimedStorage-ByteHrs", "storage"),
        ("USE1-LoadBalancerUsage", "compute"),
        ("AFS1-LOS1-BoxUsage:c6i.large", "compute"),
        ("AFS1-AmazonEKS-Hours:perCluster", "compute"),
        ("USE1-ECS-EC2-vCPU-Hours", "compute"),
        ("USE1-Fargate-GB-Hours", "compute"),
        ("SomethingNew", "other"),
        ("", "other"),
        (None, "other"),
    ],
)
def test_usage_group_table(usage_type: str | None, group: str) -> None:
    assert usage_group(usage_type) == group
    assert group in GROUPS


def test_region_prefix_stripped_once() -> None:
    assert strip_region("USE1-BoxUsage:t3.micro") == "BoxUsage:t3.micro"
    assert strip_region("EBS:VolumeUsage.gp3") == "EBS:VolumeUsage.gp3"
    assert strip_region("Requests-Tier1") == "Requests-Tier1"


def test_is_data_transfer_and_version() -> None:
    assert is_data_transfer("EUW2-DataTransfer-In-Bytes")
    assert not is_data_transfer("USE1-NatGateway-Bytes")
    assert USAGE_GROUP_VERSION == "u1"
