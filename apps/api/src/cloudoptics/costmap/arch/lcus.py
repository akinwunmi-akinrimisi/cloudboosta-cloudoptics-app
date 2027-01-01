"""Each ALB's ``ConsumedLCUs`` for M9, consolidate ALBs (ADR-023 §6; 5b-MOVES PR A2). Pure.

**What is read.** ``AWS/ApplicationELB`` ``ConsumedLCUs``, dimension ``LoadBalancer``
(``app/<name>/<id>``), statistic ``Sum``, one-hour periods, the last ``DAYS`` days: the same
series the workload profile stores (``profile.plan._alb``, tier H, the same ``series_key``), so a
series the profile already keeps is read from ``map_metric_series`` and never asked of
CloudWatch twice. ``costmap.arch_lcus`` (``arch_jobs``) reads only the ALBs without a fresh one.

**Low.** The busiest hour of each ALB over those days is at most ``LOW`` (1) capacity unit. The
ELB pricing page (read 1 Jan 2027): "An LCU measures the dimensions on which the Application Load
Balancer processes your traffic (averaged over an hour)": 25 new connections a second, 3,000
active connections a minute, 1 GB an hour for EC2, container and IP targets, or 1,000 rule
evaluations a second, and "You are charged only on the dimension with the highest usage." An
ALB that never used more than one of those in an hour has room to share one load balancer with
another; a busier one is left alone. The ALB metrics page: ``ConsumedLCUs`` is "The number of
load balancer capacity units (LCU) used by your load balancer. You pay for the number of LCUs
that you use per hour", "Always reported" and published every 60 seconds. It does not say that
an hour's ``Sum`` equals the hour's LCU-hours on the bill; we read it so, and owner test T13
compares the two on a real account.

A series must reach within ``FRESH`` of now (the profile refreshes the last 48 hours daily) and
hold at least ``MIN_HOURS`` hours with a point, else the move says so rather than call an ALB
low on a few hours.

**Requests** (PR #279 review S1). Where a merge puts more than 10 rules on one listener, the
rule evaluations it adds are bounded from each ALB's busiest hour of ``RequestCount`` (Sum,
one-hour periods, the same window; the profile stores it under the same key shape). It is
"Reported if there are registered targets", so an hour without a point had no request sent to
a target: a fresh series with no point at all is a peak of 0, and no number of hours is asked.

**Grouping.** Same account, Region, VPC, scheme and IP address type (``IpAddressType``:
``ipv4``, ``dualstack`` or ``dualstack-without-public-ipv4``; a dualstack ALB merged into an
ipv4 one would drop its IPv6 clients, review S3). An ALB whose type wasn't read (a snapshot
collected before it was kept) is not a candidate until the next map build.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from cloudoptics.costmap.arch.model import LcuRead
from cloudoptics.costmap.model import MapNodeRecord
from cloudoptics.costmap.profile.plan import ALB, series_key
from cloudoptics.costmap.profile.series import Series

METRIC = "ConsumedLCUs"
REQUESTS = "RequestCount"
#: The metrics M9 reads of each ALB, in the order the job asks for them.
METRICS = (METRIC, REQUESTS)
STAT = "Sum"
PERIOD = 3600
DAYS = 14
MIN_HOURS = 7 * 24
LOW = Decimal(1)
FRESH = timedelta(days=2)
#: An ALB's State code (elbv2 ``LoadBalancerState``) that is still serving; None: not read.
SERVING = (None, "active", "active_impaired")

GroupKey = tuple[str, str, str, str, str]


def dimension(node: MapNodeRecord) -> str:
    """``arn:…:loadbalancer/app/<name>/<id>`` -> ``app/<name>/<id>`` (the ``LoadBalancer``
    dimension, as ``profile.plan._lb_dimension``)."""
    arn = node.arn or node.native_id
    return arn.split(":loadbalancer/", 1)[1] if ":loadbalancer/" in arn else arn


def key(node: MapNodeRecord, metric: str = METRIC) -> str:
    return series_key(
        node.account_id, str(node.region), ALB, metric, {"LoadBalancer": dimension(node)}, STAT
    )


def group_key(node: MapNodeRecord) -> GroupKey | None:
    """ALBs that may share one load balancer: same account, Region, VPC, scheme (an internal
    and an internet-facing ALB never merge) and IP address type; None for a node that is not a
    serving ALB or whose VPC, scheme or IP address type wasn't read."""
    scheme, ip = node.attrs.get("Scheme"), node.attrs.get("IpAddressType")
    if (
        node.kind != "alb"
        or node.attrs.get("State") not in SERVING
        or not node.vpc_id
        or not node.region
        or not isinstance(scheme, str)
        or not isinstance(ip, str)
    ):
        return None
    return (node.account_id, node.region, node.vpc_id, scheme, ip)


def groups(nodes: Iterable[MapNodeRecord]) -> dict[GroupKey, list[MapNodeRecord]]:
    """The groups of two or more ALBs (M9's candidates), each sorted by node id."""
    out: dict[GroupKey, list[MapNodeRecord]] = {}
    for x in nodes:
        k = group_key(x)
        if k is not None:
            out.setdefault(k, []).append(x)
    return {k: sorted(v, key=lambda x: x.node_id) for k, v in sorted(out.items()) if len(v) > 1}


def hour(now: datetime) -> datetime:
    return now.astimezone(UTC).replace(minute=0, second=0, microsecond=0)


def window(now: datetime) -> tuple[datetime, datetime]:
    """The hours read: the last ``DAYS`` days of whole hours before ``now``."""
    end = hour(now)
    return end - timedelta(days=DAYS), end


def read(series: Series | None, now: datetime) -> LcuRead | None:
    """The ALB's busiest hour over the window, or None when no fresh series is stored (the job
    reads it)."""
    if series is None or series.period_s != PERIOD:
        return None
    start, end = window(now)
    if series.end < end - FRESH:
        return None
    step = timedelta(seconds=PERIOD)
    points = [
        Decimal(str(v))
        for i, v in enumerate(series.values)
        if v is not None and start <= series.start + i * step < end
    ]
    return LcuRead(max(points) if points else None, len(points))


def reads(
    albs: Iterable[MapNodeRecord],
    stored: Mapping[str, Series],
    now: datetime,
    metric: str = METRIC,
) -> dict[str, LcuRead]:
    """Node id -> read of ``metric``, for the ALBs with a fresh stored series (``stored`` by
    series key)."""
    out: dict[str, LcuRead] = {}
    for x in albs:
        got = read(stored.get(key(x, metric)), now)
        if got is not None:
            out[x.node_id] = got
    return out
