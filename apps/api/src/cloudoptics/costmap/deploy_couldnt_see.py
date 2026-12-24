"""What we couldn't see for deployment advice (cost map S5b Task 41; ADR-024 section 11, AC10).

``deploy_lines`` turns an application's ``DeployFacts`` into the ADR-024 section 11 rows that
apply, in the ADR's order. Each line says what we couldn't check (``item``) and how to let us see
more (``detail``), with the place to do it (``link``): ``map_role`` (update Cloudoptics access),
``refresh`` (a read not made yet: the next map refresh makes it), ``cw_limit`` (the monthly
CloudWatch read limit) or ``compute_optimizer`` (AWS's own page on turning Compute Optimizer
on). "Update" is said only when the stack is below 2.3.0 or a read was denied (PR 9b review).
``couldnt_see.for_application`` appends them after the S4 lines only when deployment advice is
on for the workspace.

``TEXT`` is the only place this wording lives (S45: plain words, "couldn't check", no banned
words; the test scans it). Pure: no database, no AWS call. ``deploy_jobs.deploy_facts`` reads the
facts.

Two rows say something other than ADR-024's "update to 2.3.0" when an update would not help
(checked against AWS's docs, 22 Dec 2026):

- An ECS service with the older ARN format (no cluster name) and no stored ``clusterArn``
  cannot be matched to its Application Auto Scaling target (with one, ``scaling`` matches
  it). The Amazon ECS Developer Guide, "Access Amazon ECS features with account settings":
  "For Amazon ECS services and tasks to transition to the new ARN and resource ID formats,
  you must recreate the service or task."
- The map role cannot tell which Lambda functions are Lambda Managed Instances ones (PR 1, DC27),
  and GetFunctionScalingConfig needs a qualifier we have no source for, so their limits are
  "not available yet" whatever the template version (PR 9b review finding 2).

Compute Optimizer: "There is no additional charge for AWS Compute Optimizer"; enhanced
infrastructure metrics are "a paid feature" (aws.amazon.com/compute-optimizer/pricing, read
22 Dec 2026). Opt-in is per account (Compute Optimizer User Guide, "Getting started").
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from cloudoptics.costmap.model import ScalingCoverage
from cloudoptics.costmap.report.copy import COULDNT_SEE_REPLACEABLE
from cloudoptics.costmap.routes import CouldntSee, CouldntSeeLink

# The keys, in the ADR-024 section 11 order (``couldnt_see.KEYS`` holds them too).
ORDER: tuple[str, ...] = (
    "scaling_settings",
    "profiles_paused",
    "workloads_over_limit",
    "ecs_schedules",
    "lmi_limits",
    "startup_time",
    "lambda_config",
    "k8s_autoscalers",
    "memory_use",
    "request_limits",
    "compute_optimizer",
    # Not an ADR §11 row: question 5 (plan Task 22), last.
    "replaceable",
)

# Node kinds (ADR-023 section 3) the rows look for.
ASG, ECS, LAMBDA, EC2 = "asg", "ecs_service", "lambda", "ec2_instance"
#: The kinds whose moves need question 5 (M17 Spot, M24 to Fargate, M25 to Lambda).
SERVER_KINDS = frozenset({ASG, ECS, EC2})

# Where a link follows, the detail doesn't repeat its words (PR 9b review finding 10): the web's
# label is "Update Cloudoptics access to 2.3.0", "Raise the monthly read limit" or "How to turn
# on Compute Optimizer".
UPDATE = "We read these with the map on and access version 2.3.0 or later"
NOT_YET = "We read these at the next map refresh"

# Customer wording, key -> (item, detail). "{n}" and "{parts}" are filled in for the count.
TEXT: dict[str, tuple[str, str]] = {
    "scaling_settings": ("Scaling settings", UPDATE),
    "scaling_settings_yet": ("Scaling settings: couldn't check yet", NOT_YET),
    "profiles_paused": (
        "How your apps ran this month (paused)",
        "This month's CloudWatch read limit is reached. An admin can raise it",
    ),
    "workloads_over_limit": (
        "{n} more {parts} of this application",
        "Not offered: we look at the 50 most costly parts across your account",
    ),
    "ecs_schedules": ("ECS schedules and forecasts", UPDATE),
    "ecs_schedules_yet": ("ECS schedules and forecasts: couldn't check yet", NOT_YET),
    "ecs_schedules_old_arn": (
        "ECS schedules and forecasts",
        "{n} ECS {services} the older ARN format and we couldn't read {their} cluster, so we can't "
        "match {them} to {their} scaling settings. AWS gives a service the newer format only "
        "when it is recreated",
    ),
    "lmi_limits": (
        "Lambda Managed Instances limits",
        "Not available yet: we can't yet tell which functions run on Lambda Managed Instances",
    ),
    "startup_time": ("How long your servers take to start", UPDATE),
    "startup_time_yet": ("How long your servers take to start: couldn't check yet", NOT_YET),
    "lambda_config": (
        "Lambda memory, runtime and timeout",
        "Not offered: we work out memory from your bill",
    ),
    "k8s_autoscalers": ("Kubernetes autoscaling", "Not available yet"),
    "memory_use": (
        "Server memory use",
        "The CloudWatch agent shows this (your choice, extra AWS cost)",
    ),
    "memory_use_not_yet": (
        "Server memory use: not checked yet",
        "We check this after the first profile",
    ),
    "memory_use_ecs": ("ECS task sizes", "We don't read container memory yet"),
    "request_limits": (
        "Largest request size and how long connections stay open",
        "Metrics don't show these: check them before you move (listed under each option)",
    ),
    "compute_optimizer": (
        "A second opinion from AWS Compute Optimizer",
        "Free in your AWS account; its enhanced metrics are paid",
    ),
    "replaceable": COULDNT_SEE_REPLACEABLE,  # S5b words live in report/copy.py (#174 M4)
}

SCALING_GAPS: frozenset[str] = frozenset({"template_too_old", "denied", "not_called"})
# Only these mean the access itself is what stops the read (review finding 1). ``not_called``
# on a 2.3.0 stack is a read not made yet: the job has not run, was superseded or failed once.
NEEDS_UPDATE: frozenset[str] = frozenset({"template_too_old", "denied"})


@dataclass(frozen=True)
class DeployFacts:
    """What one application's deployment advice could and couldn't read.

    ``kinds``: the node kinds in the application. ``scaling``: each ``map_scaling_config``
    source to the worst coverage among the application's Auto Scaling group and ECS service
    nodes (reads an access update would not fix, such as the older ECS ARN format, are left
    out). ``over_limit``: the application's workloads beyond the profiling ceiling.
    ``lmi_functions``: Lambda functions that may run on Managed Instances. ``co_enrolled``:
    ``enrolment_state`` of the newest judge (c) run; None until one has run, and the
    opt-in line shows only for False.

    Added to the plan's fields, defaulted: ``template_current`` (the connection's stack reports
    2.3.0 or later; PR 9b review finding 1), ``ecs_old_arn`` (ECS services with the old ARN format
    and no stored cluster, which no access update matches; ``ecs_scheduled_read`` is about
    the others) ``ecs_on_ec2`` (an ECS service whose launchType is
    EC2; a missing launchType is unknown, since capacity-provider services have none) and
    ``memory_checked`` (False before the application's server workloads have a profile) and
    ``replaceable_answered`` (question 5 has an answer; plan Task 22).
    """

    kinds: frozenset[str]
    scaling: Mapping[str, ScalingCoverage]
    paused_this_month: bool
    over_limit: int
    ecs_scheduled_read: bool
    lmi_functions: int
    lmi_scaling_read: bool
    startup_known: bool
    eks_present: bool
    memory_metrics: bool
    any_replatform_listed: bool
    co_enrolled: bool | None
    template_current: bool = True
    ecs_old_arn: int = 0
    ecs_on_ec2: bool = False
    memory_checked: bool = True
    replaceable_answered: bool = True


# GetEnrollmentStatus ``status`` values, plus ``unknown`` when the call failed (plan Task 38,
# pinned in the PR 9b review, 22 Dec 2026).
ENROLMENT_VALUES = frozenset({"Active", "Inactive", "Pending", "Failed", "unknown"})


def enrolment_state(enrolment: Any) -> bool | None:
    """The connection's Compute Optimizer enrolment from a judge (c) row's ``results.enrolment``
    (``{"<account id>": status}``): True when every account is ``Active``, False when any is
    ``Inactive``, None otherwise (no row, an empty map, a pending or failed check, or anything
    malformed). Enrolment is per account, so a StackSet connection is enrolled only when all
    its accounts are."""
    if not isinstance(enrolment, Mapping) or not enrolment:
        return None
    values = list(enrolment.values())
    if not all(isinstance(v, str) and v in ENROLMENT_VALUES for v in values):
        return None
    if "Inactive" in values:
        return False
    if all(v == "Active" for v in values):
        return True
    return None


def over_limit_item(n: int) -> str:
    """``workloads_over_limit``'s line for ``n`` parts (the report's row says it the same way,
    ``deploy_views.couldnt_rows``)."""
    return TEXT["workloads_over_limit"][0].format(n=n, parts="part" if n == 1 else "parts")


def _line(
    key: str, text: str | None = None, link: CouldntSeeLink | None = None, **fill: object
) -> CouldntSee:
    item, detail = TEXT[text or key]
    return CouldntSee(
        key=key,
        item=item.format(**fill) if fill else item,
        detail=detail.format(**fill) if fill else detail,
        link=link,
    )


def _scaling_line(f: DeployFacts, key: str, coverages: set[str]) -> CouldntSee:
    """ "Update to 2.3.0" only when the template is older or a read was denied; otherwise the
    read was not made yet and the next map refresh makes it."""
    if not f.template_current or coverages & NEEDS_UPDATE:
        return _line(key, link="map_role")
    return _line(key, f"{key}_yet", link="refresh")


def _coverages(f: DeployFacts, *sources: str) -> set[str]:
    return {f.scaling[s] for s in sources if s in f.scaling}


def deploy_lines(f: DeployFacts) -> list[CouldntSee]:
    """The ADR-024 section 11 rows that apply to ``f``, in the ADR's order."""
    kinds = f.kinds
    lines: list[CouldntSee] = []
    if any(c in SCALING_GAPS for c in f.scaling.values()):
        lines.append(_scaling_line(f, "scaling_settings", set(f.scaling.values())))
    if f.paused_this_month:
        lines.append(_line("profiles_paused", link="cw_limit"))
    if f.over_limit > 0:
        parts = "part" if f.over_limit == 1 else "parts"
        lines.append(_line("workloads_over_limit", n=f.over_limit, parts=parts))
    if ECS in kinds and not f.ecs_scheduled_read:
        ecs = _coverages(f, "aas_scheduled", "aas_forecast")
        lines.append(_scaling_line(f, "ecs_schedules", ecs))
    if ECS in kinds and f.ecs_old_arn > 0:
        # Said as well, never instead (review finding 8): a mixed application has both.
        one = f.ecs_old_arn == 1
        lines.append(
            _line(
                "ecs_schedules",
                "ecs_schedules_old_arn",
                n=f.ecs_old_arn,
                services="service uses" if one else "services use",
                their="its" if one else "their",
                them="it" if one else "them",
            )
        )
    if f.lmi_functions > 0 and not f.lmi_scaling_read:
        # No source of qualifiers exists yet (PR 1, DC27), so no access update reads them.
        lines.append(_line("lmi_limits"))
    if ASG in kinds and not f.startup_known:
        lines.append(_scaling_line(f, "startup_time", _coverages(f, "asg_activities")))
    if LAMBDA in kinds:
        lines.append(_line("lambda_config"))
    if f.eks_present:
        lines.append(_line("k8s_autoscalers"))
    if {ASG, EC2} & kinds:
        if not f.memory_checked:
            lines.append(_line("memory_use", "memory_use_not_yet"))
        elif not f.memory_metrics:
            lines.append(_line("memory_use"))
    if ECS in kinds and f.ecs_on_ec2:
        # We don't read Container Insights, so turning it on is no fix (review findings 4, 5).
        lines.append(_line("memory_use", "memory_use_ecs"))
    if f.any_replatform_listed:
        lines.append(_line("request_limits"))
    if f.co_enrolled is False:  # unknown is not "not enrolled" (PR 9b review finding 3)
        lines.append(_line("compute_optimizer", link="compute_optimizer"))
    if SERVER_KINDS & kinds and not f.replaceable_answered:
        # Question 5 unanswered blocks M17, M24 and M25 (V-LOCAL-STATE): answering clears it.
        lines.append(_line("replaceable"))
    return lines
