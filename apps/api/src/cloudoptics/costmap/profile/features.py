"""Derived features of a workload from its stored CloudWatch series (ADR-024 §2.4; plan Task 7).

Pure (S40): stored ``Series`` in, ``Features`` out. Every feature is ``None`` when the data to
compute it is missing or the formula would divide by zero: a profile never shows a number it
did not measure (S49).

**Missing points.** For the ``ZERO_TRAFFIC_METRICS`` (request, message, invocation and task
counts, which CloudWatch publishes only when non-zero, ADR-024 §2.2) a missing point inside the
series' window is a zero from the hour its resource is known to exist (``first_hour``: the
first point of any stored series of the same load balancer, target group, queue, API or
function, the oldest of the series read together; with no point at all, from the workload's
first seen). Before it the hour is unknown: a load balancer, queue or Container Insights series
newer than the compute has no point before it existed (YEAR-DEMAND). For every other metric
(utilisation, latency) a missing point is "couldn't check", never a zero.

**What the map adds** (``Known``; empty for an old snapshot, which reads exactly as before).
Where AWS gives a resource's creation time (a queue's, an ECS service's, a REST API's), its
series start at the first whole hour after it: CloudWatch continues a same-name predecessor's
series, and those hours are unknown, never zero (DEMAND-RECREATE); a Container Insights count
is known only from its own first point after it (``_known_from``). Where the map shows a load
balancer forwards only to one target group, its own ``RequestCount`` is that group's demand
before the group's first request (DEMAND-TG-SWAP, ``demand_parts``); the calibration never
reads it (``demand_parts(stand_in=False)``).

**Windows.** All end on the last whole hour the stored tier-H series reach (at most ``now``).
The workload is first seen at its first point of any series; a workload whose only series are
zero-traffic counts without a point (never invoked) is seen from the start of their window.
``history_days`` is from first seen to the end. "Recent" is the last ``RECENT_DAYS`` (28).

**Definitions** (design parameters marked *):

- ``req_month``: Σ r over the last 30 days; below 30 days of hours present, the sum scaled to
  30 days (and flagged by ``history`` below 28 days).
- ``rate_*_m``: percentiles of the per-minute demand of tier F (14 days), linear interpolation
  between order statistics (Hyndman-Fan type 7, the numpy default).
- ``rate_mean_h``, ``rate_p99_h``, ``peak_to_mean_h = rate_p99_h / rate_mean_h``: recent hours.
- ``peak_to_mean_m``: max minute rate / mean minute rate.
- ``latency_*_s``: ALB ``TargetResponseTime`` (s), else API Gateway ``IntegrationLatency`` (ms),
  else Lambda ``Duration`` (ms); recent hours. The average is request-weighted; p95, p99 and max
  are the maximum of the hourly values (conservative).
- ``diurnal[24]``, ``weekly[168]`` (Monday 00:00 first) in the time zone ``tz``: mean r per local
  hour (of week) / mean r, over all hours; ``diurnal_amplitude = max - min`` of ``diurnal``;
  ``weekend_ratio``: mean r Saturday and Sunday / mean r Monday to Friday. ``weekly`` needs 7 days.
- ``zero_hour_share``: recent hours with r = 0; ``quiet_hour_share``: r < ``QUIET_SHARE``* (5%)
  of the recent mean.
- ``burst_cv_m``: population standard deviation / mean of the minute rate. ``ramp_5m_p99``: the
  99th percentile of ``max(0, x[i] - x[i-1]) / median(x)`` over consecutive 5-minute totals x.
- ``concurrency_*``: Lambda ``ConcurrentExecutions`` Maximum per hour; else Little's law per
  hour, ``(r_h / 3600) x latency_avg_h`` (AWS: "Concurrency = (average requests per second) *
  (average request duration in seconds)"). ``busy_share = concurrency_mean / concurrency_p99``.
- ``cpu_avg``, ``cpu_p95`` (fleet: mean over the workload's CPU series per hour),
  ``headroom_p95 = 100 - cpu_p95``: recent hours.
- ``cpu_capacity_weighted``: Σ cpu x capacity / Σ capacity over the last 28 days (the mean CPU of
  an instance-hour, which step scaling is emulated at). Set by the profile job from
  ``calibrate.weighted_cpu_for``, the one place the observed capacity is read (S43; #172 review
  I5). ``cpu_weighted_missing`` says why it is ``None``: no CPU series (``cpu``), no capacity
  series (``capacity_history``: group metrics collection off) or no demand series
  (``history``).
- ``floor_util``: needs the capacity simulator (PR 5); ``None`` here.
- ``queue_age_max_s``: max of ``ApproximateAgeOfOldestMessage``; ``queue_depth_p95``: 95th
  percentile of hourly ``ApproximateNumberOfMessagesVisible`` (summed over queues).
- ``bytes_per_req_avg``: ALB Σ ``ProcessedBytes`` / Σ ``RequestCount`` (load balancer level).
- ``conn_lifetime_est_s``: mean concurrent connections / new connections per second (Little's
  law). ALB ``ActiveConnectionCount`` Sum adds a value per minute, so an hour's mean is
  Sum / 60 (assumption, owner T16); new per second is ``NewConnectionCount`` Sum / 3600.
- ``trend_month_pct``: OLS slope of the weekly totals of the last 12 whole weeks, as a share of
  the mean week, per 30 days; needs ``MIN_TREND_WEEKS``* (8) whole weeks.
- ``coverage_share``: recent hours in which demand and fleet CPU (those the workload has) have a
  point.

The observed capacity in service is not read here; it is used only to fit the calibration
(``calibrate.py``, S43).
"""

from __future__ import annotations

import itertools
import math
import statistics
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from cloudoptics.costmap.profile.plan import F_DAYS
from cloudoptics.costmap.profile.series import Key, Series, SeriesKey, parse_key

if TYPE_CHECKING:
    from cloudoptics.costmap.deploy.workloads import Workload

HOUR, MINUTE = 3600, 60
QUIET_SHARE = 0.05  # design parameter (ADR-024 §2.4)
MIN_HISTORY_DAYS = 28
MONTH_DAYS = 30
RECENT_DAYS = 28
H_WINDOW_DAYS = 365
TREND_WEEKS = 12
MIN_TREND_WEEKS = 8  # design parameter

ALB, APIGW, CF = "AWS/ApplicationELB", "AWS/ApiGateway", "AWS/CloudFront"
SQS, LAMBDA, ECS_CI, AGENT = "AWS/SQS", "AWS/Lambda", "ECS/ContainerInsights", "CWAgent"
CPU_NAMESPACES = ("AWS/EC2", "AWS/ECS", "AWS/RDS")

#: ``"<namespace>/<metric>"`` CloudWatch publishes only when non-zero: a missing point is 0.
ZERO_TRAFFIC_METRICS: frozenset[str] = frozenset(
    {
        f"{ALB}/RequestCount",
        f"{ALB}/ActiveConnectionCount",
        f"{ALB}/NewConnectionCount",
        f"{ALB}/ProcessedBytes",
        f"{APIGW}/Count",
        f"{CF}/Requests",
        f"{SQS}/NumberOfMessagesSent",
        f"{SQS}/ApproximateNumberOfMessagesVisible",
        f"{SQS}/ApproximateAgeOfOldestMessage",
        f"{ECS_CI}/RunningTaskCount",
        f"{LAMBDA}/Invocations",
        f"{LAMBDA}/ConcurrentExecutions",
    }
)

Values = list[float | None]


@dataclass(frozen=True)
class StaticFacts:
    vcpu: float | None
    memory_gib: float | None
    platform: str | None
    arch: str | None
    gpu_family: str | None
    nonroot_volumes: int | None
    single_instance: bool | None
    in_asg: bool
    ami_owner: str | None
    idle_timeout_s: int | None
    lb_scheme: str | None
    nlb_present: bool
    apigw_websocket_on_bill: bool
    region: str
    eks_version: str | None
    rds_proxy_attached: bool | None


@dataclass(frozen=True)
class Features:
    req_month: float | None = None
    rate_p50_m: float | None = None
    rate_p95_m: float | None = None
    rate_p99_m: float | None = None
    rate_max_m: float | None = None
    rate_mean_h: float | None = None
    rate_p99_h: float | None = None
    peak_to_mean_h: float | None = None
    peak_to_mean_m: float | None = None
    latency_avg_s: float | None = None
    latency_p95_s: float | None = None
    latency_p99_s: float | None = None
    latency_max_s: float | None = None
    diurnal: tuple[float | None, ...] | None = None
    weekly: tuple[float | None, ...] | None = None
    diurnal_amplitude: float | None = None
    weekend_ratio: float | None = None
    zero_hour_share: float | None = None
    quiet_hour_share: float | None = None
    burst_cv_m: float | None = None
    ramp_5m_p99: float | None = None
    concurrency_mean: float | None = None
    concurrency_p99: float | None = None
    busy_share: float | None = None
    cpu_avg: float | None = None
    cpu_p95: float | None = None
    cpu_capacity_weighted: float | None = None
    #: Why ``cpu_capacity_weighted`` is ``None``: ``cpu``, ``capacity_history`` or ``history``
    #: (#172 review round 2 I-3). ``None`` with no value: a profile from before the field.
    cpu_weighted_missing: str | None = None
    #: Why the profile job fitted no calibration, where it is not short traffic (CALIB-REASON,
    #: ``calibrate.calibration_with_reason``): ``container_insights_off``,
    #: ``container_insights_new`` or ``capacity_history``. ``None``: fitted, refused for short
    #: traffic or an unknown size, or a profile from before the field.
    calibration_missing: str | None = None
    headroom_p95: float | None = None
    floor_util: float | None = None
    queue_age_max_s: float | None = None
    queue_depth_p95: float | None = None
    bytes_per_req_avg: float | None = None
    conn_lifetime_est_s: float | None = None
    trend_month_pct: float | None = None
    history_days: int = 0
    coverage_share: float = 0.0
    couldnt_check: tuple[str, ...] = ()
    tier_dates: dict[str, str] = field(default_factory=dict)


def zone(busiest_tz: str | None) -> str:
    """The time zone of the busiest-time answer (ADR-024 §2.4), else UTC."""
    if busiest_tz:
        try:
            ZoneInfo(busiest_tz)
        except (ZoneInfoNotFoundError, ValueError):
            return "UTC"
        return busiest_tz
    return "UTC"


def percentile(values: Sequence[float], q: float) -> float | None:
    """Linear interpolation between order statistics (type 7); ``None`` when empty."""
    if not values:
        return None
    xs = sorted(values)
    pos = (len(xs) - 1) * q / 100
    lo = math.floor(pos)
    hi = min(lo + 1, len(xs) - 1)
    return xs[lo] + (xs[hi] - xs[lo]) * (pos - lo)


def _ratio(a: float | None, b: float | None) -> float | None:
    if a is None or b is None or b == 0:
        return None
    return a / b


def _mean(values: Sequence[float]) -> float | None:
    return sum(values) / len(values) if values else None


def _present(values: Values) -> list[float]:
    return [v for v in values if v is not None]


def _counts(key: Key) -> bool:
    return f"{key.namespace}/{key.metric}" in ZERO_TRAFFIC_METRICS


@dataclass(frozen=True)
class Parsed:
    key: Key
    series: Series
    #: A count's resource is known to exist from here (``exists_from``, or its creation time
    #: from the map); ``None`` for a metric that is not a count, or when nothing shows it.
    known_from: datetime | None = None
    #: A load balancer's ``RequestCount`` the map shows goes to one target group only
    #: (``Known.sole``): that group's ``TargetGroup`` dimension.
    sole: str | None = None
    #: The series counts only before this hour: a load balancer standing in for its one target
    #: group before the group's first request (``demand_parts``).
    until: datetime | None = None

    @property
    def zero_traffic(self) -> bool:
        return _counts(self.key)


@dataclass(frozen=True)
class Known:
    """What the map adds to the stored series (ADR-024 §2.4). Empty, as for a snapshot from
    before it or a caller without the map, every rule reads as before.

    ``born``: a series' metric key to the time its own resource was created, where AWS gives
    one (``plan.born_of``: an SQS queue's ``CreatedTimestamp``, an ECS service's ``createdAt``,
    a REST API's ``createdDate``; Lambda gives none). "CloudWatch treats each unique combination
    of dimensions as a separate metric", so a queue, service or API deleted and made again
    under the same name continues the old one's series: its hours before the first whole hour
    after the creation are unknown, never zero and never the old one's (DEMAND-RECREATE).

    ``sole``: a load balancer's ``LoadBalancer`` dimension to the ``TargetGroup`` dimension of
    the one target group its listeners and rules forward to, as the map shows them in full
    (``plan.sole_groups``, DEMAND-TG-SWAP)."""

    born: Mapping[str, datetime] = field(default_factory=dict)
    sole: Mapping[str, str] = field(default_factory=dict)


NOTHING = Known()


def _of_resource(count: Key, other: Key) -> bool:
    """``other`` is a series of ``count``'s resource or of a part of it: the same account,
    Region and namespace, and every dimension of the count with the same value. A target
    group's series carry its load balancer's dimension too, so they show the load balancer
    existed; the load balancer's own series do not show that a target group did (it can be
    newer). Another namespace is another resource (``AWS/ECS`` CPU is read before Container
    Insights is on).

    A count with no dimensions names no resource, so only its own series shows when it began."""
    if not count.dimensions:
        return other == count
    return (other.account_id, other.region, other.namespace) == (
        count.account_id,
        count.region,
        count.namespace,
    ) and all(other.dimensions.get(d) == v for d, v in count.dimensions.items())


def exists_from(count: Key, firsts: Sequence[tuple[Key, datetime]]) -> datetime | None:
    """The first point of any stored series of ``count``'s resource (``firsts``: each stored
    series' key and first point, at any period), or ``None``.

    A count has no point while nothing flows, so its own first point is the first request, not
    the resource's start. Other series of the same resource are reported whether or not
    anything flows: an ALB's ``ConsumedLCUs`` ("Reporting criteria: Always reported"), a target
    group's ``HealthyHostCount`` ("Reported if there are registered targets"), an SQS queue's
    depth and age ("Reported if the queue is active"). Where the resource has none (API
    Gateway, CloudFront and Lambda report only on requests; Container Insights has no point
    before it is on), this is the count's own first point (YEAR-DEMAND review round 1 S2;
    ADR-024 §2.4)."""
    seen = [t for key, t in firsts if _of_resource(count, key)]
    return min(seen) if seen else None


def _whole_hour_after(at: datetime) -> datetime:
    """The first whole hour at or after ``at`` (as the plan's reads start, ``plan._Builder``)."""
    floor = _floor(at, HOUR)
    return floor if floor == at.astimezone(UTC) else floor + timedelta(seconds=HOUR)


def _known_from(key: Key, cut: datetime | None, seen: datetime | None) -> datetime | None:
    """When a count is known to exist: from its resource's creation (``cut``, the first whole
    hour after it) where the map has it, else from the first point of its resource's series
    (``seen``, ``exists_from``). A Container Insights count is known only from the later of the
    two: "Metrics do not appear before Container Insights has been set up completely"
    (CloudWatch User Guide, Amazon ECS Container Insights metrics, read 1 Jan 2027), and it is
    turned on for the cluster, not with the service, so a service's creation says nothing of
    it. Before its first point its hours are unknown, never zero tasks (review round 1 E1)."""
    if cut is None:
        return seen
    if key.namespace == ECS_CI:
        return None if seen is None else max(cut, seen)
    return cut


def _since(s: Series, cut: datetime) -> Series:
    """``s`` from ``cut`` on; a series that ends before ``cut`` keeps no point (and its end)."""
    if cut <= s.start:
        return s
    skip = math.ceil((cut - s.start).total_seconds() / s.period_s)
    if skip >= len(s.values):
        return Series(s.end, s.period_s, ())
    return Series(s.start + timedelta(seconds=skip * s.period_s), s.period_s, s.values[skip:])


def parsed(
    series: Mapping[SeriesKey, Series], period: int, known: Known | None = None
) -> list[Parsed]:
    """The stored series of ``period``, each count with the hour its resource is known from
    (over the stored series of every period: a minute series' resource is known from its
    hourly series too).

    With ``known`` (``Known``): a series whose resource's creation time the map has starts at
    the first whole hour after it, and a count of it is known from there (DEMAND-RECREATE),
    except a Container Insights count (``_known_from``); a load balancer's ``RequestCount``
    carries the one target group the map shows it serves."""
    known = known or NOTHING
    cuts = {k: _whole_hour_after(t) for k, t in known.born.items()}
    kept = {sk: _since(s, cuts[sk[0]]) if sk[0] in cuts else s for sk, s in series.items()}
    keys = {k: parse_key(k) for k, _ in kept}
    firsts = [(keys[k], t) for (k, _), s in kept.items() if (t := _first_point(s)) is not None]
    out = []
    for (k, p), s in sorted(kept.items(), key=lambda kv: kv[0]):
        if p != period:
            continue
        key = keys[k]
        since = None
        if _counts(key):
            since = _known_from(key, cuts.get(k), exists_from(key, firsts))
        sole = None
        if key.namespace == ALB and key.metric == "RequestCount" and not _has_tg(key):
            sole = known.sole.get(key.dimensions.get("LoadBalancer", ""))
        out.append(Parsed(key, s, since, sole))
    return out


def pick(
    items: Sequence[Parsed],
    namespace: str,
    metric: str,
    stats: Sequence[str],
    where: Callable[[Key], bool] = lambda _: True,
) -> list[Parsed]:
    return [
        p
        for p in items
        if p.key.namespace == namespace
        and p.key.metric == metric
        and p.key.stat in stats
        and where(p.key)
    ]


@dataclass(frozen=True)
class Frame:
    """The hourly window of a workload: ``start`` (first seen, at most 365 days back) to ``end``
    (exclusive), in the time zone ``tz``."""

    start: datetime
    end: datetime
    first_seen: datetime
    tz: ZoneInfo

    @property
    def hours(self) -> int:
        return int((self.end - self.start).total_seconds() // HOUR)

    def at(self, i: int, period: int = HOUR) -> datetime:
        return self.start + timedelta(seconds=i * period)

    def recent(self, days: int = RECENT_DAYS) -> int:
        """Index of the first hour of the last ``days`` days."""
        return max(self.hours - days * 24, 0)


def _floor(at: datetime, period: int) -> datetime:
    at = at.astimezone(UTC)
    epoch = int(at.timestamp())
    return datetime.fromtimestamp(epoch - epoch % period, UTC)


def _first_point(s: Series) -> datetime | None:
    for i, v in enumerate(s.values):
        if v is not None:
            return s.start + timedelta(seconds=i * s.period_s)
    return None


def frame(
    series: Mapping[SeriesKey, Series], *, now: datetime, tz: str, known: Known | None = None
) -> Frame | None:
    hourly = parsed(series, HOUR, known)
    if not hourly:
        return None
    end = min(_floor(now, HOUR), max(p.series.end for p in hourly))
    seen = [t for p in hourly if (t := _first_point(p.series)) is not None]
    if not seen:
        quiet = [p.series.start for p in hourly if p.zero_traffic]
        if not quiet:
            return None
        seen = [min(quiet)]
    first = _floor(min(seen), HOUR)
    if first >= end:
        return None
    start = max(first, end - timedelta(days=H_WINDOW_DAYS))
    return Frame(start, end, first, ZoneInfo(zone(tz)))


def on_grid(p: Parsed, start: datetime, n: int, period: int, first_seen: datetime) -> Values:
    """The series' points on ``n`` periods from ``start``; zero-traffic gaps inside the series'
    window, from first seen, are 0. A stand-in (``Parsed.until``) has nothing from its end."""
    s = p.series
    out: Values = []
    zero_from = max(first_seen, s.start)
    for i in range(n):
        t = start + timedelta(seconds=i * period)
        if p.until is not None and t >= p.until:
            out.append(None)
            continue
        j = int((t - s.start).total_seconds() // period)
        v = s.values[j] if 0 <= j < len(s.values) else None
        if v is None and p.zero_traffic and zero_from <= t < s.end:
            v = 0.0
        out.append(v)
    return out


def combine(columns: Sequence[Values], how: Callable[[list[float]], float]) -> Values:
    if not columns:
        return []
    out: Values = []
    for row in zip(*columns, strict=True):
        present = [v for v in row if v is not None]
        out.append(how(present) if present else None)
    return out


def first_hour(items: Sequence[Parsed]) -> datetime | None:
    """The hour the counts among ``items`` are known from: the earliest ``known_from`` of them
    (an older and a newer target group: the older one's), on the hour; ``None`` when no count
    among them is known. Only counts: a missing point of any other metric is never a zero.

    No collector stores when a load balancer, target group or function was created, so a series
    is read a year back and stored from the read's start, with no point before the resource
    existed (``cw_reader.read_call``); a queue's, ECS service's or REST API's creation time,
    where the map has it, is its count's ``known_from`` (``parsed``). A count's hours before it
    are unknown, never zero (ADR-024 §2.4, §4.5.1; #261 review S2, YEAR-DEMAND). The one rule
    every reader of a count shares: ``hourly`` (the profile's features and calibration, judge
    (c)'s window), the minutes (``_minutes``), the report's demand series (``demand``) and the
    back-test's year (``deploy_jobs.year_demand``)."""
    seen = [p.known_from for p in items if p.zero_traffic and p.known_from is not None]
    return _floor(min(seen), HOUR) if seen else None


def hourly(items: Sequence[Parsed], f: Frame, how: Callable[[list[float]], float] = sum) -> Values:
    """``items`` on ``f``'s hours, combined by ``how``. A zero-traffic count's gap is 0 only
    from the hour its resource is known to exist (``first_hour``): a quiet hour, since
    CloudWatch reports no count while nothing flows. Before it the hour is unknown (``None``),
    so a load balancer, queue or Container Insights series newer than the workload's first seen
    never reads as months of zero. With no point at all, from the workload's first seen (a door
    with no request in the whole read and nothing else of it stored, a function never
    invoked), except a Container Insights count (``_zero_from``)."""
    since = f.first_seen
    if (first := first_hour(items)) is not None:
        since = max(since, first)
    return combine(
        [on_grid(p, f.start, f.hours, HOUR, _zero_from(p, since, f.end)) for p in items], how
    )


def _zero_from(p: Parsed, since: datetime, end: datetime) -> datetime:
    """Where ``p``'s gaps read zero (``hourly``): from ``since``; a Container Insights count
    with no point of its own never (``end``). It is known only from its own first point
    (``_known_from``): "Metrics do not appear before Container Insights has been set up
    completely" (CloudWatch User Guide, read 1 Jan 2027), so a series read with no point is
    unknown, never zero running tasks (review round 1 E1; a line fitted on such zeros had
    a = b = 0)."""
    if p.key.namespace == ECS_CI and p.known_from is None:
        return end
    return since


def _has_tg(key: Key) -> bool:
    return "TargetGroup" in key.dimensions


def _first_request(p: Parsed) -> datetime | None:
    """The start of the series' first period with a request (a point above zero), or ``None``."""
    s = p.series
    for i, v in enumerate(s.values):
        if v is not None and v > 0:
            return s.start + timedelta(seconds=i * s.period_s)
    return None


def _stand_ins(items: Sequence[Parsed], groups: Sequence[Parsed]) -> list[Parsed]:
    """DEMAND-TG-SWAP: a load balancer's own ``RequestCount`` for the periods before its one
    target group's first request (``until``). Only where the map shows it forwards to that
    group alone (``Parsed.sole``) and the group is the only one of its groups read; two groups,
    a group the map doesn't name, or a layout not read in full stay unknown. ALB
    ``RequestCount`` is "only incremented for requests where the load balancer node was able to
    choose a target", at the ``LoadBalancer`` and the ``LoadBalancer, TargetGroup`` dimensions
    (ALB CloudWatch metrics, read 1 Jan 2027), so then the two count the same requests.

    It ends at the group's first request, not where the group is known to exist: a group's
    ``HealthyHostCount`` is "Reported if there are registered targets", so a blue/green group
    exists from its registration, and until the listener switches to it the load balancer's
    requests are the old group's, the same app's. The group's quiet periods from its
    registration to its first request read zero and add nothing (review round 1 T1)."""
    out: list[Parsed] = []
    for lb in pick(items, ALB, "RequestCount", ("Sum",), lambda k: not _has_tg(k)):
        mine = [g for g in groups if _of_resource(lb.key, g.key)]
        if lb.sole is None or len(mine) != 1:
            continue
        [group] = mine
        until = _first_request(group)
        if group.key.dimensions.get("TargetGroup") != lb.sole or until is None:
            continue
        out.append(replace(lb, until=until))
    return out


def demand_parts(items: Sequence[Parsed], *, stand_in: bool = True) -> list[Parsed]:
    """The demand series r(t): the front-door count, else SQS messages sent, else invocations.
    A target group's count comes with its load balancer's before the group's first request
    where the map shows the load balancer serves only that group (``_stand_ins``).

    ``stand_in=False`` for the calibration (review round 1 T2): the map shows today's layout
    only, so the load balancer's requests before the group's can hold another app's group it
    served then. Too many requests make the features and the back-test's year busier, which
    makes a move look dearer (the conservative side), but they make the CPU per request too low
    (the unsafe side for sizing), so the line is fitted on the group's own hours only."""
    groups = pick(items, ALB, "RequestCount", ("Sum",), _has_tg)
    if groups:
        return groups + (_stand_ins(items, groups) if stand_in else [])
    for found in (
        pick(items, ALB, "RequestCount", ("Sum",), lambda k: not _has_tg(k)),
        pick(items, APIGW, "Count", ("Sum", "SampleCount")),
        pick(items, CF, "Requests", ("Sum",)),
        pick(items, SQS, "NumberOfMessagesSent", ("Sum",)),
        pick(items, LAMBDA, "Invocations", ("Sum",)),
    ):
        if found:
            return found
    return []


def demand(
    workload: Workload | None,
    series: Mapping[SeriesKey, Series],
    *,
    period: int = HOUR,
    now: datetime | None = None,
    known: Known | None = None,
) -> Series | None:
    """Hourly (or, with ``period=60``, per-minute) demand of the workload, on one grid.

    The series starts where the demand's resource is known to exist (``first_hour``: its
    first point, or an earlier point of the load balancer's, target group's or queue's other
    series), not where the workload is: a front door newer than the compute (a load balancer or
    target group added or replaced) has no point before it existed, and those hours are
    unknown, not zero traffic (ADR-024 §4.5.1; PR #261 review S2). Zero-traffic gaps are 0
    only from there on. With no point at all, the workload's first seen stands (a door with no
    request in the whole read and nothing else of it stored). Only the report job calls this
    (``deploy_jobs``); the profile's own features read ``hourly`` on the workload's frame, with
    the same rule (YEAR-DEMAND)."""
    del workload  # the series are already the workload's own (``queries_for([w])``)
    f = frame(series, now=now or datetime.now(UTC), tz="UTC", known=known)
    parts = demand_parts(parsed(series, period, known))
    if f is None or not parts:
        return None
    first = first_hour(parts)
    if first is None:
        first = f.first_seen
    if period == HOUR:
        own = Frame(max(f.start, first), f.end, first, f.tz)
        if own.start >= own.end:
            return None
        return Series(own.start, HOUR, tuple(hourly(parts, own)))
    start = min(p.series.start for p in parts)
    n = int((max(p.series.end for p in parts) - start).total_seconds() // period)
    cols = [on_grid(p, start, n, period, first) for p in parts]
    return Series(start, period, tuple(combine(cols, sum)))


def cpu_parts(items: Sequence[Parsed]) -> list[Parsed]:
    return [p for ns in CPU_NAMESPACES for p in pick(items, ns, "CPUUtilization", ("Average",))]


def fleet_cpu(items: Sequence[Parsed], f: Frame) -> Values:
    return hourly(cpu_parts(items), f, how=statistics.fmean)


def _local(at: datetime, tz: ZoneInfo) -> datetime:
    return at.astimezone(tz)


def _shape(r: Values, f: Frame) -> dict[str, object]:
    present = _present(r)
    mean = _mean(present)
    if not mean:
        return {}
    by_hour: dict[int, list[float]] = {}
    by_week: dict[int, list[float]] = {}
    weekend: list[float] = []
    weekday: list[float] = []
    for i, v in enumerate(r):
        if v is None:
            continue
        local = _local(f.at(i), f.tz)
        by_hour.setdefault(local.hour, []).append(v)
        by_week.setdefault(local.weekday() * 24 + local.hour, []).append(v)
        (weekend if local.weekday() >= 5 else weekday).append(v)

    def norm(xs: list[float] | None) -> float | None:
        return None if not xs else (sum(xs) / len(xs)) / mean

    diurnal = tuple(norm(by_hour.get(h)) for h in range(24))
    shown = [d for d in diurnal if d is not None]
    days = (f.end - f.first_seen).total_seconds() / 86400
    return {
        "diurnal": diurnal,
        "diurnal_amplitude": max(shown) - min(shown) if shown else None,
        "weekly": tuple(norm(by_week.get(h)) for h in range(168)) if days >= 7 else None,
        "weekend_ratio": _ratio(_mean(weekend), _mean(weekday)),
    }


def _latency(items: Sequence[Parsed], f: Frame, r: Values) -> dict[str, float | None]:
    lo = f.recent()
    for namespace, metric, scale, stats in (
        (ALB, "TargetResponseTime", 1.0, ("Average", "p95", "p99", "Maximum")),
        (APIGW, "IntegrationLatency", 1000.0, ("Average", "p95", "p99", "Maximum")),
        (LAMBDA, "Duration", 1000.0, ("Average", "p95", "p99", "Maximum")),
    ):
        found = {
            stat: hourly(pick(items, namespace, metric, (stat,)), f, how=max)[lo:] for stat in stats
        }
        if not any(_present(v) for v in found.values()):
            continue
        out: dict[str, float | None] = {}
        avg = found["Average"] if found["Average"] else []
        pairs = [
            (a, w)
            for a, w in zip(avg, r[lo:] if r else [None] * len(avg), strict=False)
            if a is not None
        ]
        weight = sum(w for _, w in pairs if w)
        if pairs and weight:
            out["latency_avg_s"] = sum(a * (w or 0.0) for a, w in pairs) / weight / scale
        elif pairs:
            out["latency_avg_s"] = sum(a for a, _ in pairs) / len(pairs) / scale
        for stat, name in (("p95", "latency_p95_s"), ("p99", "latency_p99_s")):
            got = _present(found[stat])
            out[name] = max(got) / scale if got else None
        top = _present(found["Maximum"])
        out["latency_max_s"] = max(top) / scale if top else None
        return out
    return {}


def _concurrency(items: Sequence[Parsed], f: Frame, r: Values) -> Values:
    lam = pick(items, LAMBDA, "ConcurrentExecutions", ("Maximum",))
    if lam:
        return hourly(lam, f, how=max)
    for namespace, metric, scale in (
        (ALB, "TargetResponseTime", 1.0),
        (APIGW, "IntegrationLatency", 1000.0),
        (LAMBDA, "Duration", 1000.0),
    ):
        lat = pick(items, namespace, metric, ("Average",))
        if lat:
            avg = hourly(lat, f, how=max)
            out: Values = []
            for rate, latency in zip(r, avg, strict=True):
                if rate is None:
                    out.append(None)
                elif rate == 0:
                    out.append(0.0)
                else:
                    out.append(None if latency is None else rate / HOUR * latency / scale)
            return out
    return []


def _minutes(items_m: Sequence[Parsed], f: Frame) -> tuple[Values, str | None]:
    """Tier F's minutes, at most ``F_DAYS`` back from the frame's end and never past it: the
    store keeps minutes read after the profile's ``now`` (a later run, or the store's 15 days),
    and they must not enter a profile worked out as of an earlier time (a stored-only rewrite).

    Minutes before their own resource is known to exist (``first_hour`` of these minute
    series) are unknown, not zero (YEAR-DEMAND). ``parsed`` takes that from every stored series
    of the resource, hourly ones included: the minutes are kept only 15 days, so their own first
    point is where the store begins, not where the door does. It is the minutes' own resource
    (the load balancer's; a target group has no per-minute read, ``plan._alb``), not the hourly
    demand's, which can be a newer target group (review round 1 S1)."""
    parts = demand_parts(items_m)
    if not parts:
        return [], None
    end = min(max(p.series.end for p in parts), f.end)
    start = max(min(p.series.start for p in parts), end - timedelta(days=F_DAYS))
    if start >= end:
        return [], None
    n = int((end - start).total_seconds() // MINUTE)
    first = first_hour(parts)
    since = f.first_seen if first is None else max(f.first_seen, first)
    cols = [on_grid(p, start, n, MINUTE, since) for p in parts]
    return combine(cols, sum), (end - timedelta(seconds=MINUTE)).date().isoformat()


def _minute_features(m: Values) -> dict[str, float | None]:
    xs = _present(m)
    mean = _mean(xs)
    if not xs or mean is None:
        return {}
    buckets: list[float] = []
    for i in range(0, len(m) - 4, 5):
        chunk = m[i : i + 5]
        if all(v is not None for v in chunk):
            buckets.append(sum(v for v in chunk if v is not None))
    med = statistics.median(buckets) if buckets else 0.0
    ramps = [max(0.0, b - a) / med for a, b in itertools.pairwise(buckets)] if med else []
    return {
        "rate_p50_m": percentile(xs, 50),
        "rate_p95_m": percentile(xs, 95),
        "rate_p99_m": percentile(xs, 99),
        "rate_max_m": max(xs),
        "peak_to_mean_m": _ratio(max(xs), mean),
        "burst_cv_m": _ratio(statistics.pstdev(xs), mean),
        "ramp_5m_p99": percentile(ramps, 99) if ramps else None,
    }


def _trend(r: Values) -> float | None:
    weeks: list[float] = []
    for w in range(TREND_WEEKS):
        hi = len(r) - w * 168
        lo = hi - 168
        if lo < 0:
            break
        chunk = r[lo:hi]
        if any(v is None for v in chunk):
            break
        weeks.append(sum(v for v in chunk if v is not None))
    if len(weeks) < MIN_TREND_WEEKS:
        return None
    weeks.reverse()
    xs = list(range(len(weeks)))
    mx, my = statistics.fmean(xs), statistics.fmean(weeks)
    if my == 0:
        return None
    slope = sum((x - mx) * (y - my) for x, y in zip(xs, weeks, strict=True)) / sum(
        (x - mx) ** 2 for x in xs
    )
    return slope * (MONTH_DAYS / 7) / my * 100


def _date(at: datetime) -> str:
    return at.date().isoformat()


def compute(
    workload: Workload,
    series: Mapping[SeriesKey, Series],
    static: StaticFacts,
    *,
    now: datetime,
    tz: str,
    known: Known | None = None,
) -> Features:
    """The §2.4 features of one workload from its own stored series (and what the map adds to
    them, ``Known``)."""
    del static  # joined by the job into the evidence pack; no feature depends on it yet
    f = frame(series, now=now, tz=tz, known=known)
    if f is None:
        return Features(couldnt_check=("history",))
    items = parsed(series, HOUR, known)
    lo = f.recent()
    month_lo = max(f.hours - MONTH_DAYS * 24, 0)
    r_parts = demand_parts(items)
    r = hourly(r_parts, f) if r_parts else []
    out: dict[str, object] = {}
    couldnt: set[str] = set()
    history = int((f.end - f.first_seen).total_seconds() // 86400)
    if history < MIN_HISTORY_DAYS:
        couldnt.add("history")

    if r:
        month = _present(r[month_lo:])
        if month:
            total = sum(month)
            hours = MONTH_DAYS * 24
            out["req_month"] = total if len(month) >= hours else total * hours / len(month)
        recent = _present(r[lo:])
        mean = _mean(recent)
        out["rate_mean_h"] = mean
        out["rate_p99_h"] = percentile(recent, 99)
        out["peak_to_mean_h"] = _ratio(out["rate_p99_h"], mean)  # type: ignore[arg-type]
        if recent:
            out["zero_hour_share"] = sum(1 for v in recent if v == 0) / len(recent)
            if mean:
                quiet = sum(1 for v in recent if v < QUIET_SHARE * mean)
                out["quiet_hour_share"] = quiet / len(recent)
        out.update(_shape(r, f))
        out["trend_month_pct"] = _trend(r)

    latency = _latency(items, f, r)
    out.update(latency)
    front = r_parts and r_parts[0].key.namespace in (ALB, APIGW)
    if front and not latency and any(_present(r[lo:])):
        couldnt.add("latency")

    conc = _present(_concurrency(items, f, r)[lo:])
    if conc:
        out["concurrency_mean"] = _mean(conc)
        out["concurrency_p99"] = percentile(conc, 99)
        out["busy_share"] = _ratio(out["concurrency_mean"], out["concurrency_p99"])  # type: ignore[arg-type]

    cpu_items = cpu_parts(items)
    cpu = fleet_cpu(items, f) if cpu_items else []
    if cpu_items:
        got = _present(cpu[lo:])
        if got:
            out["cpu_avg"] = _mean(got)
            p95 = percentile(got, 95)
            out["cpu_p95"] = p95
            out["headroom_p95"] = None if p95 is None else 100 - p95
        else:
            couldnt.add("cpu")
    if workload.kind in ("asg", "ec2_set") and not pick(
        items, AGENT, "mem_used_percent", ("Average",)
    ):
        couldnt.add("memory")

    age = _present(
        hourly(pick(items, SQS, "ApproximateAgeOfOldestMessage", ("Maximum",)), f, max)[lo:]
    )
    if age:
        out["queue_age_max_s"] = max(age)
    depth = pick(items, SQS, "ApproximateNumberOfMessagesVisible", ("Maximum",))
    if depth:
        out["queue_depth_p95"] = percentile(_present(hourly(depth, f)[lo:]), 95)

    lb = lambda k: not _has_tg(k)  # noqa: E731 - a short filter
    req_lb = hourly(pick(items, ALB, "RequestCount", ("Sum",), lb), f)[lo:]
    sent = hourly(pick(items, ALB, "ProcessedBytes", ("Sum",), lb), f)[lo:]
    both = [(b, q) for b, q in zip(sent, req_lb, strict=False) if b is not None and q is not None]
    if both:
        out["bytes_per_req_avg"] = _ratio(sum(b for b, _ in both), sum(q for _, q in both))
    active = hourly(pick(items, ALB, "ActiveConnectionCount", ("Sum",), lb), f)[lo:]
    new = hourly(pick(items, ALB, "NewConnectionCount", ("Sum",), lb), f)[lo:]
    conns = [(a, n) for a, n in zip(active, new, strict=False) if a is not None and n is not None]
    if conns:
        out["conn_lifetime_est_s"] = _ratio(
            sum(a / 60 for a, _ in conns), sum(n / HOUR for _, n in conns)
        )

    minutes, f_date = _minutes(parsed(series, MINUTE, known), f)
    if minutes:
        out.update(_minute_features(minutes))
    elif r_parts:
        couldnt.add("minute_rates")

    needed = [col for col in (r, cpu) if col]
    window = f.hours - lo
    if needed and window:
        full = sum(1 for i in range(lo, f.hours) if all(col[i] is not None for col in needed))
        coverage = full / window
    else:
        coverage = 1.0 if window else 0.0
    tier_dates = {"H": _date(f.end - timedelta(hours=1))}
    if f_date:
        tier_dates["F"] = f_date
    return Features(
        **out,  # type: ignore[arg-type]
        history_days=history,
        coverage_share=coverage,
        couldnt_check=tuple(sorted(couldnt)),
        tier_dates=tier_dates,
    )
