"""Each ALB's ``ConsumedLCUs`` and requests for M9, consolidate ALBs (ADR-023 §6; 5b-MOVES
PR A2). Pure.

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

**Requests** (PR #279 reviews S1 and n-r1-1). Where a merge puts more than 10 rules on a
listener two ALBs share, the rule evaluations it adds are bounded from each ALB's requests at
their busiest hours, read only for those ALBs (review n-r1-7). Every request is counted at least
once, from the ALB metrics page (read 1 Jan 2027): one sent to a target in ``RequestCount``
("only incremented for requests where the load balancer node was able to choose a target");
one the load balancer answers itself in ``HTTP_Fixed_Response_Count`` ("fixed-response actions
that were successful"), ``HTTP_Redirect_Count`` ("redirect actions that were successful") or a
code that originates from the load balancer (``HTTPCode_ELB_3XX_Count``, ``_4XX``, ``_5XX``:
a sign-in redirect of an authenticate action, or a 503 from a target group with no target).
Some requests are in two of them (a redirect is in ``HTTP_Redirect_Count`` and
``HTTPCode_ELB_3XX_Count``), so the bound may be higher than it need be, never lower. The page:
"If there are no requests flowing through the load balancer or no data for a metric, the metric
is not reported"; the load balancer's five are reported when "There is a nonzero value" and
``RequestCount`` "if there are registered targets" (with none, no request is sent to a target).
So a fresh series with no point in an hour had none that hour, for each of the six: zero is
what the docs say, not a guess. A series not stored fresh is not read as zero: the move says
the saving couldn't be checked.

**Grouping.** Same account, Region, VPC, scheme and IP address type (``IpAddressType``:
``ipv4``, ``dualstack`` or ``dualstack-without-public-ipv4``; a dualstack ALB merged into an
ipv4 one would drop its IPv6 clients, review S3). ALBs whose type wasn't read (a snapshot
collected before it was kept) are grouped apart, with an empty type, and M9 says the map must
be built again to check them (review n-r1-9).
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
#: Every request at least once (see **Requests**): to a target, or answered by the load
#: balancer itself.
REQUEST_METRICS = (
    REQUESTS,
    "HTTP_Fixed_Response_Count",
    "HTTP_Redirect_Count",
    "HTTPCode_ELB_3XX_Count",
    "HTTPCode_ELB_4XX_Count",
    "HTTPCode_ELB_5XX_Count",
)
#: What a card waits for (``Candidate.reads``) -> the metrics read for it.
CAPACITY = "capacity"
LOAD = "requests"
SERIES = {CAPACITY: (METRIC,), LOAD: REQUEST_METRICS}
#: Every metric M9 may read of an ALB, in the order the job asks for them.
METRICS = (METRIC, *REQUEST_METRICS)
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
    and an internet-facing ALB never merge) and IP address type ("" when it wasn't read: M9
    says so); None for a node that is not a serving ALB or whose VPC or scheme wasn't read."""
    scheme, ip = node.attrs.get("Scheme"), node.attrs.get("IpAddressType")
    if (
        node.kind != "alb"
        or node.attrs.get("State") not in SERVING
        or not node.vpc_id
        or not node.region
        or not isinstance(scheme, str)
    ):
        return None
    return (node.account_id, node.region, node.vpc_id, scheme, ip if isinstance(ip, str) else "")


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


def request_reads(
    albs: Iterable[MapNodeRecord], stored: Mapping[str, Series], now: datetime
) -> dict[str, dict[str, LcuRead]]:
    """Node id -> request metric -> read, for each of ``REQUEST_METRICS`` stored fresh (an ALB
    with none is left out)."""
    out: dict[str, dict[str, LcuRead]] = {}
    for m in REQUEST_METRICS:
        for i, got in reads(albs, stored, now, m).items():
            out.setdefault(i, {})[m] = got
    return out
