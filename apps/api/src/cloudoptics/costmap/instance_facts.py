"""An instance's platform and GPU family from what AWS documents (ADR-024 §5 ``node.platform``,
``node.gpu_family``; Sources, read 23 Dec 2026). Both fail closed: anything not documented here
is unknown (``None``), never "linux" or "no GPU", so the moves that need them stay undetected
and the vetoes that read them block as unknown.

**Platform.** From the two DescribeInstances fields the network collector keeps (EC2 API
Reference, ``Instance``, https://docs.aws.amazon.com/AWSEC2/latest/APIReference/API_Instance.html):
``platform``: "This value is ``windows`` for Windows instances; otherwise, it is empty." and
``platformDetails``: "The platform details value for the instance", whose values are the AMI
billing fields (https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/billing-info-fields.html,
"Sample data: usage operation by platform"). Only the two plain rows map (#186 review):
``linux`` for "Linux/UNIX" with no Windows flag, ``windows`` for "Windows" (the flag, when
present, agrees). Every other value is unknown: a licence-included or BYOL OS (Red Hat
Enterprise Linux, with HA or SQL Server, Red Hat BYOL Linux, SUSE Linux, Ubuntu Pro, Windows
BYOL, Windows with SQL Server), a value not in the table, a contradiction, or no details. Moving
a licensed OS to Fargate or Lambda drops the licence, and pricing it as plain Linux or Windows
drops its OS fee, so those stay unknown until a licensed-OS value and its pricing exist (a
follow-up); the present then keeps the "operating system assumed Linux" note.

**GPU family.** From the instance type's family and AWS's instance type specifications
(https://docs.aws.amazon.com/ec2/latest/instancetypes/): every family in the accelerated
computing table (``ac.html``: GPUs, and Inferentia, Trainium, FPGA, Gaudi, Qualcomm AI 100 and
video transcode accelerators, none of which Fargate or Lambda offer) is its own GPU family; a
family in the general purpose, compute optimized, memory optimized, storage optimized or HPC
tables (``gp.html``, ``co.html``, ``mo.html``, ``so.html``, ``hpc.html``), or a previous
generation family with no accelerator (``pg.html``), has none (``""``). A family in no table,
such as one launched after these were read, is unknown. Not a DescribeInstanceTypes call: the
map role isn't granted it (the resource role is; a collector is a follow-up).
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Final

__all__ = [
    "ACCELERATED_FAMILIES",
    "LINUX_DETAILS",
    "PLAIN_FAMILIES",
    "WINDOWS_DETAILS",
    "gpu_family",
    "platform",
]

#: The only ``platformDetails`` values (AMI billing fields table) that map: plain Linux and
#: plain Windows, no licence-included or BYOL OS.
LINUX_DETAILS: Final = "Linux/UNIX"
WINDOWS_DETAILS: Final = "Windows"

#: The accelerated computing table (ac.html) and pg.html's G3 and P3dn, lower case.
ACCELERATED_FAMILIES: Final = frozenset(
    {
        "dl1",
        "dl2q",
        "f2",
        "g4ad",
        "g4dn",
        "g5",
        "g5g",
        "g6",
        "g6e",
        "g6f",
        "gr6",
        "gr6f",
        "g7",
        "g7e",
        "inf1",
        "inf2",
        "p4d",
        "p4de",
        "p5",
        "p5e",
        "p5en",
        "p6-b200",
        "p6-b300",
        "p6e-gb200",
        "p7-rubin",
        "p7-verarubin",
        "p7n-verarubin",
        "trn1",
        "trn1n",
        "trn2",
        "trn2u",
        "trn3",
        "vt1",
        # Previous generation (pg.html): "1 x NVIDIA M60 GPU", "8 x NVIDIA V100 GPU".
        "g3",
        "p3dn",
    }
)

#: Families with no accelerator: gp.html, co.html, mo.html, so.html, hpc.html, and pg.html's
#: other rows, lower case.
PLAIN_FAMILIES: Final = frozenset(
    {
        # General purpose (gp.html)
        "m5",
        "m5a",
        "m5ad",
        "m5d",
        "m5dn",
        "m5n",
        "m5zn",
        "m6a",
        "m6g",
        "m6gd",
        "m6i",
        "m6id",
        "m6idn",
        "m6in",
        "m7a",
        "m7g",
        "m7gd",
        "m7i",
        "m7i-flex",
        "m8a",
        "m8azn",
        "m8g",
        "m8gb",
        "m8gd",
        "m8gn",
        "m8i",
        "m8id",
        "m8i-flex",
        "m8in",
        "m8idn",
        "m8ine",
        "m8ib",
        "m8idb",
        "m9g",
        "m9gd",
        "mac1",
        "mac2",
        "mac2-m1ultra",
        "mac2-m2",
        "mac2-m2pro",
        "mac-m3ultra",
        "mac-m4",
        "mac-m4pro",
        "mac-m4max",
        "t2",
        "t3",
        "t3a",
        "t4g",
        "t8i",
        "t9g",
        # Compute optimized (co.html)
        "c5",
        "c5a",
        "c5ad",
        "c5d",
        "c5n",
        "c6a",
        "c6g",
        "c6gd",
        "c6gn",
        "c6i",
        "c6id",
        "c6in",
        "c7a",
        "c7g",
        "c7gd",
        "c7gn",
        "c7i",
        "c7i-flex",
        "c8a",
        "c8g",
        "c8gb",
        "c8gd",
        "c8gn",
        "c8i",
        "c8id",
        "c8i-flex",
        "c8in",
        "c8ine",
        "c8ib",
        "c9g",
        "c9gd",
        # Memory optimized (mo.html)
        "r5",
        "r5a",
        "r5ad",
        "r5b",
        "r5d",
        "r5dn",
        "r5n",
        "r6a",
        "r6g",
        "r6gd",
        "r6i",
        "r6id",
        "r6idn",
        "r6in",
        "r7a",
        "r7g",
        "r7gd",
        "r7i",
        "r7iz",
        "r8a",
        "r8g",
        "r8gb",
        "r8gd",
        "r8gn",
        "r8i",
        "r8id",
        "r8i-flex",
        "r8in",
        "r8idn",
        "r8ib",
        "r8idb",
        "r9g",
        "r9gd",
        "u-3tb1",
        "u-6tb1",
        "u-9tb1",
        "u-12tb1",
        "u-18tb1",
        "u-24tb1",
        "u7i-6tb",
        "u7i-8tb",
        "u7i-12tb",
        "u7in-16tb",
        "u7in-24tb",
        "u7in-32tb",
        "u7inh-32tb",
        "u8inh-48tb",
        "x1",
        "x1e",
        "x2gd",
        "x2idn",
        "x2iedn",
        "x2iezn",
        "x8g",
        "x8aedz",
        "x8i",
        "x9g",
        "x9gd",
        "z1d",
        # Storage optimized (so.html)
        "d2",
        "d3",
        "d3en",
        "h1",
        "i3",
        "i3en",
        "i4g",
        "i4i",
        "i7i",
        "i7ie",
        "i8g",
        "i8ge",
        "i9g",
        "i9ge",
        "im4gn",
        "is4gen",
        # High-performance computing (hpc.html)
        "hpc6a",
        "hpc6id",
        "hpc7a",
        "hpc7g",
        "hpc8a",
        # Previous generation with no accelerator (pg.html)
        "a1",
        "c1",
        "c3",
        "c4",
        "i2",
        "m1",
        "m2",
        "m3",
        "m4",
        "r3",
        "r4",
        "t1",
    }
)


def _text(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def platform(attrs: Mapping[str, Any]) -> str | None:
    """``windows``, ``linux`` or unknown (``None``) from an instance's kept ``Platform`` and
    ``PlatformDetails`` (module docstring)."""
    flag = _text(attrs.get("Platform"))
    details = _text(attrs.get("PlatformDetails"))
    if details == WINDOWS_DETAILS and flag in (None, "windows"):
        return "windows"
    if details == LINUX_DETAILS and flag is None:
        return "linux"
    return None


def gpu_family(instance_type: Any) -> str | None:
    """The instance type's family when it has an accelerator, ``""`` when its family has none,
    unknown (``None``) for a family in no table or no type (module docstring)."""
    itype = _text(instance_type)
    if itype is None or "." not in itype:
        return None
    family = itype.split(".", 1)[0].lower()
    if family in ACCELERATED_FAMILIES:
        return family
    return "" if family in PLAIN_FAMILIES else None
