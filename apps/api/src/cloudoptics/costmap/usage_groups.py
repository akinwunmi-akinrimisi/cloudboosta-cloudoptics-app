"""Which kind of cost a bill line is (ADR-023 section 5, ``usage_type_group``).

Six groups: ``compute``, ``storage``, ``data_processing``, ``data_transfer``, ``requests`` and
``other``. A usage type (``line_item_usage_type``) is matched case-sensitively, after its Region
prefix (``USE1-``, ``EUW2-``, ``AFS1-``) is stripped, against an ordered table; the first row
that matches wins. The table is versioned: a change bumps ``USAGE_GROUP_VERSION`` and
``costs.COST_VERSION``, so the re-cost sweep recomputes every map.

Pure: no I/O, no AWS.
"""

from __future__ import annotations

import re
from functools import lru_cache
from typing import Literal

USAGE_GROUP_VERSION = "u1"

UsageGroup = Literal["compute", "storage", "data_processing", "data_transfer", "requests", "other"]
GROUPS: tuple[UsageGroup, ...] = (
    "compute",
    "storage",
    "data_processing",
    "data_transfer",
    "requests",
    "other",
)

# Usage types begin with a Region code and a hyphen ("USE1-BoxUsage:t3.micro"). Only the first
# is stripped: an inter-Region transfer names two ("USE1-EUW2-AWS-Out-Bytes").
_REGION_PREFIX = re.compile(r"^[A-Z]{2,4}[0-9]?-")

TABLE: tuple[tuple[re.Pattern[str], UsageGroup], ...] = (
    # NAT gateway bytes are processing, not transfer (ADR-023 section 5).
    (re.compile(r"NatGateway-Bytes$"), "data_processing"),
    (
        re.compile(
            r"DataTransfer-|-In-Bytes|-Out-Bytes|-AWS-In-Bytes|-AWS-Out-Bytes|-Regional-Bytes"
        ),
        "data_transfer",
    ),
    (re.compile(r"LCUUsage|DataProcessing-Bytes|-Bytes$"), "data_processing"),
    (
        re.compile(r"^EBS:|VolumeUsage|SnapshotUsage|TimedStorage|StorageUsage|Storage"),
        "storage",
    ),
    (re.compile(r"Request|Requests-Tier|API"), "requests"),
    (
        re.compile(
            r"BoxUsage|InstanceUsage|SpotUsage|DedicatedUsage|NodeUsage|Hours|GB-Second"
            r"|Lambda-GB|Fargate|vCPU|-GB-Hours|ServerlessUsage|ACU|LoadBalancerUsage"
        ),
        "compute",
    ),
)


def strip_region(usage_type: str) -> str:
    return _REGION_PREFIX.sub("", usage_type, count=1)


@lru_cache(maxsize=8192)
def usage_group(usage_type: str | None) -> UsageGroup:
    """The cost group of a usage type; ``other`` when none of the table's rows match."""
    if not usage_type:
        return "other"
    stripped = strip_region(usage_type)
    for pattern, group in TABLE:
        if pattern.search(stripped):
            return group
    return "other"


def is_data_transfer(usage_type: str | None) -> bool:
    return usage_group(usage_type) == "data_transfer"
