"""An instance's platform and GPU family from AWS's documented fields (ADR-024 §5; Sources)."""

from __future__ import annotations

import pytest

from cloudoptics.costmap.instance_facts import (
    ACCELERATED_FAMILIES,
    PLAIN_FAMILIES,
    gpu_family,
    platform,
)


@pytest.mark.parametrize(
    ("attrs", "want"),
    [
        # Linux x86: DescribeInstances leaves Platform out and says "Linux/UNIX".
        ({"PlatformDetails": "Linux/UNIX"}, "linux"),
        ({"PlatformDetails": "Red Hat Enterprise Linux"}, "linux"),
        ({"PlatformDetails": "SUSE Linux"}, "linux"),
        ({"PlatformDetails": "Ubuntu Pro"}, "linux"),
        # Windows: Platform "windows", details "Windows..." (either is enough, both agree).
        ({"Platform": "windows", "PlatformDetails": "Windows"}, "windows"),
        ({"Platform": "windows"}, "windows"),
        ({"PlatformDetails": "Windows with SQL Server Standard"}, "windows"),
        ({"PlatformDetails": "Windows BYOL"}, "windows"),
        # Unknown: no data, a value not in the table, a SQL Server row, or a contradiction.
        ({}, None),
        ({"PlatformDetails": ""}, None),
        ({"PlatformDetails": "macOS"}, None),
        ({"PlatformDetails": "SQL Server Standard"}, None),
        ({"PlatformDetails": "Red Hat Enterprise Linux with SQL Server Standard"}, None),
        ({"Platform": "windows", "PlatformDetails": "Linux/UNIX"}, None),
        ({"Platform": "linux", "PlatformDetails": "Linux/UNIX"}, None),
        ({"PlatformDetails": 7}, None),
    ],
)
def test_platform(attrs: dict[str, object], want: str | None) -> None:
    assert platform(attrs) == want


@pytest.mark.parametrize(
    ("itype", "want"),
    [
        ("t3.medium", ""),  # general purpose: no GPU
        ("m7i-flex.large", ""),
        ("c6gn.medium", ""),
        ("u7i-12tb.224xlarge", ""),
        ("m4.large", ""),  # previous generation, no accelerator
        ("g5.xlarge", "g5"),  # GPU
        ("G4DN.XLARGE", "g4dn"),
        ("p6-b200.48xlarge", "p6-b200"),
        ("inf2.xlarge", "inf2"),  # other accelerators count too
        ("trn1.2xlarge", "trn1"),
        ("g3.4xlarge", "g3"),  # previous generation GPU
        ("p3.2xlarge", None),  # in no table read: unknown, never "no GPU"
        ("zz9.large", None),
        ("t3", None),
        ("", None),
        (None, None),
    ],
)
def test_gpu_family(itype: str | None, want: str | None) -> None:
    assert gpu_family(itype) == want


def test_family_tables_are_disjoint_and_lower_case() -> None:
    assert not ACCELERATED_FAMILIES & PLAIN_FAMILIES
    assert all(f == f.lower() for f in ACCELERATED_FAMILIES | PLAIN_FAMILIES)
