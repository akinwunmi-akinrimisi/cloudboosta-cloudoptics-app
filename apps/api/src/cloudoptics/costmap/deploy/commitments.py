"""Held commitments with the daily utilisation check (ADR-024 §4.6; plan Task 17).

A held Savings Plan or reservation is a fixed amount an hour. Moving a workload can leave part of
it unused, so the alternative's cost is never "list minus the discount on everything":

- ``held_from_rows`` turns ``commitment`` rows into ``Held``;
- ``carries_over`` is the §4.6 portability table;
- ``effective_cost`` is the alternative's effective month (eligible usage covered as far as
  the freed commitment at the plan's rate, the rest at list, fees at list, plus the lost
  commitment), the lost amount a month, and the **stranded** total until each commitment ends;
- ``present_effective`` is the present's bill, unchanged.

**Portability (§4.6, DC22)**

==========================  =================================================================
Held                        Carries over to
==========================  =================================================================
Compute Savings Plan        EC2 (ECS on EC2, EKS nodes), Fargate (ECS Fargate, Express Mode),
                            Lambda; the EC2 part of ECS Managed Instances and Lambda Managed
                            Instances, never their fees. Never Spot.
EC2 Instance Savings Plan   EC2 of the same family in the same Region.
EC2 RI                      EC2 in the same Region of the same family when the reservation is
                            size-flexible (regional, Linux/UNIX, not one of the listed
                            families), else the same instance type.
RDS RI                      The same engine and licence in the same Region: RDS for the
                            same class type (the exact class for SQL Server, Oracle License
                            Included and Db2), Aurora provisioned for an Aurora engine. Never
                            Aurora Serverless; never from Aurora to RDS or back.
==========================  =================================================================

DC22, read 22 Dec 2026:

- EC2 (https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/apply_ri.html): "Instance size
  flexibility is only supported for Regional Reserved Instances." It is "not supported" for
  zonal RIs, for "G4ad, G4dn, G5, G5g, G6, G6e, G6f, Gr6, Gr6f, hpc7a, P5, Inf1, Inf2, u7i-6tb,
  and u7i-8tb instances", for Windows, RHEL and SUSE RIs and for dedicated tenancy. Those
  reservations keep their exact instance type here (``family`` holds ``c4.xlarge``, not ``c4``).
  Dedicated tenancy is not on the commitment row; such an RI is treated as size-flexible (stated
  as a limit).
- RDS (https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/USER_WorkingWithReservedDBInstances.html,
  #173 review I3): the instance must match "AWS Region", "DB engine (The DB engine's version
  number doesn't need to match.)", "DB instance type", "Edition" and "License type
  (license-included or bring-your-own-license)". "Size-flexible reserved DB instances can only
  scale in their instance class type." "Size flexibility does not apply to RDS for SQL Server
  and RDS for Oracle License Included." The page lists Db2 both as size-flexible and among the
  engines whose "DB instance size" must match; the worst case (exact class) is taken. The engine
  and licence come from the RI's ``ProductDescription`` kept in the row's description
  ("1 x db.r5.large oracle-ee(byol)"); "aurora" is Aurora MySQL's legacy engine name. Aurora
  engines ("aurora-mysql", "aurora-postgresql") are engines of their own, so an Aurora RI never
  covers RDS and an RDS RI never covers Aurora. Aurora
  (https://docs.aws.amazon.com/AmazonRDS/latest/AuroraUserGuide/USER_WorkingWithReservedDBInstances.html):
  "Discounts for reserved DB instances are tied to instance type and AWS Region."; the page names
  no Aurora Serverless coverage, so capacity units are never covered (worst case).

**The plan's rate (DC24).** ``absorb`` needs each service's Savings Plans rate. The Price List
publishes them per discounted SKU in the Savings Plans offer files
(``https://pricing.us-east-1.amazonaws.com/savingsPlan/v1.0/aws/AWSComputeSavingsPlan/current/
region_index.json``; ``discountedRate`` per ``discountedUsageType``; read 22 Dec 2026 from
https://docs.aws.amazon.com/awsaccountbilling/latest/aboutv2/reading-service-price-list-file-for-savings-plans.html),
but our rate cache (Task 11) does not load them yet, so DC24 stays **unsettled** in code: callers
pass ``sp_rate_share=None`` and the moved usage's observed discount (``observed_share``, the bill's
commitment-covered cost over its list cost), and ``rate_estimated`` caps confidence at medium.

**The daily check** (per commitment, per day of the last 30, in commitment dollars)::

    freed_d     = commitment spend applied that day to the usage being moved
    absorb_d    = alternative eligible usage at the plan's rate (that day's room, taken once)
    elsewhere_d = on-demand eligible usage elsewhere that the freed commitment would float to
                  (one pool for the account per day, taken up once across commitments)
    lost_d      = max(0, freed_d - absorb_d - elsewhere_d)   (carried over)
    lost_d      = freed_d                                    (does not carry over: worst case)

Daily figures become a month at 730 / 24 days. A commitment that has ended loses nothing.

Pure (S40): Decimal only, no I/O. No percentage constant anywhere (ADR-024 §4.6 item 6).
"""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import ROUND_HALF_EVEN, Decimal
from typing import Any, Literal, Protocol

from cloudoptics.costmap.deploy.types import Held, HeldKind

__all__ = [
    "Day",
    "Effective",
    "carries_over",
    "confidence_cap",
    "effective_cost",
    "held_from_rows",
    "lost",
    "present_effective",
]

MICRO = Decimal("1E-6")
HOURS_PER_MONTH = Decimal(730)
DAYS_PER_MONTH = HOURS_PER_MONTH / Decimal(24)

KIND: Mapping[tuple[str, str | None], HeldKind] = {
    ("savings_plan", "Compute"): "compute_sp",
    ("savings_plan", "EC2Instance"): "ec2_instance_sp",
    ("ec2_reserved", None): "ec2_ri",
    ("rds_reserved", None): "rds_ri",
}

#: Options that run EC2 instances the customer pays for by the hour.
EC2_OPTIONS = frozenset({"ec2_on_demand", "ecs_ec2", "eks_ec2_nodes"})
#: Options whose instances a Compute Savings Plan covers, but not their management fee.
MANAGED_EC2_OPTIONS = frozenset({"ecs_managed_instances", "lambda_managed_instances"})
FARGATE_OPTIONS = frozenset({"ecs_fargate", "ecs_express_mode"})
LAMBDA_OPTIONS = frozenset({"lambda_event", "lambda_function_url"})
RDS_OPTIONS = frozenset({"rds_instance"})
#: Provisioned Aurora; Aurora Serverless capacity units are never covered (DC22).
AURORA_OPTIONS = frozenset({"aurora_provisioned"})
COMPUTE_SP_OPTIONS = EC2_OPTIONS | MANAGED_EC2_OPTIONS | FARGATE_OPTIONS | LAMBDA_OPTIONS

#: EC2 families without size flexibility (DC22, apply_ri.html, read 22 Dec 2026).
NOT_SIZE_FLEXIBLE = frozenset(
    {
        "g4ad",
        "g4dn",
        "g5",
        "g5g",
        "g6",
        "g6e",
        "g6f",
        "gr6",
        "gr6f",
        "hpc7a",
        "p5",
        "inf1",
        "inf2",
        "u7i-6tb",
        "u7i-8tb",
    }
)
#: RDS engines whose RIs keep their exact class (prefixes of the engine name; see DC22).
_EXACT_ENGINES = ("sqlserver", "db2")
_LICENCES = {"li": "license-included", "byol": "bring-your-own-license"}
_ENGINE_ALIASES = {"aurora": "aurora-mysql", "postgres": "postgresql"}
_RDS_DESCRIPTION = re.compile(r"^\d+ x db\.\S+ ([a-z0-9-]+)(?:\((li|byol)\))?(?: |$)")
#: Platforms whose RIs are not size-flexible, as they appear in the RI's product description.
_FIXED_PLATFORM = re.compile(r"windows|red hat|rhel|suse", re.IGNORECASE)


class CommitmentRowLike(Protocol):
    """A ``commitment`` row as the report job reads it (read-only)."""

    @property
    def kind(self) -> str: ...
    @property
    def commitment_id(self) -> str: ...
    @property
    def plan_type(self) -> str | None: ...
    @property
    def hourly_commitment_usd(self) -> Any: ...
    @property
    def ends_at(self) -> datetime | None: ...
    @property
    def region_id(self) -> str | None: ...
    @property
    def details(self) -> Mapping[str, Any] | None: ...


def _family(instance_type: str | None) -> str | None:
    """``m5.large`` -> ``m5``; ``db.r6g.large`` -> ``db.r6g``."""
    if not instance_type:
        return None
    parts = instance_type.split(".")
    if parts[0] == "db" and len(parts) >= 3:
        return f"db.{parts[1]}"
    return parts[0] if len(parts) >= 2 else instance_type


def _ec2_ri_family(row: CommitmentRowLike, details: Mapping[str, Any]) -> str | None:
    itype = details.get("instanceType")
    if not itype:
        return None
    family = _family(str(itype))
    zonal = str(details.get("scope") or "Region") != "Region"
    platform_fixed = bool(_FIXED_PLATFORM.search(str(getattr(row, "description", "") or "")))
    if zonal or platform_fixed or (family or "").lower() in NOT_SIZE_FLEXIBLE:
        return str(itype)
    return family


def _sp_family(row: CommitmentRowLike, details: Mapping[str, Any]) -> str | None:
    family = details.get("ec2InstanceFamily") or details.get("instanceFamily")
    if family:
        return str(family)
    # ``DescribeSavingsPlans`` keeps the family in the stored description:
    # "EC2Instance Savings Plan m5 us-east-1" (commitments/aws.py).
    words = str(getattr(row, "description", "") or "").split()
    if len(words) >= 4 and words[1:3] == ["Savings", "Plan"]:
        return words[3]
    return None


def engine_name(engine: str | None) -> str | None:
    """AWS engine names as one spelling: ``postgres`` (DescribeDBInstances) is the RI's
    ``postgresql``; ``aurora`` is ``aurora-mysql``."""
    if not engine:
        return None
    name = engine.strip().lower()
    return _ENGINE_ALIASES.get(name, name)


def _rds_engine(row: CommitmentRowLike) -> tuple[str | None, str | None]:
    """Engine and licence from "{count} x {class} {ProductDescription}[ Multi-AZ]"."""
    found = _RDS_DESCRIPTION.match(str(getattr(row, "description", "") or ""))
    if found is None:
        return None, None
    return engine_name(found.group(1)), _LICENCES.get(found.group(2) or "")


def _rds_family(details: Mapping[str, Any], engine: str | None, licence: str | None) -> str | None:
    cls = details.get("instanceClass")
    if not cls:
        return None
    exact = (engine or "").startswith(_EXACT_ENGINES) or (
        (engine or "").startswith("oracle") and licence == "license-included"
    )
    return str(cls) if exact else _family(str(cls))


def _hourly(row: CommitmentRowLike) -> Decimal:
    """A Savings Plan's commitment is its whole hourly amount. An RI's row keeps the recurring
    hourly charge; its upfront fee is spread over the term so an All Upfront RI is not free to
    strand, as the bill's amortised effective cost is not."""
    hourly = Decimal(str(row.hourly_commitment_usd))
    if row.kind == "savings_plan":
        return hourly
    upfront = getattr(row, "upfront_usd", None)
    months = getattr(row, "term_months", None)
    if upfront and months:
        hourly += Decimal(str(upfront)) / (Decimal(months) * HOURS_PER_MONTH)
    return hourly.quantize(MICRO, rounding=ROUND_HALF_EVEN)


def held_from_rows(rows: Sequence[CommitmentRowLike]) -> tuple[Held, ...]:
    """``savings_plan`` Compute -> ``compute_sp``, EC2 Instance -> ``ec2_instance_sp``;
    ``ec2_reserved`` -> ``ec2_ri``; ``rds_reserved`` -> ``rds_ri``. Other plan types, rows with
    no end or no hourly amount are left out. Sorted by id (S49)."""
    out: list[Held] = []
    for r in rows:
        kind = KIND.get((r.kind, r.plan_type if r.kind == "savings_plan" else None))
        if kind is None or r.ends_at is None or r.hourly_commitment_usd is None:
            continue
        details = r.details or {}
        engine = licence = None
        if kind == "compute_sp":
            family, region = None, None
        elif kind == "ec2_instance_sp":
            family, region = _sp_family(r, details), r.region_id
        elif kind == "ec2_ri":
            family, region = _ec2_ri_family(r, details), r.region_id
        else:
            engine, licence = _rds_engine(r)
            family, region = _rds_family(details, engine, licence), r.region_id
        out.append(
            Held(
                commitment_id=str(r.commitment_id),
                kind=kind,
                hourly_usd=_hourly(r),
                # UTC: the row comes in the database session's zone, and every reader takes
                # ``ends_at.date()`` as a UTC day.
                ends_at=r.ends_at.astimezone(UTC),
                family=family,
                region=region,
                engine=engine,
                licence=licence,
            )
        )
    return tuple(sorted(out, key=lambda h: h.commitment_id))


def _same_family(held_family: str | None, target: str | None) -> bool:
    if held_family is None or target is None:
        return False
    if held_family.count(".") >= (2 if held_family.startswith("db.") else 1):
        return held_family == target  # an exact instance type: not size-flexible
    return held_family == _family(target) or held_family == target


def carries_over(
    h: Held,
    option_id: str,
    variant: str,
    family: str | None,
    region: str,
    *,
    engine: str | None = None,
    licence: str | None = None,
) -> bool:
    """Whether ``h`` covers the alternative (§4.6). ``family`` is the alternative's instance
    type or family (``m5.large`` or ``m5``; ``db.r6g.large``), ``None`` for serverless.
    ``engine`` and ``licence`` are the alternative database's (RDS RIs only); unknown is not a
    match (worst case)."""
    if variant == "spot":
        return False  # no Savings Plan or RI applies to Spot
    if h.kind == "compute_sp":
        return option_id in COMPUTE_SP_OPTIONS
    same_region = h.region is None or h.region == region
    if h.kind in ("ec2_instance_sp", "ec2_ri"):
        return option_id in EC2_OPTIONS and same_region and _same_family(h.family, family)
    return (
        _rds_covers(h, option_id, engine, licence)
        and same_region
        and (_same_family(h.family, family))
    )


def _rds_covers(h: Held, option_id: str, engine: str | None, licence: str | None) -> bool:
    held_engine, target = engine_name(h.engine), engine_name(engine)
    if held_engine is None or held_engine != target:
        return False
    if h.licence is not None and h.licence != licence:
        return False
    aurora = held_engine.startswith("aurora")
    return option_id in (AURORA_OPTIONS if aurora else RDS_OPTIONS)


@dataclass(frozen=True)
class Day:
    """One commitment's figures on one day, in commitment dollars (module docstring)."""

    freed_usd: Decimal
    absorb_usd: Decimal
    elsewhere_usd: Decimal
    commitment_id: str
    #: The day, so the commitments' figures line up day by day (#173 review round 3 I1).
    on: date


def lost(d: Day) -> Decimal:
    """``max(0, freed - absorb - elsewhere)``."""
    return max(Decimal(0), d.freed_usd - d.absorb_usd - d.elsewhere_usd)


@dataclass(frozen=True)
class Effective:
    month_usd: Decimal
    lost_month_usd: Decimal
    stranded_usd: Decimal
    #: The plan's rate is the moved usage's observed discount, not the Price List's (DC24).
    rate_estimated: bool


def _q(x: Decimal) -> Decimal:
    return x.quantize(MICRO, rounding=ROUND_HALF_EVEN)


def _mean(values: Sequence[Decimal]) -> Decimal:
    return sum(values, Decimal(0)) / Decimal(len(values)) if values else Decimal(0)


def effective_cost(
    alt_list_month: Decimal,
    alt_eligible_month: Decimal,
    alt_fee_month: Decimal,
    held: Sequence[Held],
    days: Sequence[Day],
    today: date,
    sp_rate_share: Decimal | None,
    *,
    carried: Collection[str],
    observed_share: Decimal | None = None,
) -> Effective:
    """The alternative's effective month with the held commitments (module docstring).

    ``alt_list_month`` is everything at list; ``alt_eligible_month`` the part a commitment may
    cover (instances, Fargate vCPU and memory, Lambda compute); ``alt_fee_month`` the fees, which
    are never discounted and so never inside the eligible part. ``carried`` holds the ids of the
    commitments that carry over (``carries_over``). ``sp_rate_share`` is the plan's rate over the
    list rate from the Price List (DC24); without it ``observed_share`` is used and the result is
    ``rate_estimated``."""
    if min(alt_list_month, alt_eligible_month, alt_fee_month) < 0:
        raise ValueError("monthly figures are never negative")
    if alt_eligible_month + alt_fee_month > alt_list_month:
        raise ValueError("fees are never discounted: eligible usage plus fees exceed the list cost")
    by_id: dict[str, list[Day]] = defaultdict(list)
    for d in days:
        by_id[d.commitment_id].append(d)
    live = [h for h in held if h.ends_at.date() > today and by_id.get(h.commitment_id)]
    any_carried = any(h.commitment_id in carried for h in live)
    share = sp_rate_share if sp_rate_share is not None else observed_share
    if any_carried and (share is None or not Decimal(0) < share <= Decimal(1)):
        raise ValueError("a carried commitment needs the plan's rate share in (0, 1]")

    for ds in by_id.values():
        if len({d.on for d in ds}) != len(ds):
            raise ValueError("one Day per commitment per day")
    # Each day, the alternative's eligible usage (commitment dollars) is room taken up once by
    # the carried commitments in id order, so the discount never reaches beyond eligible usage;
    # other eligible usage in the account (``elsewhere_usd``, the account's figure for that day,
    # the same on every commitment's Day) is one pool taken up the same way (#173 review I1,
    # round 3: per day, not a monthly mean, so no day lends what it does not have).
    daily_room = alt_eligible_month * share / DAYS_PER_MONTH if share else Decimal(0)
    room: dict[date, Decimal] = defaultdict(lambda: daily_room)
    pool: dict[date, Decimal] = {}
    for h in live:
        for d in by_id[h.commitment_id]:
            pool[d.on] = max(pool.get(d.on, Decimal(0)), d.elsewhere_usd)
    covered_month = lost_month = stranded = Decimal(0)
    for h in sorted(live, key=lambda x: x.commitment_id):
        ds = by_id[h.commitment_id]
        if h.commitment_id in carried:
            absorbs, losses = [], []
            for d in ds:
                a = min(d.absorb_usd, d.freed_usd, room[d.on])
                room[d.on] -= a
                f = min(max(Decimal(0), d.freed_usd - a), d.elsewhere_usd, pool[d.on])
                pool[d.on] -= f
                absorbs.append(a)
                losses.append(max(Decimal(0), d.freed_usd - a - f))
            covered = _mean(absorbs)
        else:
            covered = Decimal(0)
            losses = [max(Decimal(0), d.freed_usd) for d in ds]
        daily_lost = _mean(losses)
        covered_month += covered * DAYS_PER_MONTH
        lost_month += daily_lost * DAYS_PER_MONTH
        stranded += daily_lost * Decimal((h.ends_at.date() - today).days)

    covered_list = covered_month / share if share and covered_month else Decimal(0)
    month = alt_list_month - covered_list + covered_month + lost_month
    return Effective(
        month_usd=_q(month),
        lost_month_usd=_q(lost_month),
        stranded_usd=_q(stranded),
        rate_estimated=any_carried and sp_rate_share is None,
    )


def confidence_cap(e: Effective) -> Literal["medium"] | None:
    """An estimated plan rate caps confidence at medium (§6.1, DC24)."""
    return "medium" if e.rate_estimated else None


def present_effective(bill_effective_usd: Decimal) -> Decimal:
    """The present's effective month is its bill's ``effective_cost_usd``, unchanged (rounded
    once)."""
    return _q(bill_effective_usd)
