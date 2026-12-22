r"""Scaling settings read with the map role into ``map_scaling_config`` (ADR-024 sections 1 and 9).

Cost map stage S5b.1. For a built snapshot, the map role (template 2.3.0,
``Sid: ScalingConfiguration``) reads how each Auto Scaling group, ECS service, DynamoDB table,
Aurora cluster and Lambda function on the map scales. Only the fields in ``ALLOWED_FIELDS`` are
kept (data minimisation: GDPR art. 5(1)(c), "limited to what is necessary"); names, ARNs, tags,
alarms, customized metric definitions and free text other than a cut activity description
never reach the database.

A failed read is recorded, never raised, per node and read (``ScalingCoverage``): ``denied``
when the account's map role predates 2.3.0 (a StackSet member not yet updated), ``not_called``
when the role could not be assumed or the call failed, ``template_too_old`` when the stack
reports a version below 2.3.0, in which case nothing is called at all. Moves that need these
settings then say "couldn't check" (Review Focus 1). Logs carry ids, actions and verdicts only.

Response fields, from each API reference page (read 20 Dec 2026; DC26 to DC28):

- DC26, Application Auto Scaling ``DescribeScheduledActions`` (ScheduledAction): Schedule,
  Timezone, StartTime, EndTime, ScalableDimension, ScalableTargetAction {MinCapacity,
  MaxCapacity}, plus ScheduledActionName, ScheduledActionARN, ResourceId, ServiceNamespace,
  CreationTime. Schedule: "The schedule for this action." Kept: the schedule and capacities.
- DC26, ``GetPredictiveScalingForecast``: LoadForecast[] {Timestamps, Values,
  MetricSpecification}, CapacityForecast {Timestamps, Values}, UpdateTime ("The time the
  forecast was made."). MetricSpecification carries customer metric labels, expressions and
  dimension values: not kept.
- DC27, Lambda ``GetFunctionScalingConfig``: "Retrieves the scaling configuration for a Lambda
  Managed Instances function." Returns FunctionArn, AppliedFunctionScalingConfig and
  RequestedFunctionScalingConfig, each {MinExecutionEnvironments, MaxExecutionEnvironments}.
  ``Qualifier`` is required, pattern ``(\$LATEST\.PUBLISHED|[0-9]+)``: a version number or
  ``$LATEST.PUBLISHED``, not an alias (the page's text says "version or alias"; the pattern
  rules). Its errors are InvalidParameterValueException, ResourceNotFoundException,
  ServiceException and TooManyRequestsException; none is documented for a function that is
  not a Managed Instances one, so an error cannot be read as "not applicable". The map role
  cannot tell which functions are Managed Instances ones (GetFunctionConfiguration and
  ListFunctions are denied: they return environment variables). Decision (review I4, 20 Dec
  2026): no call is made on a guess. Every Lambda node gets a ``lambda_scaling`` row:
  ``not_called`` with reason ``lmi_unknown`` unless the caller passes a qualifier
  (``lambda_qualifiers``, from a later stage), ``qualifier_invalid`` when that qualifier does
  not match the pattern. Moves that need these settings say "couldn't check".
- DC28, EC2 Auto Scaling ``DescribeScalingActivities`` (Activity): ActivityId,
  AutoScalingGroupName, Cause ("The reason the activity began."), StartTime, StatusCode,
  AutoScalingGroupARN, AutoScalingGroupState, Description ("A friendly, more verbose
  description of the activity."), Details, EndTime, Progress, StatusMessage. Kept: StartTime,
  EndTime, StatusCode and Description cut to 200 characters; Cause, Details and StatusMessage
  are free text with no documented format and are not kept.

Every call goes through an entry of ``permissions.ROLE_OPERATIONS["map"]``; the botocore hook
in tests/costmap_stub.py fails any other.
"""

from __future__ import annotations

import json
import logging
import re
import uuid
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from datetime import UTC, date, datetime, timedelta
from typing import Any, Literal

from botocore.exceptions import BotoCoreError, ClientError
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from starlette.concurrency import run_in_threadpool

from cloudoptics.connectors import aws
from cloudoptics.connectors.crypto import get_encryptor
from cloudoptics.connectors.service import get_connection, get_session_factory
from cloudoptics.costmap.model import (
    Collected,
    MapNodeRecord,
    ScalingCoverage,
    ScalingReason,
    ScalingRow,
    paged,
    single,
)
from cloudoptics.inventory.scanner import USABLE
from cloudoptics.platform.db import get_sessionmaker, scope
from cloudoptics.platform.settings import get_settings

__all__ = [
    "ALLOWED_FIELDS",
    "MIN_TEMPLATE",
    "SOURCES",
    "ScalingCoverage",
    "ScalingRow",
    "read_connection",
    "read_scaling",
    "scale_snapshot",
    "to_rows",
]

log = logging.getLogger(__name__)

# The template version whose map role can make these reads (ADR-024 X1).
MIN_TEMPLATE = "2.3.0"

SOURCES: tuple[str, ...] = (
    "asg",
    "asg_policies",
    "asg_scheduled",
    "asg_warm_pool",
    "asg_activities",
    "aas_targets",
    "aas_policies",
    "aas_scheduled",
    "aas_forecast",
    "lambda_scaling",
)
ASG_SOURCES = ("asg", "asg_policies", "asg_scheduled", "asg_warm_pool", "asg_activities")
AAS_SOURCES = ("aas_targets", "aas_policies", "aas_scheduled")
# One object per node; the other sources keep a list under "items" (an empty list is a real
# "none": the read worked and the node has no policy, schedule or target).
SINGLE = frozenset({"asg", "asg_warm_pool", "lambda_scaling"})

# Application Auto Scaling service namespace per node kind.
NAMESPACE: dict[str, str] = {
    "ecs_service": "ecs",
    "dynamodb_table": "dynamodb",
    "rds_cluster": "rds",
    "lambda": "lambda",
}
SCALING_KINDS: frozenset[str] = frozenset({"asg", *NAMESPACE})

# Policy configurations, leaf by leaf: numbers and enums only (API reference pages for EC2 Auto
# Scaling TargetTrackingConfiguration and PredictiveScalingConfiguration, and Application Auto
# Scaling TargetTracking/StepScaling/PredictiveScalingPolicyConfiguration, read 20 Dec 2026).
# Not kept: CustomizedMetricSpecification names, namespaces, dimension values, metric-math
# labels and expressions, and ResourceLabel, which "appending the final portion of the load
# balancer ARN and the final portion of the target group ARN" makes customer-named text.
_STEPS = (
    "StepAdjustments[].MetricIntervalLowerBound",
    "StepAdjustments[].MetricIntervalUpperBound",
    "StepAdjustments[].ScalingAdjustment",
)


def _tracking(prefix: str, cooldowns: bool) -> set[str]:
    out = {
        f"{prefix}.TargetValue",
        f"{prefix}.DisableScaleIn",
        f"{prefix}.PredefinedMetricSpecification.PredefinedMetricType",
        f"{prefix}.CustomizedMetricSpecification.Statistic",
        f"{prefix}.CustomizedMetricSpecification.Unit",
    }
    if cooldowns:
        out |= {f"{prefix}.ScaleInCooldown", f"{prefix}.ScaleOutCooldown"}
    return out


def _predictive(prefix: str) -> set[str]:
    spec = f"{prefix}.MetricSpecifications[]"
    return {
        f"{spec}.TargetValue",
        *(
            f"{spec}.{kind}.PredefinedMetricType"
            for kind in (
                "PredefinedMetricPairSpecification",
                "PredefinedScalingMetricSpecification",
                "PredefinedLoadMetricSpecification",
            )
        ),
        f"{prefix}.Mode",
        f"{prefix}.SchedulingBufferTime",
        f"{prefix}.MaxCapacityBreachBehavior",
        f"{prefix}.MaxCapacityBuffer",
    }


# Per source, the response fields kept: dotted paths, ``[]`` marking a list of objects. A path
# that ends on an object keeps it whole only where its API reference page documents numbers,
# booleans and enums alone (InstancesDistribution, InstanceRequirements, InstanceReusePolicy,
# SuspendedState); nothing that holds customer text is kept whole.
ALLOWED_FIELDS: Mapping[str, frozenset[str]] = {
    "asg": frozenset(
        {
            "MinSize",
            "MaxSize",
            "DesiredCapacity",
            "DefaultCooldown",
            "DefaultInstanceWarmup",
            "VPCZoneIdentifier",
            "Instances[].InstanceId",
            "Instances[].InstanceType",
            "Instances[].AvailabilityZone",
            "Instances[].LifecycleState",
            "LaunchTemplate.LaunchTemplateId",
            "LaunchTemplate.Version",
            "MixedInstancesPolicy.InstancesDistribution",
            "MixedInstancesPolicy.LaunchTemplate.LaunchTemplateSpecification.LaunchTemplateId",
            "MixedInstancesPolicy.LaunchTemplate.LaunchTemplateSpecification.Version",
            "MixedInstancesPolicy.LaunchTemplate.Overrides[].InstanceType",
            "MixedInstancesPolicy.LaunchTemplate.Overrides[].WeightedCapacity",
            "MixedInstancesPolicy.LaunchTemplate.Overrides[].InstanceRequirements",
            "CapacityRebalance",
            "WarmPoolConfiguration.MinSize",
            "WarmPoolConfiguration.MaxGroupPreparedCapacity",
            "WarmPoolConfiguration.PoolState",
            "WarmPoolConfiguration.Status",
            "WarmPoolConfiguration.InstanceReusePolicy",
        }
    ),
    "asg_policies": frozenset(
        {
            "PolicyType",
            "AdjustmentType",
            "MinAdjustmentStep",
            "MinAdjustmentMagnitude",
            "ScalingAdjustment",
            "Cooldown",
            *_STEPS,
            "MetricAggregationType",
            "EstimatedInstanceWarmup",
            "Enabled",
            *_tracking("TargetTrackingConfiguration", cooldowns=False),
            *_predictive("PredictiveScalingConfiguration"),
        }
    ),
    "asg_scheduled": frozenset(
        {"StartTime", "EndTime", "Recurrence", "TimeZone", "MinSize", "MaxSize", "DesiredCapacity"}
    ),
    "asg_warm_pool": frozenset(
        {
            "WarmPoolConfiguration.MinSize",
            "WarmPoolConfiguration.MaxGroupPreparedCapacity",
            "WarmPoolConfiguration.PoolState",
            "WarmPoolConfiguration.Status",
            "WarmPoolConfiguration.InstanceReusePolicy",
            "Instances[].InstanceId",
            "Instances[].InstanceType",
            "Instances[].AvailabilityZone",
            "Instances[].LifecycleState",
        }
    ),
    "asg_activities": frozenset({"StartTime", "EndTime", "StatusCode", "Description"}),
    "aas_targets": frozenset(
        {
            "ResourceSuffix",  # added by the reader: index/<name> or a Lambda qualifier
            "ServiceNamespace",
            "ScalableDimension",
            "MinCapacity",
            "MaxCapacity",
            "SuspendedState",
            "PredictedCapacity",
        }
    ),
    "aas_policies": frozenset(
        {
            "ResourceSuffix",
            "PolicyType",
            "ScalableDimension",
            *_tracking("TargetTrackingScalingPolicyConfiguration", cooldowns=True),
            "StepScalingPolicyConfiguration.AdjustmentType",
            "StepScalingPolicyConfiguration.Cooldown",
            "StepScalingPolicyConfiguration.MetricAggregationType",
            "StepScalingPolicyConfiguration.MinAdjustmentMagnitude",
            *(f"StepScalingPolicyConfiguration.{step}" for step in _STEPS),
            *_predictive("PredictiveScalingPolicyConfiguration"),
        }
    ),
    "aas_scheduled": frozenset(
        {
            "ResourceSuffix",
            "Schedule",
            "Timezone",
            "StartTime",
            "EndTime",
            "ScalableDimension",
            "ScalableTargetAction.MinCapacity",
            "ScalableTargetAction.MaxCapacity",
        }
    ),
    "aas_forecast": frozenset(
        {
            "ScalableDimension",
            "LoadForecast[].Timestamps",
            "LoadForecast[].Values",
            "CapacityForecast.Timestamps",
            "CapacityForecast.Values",
            "UpdateTime",
        }
    ),
    "lambda_scaling": frozenset(
        {
            f"{config}.{bound}"
            for config in ("AppliedFunctionScalingConfig", "RequestedFunctionScalingConfig")
            for bound in ("MinExecutionEnvironments", "MaxExecutionEnvironments")
        }
    ),
}
DESCRIPTION_CHARS = 200  # asg_activities: the description is cut, never stored whole
NAME_CHUNK = 50  # Auto Scaling group names per DescribeAutoScalingGroups call
ACTIVITIES = 100  # one page of the newest activities per group (S7: bounded work)
FORECAST_HOURS = 48
# "Predictive scaling is supported on Amazon ECS services" (Application Auto Scaling
# PredictiveScalingPolicyConfiguration, read 20 Dec 2026): only ECS nodes get aas_forecast rows,
# so no forecast is read for another namespace.
FORECAST_NAMESPACES = frozenset({"ecs"})
# GetFunctionScalingConfig's Qualifier pattern (API reference, read 20 Dec 2026).
QUALIFIER = re.compile(r"\$LATEST\.PUBLISHED|[0-9]+")

ACTION: dict[str, str] = {
    "asg": "autoscaling:DescribeAutoScalingGroups",
    "asg_policies": "autoscaling:DescribePolicies",
    "asg_scheduled": "autoscaling:DescribeScheduledActions",
    "asg_warm_pool": "autoscaling:DescribeWarmPool",
    "asg_activities": "autoscaling:DescribeScalingActivities",
    "aas_targets": "application-autoscaling:DescribeScalableTargets",
    "aas_policies": "application-autoscaling:DescribeScalingPolicies",
    "aas_scheduled": "application-autoscaling:DescribeScheduledActions",
    "aas_forecast": "application-autoscaling:GetPredictiveScalingForecast",
    "lambda_scaling": "lambda:GetFunctionScalingConfig",
}
_RANK: dict[str, int] = {"ok": 0, "template_too_old": 1, "not_called": 2, "denied": 3}

Tree = dict[str, Any]  # path segment -> True (keep whole) or a subtree


def _tree(paths: Iterable[str]) -> Tree:
    tree: Tree = {}
    for path in sorted(paths):
        node = tree
        parts = [p.removesuffix("[]") for p in path.split(".")]
        for part in parts[:-1]:
            node = node.setdefault(part, {})
        node[parts[-1]] = True
    return tree


_TREES: dict[str, Tree] = {source: _tree(paths) for source, paths in ALLOWED_FIELDS.items()}


def allowed_keys(source: str) -> set[str]:
    """The top-level keys a stored item of ``source`` may have."""
    return set(_TREES[source])


def _plain(value: Any) -> Any:
    """JSON-safe: timestamps as ISO 8601 strings."""
    if isinstance(value, datetime | date):
        return value.isoformat()
    if isinstance(value, Mapping):
        return {str(k): _plain(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [_plain(v) for v in value]
    return value


def _pick(value: Any, tree: Tree | bool) -> Any:
    if tree is True:
        return _plain(value)
    if isinstance(value, list):
        return [p for p in (_pick(v, tree) for v in value) if p is not None]
    if not isinstance(value, Mapping) or not isinstance(tree, dict):
        return None
    out: dict[str, Any] = {}
    for key in sorted(tree):
        if value.get(key) is None:
            continue
        picked = _pick(value[key], tree[key])
        if picked is not None:
            out[key] = picked
    return out


def keep(source: str, item: Mapping[str, Any]) -> dict[str, Any]:
    """Only the allow-listed fields of one response item."""
    out: dict[str, Any] = _pick(item, _TREES[source])
    if source == "asg_activities" and isinstance(out.get("Description"), str):
        out["Description"] = out["Description"][:DESCRIPTION_CHARS]
    return out


def to_rows(
    responses: Mapping[str, Sequence[tuple[str, Mapping[str, Any]]]],
    node_ids: Mapping[str, Mapping[str, str]],
    coverage: Mapping[str, Mapping[str, ScalingCoverage]] | None = None,
) -> list[ScalingRow]:
    """Pure: the rows for every node a read covers.

    ``responses[source]``: ``(key, item)`` pairs as AWS returned them; ``node_ids[source]``:
    key -> graph node id (an Auto Scaling group name, an Application Auto Scaling
    ``<namespace>:<resource id>`` or a node id); ``coverage[source][key]``: how the read went
    (missing: ``not_called``). Items for keys not on the map are dropped. A single-object read
    that worked but did not return the node (the group was deleted since) gives no row.
    """
    coverage = coverage or {}
    rows: list[ScalingRow] = []
    for source in SOURCES:
        targets = node_ids.get(source) or {}
        found: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for key, item in responses.get(source) or ():
            if key in targets:
                found[key].append(keep(source, item))
        for key, node in sorted(targets.items(), key=lambda kv: (kv[1], kv[0])):
            verdict = (coverage.get(source) or {}).get(key, "not_called")
            if verdict != "ok":
                rows.append(ScalingRow(node, source, {}, verdict))
            elif source in SINGLE:
                if found.get(key):
                    rows.append(ScalingRow(node, source, found[key][0], "ok"))
            else:
                rows.append(ScalingRow(node, source, {"items": found.get(key, [])}, "ok"))
    return rows


def _aas_split(namespace: str, resource_id: str) -> tuple[str, str | None]:
    """``(<namespace>:<resource id>, suffix)``: a DynamoDB index's target goes to its table with
    suffix ``index/<name>``, a Lambda alias's or version's to its function with the qualifier as
    suffix (None for the parent itself)."""
    suffix: str | None = None
    if namespace == "dynamodb" and "/index/" in resource_id:
        resource_id, name = resource_id.split("/index/", 1)
        suffix = f"index/{name}"
    if namespace == "lambda" and resource_id.count(":") >= 2:
        resource_id, suffix = resource_id.rsplit(":", 1)
    return f"{namespace}:{resource_id}", suffix


def _aas_key(namespace: str, resource_id: str) -> str:
    return _aas_split(namespace, resource_id)[0]


def _ecs_resource(resource: str, cluster_arn: Any) -> str | None:
    """``service/<cluster>/<service>``, the Application Auto Scaling resource id of an ECS
    service. The long ARN format carries it; the old short one (``service/<service>``) does
    not, so the cluster's name comes from the ``clusterArn`` the collector stored
    (``arn:aws:ecs:<region>:<account>:cluster/<cluster>``). Amazon ECS Developer Guide,
    "Access Amazon ECS features with account settings", ARN formats (read 22 Dec 2026):
    current ``service/{service-name}``, new ``service/{cluster-name}/{service-name}``.
    None when neither gives a cluster name."""
    if resource.count("/") == 2:
        return resource
    parts = resource.split("/")
    if len(parts) != 2 or parts[0] != "service" or not parts[1] or not isinstance(cluster_arn, str):
        return None
    cluster = cluster_arn.split(":", 5)
    if len(cluster) < 6 or cluster[0] != "arn" or not cluster[5].startswith("cluster/"):
        return None
    name = cluster[5].removeprefix("cluster/")
    if not name or "/" in name:
        return None
    return f"service/{name}/{parts[1]}"


def _node_key(node: MapNodeRecord) -> str | None:
    """The Application Auto Scaling key of a node, from its ARN (an ECS service with the old
    short ARN format is keyed through its stored ``clusterArn``; None when that is missing too,
    whose rows say ``ecs_short_arn``)."""
    namespace = NAMESPACE.get(node.kind)
    arn = node.arn or node.native_id
    parts = arn.split(":", 5)
    if namespace is None or len(parts) < 6 or parts[0] != "arn":
        return None
    resource = parts[5]
    if namespace == "ecs":
        found = _ecs_resource(resource, node.attrs.get("clusterArn"))
        if found is None:
            return None
        resource = found
    if namespace == "lambda":
        name = resource.split(":")
        if len(name) < 2 or name[0] != "function":
            return None
        resource = f"function:{name[1]}"
    return _aas_key(namespace, resource)


def _sources(node: MapNodeRecord) -> list[str]:
    if node.kind == "asg":
        return list(ASG_SOURCES)
    if node.kind not in NAMESPACE:
        return []
    out = list(AAS_SOURCES)
    if node.kind == "ecs_service":
        out.append("aas_forecast")
    if node.kind == "lambda":
        out.append("lambda_scaling")
    return out


def _all(nodes: Iterable[MapNodeRecord], verdict: ScalingCoverage) -> list[ScalingRow]:
    return [
        ScalingRow(n.node_id, source, {}, verdict)
        for n in sorted(nodes, key=lambda n: n.node_id)
        for source in _sources(n)
    ]


class _Reads:
    def __init__(self) -> None:
        self.responses: dict[str, list[tuple[str, Mapping[str, Any]]]] = defaultdict(list)
        self.targets: dict[str, dict[str, str]] = defaultdict(dict)
        self.coverage: dict[str, dict[str, ScalingCoverage]] = defaultdict(dict)
        self.skipped: list[ScalingRow] = []  # reads not made, with the reason

    def target(self, source: str, key: str, node_id: str) -> None:
        self.targets[source][key] = node_id

    def answer(self, source: str, key: str, item: Mapping[str, Any]) -> None:
        self.responses[source].append((key, item))

    def mark(
        self, source: str, keys: Iterable[str], collected: Collected, action: str | None = None
    ) -> None:
        """Record how ``action`` (default: the source's own) went for these keys, keeping the
        worst verdict. Throttled, failed and unavailable calls are ``not_called``."""
        raw = collected.calls.get(action or ACTION[source], "not_called")
        verdict: ScalingCoverage = (
            "ok" if raw == "ok" else "denied" if raw == "denied" else ("not_called")
        )
        for key in keys:
            previous = self.coverage[source].get(key)
            if previous is None or _RANK[verdict] > _RANK[previous]:
                self.coverage[source][key] = verdict

    def rows(self) -> list[ScalingRow]:
        return to_rows(self.responses, self.targets, self.coverage) + self.skipped


def _chunks(items: Sequence[str], size: int) -> list[Sequence[str]]:
    return [items[i : i + size] for i in range(0, len(items), size)]


def _auto_scaling(client: Any, groups: Sequence[MapNodeRecord], reads: _Reads) -> None:
    names = sorted({g.native_id for g in groups})
    for g in groups:
        for source in ASG_SOURCES:
            reads.target(source, g.native_id, g.node_id)
    for chunk in _chunks(names, NAME_CHUNK):
        c = Collected()
        for item in paged(
            c,
            ACTION["asg"],
            client.describe_auto_scaling_groups,
            "AutoScalingGroups",
            "NextToken",
            "NextToken",
            AutoScalingGroupNames=list(chunk),
        ):
            reads.answer("asg", str(item.get("AutoScalingGroupName")), item)
        reads.mark("asg", chunk, c)
    for source, fn, key in (
        ("asg_policies", client.describe_policies, "ScalingPolicies"),
        ("asg_scheduled", client.describe_scheduled_actions, "ScheduledUpdateGroupActions"),
    ):
        c = Collected()
        for item in paged(c, ACTION[source], fn, key, "NextToken", "NextToken"):
            reads.answer(source, str(item.get("AutoScalingGroupName")), item)
        reads.mark(source, names, c)
    for name in names:
        c = Collected()
        pool = single(
            c, ACTION["asg_warm_pool"], client.describe_warm_pool, AutoScalingGroupName=name
        )
        if pool is not None:
            reads.answer("asg_warm_pool", name, pool)
        reads.mark("asg_warm_pool", [name], c)
        c = Collected()
        activities = single(
            c,
            ACTION["asg_activities"],
            client.describe_scaling_activities,
            AutoScalingGroupName=name,
            MaxRecords=ACTIVITIES,
        )
        for item in (activities or {}).get("Activities") or []:
            reads.answer("asg_activities", name, item)
        reads.mark("asg_activities", [name], c)


def _application_auto_scaling(
    client: Any, nodes: Sequence[MapNodeRecord], reads: _Reads, now: datetime
) -> None:
    keys: dict[str, list[str]] = defaultdict(list)
    for node in nodes:
        key = _node_key(node)
        if key is None:
            # Not matchable to an Application Auto Scaling target: say so per read.
            reason: ScalingReason = (
                "ecs_short_arn" if node.kind == "ecs_service" else "arn_unreadable"
            )
            reads.skipped += [
                ScalingRow(node.node_id, source, {}, "not_called", reason)
                for source in _sources(node)
                if source in (*AAS_SOURCES, "aas_forecast")
            ]
            continue
        namespace = NAMESPACE[node.kind]
        keys[namespace].append(key)
        for source in AAS_SOURCES:
            reads.target(source, key, node.node_id)
        if namespace in FORECAST_NAMESPACES:
            reads.target("aas_forecast", key, node.node_id)
    for namespace in sorted(keys):
        mapped = keys[namespace]
        predictive: list[Mapping[str, Any]] = []
        for source, fn, field in (
            ("aas_targets", client.describe_scalable_targets, "ScalableTargets"),
            ("aas_policies", client.describe_scaling_policies, "ScalingPolicies"),
            ("aas_scheduled", client.describe_scheduled_actions, "ScheduledActions"),
        ):
            c = Collected()
            for item in paged(
                c, ACTION[source], fn, field, "NextToken", "NextToken", ServiceNamespace=namespace
            ):
                key, suffix = _aas_split(namespace, str(item.get("ResourceId")))
                # Several targets fold into one node: the suffix and ScalableDimension say which.
                reads.answer(source, key, {**item, "ResourceSuffix": suffix} if suffix else item)
                if (
                    source == "aas_policies"
                    and namespace in FORECAST_NAMESPACES
                    and item.get("PolicyType") == "PredictiveScaling"
                ):
                    predictive.append(item)
            reads.mark(source, mapped, c)
            if source == "aas_policies" and namespace in FORECAST_NAMESPACES:
                # No policies read: no forecast either.
                reads.mark("aas_forecast", mapped, c, ACTION["aas_policies"])
        for policy in predictive:
            key = _aas_key(namespace, str(policy.get("ResourceId")))
            if key not in mapped:
                continue
            c = Collected()
            forecast = single(
                c,
                ACTION["aas_forecast"],
                client.get_predictive_scaling_forecast,
                ServiceNamespace=namespace,
                ResourceId=policy["ResourceId"],
                ScalableDimension=policy["ScalableDimension"],
                PolicyName=policy["PolicyName"],
                StartTime=now,
                EndTime=now + timedelta(hours=FORECAST_HOURS),
            )
            if forecast is not None:
                item = {**forecast, "ScalableDimension": policy["ScalableDimension"]}
                reads.answer("aas_forecast", key, item)
            reads.mark("aas_forecast", [key], c)


def _lambda(
    client: Any, functions: Sequence[MapNodeRecord], qualifiers: Mapping[str, str], reads: _Reads
) -> None:
    for node in functions:
        qualifier = qualifiers.get(node.node_id)
        if not qualifier or not QUALIFIER.fullmatch(qualifier):
            reason: ScalingReason = "qualifier_invalid" if qualifier else "lmi_unknown"
            reads.skipped.append(
                ScalingRow(node.node_id, "lambda_scaling", {}, "not_called", reason)
            )
            continue
        reads.target("lambda_scaling", node.node_id, node.node_id)
        c = Collected()
        config = single(
            c,
            ACTION["lambda_scaling"],
            client.get_function_scaling_config,
            FunctionName=node.arn or node.native_id,
            Qualifier=qualifier,
        )
        if config is not None:
            reads.answer("lambda_scaling", node.node_id, config)
        reads.mark("lambda_scaling", [node.node_id], c)


def _read(
    session: Any,
    regions: Sequence[str],
    nodes: Sequence[MapNodeRecord],
    qualifiers: Mapping[str, str],
    now: datetime,
) -> list[ScalingRow]:
    """Blocking (called through run_in_threadpool): every client is built and used in this one
    thread, one per service and Region, and dropped at the end (S6).

    One ``_Reads`` per Region: the keys (a group name, ``dynamodb:table/Orders``) carry no
    Region, and a global table or a reused name is a different resource in each Region."""
    rows: list[ScalingRow] = []
    for region in regions:
        reads = _Reads()
        here = [n for n in nodes if n.region == region]
        groups = [n for n in here if n.kind == "asg"]
        targets = [n for n in here if n.kind in NAMESPACE]
        functions = [n for n in here if n.kind == "lambda"]
        if groups:
            _auto_scaling(session.client("autoscaling", region), groups, reads)
        if targets:
            client = session.client("application-autoscaling", region)
            _application_auto_scaling(client, targets, reads, now)
        if functions:
            callable_ = any(QUALIFIER.fullmatch(qualifiers.get(n.node_id, "")) for n in functions)
            client = session.client("lambda", region) if callable_ else None
            _lambda(client, functions, qualifiers, reads)
        rows += reads.rows()
    return rows


def _too_old(template_version: str | None) -> bool:
    return aws.version_tuple(template_version) < aws.version_tuple(MIN_TEMPLATE)


async def read_scaling(
    session: Any,
    regions: Sequence[str],
    nodes: Sequence[MapNodeRecord],
    *,
    template_version: str | None,
    lambda_qualifiers: Mapping[str, str] | None = None,
    now: datetime | None = None,
) -> list[ScalingRow]:
    """One account's scaling settings, read with its map role session.

    ``template_version``: what the connection's stack callback reported (None for the older
    stacks); below 2.3.0 every row is ``template_too_old`` and nothing is called.
    ``lambda_qualifiers``: node id -> version number or ``$LATEST.PUBLISHED`` of the Lambda
    Managed Instances functions to read (``GetFunctionScalingConfig`` requires one; any other
    function's row is ``not_called`` with a reason). Nodes outside ``regions`` are
    ``not_called``.
    """
    qualifiers = dict(lambda_qualifiers or {})
    relevant = [n for n in nodes if n.kind in SCALING_KINDS]
    if _too_old(template_version):
        return _all(relevant, "template_too_old")
    inside = [n for n in relevant if n.region in regions]
    outside = [n for n in relevant if n.region not in regions]
    used = sorted({str(n.region) for n in inside})
    rows = await run_in_threadpool(
        _read, session, used, inside, qualifiers, now or datetime.now(UTC)
    )
    return rows + _all(outside, "not_called")


async def read_connection(
    tenant_id: uuid.UUID,
    external_id: str,
    nodes: Sequence[MapNodeRecord],
    *,
    template_version: str | None,
    lambda_qualifiers: Mapping[str, str] | None = None,
) -> list[ScalingRow]:
    """Every account's nodes, each through that account's own map role.

    A StackSet member whose map role cannot be assumed gets ``not_called`` rows; the other
    accounts are unaffected.
    """
    qualifiers = dict(lambda_qualifiers or {})
    by_account: dict[str, list[MapNodeRecord]] = defaultdict(list)
    for node in nodes:
        if node.kind in SCALING_KINDS:
            by_account[node.account_id].append(node)
    if _too_old(template_version):
        return _all([n for ns in by_account.values() for n in ns], "template_too_old")
    factory = get_session_factory()
    rows: list[ScalingRow] = []
    for account_id in sorted(by_account):
        mine = by_account[account_id]
        try:
            session = await run_in_threadpool(
                factory.assume,
                aws.map_role_arn(account_id),
                external_id,
                aws.session_name(tenant_id, "map"),
            )
        except (ClientError, BotoCoreError) as exc:
            code = (
                str(exc.response.get("Error", {}).get("Code", "ClientError"))
                if isinstance(exc, ClientError)
                else type(exc).__name__
            )
            log.warning("costmap scaling account %s: assume failed (%s)", account_id, code)
            rows += _all(mine, "not_called")
            continue
        regions = sorted({str(n.region) for n in mine if n.region})
        rows += await read_scaling(
            session,
            regions,
            mine,
            template_version=template_version,
            lambda_qualifiers=qualifiers,
        )
    return rows


SNAPSHOT = text(
    "SELECT connection_id, status, graph_version, built_at FROM map_snapshot WHERE id = :s "
    "FOR UPDATE"
)
SCALING_NODES = text(
    "SELECT node_id, kind, native_id, account_id, region, arn, "
    "jsonb_build_object('clusterArn', attrs -> 'clusterArn') AS attrs FROM map_node "
    "WHERE snapshot_id = :s AND kind = ANY(:kinds) ORDER BY node_id"
)
DELETE_ROWS = text("DELETE FROM map_scaling_config WHERE snapshot_id = :s")
INSERT_ROW = text(
    "INSERT INTO map_scaling_config (tenant_id, snapshot_id, node_id, source, config, coverage, "
    "reason, fetched_at) VALUES (:t, :s, :node_id, :source, CAST(:config AS jsonb), :coverage, "
    ":reason, :at)"
)
GOOD = ("succeeded", "partial")
ScaleResult = Literal["skipped", "gone", "superseded", "succeeded", "partial"]
FOREIGN_KEY_VIOLATION = "23503"  # PostgreSQL SQLSTATE


async def scale_snapshot(
    tenant_id: uuid.UUID, connection_id: uuid.UUID, snapshot_id: uuid.UUID
) -> ScaleResult:
    """Read and store one built snapshot's scaling settings (job ``costmap.scaling``).

    A no-op (``skipped``) unless S5b is on for the workspace (``deploy_enabled``) and the
    connection is a usable AWS connection with the map on. ``partial``: some reads were denied
    or failed (a read skipped with a ``reason`` does not count). The snapshot's rows are
    replaced in one transaction. ``superseded``: the snapshot was rebuilt while AWS was read,
    so nothing is written (the rebuild starts its own read).
    """
    if not get_settings().deploy_enabled(tenant_id):
        return "skipped"
    async with get_sessionmaker()() as session, session.begin():
        await scope(session, tenant_id=tenant_id)
        conn = await get_connection(session, connection_id)
        if conn.provider != "aws" or conn.status not in USABLE or conn.map_access != "on":
            return "skipped"
        rows = (await session.execute(SNAPSHOT.bindparams(s=snapshot_id))).all()
        if not rows or rows[0].connection_id != connection_id:
            return "gone"
        if rows[0].status not in GOOD or rows[0].graph_version is None:
            return "skipped"
        built_at = rows[0].built_at
        found = await session.execute(
            SCALING_NODES, {"s": snapshot_id, "kinds": sorted(SCALING_KINDS)}
        )
        nodes = [
            MapNodeRecord(
                node_id=r.node_id,
                kind=r.kind,
                native_id=r.native_id,
                account_id=str(r.account_id).strip(),
                region=r.region,
                arn=r.arn,
                attrs={k: v for k, v in (r.attrs or {}).items() if v is not None},
            )
            for r in found
        ]
    on_access = conn.stack_name == aws.ACCESS_STACK_NAME
    version = conn.stack_version if on_access else None
    external_id = get_encryptor().decrypt(bytes(conn.external_id_enc), tenant_id)
    # Which functions are Lambda Managed Instances ones, and their qualifiers, come from a later
    # stage (DC27): until then every function's lambda_scaling row is not_called, lmi_unknown.
    out = await read_connection(tenant_id, external_id, nodes, template_version=version)
    at = datetime.now(UTC)
    try:
        async with get_sessionmaker()() as session, session.begin():
            await scope(session, tenant_id=tenant_id)
            # The same row lock as the build: a rebuild either finished before this (built_at
            # moved on, its own scaling job reads the new nodes) or waits for this write.
            now_row = (await session.execute(SNAPSHOT.bindparams(s=snapshot_id))).first()
            if not now_row:
                return "gone"  # retention removed it while we read
            if now_row.built_at != built_at:
                return "superseded"
            await session.execute(DELETE_ROWS, {"s": snapshot_id})
            if out:
                await session.execute(
                    INSERT_ROW,
                    [
                        {
                            "t": tenant_id,
                            "s": snapshot_id,
                            "node_id": r.node_id,
                            "source": r.source,
                            "config": json.dumps(r.config, sort_keys=True),
                            "coverage": r.coverage,
                            "reason": r.reason,
                            "at": at,
                        }
                        for r in out
                    ],
                )
    except IntegrityError as exc:
        # A node read went away without a rebuild mark: the whole write is rolled back (no
        # partial rows) and the next build's job reads the snapshot again.
        if getattr(exc.orig, "sqlstate", None) != FOREIGN_KEY_VIOLATION:
            raise
        log.info("costmap scaling snapshot %s: superseded (node gone)", snapshot_id)
        return "superseded"
    verdicts = {r.coverage for r in out}
    # A read not made on purpose (a reason given, e.g. lmi_unknown) is not a failure.
    failed = {r.coverage for r in out if r.reason is None} & {"denied", "not_called"}
    log.info(
        "costmap scaling snapshot %s: %d rows (%s)",
        snapshot_id,
        len(out),
        ",".join(sorted(verdicts)) or "none",
    )
    return "partial" if failed else "succeeded"
