"""The CloudWatch query plan and the packer (ADR-024 §2.2, §2.3; plan Task 5).

``queries_for`` turns workloads into one ``MetricQuery`` per (metric, dimensions, statistic, tier):
the §2.2 table, with the DC14 outcomes below. ``pack`` groups them by account, Region and tier,
sorts by ``metric_key`` and packs them first-fit into ``Call``s with at most ``MAX_QUERIES``
queries and ``MAX_DATAPOINTS`` datapoints each (every query counted over the call's one
window), so no ``GetMetricData`` call ever needs ``NextToken`` (S41; a property test checks
every generated plan).

**Tiers.** H: 3,600 s over ``min(365 d, resource age)`` ending on the last whole hour; F: 60 s
over 14 days; D: every tier-H query again over the last 48 hours, or from the end of the stored
series when that is earlier (at most 455 days), written into the tier-H series (the same
``metric_key``). Retention (GetMetricData API reference, read 21 Dec 2026,
https://docs.aws.amazon.com/AmazonCloudWatch/latest/APIReference/API_GetMetricData.html):
"Data points with a period of 60 seconds (1-minute) are available for 15 days" and "Data points
with a period of 3600 seconds (1 hour) are available for 455 days (15 months)". Of the creation
times in ``CREATED_ATTRS`` the collectors keep only an ECS service's ``createdAt``
(DEMAND-RECREATE), so a service's reads start at its creation and every other resource gets the
full 365 days.

**Creation times** (``MetricQuery.born``, ``born_of``; DEMAND-RECREATE). A queue, ECS service
or REST API deleted and made again under the same name continues the old one's CloudWatch
series, so each series of one carries its own resource's creation time where AWS gives one
(``BORN_ATTRS``), for ``features.parsed`` to start it there. A call stores every query's series
over the call's whole window, so a read starting at the creation does not do that on its own.
Not an ECS service's Container Insights series: Container Insights is turned on for the
cluster, not with the service, and its metrics "do not appear before Container Insights has
been set up completely" (CloudWatch User Guide, read 1 Jan 2027), so the service's creation is
not when its count began (review round 1 E1).

**One target group** (``sole_groups``; DEMAND-TG-SWAP). Which load balancers the map shows
forwarding to one target group only, for ``features.demand_parts`` to read the load balancer's
requests as that group's before the group's first request (ADR-024 §2.4). Only in a Region
whose load balancer calls the snapshot read in full (``elb_read_regions``).

**Limits** (same page): "as many as 500 different metrics in a single request, with a total of as
many as 100,800 data points"; ``MaxDatapoints`` "If you omit this, the default of 100,800 is
used."

**Series key.** ``metric_key = "<account>|<region>|<namespace>|<metric>|<k=v;… sorted>|<stat>"``.
The plan's key had no account or Region; a function or queue name can repeat across accounts and
Regions of one connection, so both are in the key, and ``MetricQuery`` and ``Call`` carry them
(a call is made with one account's role in one Region).

**DC14** (read 21 Dec 2026):
- ALB, https://docs.aws.amazon.com/elasticloadbalancing/latest/application/load-balancer-cloudwatch-metrics.html:
  ``NewConnectionCount`` "The total number of new TCP connections established from clients to the
  load balancer and from the load balancer to targets." Confirmed. ``LoadBalancer`` is
  "app/load-balancer-name/1234567890123456 (the final portion of the load balancer ARN)".
- Lambda, https://docs.aws.amazon.com/lambda/latest/dg/monitoring-metrics-view.html:
  "By Function Name (FunctionName) - View aggregate metrics for all versions and aliases".
  Confirmed. ``ConcurrentExecutions``: "view these metrics with the Maximum statistic"
  (https://docs.aws.amazon.com/lambda/latest/dg/monitoring-metrics-types.html).
- HTTP API, https://docs.aws.amazon.com/apigateway/latest/developerguide/http-api-metrics.html:
  "ApiId | Filters API Gateway metrics for an API with the specified API ID." The namespace is the
  service's ``AWS/ApiGateway`` ("Amazon API Gateway | AWS/ApiGateway",
  https://docs.aws.amazon.com/AmazonCloudWatch/latest/monitoring/aws-services-cloudwatch-metrics.html).
  The map does not keep stage names, so HTTP and REST queries use the ``ApiId`` / ``ApiName``
  dimension alone (both documented alone), not with ``Stage``.
- REST API ``Count``: "The SampleCount statistic represents this metric"
  (https://docs.aws.amazon.com/apigateway/latest/developerguide/api-gateway-metrics-and-dimensions.html).
  Changed: REST ``Count`` is read with ``SampleCount``, not ``Sum``.
- DynamoDB, https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/metrics-dimensions.html:
  namespace ``AWS/DynamoDB``; consumed units "Sum - The total read capacity units consumed. This
  is the most useful statistic". Confirmed. Changed: ``ThrottledRequests`` has dimensions
  "TableName, Operation" only, so with ``TableName`` alone it does not exist: dropped (throttling
  is "couldn't check").

Not read (couldn't check, no query): EKS node CPU (the node groups' Auto Scaling group names are
not on the map) and per-target-group ``TargetResponseTime`` (the load balancer's is read).

Pure (S40).
"""

from __future__ import annotations

import hashlib
import math
from collections import defaultdict
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, Literal
from uuid import UUID

if TYPE_CHECKING:
    from cloudoptics.costmap.deploy.workloads import Workload
    from cloudoptics.costmap.model import MapNodeRecord

Tier = Literal["H", "F", "D"]
TIERS: tuple[Tier, ...] = ("H", "F", "D")
PERIOD: dict[str, int] = {"H": 3600, "F": 60, "D": 3600}
MAX_DATAPOINTS = 100_800
MAX_QUERIES = 500
H_DAYS = 365
F_DAYS = 14
D_HOURS = 48
#: Hourly points are kept 455 days (the API reference above): tier D never asks further back.
D_MAX_DAYS = 455
#: FQ6: the monthly read limit is the planned monthly count times this, rounded up to 1,000.
CAP_MARGIN_NUM, CAP_MARGIN_DEN = 5, 4
CAP_STEP = 1000
CLOUDFRONT_REGION = "us-east-1"
CREATED_ATTRS = ("LaunchTime", "InstanceCreateTime", "CreatedTime", "createdAt", "CreationDate")
#: Each kind's own creation time, as the collectors keep it (DEMAND-RECREATE; read 1 Jan 2027):
#: SQS ``GetQueueAttributes`` "CreatedTimestamp - Returns the time when the queue was created in
#: seconds (epoch time)" (a string in the attribute map); ECS ``DescribeServices`` ``createdAt``
#: "The Unix timestamp for the time when the service was created"; API Gateway ``GetRestApis``
#: ``createdDate`` "The timestamp when the API was created". Lambda gives none (``LastModified``
#: is "The date and time that the function was last updated").
BORN_ATTRS: Mapping[str, str] = {
    "sqs_queue": "CreatedTimestamp",
    "ecs_service": "createdAt",
    "apigw_rest": "createdDate",
}

# Namespaces and the demand series tier F may hold (S41: tier F is demand only).
ALB, NLB, APIGW = "AWS/ApplicationELB", "AWS/NetworkELB", "AWS/ApiGateway"  # gitleaks:allow
CF, EC2, ASG, ECS = "AWS/CloudFront", "AWS/EC2", "AWS/AutoScaling", "AWS/ECS"
ECS_CI, AGENT, LAMBDA = "ECS/ContainerInsights", "CWAgent", "AWS/Lambda"
SQS, RDS, DDB = "AWS/SQS", "AWS/RDS", "AWS/DynamoDB"


@dataclass(frozen=True, order=True)
class MetricQuery:
    metric_key: str
    namespace: str
    metric: str
    dimensions: tuple[tuple[str, str], ...]
    stat: str
    tier: Tier
    start: datetime
    end: datetime
    account_id: str = ""
    region: str = ""
    #: Seconds per point when not the tier's own (tier F of a basic-monitoring CPU: 300).
    period: int = 0
    #: When the series' own resource was created, where AWS gives it (``BORN_ATTRS``); not part
    #: of the query, so not compared.
    born: datetime | None = field(default=None, compare=False)

    @property
    def period_s(self) -> int:
        return self.period or PERIOD[self.tier]

    @property
    def datapoints(self) -> int:
        return math.ceil((self.end - self.start).total_seconds() / self.period_s)


@dataclass(frozen=True)
class Call:
    tier: Tier
    queries: tuple[MetricQuery, ...]
    account_id: str = ""
    region: str = ""

    @property
    def period_s(self) -> int:
        """One ``Period`` for every query of a call (``pack`` groups by it)."""
        return self.queries[0].period_s

    @property
    def start(self) -> datetime:
        return min(q.start for q in self.queries)

    @property
    def end(self) -> datetime:
        return max(q.end for q in self.queries)

    @property
    def datapoints(self) -> int:
        """GetMetricData takes one ``StartTime``/``EndTime`` per call, so every query is counted
        over the call's whole window: a resource relaunched (a newer ``LaunchTime``) may still
        have points before its own start."""
        return len(self.queries) * _points(self.start, self.end, self.period_s)


def _points(start: datetime, end: datetime, period_s: int) -> int:
    return math.ceil((end - start).total_seconds() / period_s)


def series_key(
    account_id: str,
    region: str,
    namespace: str,
    metric: str,
    dimensions: Mapping[str, str],
    stat: str,
) -> str:
    dims = ";".join(f"{k}={v}" for k, v in sorted(dimensions.items()))
    return f"{account_id}|{region}|{namespace}|{metric}|{dims}|{stat}"


def _hour(now: datetime) -> datetime:
    now = now.astimezone(UTC)
    return now.replace(minute=0, second=0, microsecond=0)


def _when(value: object) -> datetime | None:
    """A time as a node keeps it: a ``datetime`` (boto3), or its text (``str(datetime)`` once
    stored, ISO 8601 with ``Z`` in a fixture)."""
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=UTC)
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
    return None


def _created(node: MapNodeRecord | None) -> datetime | None:
    if node is None:
        return None
    for attr in CREATED_ATTRS:
        if (at := _when(node.attrs.get(attr))) is not None:
            return at
    return None


def _born(node: MapNodeRecord) -> datetime | None:
    """The node's own creation time (``BORN_ATTRS``), or ``None``. SQS gives epoch seconds."""
    attr = BORN_ATTRS.get(node.kind)
    value = node.attrs.get(attr) if attr is not None else None
    if isinstance(value, str) and value.isdigit():
        return datetime.fromtimestamp(int(value), UTC)
    return _when(value)


def _tail(value: str) -> str:
    return value.rsplit("/", 1)[-1].rsplit(":", 1)[-1]


def _lb_dimension(node: MapNodeRecord) -> str:
    arn = node.arn or node.native_id
    return arn.split(":loadbalancer/", 1)[1] if ":loadbalancer/" in arn else arn


def _tg_dimension(node: MapNodeRecord) -> str:
    arn = node.arn or node.native_id
    return "targetgroup/" + arn.split(":targetgroup/", 1)[1] if ":targetgroup/" in arn else arn


def _function_name(node: MapNodeRecord) -> str:
    arn = node.arn or node.native_id
    parts = arn.split(":")
    if len(parts) >= 7 and parts[0] == "arn" and parts[5] == "function":
        return parts[6]
    return node.name or arn


# One row per metric: (namespace, metric, stats for H, stats also read in F).
_Spec = tuple[str, str, tuple[str, ...], tuple[str, ...]]


class _Builder:
    def __init__(
        self,
        nodes: Mapping[str, MapNodeRecord],
        now: datetime,
        tiers: frozenset[str],
        d_since: datetime | None = None,
        weekly_since: datetime | None = None,
    ) -> None:
        self.nodes = nodes
        self.end = _hour(now)
        self.tiers = tiers
        self.d_since = d_since
        self.weekly_since = weekly_since
        self.out: dict[tuple[str, str], MetricQuery] = {}

    def window(
        self, tier: Tier, created: datetime | None, weekly: bool = False
    ) -> tuple[datetime, datetime]:
        if tier == "F":
            return self.end - timedelta(days=F_DAYS), self.end
        if tier == "D":
            start = self.end - timedelta(hours=D_HOURS)
            # A weekly series starts from its own end, so the daily series'
            # window stays 48 hours on the days between.
            since = self.weekly_since if weekly else self.d_since
            if since is not None and since < start:
                # Review M1: back to the end of what is stored, so a paused or failed stretch
                # leaves no hole; never past the retention of hourly points.
                start = max(_hour(since), self.end - timedelta(days=D_MAX_DAYS))
            return start, self.end
        start = self.end - timedelta(days=H_DAYS)
        if created is not None and created > start:
            # Whole hours only, never after the window's end.
            start = min(_hour(created + timedelta(minutes=59, seconds=59)), self.end)
        return start, self.end

    def add(
        self,
        anchor: MapNodeRecord,
        dims: Mapping[str, str],
        specs: Sequence[_Spec],
        region: str | None = None,
        fine_period: int = 0,
        *,
        weekly: bool = False,
        born: datetime | None = None,
    ) -> None:
        """``weekly``: tier D only on the tier-F day (the refresh that has F), not every day.
        ``born``: the series' own resource's creation time (``MetricQuery.born``)."""
        where = region or anchor.region or ""
        created = _created(anchor)
        for namespace, metric, stats, fine in specs:
            for stat in stats:
                key = series_key(anchor.account_id, where, namespace, metric, dims, stat)
                tiers: list[Tier] = []
                if "H" in self.tiers:
                    tiers.append("H")
                if "D" in self.tiers and (not weekly or "F" in self.tiers):
                    tiers.append("D")
                if "F" in self.tiers and stat in fine:
                    tiers.append("F")
                for tier in tiers:
                    start, end = self.window(tier, created, weekly)
                    if start >= end:
                        continue
                    self.out[(key, tier)] = MetricQuery(
                        metric_key=key,
                        namespace=namespace,
                        metric=metric,
                        dimensions=tuple(sorted(dims.items())),
                        stat=stat,
                        tier=tier,
                        start=start,
                        end=end,
                        account_id=anchor.account_id,
                        region=where,
                        period=fine_period if tier == "F" else 0,
                        born=born,
                    )


S, AVG_MAX, MAX = ("Sum",), ("Average", "Maximum"), ("Maximum",)
#: The back-test's Auto Scaling group counts (#180 round 4 N4), read for nothing else.
WARM_POOL = "GroupAndWarmPoolTotalCapacity"
GROUP_COUNTS: tuple[str, ...] = ("GroupTotalInstances", "GroupStandbyInstances", WARM_POOL)


def _alb(b: _Builder, lb: MapNodeRecord, groups: Sequence[MapNodeRecord]) -> None:
    dims = {"LoadBalancer": _lb_dimension(lb)}
    b.add(
        lb,
        dims,
        [
            (ALB, "RequestCount", S, S),
            (ALB, "TargetResponseTime", ("Average", "p95", "p99", "Maximum"), ()),
            (ALB, "ActiveConnectionCount", S, ()),
            (ALB, "NewConnectionCount", S, ()),
            (ALB, "ProcessedBytes", S, ()),
            (ALB, "ConsumedLCUs", S, ()),
        ],
    )
    for tg in groups:
        tg_dims = {**dims, "TargetGroup": _tg_dimension(tg)}
        b.add(
            lb,
            tg_dims,
            [(ALB, "RequestCount", S, ()), (ALB, "HealthyHostCount", ("Average", "Minimum"), ())],
        )


def _nlb(b: _Builder, lb: MapNodeRecord) -> None:
    b.add(
        lb,
        {"LoadBalancer": _lb_dimension(lb)},
        [
            (NLB, "ActiveFlowCount", AVG_MAX, ()),
            (NLB, "NewFlowCount", S, ()),
            (NLB, "ProcessedBytes", S, ()),
        ],
    )


def _front_door(b: _Builder, w: Workload) -> None:
    doors = [b.nodes[n] for n in w.front_door_ids if n in b.nodes]
    groups = [n for n in doors if n.kind == "target_group"]
    for door in doors:
        if door.kind == "alb":
            mine = [g for g in groups if (door.arn or door.native_id) in _lbs_of(g)]
            _alb(b, door, mine)
        elif door.kind == "nlb":
            _nlb(b, door)
        elif door.kind == "apigw_rest":
            b.add(
                door,
                {"ApiName": door.name or door.native_id},
                [
                    (APIGW, "Count", ("SampleCount",), ("SampleCount",)),
                    (APIGW, "IntegrationLatency", ("p99", "Maximum"), ()),
                ],
                born=_born(door),
            )
        elif door.kind == "apigw_http":
            b.add(
                door,
                {"ApiId": door.native_id},
                [(APIGW, "Count", S, S), (APIGW, "IntegrationLatency", ("p99", "Maximum"), ())],
            )
        elif door.kind == "cloudfront":
            b.add(
                door,
                {"DistributionId": _tail(door.native_id), "Region": "Global"},
                [(CF, "Requests", S, ()), (CF, "BytesDownloaded", S, ())],
                region=CLOUDFRONT_REGION,
            )
        elif door.kind == "sqs_queue":
            _sqs(b, door)


def _lbs_of(group: MapNodeRecord) -> list[str]:
    arns = group.attrs.get("LoadBalancerArns")
    return [str(a) for a in arns] if isinstance(arns, list) else []


def _sqs(b: _Builder, queue: MapNodeRecord) -> None:
    b.add(
        queue,
        {"QueueName": queue.name or _tail(queue.native_id)},
        [
            (SQS, "NumberOfMessagesSent", S, S),
            (SQS, "ApproximateNumberOfMessagesVisible", ("Maximum",), ()),
            (SQS, "ApproximateAgeOfOldestMessage", ("Maximum",), ()),
        ],
        born=_born(queue),
    )


def detailed_monitoring(node: MapNodeRecord) -> bool:
    """Detailed monitoring known to be on: the launch configuration's ``InstanceMonitoring``
    (``Enabled``) or an instance's ``Monitoring`` (``State`` "enabled": "Indicates whether
    detailed monitoring is enabled. Otherwise, basic monitoring is enabled", EC2 API reference
    ``Monitoring``, read 22 Dec 2026). Unknown is basic, the EC2 default."""
    launch = node.attrs.get("InstanceMonitoring")
    instance = node.attrs.get("Monitoring")
    return (isinstance(launch, dict) and launch.get("Enabled") is True) or (
        isinstance(instance, dict) and instance.get("State") == "enabled"
    )


#: Basic monitoring: "All other default metrics are available in 5-minute periods" (EC2 User
#: Guide, "Manage detailed monitoring", read 22 Dec 2026). A 60 s read would pay for five.
BASIC_PERIOD = 300


def _ec2(
    b: _Builder, anchor: MapNodeRecord, dims: Mapping[str, str], fine_cpu: bool, agent: bool
) -> None:
    specs: list[_Spec] = [
        (EC2, "CPUUtilization", AVG_MAX, ("Average",) if fine_cpu else ()),
        (EC2, "NetworkOut", S, ()),
    ]
    if agent:
        specs.append((AGENT, "mem_used_percent", AVG_MAX, ()))
    # Review M7: tier F reads CPU at the period the group publishes it.
    b.add(anchor, dims, specs, fine_period=0 if detailed_monitoring(anchor) else BASIC_PERIOD)


def _db(b: _Builder, w: Workload) -> None:
    for node_id in w.node_ids:
        node = b.nodes.get(node_id)
        if node is None:
            continue
        if node.kind == "rds_instance":
            b.add(
                node,
                {"DBInstanceIdentifier": node.name or _tail(node.native_id)},
                [
                    (RDS, "CPUUtilization", AVG_MAX, ()),
                    (RDS, "DatabaseConnections", ("Minimum", "Maximum"), ()),
                    (RDS, "FreeableMemory", ("Minimum",), ()),
                    (RDS, "ReadIOPS", ("Average",), ()),
                    (RDS, "WriteIOPS", ("Average",), ()),
                ],
            )
        elif node.kind == "rds_cluster":
            b.add(
                node,
                {"DBClusterIdentifier": node.name or _tail(node.native_id)},
                [(RDS, "ServerlessDatabaseCapacity", AVG_MAX, ())],
            )
        elif node.kind == "dynamodb_table":
            b.add(
                node,
                {"TableName": node.name or _tail(node.native_id)},
                [
                    (DDB, "ConsumedReadCapacityUnits", S, S),
                    (DDB, "ConsumedWriteCapacityUnits", S, S),
                    (DDB, "ProvisionedReadCapacityUnits", ("Average",), ()),
                    (DDB, "ProvisionedWriteCapacityUnits", ("Average",), ()),
                ],
            )


def queries_for(
    ws: Sequence[Workload],
    nodes: Mapping[str, MapNodeRecord],
    *,
    now: datetime,
    tiers: frozenset[str],
    cwagent: frozenset[str],
    container_insights: frozenset[str],
    predictive: frozenset[str],
    d_since: datetime | None = None,
    warm_pools: frozenset[str] | None = None,
    backtest_counts: bool = True,
    weekly_since: datetime | None = None,
) -> list[MetricQuery]:
    """Every query the workloads need for ``tiers``, sorted and without duplicates.

    ``cwagent``: instance ids and Auto Scaling group names ``ListMetrics`` found ``CWAgent``
    memory for; ``container_insights``: ``"<cluster>/<service>"`` with Container Insights;
    ``predictive``: ``"<group name>|<policy name>"`` of predictive scaling policies;
    ``d_since``: where the stored hourly series end, so tier D reads from there when that is
    more than 48 hours back (at most ``D_MAX_DAYS``); ``warm_pools``: Auto Scaling group names
    whose settings show a warm pool, or whose settings weren't read (None: every group, the
    upper bound); ``backtest_counts``: read the back-test's group counts (``GROUP_COUNTS``);
    ``weekly_since``: where the weekly-read series end, for their tier D to start from."""
    b = _Builder(nodes, now, tiers, d_since, weekly_since)
    for w in sorted(ws):
        primary = nodes.get(w.primary_node)
        _front_door(b, w)
        if w.kind == "asg" and primary is not None:
            name = primary.native_id
            dims = {"AutoScalingGroupName": name}
            _ec2(b, primary, dims, fine_cpu=True, agent=name in cwagent)
            b.add(primary, dims, [(ASG, "GroupInServiceInstances", AVG_MAX, ())])
            # #180 round 4 N4: every billed instance of the group, for the back-test only: in
            # service, pending and terminating, in Standby, and with a warm pool the pool too
            # (the hourly Maximum of the one-minute group metrics; only when group metrics are
            # enabled). Judges follow-up A: they are the first reads left out when the plan
            # needs more than the accepted cap (``backtest_counts``); the warm pool's metric
            # is published only for a group with a pool, so it is read daily only for a group
            # whose settings show one now (``warm_pools``), else in the first build and weekly
            # (follow-up C: a pool added or removed later is still seen).
            if backtest_counts:
                b.add(
                    primary,
                    dims,
                    [(ASG, metric, MAX, ()) for metric in GROUP_COUNTS if metric != WARM_POOL],
                )
                b.add(
                    primary,
                    dims,
                    [(ASG, WARM_POOL, MAX, ())],
                    weekly=warm_pools is not None and name not in warm_pools,
                )
            for entry in sorted(predictive):
                group, _, policy = entry.partition("|")
                if group == name and policy:
                    b.add(
                        primary,
                        {**dims, "PolicyName": policy, "PairIndex": "0"},
                        [(ASG, "PredictiveScalingLoadForecast", ("Average",), ())],
                    )
        elif w.kind == "ec2_set":
            for node_id in w.compute_ids:
                inst = nodes.get(node_id)
                if inst is not None and inst.kind == "ec2_instance":
                    _ec2(b, inst, {"InstanceId": inst.native_id}, False, inst.native_id in cwagent)
        elif w.kind == "ecs_service" and primary is not None:
            cluster = _tail(str(primary.attrs.get("clusterArn") or ""))
            service = primary.name or _tail(primary.native_id)
            dims = {"ClusterName": cluster, "ServiceName": service}
            specs: list[_Spec] = [
                (ECS, "CPUUtilization", AVG_MAX, ()),
                (ECS, "MemoryUtilization", AVG_MAX, ()),
            ]
            b.add(primary, dims, specs, born=_born(primary))
            if f"{cluster}/{service}" in container_insights:
                # No creation time: Container Insights began when it was turned on for the
                # cluster, not with the service (review round 1 E1; ``features._known_from``).
                insights: list[_Spec] = [
                    (ECS_CI, "RunningTaskCount", AVG_MAX, ()),
                    (ECS_CI, "CpuReserved", AVG_MAX, ()),
                    (ECS_CI, "MemoryReserved", AVG_MAX, ()),
                ]
                b.add(primary, dims, insights)
        elif w.kind == "lambda_fn" and primary is not None:
            b.add(
                primary,
                {"FunctionName": _function_name(primary)},
                [
                    (LAMBDA, "Invocations", S, S),
                    (LAMBDA, "Duration", ("Average", "p99", "Maximum", "Sum"), ()),
                    (LAMBDA, "ConcurrentExecutions", ("Maximum",), ("Maximum",)),
                    (LAMBDA, "Throttles", S, ()),
                    (LAMBDA, "ProvisionedConcurrencyUtilization", ("Maximum",), ()),
                ],
            )
        elif w.kind == "db":
            _db(b, w)
    return sorted(b.out.values())


def born_of(qs: Sequence[MetricQuery]) -> dict[str, datetime]:
    """Each planned series' own resource's creation time, where the map has it (DEMAND-RECREATE;
    ``features.Known.born``)."""
    return {q.metric_key: q.born for q in qs if q.born is not None}


def _forwards_to(node: MapNodeRecord) -> set[str] | None:
    """The target groups a listener's default actions or a rule's actions forward to (as
    ``collectors.compute._actions`` keeps them); ``None`` when a forward names none (not read
    in full). Redirect and fixed-response actions choose no target."""
    found: set[str] = set()
    for action in node.attrs.get("Actions") or []:
        arns = [str(a) for a in action.get("TargetGroupArns") or []]
        if action.get("Type") == "forward" and not arns:
            return None
        found.update(arns)
    return found


#: The calls that show a load balancer's layout (``collectors.compute._elb``): the snapshot's
#: coverage must say "ok" for each in the load balancer's Region (review round 1 N1).
ELB_READS = (
    "elasticloadbalancing:DescribeLoadBalancers",
    "elasticloadbalancing:DescribeListeners",
    "elasticloadbalancing:DescribeRules",
    "elasticloadbalancing:DescribeTargetGroups",
)


def elb_read_regions(coverage: Mapping[str, Any] | None) -> frozenset[str]:
    """The Regions whose load balancers, listeners, rules and target groups a snapshot read in
    full: every call of ``ELB_READS`` "ok" there in its coverage (``{"calls": {action: {Region:
    verdict}}}``, the worst verdict over its accounts, ``discovery.Run.calls``). A page lost
    (throttled, denied, an error) or a call not made leaves the Region out."""
    calls = (coverage or {}).get("calls") or {}
    seen = [calls.get(action) or {} for action in ELB_READS]
    regions = set(seen[0])
    return frozenset(r for r in regions if all(by.get(r) == "ok" for by in seen))


def sole_groups(
    ws: Sequence[Workload], nodes: Mapping[str, MapNodeRecord], *, read: Collection[str]
) -> dict[str, str]:
    """The workloads' Application Load Balancers the map shows forwarding to one target group
    only, ``LoadBalancer`` dimension -> that group's ``TargetGroup`` dimension (DEMAND-TG-SWAP,
    ADR-024 §2.4). Only when the layout was read in full: the load balancer's Region in
    ``read`` (``elb_read_regions``: every load balancer call "ok"), at least one listener, and
    every listener with its default rule (DescribeRules' output "includes the default rule",
    ELB API Reference, read 1 Jan 2027, so a listener whose rules were not read has none); then
    the groups every listener's default actions and every rule forward to, and every group
    whose ``LoadBalancerArns`` names the load balancer ("You can use each target group with
    only one load balancer"), must be one group. Anything else is left out: unknown, never
    guessed."""
    listeners = [n for n in nodes.values() if n.kind == "listener"]
    rules = [n for n in nodes.values() if n.kind == "listener_rule"]
    groups = [n for n in nodes.values() if n.kind == "target_group"]
    out: dict[str, str] = {}
    for w in ws:
        for door_id in w.front_door_ids:
            lb = nodes.get(door_id)
            if lb is None or lb.kind != "alb" or lb.region not in read:
                continue
            arn = lb.arn or lb.native_id
            mine = [n for n in listeners if n.attrs.get("LoadBalancerArn") == arn]
            ids = {n.arn or n.native_id for n in mine}
            theirs = [r for r in rules if r.attrs.get("ListenerArn") in ids]
            defaults = {
                r.attrs.get("ListenerArn") for r in theirs if r.attrs.get("IsDefault") is True
            }
            if not mine or defaults != ids:
                continue
            paths = [_forwards_to(n) for n in (*mine, *theirs)]
            if any(p is None for p in paths):
                continue
            targets = {a for p in paths if p is not None for a in p}
            targets |= {g.arn or g.native_id for g in groups if arn in _lbs_of(g)}
            if len(targets) != 1:
                continue
            [group] = targets
            if ":targetgroup/" in group:
                out[_lb_dimension(lb)] = "targetgroup/" + group.split(":targetgroup/", 1)[1]
    return out


def pack(qs: Sequence[MetricQuery]) -> list[Call]:
    """First-fit by (account, Region, tier, period), queries sorted by ``metric_key``: every call
    holds at most ``MAX_QUERIES`` queries and ``MAX_DATAPOINTS`` datapoints (S41).

    Tier D also by start: a call reads every query over its whole window, so a series that
    reads back further (a weekly series, a paused workload) gets its own call and the others
    still read 48 hours. Billing is per metric, so the extra call costs nothing."""
    groups: dict[tuple[str, str, str, int, datetime | None], list[MetricQuery]] = defaultdict(list)
    for q in qs:
        if q.datapoints > MAX_DATAPOINTS:
            raise ValueError(f"one query is over {MAX_DATAPOINTS} datapoints: {q.metric_key}")
        start = q.start if q.tier == "D" else None
        groups[(q.account_id, q.region, q.tier, q.period_s, start)].append(q)
    calls: list[Call] = []
    for (account, region, tier, period, _), items in sorted(
        groups.items(), key=lambda g: (g[0][:4], g[0][4] or datetime.min.replace(tzinfo=UTC))
    ):
        bins: list[list[MetricQuery]] = []
        spans: list[tuple[datetime, datetime]] = []
        for q in sorted(items, key=lambda q: (q.metric_key, q.start)):
            for i, held in enumerate(bins):
                lo, hi = min(spans[i][0], q.start), max(spans[i][1], q.end)
                if (
                    len(held) < MAX_QUERIES
                    and (len(held) + 1) * _points(lo, hi, period) <= MAX_DATAPOINTS
                ):
                    held.append(q)
                    spans[i] = (lo, hi)
                    break
            else:
                bins.append([q])
                spans.append((q.start, q.end))
        calls += [Call(tier, tuple(held), account, region) for held in bins]  # type: ignore[arg-type]
    return calls


#: The profile runs daily from 04:00 UTC plus the connection's slot, inside 04:00-08:00 (§7).
SLOT_START_HOUR = 4
SLOT_MINUTES = 240


def slot_minute(connection_id: UUID) -> int:
    """Minutes after 04:00 UTC this connection's reads start, spread evenly over four hours so
    connections do not all read at once; ``slot_minute % 7`` is its weekly tier-F weekday."""
    digest = hashlib.sha256(connection_id.bytes).digest()
    return int.from_bytes(digest[:4], "big") % SLOT_MINUTES


def monthly_metrics(qs_h: int, qs_f: int, qs_w: int = 0) -> int:
    """Metrics requested in a month: tier D daily re-reads every tier-H query (30) but the
    ``qs_w`` of them refreshed weekly, tier F weekly (4.35), and one first build of both."""
    return math.ceil((qs_h - qs_w) * 30 + (qs_f + qs_w) * 4.35 + qs_h + qs_f)


def cap_for(monthly: int) -> int:
    """The monthly read limit: ``monthly`` x 1.25, rounded up to the next 1,000 (FQ6)."""
    return -(-monthly * CAP_MARGIN_NUM // (CAP_MARGIN_DEN * CAP_STEP)) * CAP_STEP


def refreshed_weekly(q: MetricQuery, warm_pools: frozenset[str] | None) -> bool:
    """A tier-H query whose tier D runs weekly only: a group's warm pool capacity, when its
    settings show no pool (``queries_for``)."""
    group = dict(q.dimensions).get("AutoScalingGroupName")
    return (
        q.metric == WARM_POOL
        and warm_pools is not None
        and group is not None
        and group not in warm_pools
        and "PolicyName" not in dict(q.dimensions)
    )


def counts(qs: Sequence[MetricQuery], warm_pools: frozenset[str] | None = None) -> dict[str, Any]:
    """Queries per tier, for the opt-in estimate and the profile row; ``W``: the tier-H queries
    refreshed weekly (``refreshed_weekly``)."""
    per = {t: sum(1 for q in qs if q.tier == t) for t in TIERS}
    weekly = sum(1 for q in qs if q.tier == "H" and refreshed_weekly(q, warm_pools))
    return {"H": per["H"], "F": per["F"], "D": per["D"], "W": weekly}
