"""Judge (a2): the staging round trip comparison (ADR-024 §8; plan Task 39 PR 12b-2, X16, T25).

Three deployments of one test service ran the same seeded load in the staging account (PR 12b-1,
``infra/roundtrip``): A on servers (an Auto Scaling group), B on Lambda, C on Fargate. Cloudoptics
profiles A and predicts B's and C's compute cost with the simulator; this module compares each
prediction with that deployment's billed compute list cost and records the verdict per
translation.

**The rule** (``compare``): a pair passes when |P50 - billed| / billed <= ``ROUNDTRIP_TOLERANCE``
(15%, a design parameter of the plan) **and** the billed figure lies inside the predicted
P10-P90. Nothing billed is no verdict (``CantJudgeError``), never a pass.

**Compute only, on both sides (X16, decided 20 Dec 2026, PR 12b-1 review I4).** A bill line
counts for a deployment when it carries ``cloudoptics:roundtrip=t25`` **and**
``cloudoptics:deployment`` = ``asg`` / ``lambda`` / ``fargate``, and its usage type, after any
Region prefix, is in that deployment's list (``COMPUTE_USAGE_TYPES``):

- A (servers): ``BoxUsage:t4g.*``, ``CPUCredits:t4g``, ``EBS:VolumeUsage.gp3``;
- B (Lambda): ``Request-ARM``, ``Lambda-GB-Second-ARM``;
- C (Fargate): ``Fargate-ARM-vCPU-Hours:perCPU``, ``Fargate-ARM-GB-Hours``.

ALB hours and LCUs, public IPv4, data transfer and CloudWatch (logs, alarms, detailed monitoring)
are excluded (``EXCLUDED_USAGE_TYPES``); the prediction leaves out the same components (the
target configurations have no front door and only the compute drivers are priced,
``COMPUTE_DRIVERS``). The load generator (``loadgen``) and the base stack (``base``) are never
counted. A tagged line of A, B or C whose usage type is in neither list stops the comparison
(``UnknownUsageTypeError``): ``infra/roundtrip/README.md`` says PR 12b-2 checks the usage types
against the settled bill and stops if a line doesn't match, rather than guess.

**Tags as the bill holds them.** CUR 2.0's ``resource_tags`` map holds a tag key "only ... if
they've been enabled as cost allocation tags in the Billing console"
(https://docs.aws.amazon.com/cur/latest/userguide/table-dictionary-cur2-resource-tags.html, read
22 Dec 2026), and "Resource tags and Cost category names are normalized to remove special
characters and spaces" (https://docs.aws.amazon.com/cur/latest/userguide/dataexports-migrate.html,
read 22 Dec 2026), by the rules on
https://docs.aws.amazon.com/cur/latest/userguide/cur-ate-run.html#column-transformations (read 22
Dec 2026): "Any non-alphanumeric characters are replaced with an underscore". So
``user:cloudoptics:roundtrip`` arrives as ``user_cloudoptics_roundtrip`` (``user_`` as in
``analysis/billing.bill_tags``). ``deployment_of`` applies the same rules to both sides, so the raw
key, the normalised one and the bare key all match. Values are not normalised.

**Usage types.** ``line_item_usage_type``: "For example, USW2-BoxUsage:m2.2xlarge describes an M2
High Memory Double Extra Large instance in the US West (Oregon) Region."
(https://docs.aws.amazon.com/cur/latest/userguide/table-dictionary-cur2-line-item.html, read 22
Dec 2026): the Region prefix is dropped (``gate.bare_usage_type``) before matching.

**List cost.** Both sides are list cost (A1): ``list_cost_usd`` is CUR 2.0
``pricing_public_on_demand_cost``, "The total cost for the line item based on public On-Demand
Instance rates." (https://docs.aws.amazon.com/cur/latest/userguide/table-dictionary-cur2-pricing.html,
read 22 Dec 2026). A line without one stops the comparison (A1b: never read as 0).

**Which days.** ``line_item_usage_start_date`` is "The start date and time for the line item in
UTC, inclusive." (CUR 2.0 line item columns, as above), so bill days are UTC days. The deploy day
and the teardown day are partial and hold the warm-up the README says to leave out of the
analysis; both sides compare the whole UTC days between them (``judged_days``).

**The prediction** (``predict``): A's hourly demand over the judged days, A's calibration with the
slope ``b`` and ε drawn per draw as a report draws them (``draws.shared_draws``: same workload
seed, S49), the deployed configuration of B or C (``target_config``, checked against the stack
templates by a test), priced on the compute drivers only. Traffic is not resampled: the judged
days are the days that were billed.

**Tiered rates** (#179 verify N1, decided 22 Dec 2026; ADR-024 §8). Lambda's Arm GB-seconds are
tiered, and the gate's strict rule judges no tiered SKU until owner action O5. Here only, they are
priced at the staging account's monthly tier position (``RateCard.tiered``, ``tier_rates``) on the
bill side (``check_prices``) and the prediction side (``with_rates``) alike.

**The row** (``results_json``) is ``map_judge_run.results`` for ``kind = 'roundtrip'``, one row per
pair: ``pair``, ``move``, ``option``, ``variant``, ``passed`` (JSON boolean) and the figures.
``translation_caps`` reads the newest row per pair into the confidence cap of each (move, target
option): no row is ``medium``, ``passed`` lifts it (``None``), a failed run is ``low`` (never
recommended) (review I11, X14). A pass lifts only the option the stacks ran; a failed Fargate run
also caps Express Mode at low, which runs on Fargate (#179 review I2, decided 22 Dec 2026).

Pure (S40): numpy and Decimal, no I/O. Bounded (S50): N draws x the judged hours.
"""

from __future__ import annotations

import re
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_EVEN, Decimal
from typing import Any, Final, Literal

import numpy as np

from cloudoptics.costmap.deploy.draws import method, to_range
from cloudoptics.costmap.deploy.gate import (
    MAPPING_TOLERANCE,
    PricedLine,
    bare_usage_type,
    price_check,
)
from cloudoptics.costmap.deploy.simulate import (
    SIMULATOR_VERSION,
    PriceVector,
    cost_vec,
    simulate_vec,
)
from cloudoptics.costmap.deploy.types import (
    HOURS_PER_WEEK,
    OptionConfig,
    Range,
    ScalingRule,
    UnitSize,
)
from cloudoptics.costmap.options.rates import CouldntPrice, RateCard
from cloudoptics.costmap.options.schema import Option, PriceRef
from cloudoptics.costmap.profile.calibrate import Calibration

__all__ = [
    "COMPUTE_DRIVERS",
    "COMPUTE_USAGE_TYPES",
    "EXCLUDED_USAGE_TYPES",
    "PAIRS",
    "ROUNDTRIP_TOLERANCE",
    "BillLine",
    "CantJudgeError",
    "Pair",
    "RoundTrip",
    "UnknownUsageTypeError",
    "billed_compute",
    "billed_quantities",
    "check_commitments",
    "check_coverage",
    "check_deployed",
    "check_prices",
    "check_quantities",
    "check_region",
    "check_usage_types",
    "compare",
    "deployed_params",
    "deployment_of",
    "is_compute",
    "judge_pair",
    "judged_days",
    "predict",
    "priced_lines",
    "results_json",
    "target_config",
    "tier_rates",
    "tiered_usage_types",
    "translation_caps",
    "with_rates",
]

#: Design parameter (plan Task 39): the largest |P50 - billed| / billed that passes.
ROUNDTRIP_TOLERANCE: Final = Decimal("0.15")
#: The run's tags (PR 12b-1, ``infra/roundtrip/README.md``).
RUN_TAG: Final = ("cloudoptics:roundtrip", "t25")
DEPLOYMENT_TAG: Final = "cloudoptics:deployment"
DEPLOYMENTS: Final = ("asg", "lambda", "fargate")
#: Every deployment tag value the stacks set (``infra/roundtrip/README.md``). A run line with any
#: other value, or none, stops the comparison (#179 review I1): matched exactly and
#: case-sensitively, as CUR keeps tag values unchanged (only keys are normalised).
KNOWN_DEPLOYMENTS: Final = (*DEPLOYMENTS, "loadgen", "base")
#: The row's ``results`` schema; bump when its keys change (``translation_caps`` reads it).
RESULTS_VERSION: Final = "roundtrip-1"
_MICRO = Decimal("0.000001")

Cap = Literal["medium", "low"]


@dataclass(frozen=True)
class Pair:
    """One translation the stacks test: A's servers to ``deployment``, judged for ``move``'s
    target ``option`` in ``variant`` (ADR-024 §6.1: M24 is ASG or EC2 to ECS on Fargate or
    Express Mode, M25 is ASG, EC2 or ECS to Lambda)."""

    name: str
    deployment: str
    move: str
    option: str
    variant: str
    #: Other (move, option) a failed run caps at low as well: they run on the same compute
    #: (#179 review I2, decided 22 Dec 2026: Express Mode runs on Fargate, and X14 caps the move
    #: on failure). A pass never lifts them: the stack didn't run them.
    also_failed: tuple[tuple[str, str], ...] = ()


PAIRS: Final[Mapping[str, Pair]] = {
    "asg_to_lambda": Pair("asg_to_lambda", "lambda", "M25", "lambda_event", "arm64"),
    "asg_to_fargate": Pair(
        "asg_to_fargate",
        "fargate",
        "M24",
        "ecs_fargate",
        "arm64",
        also_failed=(("M24", "ecs_express_mode"),),
    ),
}


def caps_by_pair(pairs: Mapping[str, Pair]) -> dict[str, tuple[tuple[str, str], ...]]:
    """Pair -> every (move, option) its verdict can cap: its own first, then ``also_failed``."""
    return {name: ((p.move, p.option), *p.also_failed) for name, p in pairs.items()}


#: The one source of which (move, option) each translation caps (#179 follow-up F4):
#: ``replatform.ROUNDTRIP_PAIRS`` is this object.
CAPS_BY_PAIR: Final[Mapping[str, tuple[tuple[str, str], ...]]] = caps_by_pair(PAIRS)
#: Every (move, option) a translation's verdict could touch; each starts at the default.
CAPPED: Final[tuple[tuple[str, str], ...]] = tuple(
    sorted({key for keys in CAPS_BY_PAIR.values() for key in keys})
)
DEFAULT_CAP: Final[Cap] = "medium"

#: X16's compute usage types per deployment, on the bare (prefix-free, lower-case) usage type.
COMPUTE_USAGE_TYPES: Final[Mapping[str, tuple[re.Pattern[str], ...]]] = {
    "asg": (
        re.compile(r"^boxusage:t4g\.[a-z0-9]+$"),
        re.compile(r"^cpucredits:t4g$"),
        re.compile(r"^ebs:volumeusage\.gp3$"),
    ),
    "lambda": (re.compile(r"^request-arm$"), re.compile(r"^lambda-gb-second-arm$")),
    "fargate": (
        re.compile(r"^fargate-arm-vcpu-hours:percpu$"),
        re.compile(r"^fargate-arm-gb-hours$"),
    ),
}
#: X16's exclusions, on the bare usage type: the load balancers, public IPv4, data transfer
#: (``DataTransfer-*`` and the ``*-Bytes`` transfer and processing types) and CloudWatch
#: (metrics and alarms ``CW:*``, log storage ``TimedStorage-ByteHrs``).
EXCLUDED_USAGE_TYPES: Final[tuple[re.Pattern[str], ...]] = (
    re.compile(r"^loadbalancerusage$"),
    re.compile(r"^lcuusage$"),
    re.compile(r"^publicipv4:"),
    re.compile(r"^datatransfer-"),
    re.compile(r"-bytes$"),
    re.compile(r"^cw:"),
    re.compile(r"^timedstorage-bytehrs$"),
)

#: The deployed A, B and C (``infra/roundtrip``; ``test_target_configs_match_the_stacks``,
#: ``test_deployed_parameters_are_checked_and_recorded``).
INSTANCE_TYPE: Final = "t4g.small"
LAMBDA_MEMORY_GB: Final = 1.0
FARGATE_TASK: Final = UnitSize(0.5, 1.0, "0.5 vCPU, 1 GB")
FARGATE_MIN: Final = 2
FARGATE_MAX: Final = 4
FARGATE_TARGET: Final = 0.5
#: Per-day floors (#179 review B1): a judged day whose compute is below what the deployment
#: bills at its minimum is a day the bill doesn't fully hold yet (late tag activation, a CUR
#: refresh still running). A: 2 instances x 24 h of ``BoxUsage``; C: 2 tasks x 0.5 vCPU x 24 h;
#: B: the load generator's lowest rate, 0.9 x ``BaseRps`` a second (``rate`` in
#: ``infra/roundtrip/loadgen/handler.py``: the daily curve never goes below ``BaseRps`` and the
#: noise below 0.9), all day. ``FLOOR_SLACK`` (1% of the day's floor: for A, 1% of 48
#: instance-hours is 0.48 h, about 29 minutes of one instance; for C, 1% of 24 vCPU-hours is
#: 0.24 vCPU-hours, about 29 minutes of one 0.5 vCPU task) leaves room for an instance or task
#: being replaced; it is a design parameter.
FLOOR_SLACK: Final = Decimal("0.01")
#: #179 verify N7: design parameters of their own. C's billed GB-hours over vCPU-hours must be
#: the pinned task's GB per vCPU within this share (``check_deployed``); C's vCPU-hours must lie
#: within ``FARGATE_MIN``-``FARGATE_MAX`` tasks' vCPU-hours widened by this share
#: (``check_quantities``).
FARGATE_SHAPE_TOLERANCE: Final = Decimal("0.01")
TASK_COUNT_SLACK: Final = Decimal("0.01")
ASG_MIN: Final = 2
LOADGEN_BASE_RPS: Final = 3
LAMBDA_REQUESTS_FLOOR_PER_DAY: Final = Decimal(9) * LOADGEN_BASE_RPS * 86_400 / 10
#: (deployment, usage-type pattern, floor per day) of the floor checks.
DAY_FLOORS: Final[tuple[tuple[str, re.Pattern[str], Decimal], ...]] = (
    ("asg", re.compile(r"^boxusage:"), Decimal(ASG_MIN * 24) * (1 - FLOOR_SLACK)),
    ("lambda", re.compile(r"^request-arm$"), LAMBDA_REQUESTS_FLOOR_PER_DAY),
    (
        "fargate",
        re.compile(r"^fargate-arm-vcpu-hours:percpu$"),
        Decimal(str(2 * 0.5 * 24)) * (1 - FLOOR_SLACK),
    ),
)

#: The drivers each target is priced on (X16: compute only).
COMPUTE_DRIVERS: Final[Mapping[str, tuple[str, ...]]] = {
    "lambda_event": ("gb_seconds", "requests"),
    "ecs_fargate": ("mem_gb_seconds", "vcpu_seconds"),
}


class CantJudgeError(ValueError):
    """The comparison can't give a verdict (nothing billed, a missing list cost, too few days)."""


class UnknownUsageTypeError(CantJudgeError):
    """A tagged line of A, B or C whose usage type is neither compute nor excluded (X16)."""

    def __init__(self, found: Sequence[tuple[str, str]]) -> None:
        self.found = tuple(sorted(set(found)))
        super().__init__(
            "usage types neither counted nor excluded by X16: "
            + ", ".join(f"{d} {u}" for d, u in self.found)
        )


@dataclass(frozen=True)
class BillLine:
    """Bill lines of one usage type and tag set over the judged days (summed)."""

    usage_type: str
    usage_quantity: Decimal
    #: None when any summed row had no list cost (A1b).
    list_cost_usd: Decimal | None
    tags: Mapping[str, str]
    service_code: str = ""
    #: The UTC bill day (``cost_resource_daily.usage_date``); None only in callers that don't
    #: need the per-day checks.
    usage_date: date | None = None
    #: Σ ``sp_effective_usd`` and ``ri_effective_usd`` (X9): the lines' cost a Savings Plan or a
    #: Reserved Instance covered; None when any summed row predates them (A1b).
    sp_usd: Decimal | None = Decimal(0)
    ri_usd: Decimal | None = Decimal(0)
    #: ``cost_resource_daily.region_id`` (``product_region_code``).
    region: str | None = None


@dataclass(frozen=True)
class RoundTrip:
    pair: str
    predicted: Range
    billed_list_usd: Decimal
    error_share: Decimal
    inside_band: bool
    passed: bool


# --- the rule -------------------------------------------------------------------------------


def compare(predicted: Range, billed_list_usd: Decimal, pair: str) -> RoundTrip:
    """Passes when |P50 - billed| / billed <= 15% **and** billed is inside P10-P90."""
    if billed_list_usd <= 0:
        raise CantJudgeError(f"{pair}: nothing billed to compare with")
    # Judged unrounded; only the stored figure is rounded (#179 review M1: 0.1500004 fails).
    error = abs(predicted.p50 - billed_list_usd) / billed_list_usd
    inside = predicted.p10 <= billed_list_usd <= predicted.p90
    return RoundTrip(
        pair=pair,
        predicted=predicted,
        billed_list_usd=billed_list_usd,
        error_share=error.quantize(_MICRO, rounding=ROUND_HALF_EVEN),
        inside_band=inside,
        passed=inside and error <= ROUNDTRIP_TOLERANCE,
    )


def judged_days(run_from: date, run_to: date) -> tuple[date, date]:
    """The whole UTC days strictly between the deploy day and the teardown day."""
    first, last = run_from + timedelta(days=1), run_to - timedelta(days=1)
    if last < first:
        raise CantJudgeError("the run has no whole day between its deploy and teardown days")
    return first, last


# --- the bill side --------------------------------------------------------------------------


def _key(key: str) -> str:
    """CUR's normalisation of a tag key (cur-ate-run.html#column-transformations)."""
    out = re.sub(r"([A-Z])", r"_\1", key).lower()
    out = re.sub(r"[^a-z0-9]", "_", out)
    return re.sub(r"_+", "_", out).strip("_")


def _tag(tags: Mapping[str, str], key: str) -> str | None:
    wanted = {_key(f"user:{key}"), _key(key)}
    for k, v in sorted(tags.items()):
        if _key(k) in wanted:
            return v
    return None


def deployment_of(tags: Mapping[str, str]) -> str | None:
    """The line's deployment when it belongs to the run (``cloudoptics:roundtrip=t25``)."""
    if _tag(tags, RUN_TAG[0]) != RUN_TAG[1]:
        return None
    return _tag(tags, DEPLOYMENT_TAG)


def _kind(bare: str, deployment: str) -> Literal["compute", "excluded", "unknown"]:
    if any(p.search(bare) for p in COMPUTE_USAGE_TYPES[deployment]):
        return "compute"
    if any(p.search(bare) for p in EXCLUDED_USAGE_TYPES):
        return "excluded"
    return "unknown"


def is_compute(usage_type: str, deployment: str) -> bool:
    """Whether X16 counts ``usage_type`` as the deployment's compute."""
    return _kind(bare_usage_type(usage_type), deployment) == "compute"


def check_usage_types(
    lines: Iterable[BillLine], deployments: Collection[str] = DEPLOYMENTS
) -> None:
    """Stop on any run line whose deployment tag isn't one the stacks set (#179 review I1), and
    on any tagged line of ``deployments`` (default A, B and C) that X16 neither counts nor
    excludes. The judge checks A's lines once for the run and B's or C's in that pair's own
    no verdict (#179 follow-up F1, F2)."""
    lines = list(lines)
    strays = sorted(
        {
            repr(_tag(ln.tags, DEPLOYMENT_TAG))
            for ln in lines
            if _tag(ln.tags, RUN_TAG[0]) == RUN_TAG[1]
            and _tag(ln.tags, DEPLOYMENT_TAG) not in KNOWN_DEPLOYMENTS
        }
    )
    if strays:
        raise CantJudgeError(
            "run lines with a deployment tag the stacks don't set: " + ", ".join(strays)
        )
    unknown = [
        (d, ln.usage_type)
        for ln in lines
        if (d := deployment_of(ln.tags)) in DEPLOYMENTS
        and d in deployments
        and _kind(bare_usage_type(ln.usage_type), d) == "unknown"
    ]
    if unknown:
        raise UnknownUsageTypeError(unknown)


def check_region(
    lines: Iterable[BillLine], region: str, deployments: Collection[str] = DEPLOYMENTS
) -> None:
    """Every compute line of ``deployments`` (default A, B and C) is in A's Region (#179 review
    M2): the prediction is priced there, and the stacks run in one Region."""
    elsewhere = sorted(
        {
            f"{dep} {ln.usage_type} in {ln.region}"
            for ln in lines
            if (dep := deployment_of(ln.tags)) in DEPLOYMENTS
            and dep in deployments
            and is_compute(ln.usage_type, dep)
            and ln.region != region
        }
    )
    if elsewhere:
        raise CantJudgeError(f"compute lines outside A's Region {region}: " + ", ".join(elsewhere))


def check_deployed(
    instance_type: str | None,
    lines: Iterable[BillLine],
    deployments: Collection[str] = DEPLOYMENTS,
) -> None:
    """The run's ``deployments`` (default all) are the ones the stacks pin (#179 review M4).

    - A: the instance type of the snapshot's scaling settings (the present's ``$instance_type``)
      and every billed ``BoxUsage`` line are ``INSTANCE_TYPE``;
    - C: billed GB-hours over vCPU-hours is the pinned task's memory per vCPU (within 1%), so the
      tasks ran the pinned shape;
    - B: Lambda's memory is in neither the map (the collectors don't read it) nor the bill (B has
      no Duration series to divide GB-seconds by), so the pin is recorded as assumed
      (``deployed_params``)."""
    lines = list(lines)
    if "asg" in deployments:
        _check_deployed_a(instance_type, lines)
    if "fargate" in deployments:
        _check_task_shape(lines)


def _check_deployed_a(instance_type: str | None, lines: Sequence[BillLine]) -> None:
    if instance_type is None:
        raise CantJudgeError("A: couldn't read the instance type from the scaling settings")
    if instance_type != INSTANCE_TYPE:
        raise CantJudgeError(f"A runs {instance_type}, not the stack's {INSTANCE_TYPE}")
    sizes = sorted(
        {
            bare_usage_type(ln.usage_type).removeprefix("boxusage:")
            for ln in lines
            if deployment_of(ln.tags) == "asg"
            and bare_usage_type(ln.usage_type).startswith("boxusage:")
        }
        - {INSTANCE_TYPE}
    )
    if sizes:
        raise CantJudgeError(f"A billed {', '.join(sizes)}, not the stack's {INSTANCE_TYPE}")


def _check_task_shape(lines: Sequence[BillLine]) -> None:
    q = billed_quantities(lines, "fargate")
    vcpu_h = q.get(_VCPU_H, Decimal(0))
    if vcpu_h > 0:
        ratio = q.get("fargate-arm-gb-hours", Decimal(0)) / vcpu_h
        pinned = Decimal(str(FARGATE_TASK.memory_gib)) / Decimal(str(FARGATE_TASK.vcpu))
        if abs(ratio - pinned) > FARGATE_SHAPE_TOLERANCE * pinned:
            raise CantJudgeError(
                f"C billed {ratio} GB per vCPU, not the stack's task ({pinned} GB per vCPU)"
            )


def deployed_params() -> dict[str, Any]:
    """The pinned parameters the prediction priced (recorded on every row, M4)."""
    return {
        "instance_type": INSTANCE_TYPE,
        "asg_min": ASG_MIN,
        "lambda_memory_mb": int(LAMBDA_MEMORY_GB * 1024),
        "lambda_memory_source": (
            "template pin, assumed (not in the map, not derivable from the bill)"
        ),
        "fargate_task_cpu_units": int(FARGATE_TASK.vcpu * 1024),
        "fargate_task_memory_mb": int(FARGATE_TASK.memory_gib * 1024),
        "fargate_tasks": [FARGATE_MIN, FARGATE_MAX],
    }


def check_commitments(
    lines: Iterable[BillLine], deployments: Collection[str] = DEPLOYMENTS
) -> None:
    """Stop when a Savings Plan or a Reserved Instance covered any compute line of
    ``deployments`` (default A, B and C; #179 review I3). A Compute Savings Plan, possibly one
    shared across the organisation, can cover Lambda, Fargate and EC2; the covered lines' cost
    then isn't what the deployment would bill on its own, and a comparison at list would be a
    false fail or a meaningless figure."""
    for ln in lines:
        dep = deployment_of(ln.tags)
        if dep not in DEPLOYMENTS or dep not in deployments or not is_compute(ln.usage_type, dep):
            continue
        if ln.sp_usd is None or ln.ri_usd is None:
            raise CantJudgeError(
                f"{dep}: couldn't check commitment cover of {ln.usage_type} (reload the month)"
            )
        if ln.sp_usd > 0:
            raise CantJudgeError(
                f"{dep}: a Savings Plan covered this run's compute ({ln.usage_type}); "
                "can't judge at list"
            )
        if ln.ri_usd > 0:
            raise CantJudgeError(
                f"{dep}: a Reserved Instance covered this run's compute ({ln.usage_type}); "
                "can't judge at list"
            )


def billed_compute(lines: Iterable[BillLine], deployment: str) -> Decimal | None:
    """The deployment's billed compute list cost over the lines, or None when it has no compute
    line at all (not deployed, or not tagged). Raises on a stray run line, and on an unknown
    usage type of A or of ``deployment`` (another pair's unknown line is that pair's no
    verdict, #179 follow-up F2). Not a "deployed?" test: it raises on a missing list cost
    (``billed_quantities`` doesn't)."""
    lines = list(lines)
    check_usage_types(lines, ("asg", deployment))
    mine = [ln for ln in lines if deployment_of(ln.tags) == deployment]
    compute = [ln for ln in mine if _kind(bare_usage_type(ln.usage_type), deployment) == "compute"]
    if not compute:
        return None
    if any(ln.list_cost_usd is None for ln in compute):
        raise CantJudgeError(f"{deployment}: a compute line has no list cost (reload the month)")
    return sum((ln.list_cost_usd or Decimal(0) for ln in compute), Decimal(0))


def check_coverage(
    lines: Sequence[BillLine],
    days: tuple[date, date],
    deployments: Collection[str] = DEPLOYMENTS,
) -> None:
    """Stop unless the bill holds every judged day for each of ``deployments`` (default all;
    #179 review B1).

    A must have compute lines every day. B and C either have none at all (not deployed: no
    verdict for that pair) or compute lines every day, each day at or above its floor
    (``DAY_FLOORS``). A missing day would read as a deployment that cost less, which can hide an
    under-prediction: 5 of 6 days is about 17% low."""
    want = {days[0] + timedelta(days=i) for i in range((days[1] - days[0]).days + 1)}
    floors = {dep: (pattern, floor) for dep, pattern, floor in DAY_FLOORS}
    for dep in (d for d in DEPLOYMENTS if d in deployments):
        compute = [
            ln for ln in lines if deployment_of(ln.tags) == dep and is_compute(ln.usage_type, dep)
        ]
        if not compute:
            if dep == "asg":
                raise CantJudgeError("asg: no compute line in the judged days")
            continue
        missing = sorted(want - {ln.usage_date for ln in compute if ln.usage_date})
        if missing:
            raise CantJudgeError(
                f"{dep}: the bill has no compute line on "
                + ", ".join(d.isoformat() for d in missing)
                + " (the bill isn't settled, or the tags weren't active then: activation isn't"
                " retroactive, so backfill the cost allocation tags in the Billing console,"
                " wait for the CUR refresh, then reload the month)"
            )
        pattern, floor = floors[dep]
        for day in sorted(want):
            got = sum(
                (
                    ln.usage_quantity
                    for ln in compute
                    if ln.usage_date == day and pattern.search(bare_usage_type(ln.usage_type))
                ),
                Decimal(0),
            )
            if got < floor:
                raise CantJudgeError(
                    f"{dep}: {day.isoformat()} bills {got} where the deployment's minimum is "
                    f"{floor} (the bill doesn't hold the whole day yet)"
                )


#: #179 review B2: B must have received A's requests (the load generator sends every
#: deployment the same requests): billed ``Request-ARM`` within 2% of A's counted requests
#: (a design parameter; errors and unsent requests show in the load generator's log).
REQUESTS_TOLERANCE: Final = Decimal("0.02")
_REQUESTS = "request-arm"
_VCPU_H = "fargate-arm-vcpu-hours:percpu"


def billed_quantities(lines: Iterable[BillLine], deployment: str) -> dict[str, Decimal]:
    """Σ billed quantity per bare usage type of the deployment's compute lines."""
    out: dict[str, Decimal] = {}
    for ln in lines:
        if deployment_of(ln.tags) == deployment and is_compute(ln.usage_type, deployment):
            key = bare_usage_type(ln.usage_type)
            out[key] = out.get(key, Decimal(0)) + ln.usage_quantity
    return out


def priced_lines(lines: Iterable[BillLine], deployment: str, node_id: str = "") -> list[PricedLine]:
    """The deployment's compute lines as the gate's price-check lines, one per usage type and
    service, summed over the days."""
    sums: dict[tuple[str, str], list[BillLine]] = {}
    for ln in lines:
        if deployment_of(ln.tags) == deployment and is_compute(ln.usage_type, deployment):
            sums.setdefault((ln.usage_type, ln.service_code), []).append(ln)
    out = []
    for (usage_type, service), group in sorted(sums.items()):
        complete = all(ln.list_cost_usd is not None for ln in group)
        out.append(
            PricedLine(
                node_id=node_id,
                usage_type=usage_type,
                usage_quantity=sum((ln.usage_quantity for ln in group), Decimal(0)),
                list_cost_usd=(
                    sum((ln.list_cost_usd or Decimal(0) for ln in group), Decimal(0))
                    if complete
                    else None
                ),
                list_complete=complete,
                service_code=service,
            )
        )
    return out


@dataclass(frozen=True)
class _Tiered:
    driver: str
    ref: PriceRef
    factor: Decimal


def _tiered_terms(pair: Pair, option: Option, region: str, rates: RateCard) -> dict[str, _Tiered]:
    """Bare usage type -> the compute term whose one SKU is tiered (Lambda's GB-seconds)."""
    out: dict[str, _Tiered] = {}
    for term in option.cost:
        ref = term.price_ref
        if term.driver not in COMPUTE_DRIVERS[pair.option] or ref is None:
            continue
        got = rates.resolve(ref, region, pair.variant)
        if not isinstance(got, CouldntPrice) or got.reason != "tiered":
            continue
        rows = rates.sku_rows(ref, region, pair.variant)
        if isinstance(rows, CouldntPrice):  # pragma: no cover - resolve found the SKU
            raise CantJudgeError(f"{pair.name}: couldn't price {term.driver} ({rows.reason})")
        out[bare_usage_type(rows[0].attrs.get("usagetype", ""))] = _Tiered(
            term.driver, ref, term.factor
        )
    return out


def tiered_usage_types(pair: Pair, option: Option, region: str, rates: RateCard) -> list[str]:
    """The bare usage types of the pair's tiered compute terms (whose tier position is needed)."""
    return sorted(_tiered_terms(pair, option, region, rates))


def _position(pair: Pair, positions: Mapping[str, Decimal], usage: str) -> Decimal:
    if usage not in positions:
        raise CantJudgeError(f"{pair.name}: the account's tier position of {usage} is unknown")
    return positions[usage]


def tier_rates(
    pair: Pair, option: Option, region: str, rates: RateCard, positions: Mapping[str, Decimal]
) -> dict[str, Decimal]:
    """Driver -> the rate of the tier the account is in at its monthly ``positions`` (the bare
    usage type's quantity billed earlier in the month), for each tiered compute term (#179 verify
    N1, decided 22 Dec 2026: the round trip only; the customer gate keeps the strict rule)."""
    out: dict[str, Decimal] = {}
    for usage, t in sorted(_tiered_terms(pair, option, region, rates).items()):
        at = _position(pair, positions, usage)
        got = rates.tiered(t.ref, region, Decimal(1), at, pair.variant)
        if isinstance(got, CouldntPrice):  # pragma: no cover - _tiered_terms found the SKU
            raise CantJudgeError(f"{pair.name}: couldn't price {t.driver} ({got.reason})")
        out[t.driver] = got * t.factor
    return out


def check_prices(
    pair: Pair,
    lines: Sequence[BillLine],
    option: Option,
    region: str,
    rates: RateCard,
    *,
    positions: Mapping[str, Decimal] | None = None,
) -> None:
    """The billed quantities of B or C priced at our Price List rates must give the billed list
    cost within 1% (``gate.price_check``, the same rule as the present's price check, #179 review
    B2), so a pricing error can't cancel a translation error. Every compute line must be priced.

    A tiered SKU (Lambda's Arm GB-seconds) is priced at the account's monthly tier position
    (``RateCard.tiered`` from ``positions``, ``tier_rates``), never by the gate's strict rule,
    which judges no SKU whose highest price and last tier differ until owner action O5 (#179
    verify N1). Judged days that cross a tier boundary are no verdict: the prediction is priced
    at one rate."""
    priced = priced_lines(lines, pair.deployment)
    tiered = _tiered_terms(pair, option, region, rates)
    flat = [p for p in priced if bare_usage_type(p.usage_type) not in tiered]
    if not priced:
        raise CantJudgeError(f"{pair.name}: billed prices not checked (no compute lines)")
    if flat:
        check = price_check(flat, option, region, rates, variant=pair.variant)
        if check.ok is None:
            raise CantJudgeError(f"{pair.name}: billed prices not checked ({check.reason})")
        if not check.ok:
            raise CantJudgeError(
                f"{pair.name}: our price of the billed quantities is {check.diff_share} off the "
                "billed list cost (over 1%)"
            )
        if check.lines != len(flat):
            raise CantJudgeError(
                f"{pair.name}: {len(flat) - check.lines} compute line(s) no price of ours names"
            )
    rate_at = tier_rates(pair, option, region, rates, positions or {}) if tiered else {}
    for usage, t in sorted(tiered.items()):
        mine = [p for p in priced if bare_usage_type(p.usage_type) == usage]
        if not mine:
            continue
        if any(p.list_cost_usd is None for p in mine):
            raise CantJudgeError(f"{pair.name}: billed prices not checked (list_cost_missing)")
        qty = sum((p.usage_quantity for p in mine), Decimal(0))
        billed = sum((p.list_cost_usd or Decimal(0) for p in mine), Decimal(0))
        at = _position(pair, positions or {}, usage)
        cost = rates.tiered(t.ref, region, qty, at, pair.variant)
        if isinstance(cost, CouldntPrice):  # pragma: no cover - _tiered_terms found the SKU
            raise CantJudgeError(f"{pair.name}: couldn't price {t.driver} ({cost.reason})")
        if cost * t.factor != qty * rate_at[t.driver]:
            raise CantJudgeError(
                f"{pair.name}: the judged {usage} cross a tier boundary from the account's "
                f"position {at}; one rate can't price them"
            )
        if billed <= 0 or abs(cost * t.factor - billed) > MAPPING_TOLERANCE * billed:
            raise CantJudgeError(
                f"{pair.name}: our tiered price of the billed {usage} is off the billed list "
                "cost (over 1%)"
            )


def check_quantities(
    pair: Pair, quantities: Mapping[str, Decimal], demand_h: Sequence[float | None]
) -> None:
    """B received A's load; C's vCPU-hours fit its task count bounds (#179 review B2)."""
    hours = len(demand_h)
    if pair.deployment == "lambda":
        sent = Decimal(repr(sum(0.0 if v is None else float(v) for v in demand_h)))
        got = quantities.get(_REQUESTS, Decimal(0))
        if sent <= 0 or abs(got - sent) / sent > REQUESTS_TOLERANCE:
            raise CantJudgeError(
                f"{pair.name}: B billed {got} requests where A counted {sent} (over 2% apart)"
            )
    elif pair.deployment == "fargate":
        got = quantities.get(_VCPU_H, Decimal(0))
        per_task = Decimal(str(FARGATE_TASK.vcpu))
        low = FARGATE_MIN * per_task * hours * (1 - TASK_COUNT_SLACK)
        high = FARGATE_MAX * per_task * hours * (1 + TASK_COUNT_SLACK)
        if not low <= got <= high:
            raise CantJudgeError(
                f"{pair.name}: C billed {got} vCPU-hours, outside {low}-{high} for "
                f"{FARGATE_MIN}-{FARGATE_MAX} tasks"
            )


# --- the prediction side --------------------------------------------------------------------


@dataclass(frozen=True)
class _Fixed:
    mem_gb: np.ndarray
    cache_hit: np.ndarray
    lmi_conc: np.ndarray


def fixed_draws(cfg: OptionConfig, n: int) -> _Fixed:
    """The deployed configuration leaves nothing option-specific to draw: memory is set."""
    mem = cfg.mem_gb if cfg.mem_gb is not None else LAMBDA_MEMORY_GB
    return _Fixed(np.full(n, mem), np.zeros(n), np.ones(n))


def target_config(pair: Pair, latency_avg_s: float | None) -> OptionConfig:
    """B or C as the stacks deploy them, with no front door (X16)."""
    if pair.option == "lambda_event":
        return OptionConfig(
            option_id="lambda_event",
            variant=pair.variant,
            unit=None,
            floor_how=(0,) * HOURS_PER_WEEK,
            ceiling=0,
            rule=ScalingRule("fixed", None, 0),
            min_units=0,
            mem_gb=LAMBDA_MEMORY_GB,
            provisioned_concurrency=0,
            front_door="none",
            latency_avg_s=latency_avg_s,
        )
    if pair.option == "ecs_fargate":
        return OptionConfig(
            option_id="ecs_fargate",
            variant=pair.variant,
            unit=FARGATE_TASK,
            floor_how=(FARGATE_MIN,) * HOURS_PER_WEEK,
            ceiling=FARGATE_MAX,
            rule=ScalingRule("target_tracking", FARGATE_TARGET, None),
            min_units=FARGATE_MIN,
            mem_gb=None,
            provisioned_concurrency=0,
            front_door="none",
            platform="linux",
        )
    raise ValueError(f"no stack for {pair.option}")


def predict(
    cfg: OptionConfig,
    pv: PriceVector,
    demand_h: Sequence[float | None],
    calib: Calibration | None,
    b: np.ndarray,
    eps: np.ndarray,
    *,
    start_how: int = 0,
) -> Range:
    """P10/P50/P90 of the target's compute list cost over ``demand_h`` (the judged hours), one
    value per draw of ``b`` and ε. Only ``COMPUTE_DRIVERS`` are priced."""
    drivers = COMPUTE_DRIVERS[cfg.option_id]
    b = np.asarray(b, dtype=np.float64)
    hours = np.asarray([0.0 if v is None else float(v) for v in demand_h], dtype=np.float64)
    months = np.tile(hours, (len(b), 1))
    q = simulate_vec(cfg, months, calib, b, 1.0, fixed_draws(cfg, len(b)), start_how=start_how)
    extra = set(q) - set(drivers)
    if extra:
        raise ValueError(f"{cfg.option_id}: non-compute drivers {sorted(extra)} (X16)")
    priced = PriceVector(tuple((d, r) for d, r in pv.terms if d in drivers))
    return to_range(cost_vec(q, priced, eps))


def with_rates(pv: PriceVector, rates: Mapping[str, Decimal]) -> PriceVector:
    """``pv`` with the drivers in ``rates`` priced at those rates (``tier_rates``, N1)."""
    return PriceVector(tuple((d, float(rates[d]) if d in rates else r) for d, r in pv.terms))


def judge_pair(pair: Pair, predicted: Range, lines: Sequence[BillLine]) -> RoundTrip | None:
    """One pair's verdict, or None when its deployment has no compute line (C is optional).
    A's lines and the pair's own are checked (I1); the other pair's are that pair's concern
    (#179 follow-up F1: one pair's problem never loses the other pair's verdict)."""
    check_commitments(lines, ("asg", pair.deployment))
    billed = billed_compute(lines, pair.deployment)
    if billed is None:
        return None
    return compare(predicted, billed, pair.name)


# --- the row --------------------------------------------------------------------------------


def _s(x: Decimal) -> str:
    return str(x)


def results_json(
    got: RoundTrip,
    *,
    eps: Decimal,
    window: tuple[date, date],
    billed_quantities: Mapping[str, Decimal] | None = None,
    extra: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """``map_judge_run.results`` for one pair (``kind = 'roundtrip'``): plain JSON."""
    pair = PAIRS[got.pair]
    return {
        "schema": RESULTS_VERSION,
        "pair": pair.name,
        "move": pair.move,
        "option": pair.option,
        "variant": pair.variant,
        "passed": got.passed,
        "inside_band": got.inside_band,
        "error_share": _s(got.error_share),
        "tolerance": _s(ROUNDTRIP_TOLERANCE),
        "predicted": {
            "p10": _s(got.predicted.p10),
            "p50": _s(got.predicted.p50),
            "p90": _s(got.predicted.p90),
        },
        "billed_list_usd": _s(got.billed_list_usd),
        "billed_quantities": {k: _s(v) for k, v in sorted((billed_quantities or {}).items())},
        "band_width_usd": _s(got.predicted.p90 - got.predicted.p10),
        "band_width_share": (
            _s(
                ((got.predicted.p90 - got.predicted.p10) / got.predicted.p50).quantize(
                    _MICRO, rounding=ROUND_HALF_EVEN
                )
            )
            if got.predicted.p50 > 0
            else None
        ),
        "eps": _s(eps),
        # #179 review M3: a pre-existing limitation, stated on the row.
        "currency": "USD",
        "currency_note": (
            "assumed: the bill's list cost columns are read as USD; a bill in another currency "
            "is not converted"
        ),
        "window": {"from": window[0].isoformat(), "through": window[1].isoformat()},
        "deployed": deployed_params(),
        "simulator_version": SIMULATOR_VERSION,
        "method": method(),
        **dict(extra or {}),
    }


def _verdict(results: Any) -> tuple[str, bool | None] | None:
    """(pair, passed) of a row of this ``schema``; ``passed`` is None when it is not a JSON
    boolean. A row of another schema, or naming no known pair, is no verdict."""
    if not isinstance(results, Mapping) or results.get("schema") != RESULTS_VERSION:
        return None
    if results.get("pair") not in PAIRS:
        return None
    passed = results.get("passed")
    return str(results["pair"]), passed if isinstance(passed, bool) else None


def _tie_rank(results: Any) -> int:
    """Among rows of one ``run_at``: a fail first, then no verdict, then a pass (#179 verify N6:
    equal times never lift a cap a fail set)."""
    verdict = _verdict(results)
    passed = None if verdict is None else verdict[1]
    return 0 if passed is False else 2 if passed is True else 1


def translation_caps(rows: Iterable[tuple[datetime, Any]]) -> dict[tuple[str, str], Cap | None]:
    """The cap each (move, option) gets from the newest row per pair, given ``(run_at, results)``
    rows in any order (sorted here, newest first; on an equal ``run_at`` a failed row comes first,
    then a row without a verdict, then a pass, then input order: ``deploy_jobs`` reads them by
    ``id``): no row, or a newest row without a boolean ``passed``, ``medium``; passed ``None``
    (lifted); failed ``low``. A row of another ``schema`` or naming no known pair is skipped."""
    by_rank = sorted(rows, key=lambda row: _tie_rank(row[1]))  # stable: input order kept
    newest_first = [r for _, r in sorted(by_rank, key=lambda row: row[0], reverse=True)]
    caps: dict[tuple[str, str], Cap | None] = dict.fromkeys(CAPPED, DEFAULT_CAP)
    seen: set[str] = set()
    for results in newest_first:
        verdict = _verdict(results)
        if verdict is None or verdict[0] in seen:
            continue
        name, passed = verdict
        seen.add(name)
        if passed is not None:
            pair = PAIRS[name]
            caps[(pair.move, pair.option)] = None if passed else "low"
            if not passed:
                for key in pair.also_failed:
                    caps[key] = "low"
    return caps
