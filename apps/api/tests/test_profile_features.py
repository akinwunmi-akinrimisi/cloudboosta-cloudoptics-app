"""Workload features and the CPU-per-request calibration (ADR-024 §2.4-2.5, plan Task 7).

The fixtures in ``tests/fixtures/profile`` describe hand-made series with hand-computed expected
features (their ``working`` lines); see its README.
"""

from __future__ import annotations

import ast
import json
import random
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from cloudoptics.costmap.deploy.workloads import Workload
from cloudoptics.costmap.profile import calibrate as cal
from cloudoptics.costmap.profile.calibrate import MIN_POINTS, Calibration, calibrate
from cloudoptics.costmap.profile.features import (
    MIN_HISTORY_DAYS,
    QUIET_SHARE,
    ZERO_TRAFFIC_METRICS,
    Parsed,
    StaticFacts,
    compute,
    demand,
    demand_parts,
    exists_from,
    first_hour,
    parsed,
    zone,
)
from cloudoptics.costmap.profile.series import Series, SeriesKey, parse_key

FIXTURES = Path(__file__).parent / "fixtures" / "profile"
COSTMAP = Path(__file__).parents[1] / "src" / "cloudoptics" / "costmap"
A, R = "111122223333", "eu-west-2"
NOW = datetime(2026, 12, 21, 0, 30, tzinfo=UTC)
END = datetime(2026, 12, 21, tzinfo=UTC)
STATIC = StaticFacts(
    vcpu=2.0,
    memory_gib=8.0,
    platform="Linux/UNIX",
    arch="x86_64",
    gpu_family=None,
    nonroot_volumes=0,
    single_instance=False,
    in_asg=True,
    ami_owner=None,
    idle_timeout_s=60,
    lb_scheme="internet-facing",
    nlb_present=False,
    apigw_websocket_on_bill=False,
    region=R,
    eks_version=None,
    rds_proxy_attached=None,
)


def _workload(kind: str) -> Workload:
    return Workload(
        workload_id="w-0123456789abcdef",
        group_id=uuid.UUID("0190a000-0000-7000-8000-000000000001"),
        kind=kind,  # type: ignore[arg-type]
        primary_node=f"{A}:{R}:x",
        node_ids=(f"{A}:{R}:x",),
        front_door_ids=(),
        data_store_ids=(),
        region=R,
        month_cost_usd=Decimal("10"),
        month_list_usd=None,
    )


def _at(text: str) -> datetime:
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


def _build(spec: dict[str, Any]) -> Series:
    start, period = _at(spec["start"]), int(spec["period"])
    points = {int(k): v for k, v in spec.get("points", {}).items()}
    values: list[float | None] = []
    for i in range(int(spec["length"])):
        at = start + timedelta(seconds=i * period)
        value = spec["default"]
        for rule in spec["rules"]:
            if at.weekday() in rule["weekdays"] and at.hour in rule["hours"]:
                value = rule["value"]
        value = points.get(i, value)
        values.append(None if value is None else float(value))
    return Series(start, period, tuple(values))


def _fixture(name: str) -> tuple[dict[str, Any], dict[SeriesKey, Series]]:
    data = json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))
    series = {(s["key"], int(s["period"])): _build(s) for s in data["series"]}
    return data, series


def _key(namespace: str, metric: str, dims: str, stat: str) -> str:
    return f"{A}|{R}|{namespace}|{metric}|{dims}|{stat}"


def _approx(value: Any) -> Any:
    return value if value is None else pytest.approx(value, rel=1e-9, abs=1e-12)


@pytest.mark.parametrize("name", ["diurnal_web", "spiky_worker"])
def test_features_match_fixtures(name: str) -> None:
    data, series = _fixture(name)
    got = compute(
        _workload(data["workload"]["kind"]), series, STATIC, now=_at(data["now"]), tz=data["tz"]
    )
    expected = dict(data["expected"])
    for special in ("diurnal_busy", "diurnal_other", "weekly_busy", "weekly_other"):
        expected.pop(special, None)
    for name_, value in expected.items():
        actual = getattr(got, name_)
        if name_ == "couldnt_check":
            assert list(actual) == value, name_
        elif name_ in ("tier_dates", "history_days"):
            assert actual == value, name_
        else:
            assert actual == _approx(value), name_
    assert got.diurnal is not None and got.weekly is not None
    assert len(got.diurnal) == 24 and len(got.weekly) == 168
    if name == "diurnal_web":
        busy, other = data["expected"]["diurnal_busy"], data["expected"]["diurnal_other"]
        assert got.diurnal == tuple(_approx(busy if 9 <= h <= 16 else other) for h in range(24))
        wbusy, wother = data["expected"]["weekly_busy"], data["expected"]["weekly_other"]
        # Monday 00:00 first.
        assert got.weekly == tuple(
            _approx(wbusy if h // 24 < 5 and 9 <= h % 24 <= 16 else wother) for h in range(168)
        )
    else:
        assert got.diurnal == tuple(_approx(24.0 if h == 2 else 0.0) for h in range(24))
        assert got.weekly == tuple(_approx(24.0 if h % 24 == 2 else 0.0) for h in range(168))


def _hours(n: int, value: float | None, end: datetime = END) -> Series:
    return Series(end - timedelta(hours=n), 3600, tuple(value for _ in range(n)))


def test_features_zero_traffic_are_none() -> None:
    """A Lambda function never invoked: zero requests, and no ratio of zeros."""
    inv = _key("AWS/Lambda", "Invocations", "FunctionName=idle", "Sum")
    conc = _key("AWS/Lambda", "ConcurrentExecutions", "FunctionName=idle", "Maximum")
    dur = _key("AWS/Lambda", "Duration", "FunctionName=idle", "Average")
    series = {
        (inv, 3600): _hours(30 * 24, None),
        (conc, 3600): _hours(30 * 24, None),
        (dur, 3600): _hours(30 * 24, None),
        (inv, 60): Series(END - timedelta(days=14), 60, (None,) * (14 * 1440)),
    }
    got = compute(_workload("lambda_fn"), series, STATIC, now=NOW, tz="UTC")
    assert got.req_month == 0
    assert got.zero_hour_share == 1.0
    assert got.busy_share is None and got.peak_to_mean_h is None
    assert got.quiet_hour_share is None and got.weekend_ratio is None and got.diurnal is None
    assert got.peak_to_mean_m is None and got.burst_cv_m is None
    assert got.concurrency_mean == 0 and got.concurrency_p99 == 0
    assert got.latency_avg_s is None
    zeros = [0.0] * (28 * 24)
    assert calibrate(zeros, [1.0] * len(zeros), 2.0, zeros) is None


def test_missing_utilisation_is_couldnt_check() -> None:
    """CPU points missing while the instances run: couldn't check, never 0. Missing ALB
    request points are zero traffic."""
    req = _key("AWS/ApplicationELB", "RequestCount", "LoadBalancer=app/a/1", "Sum")
    cpu = _key("AWS/EC2", "CPUUtilization", "InstanceId=i-1", "Average")
    values: list[float | None] = [None if i % 2 else 50.0 for i in range(28 * 24)]
    series = {
        (req, 3600): Series(END - timedelta(days=28), 3600, tuple(values)),
        (cpu, 3600): _hours(28 * 24, None),
    }
    got = compute(_workload("ec2_set"), series, STATIC, now=NOW, tz="UTC")
    assert got.cpu_avg is None and got.cpu_p95 is None and got.headroom_p95 is None
    assert "cpu" in got.couldnt_check
    assert got.rate_mean_h == 25.0  # the missing request points are zeros
    assert got.zero_hour_share == 0.5
    assert got.coverage_share == 0.0  # no hour has CPU


def test_three_days_history_flags_not_enough() -> None:
    req = _key("AWS/ApplicationELB", "RequestCount", "LoadBalancer=app/a/1", "Sum")
    series = {(req, 3600): _hours(3 * 24, 10.0)}
    got = compute(_workload("ecs_service"), series, STATIC, now=NOW, tz="UTC")
    assert got.history_days == 3 < MIN_HISTORY_DAYS
    assert "history" in got.couldnt_check
    assert got.weekly is None  # a week shape needs a week
    assert got.req_month == pytest.approx(10.0 * 30 * 24)  # scaled to 30 days, flagged


def test_timezone_from_busiest_answer() -> None:
    assert zone("Africa/Lagos") == "Africa/Lagos"
    assert zone(None) == "UTC" and zone("") == "UTC" and zone("Not/AZone") == "UTC"
    data, series = _fixture("diurnal_web")
    got = compute(_workload("asg"), series, STATIC, now=NOW, tz=zone("Africa/Lagos"))
    busy, other = data["expected"]["diurnal_busy"], data["expected"]["diurnal_other"]
    # Lagos is UTC+1 all year: 09:00-16:59 UTC is 10:00-17:59 local.
    assert got.diurnal == tuple(_approx(busy if 10 <= h <= 17 else other) for h in range(24))


def test_littles_law_concurrency() -> None:
    req = _key("AWS/ApplicationELB", "RequestCount", "LoadBalancer=app/a/1", "Sum")
    lat = _key("AWS/ApplicationELB", "TargetResponseTime", "LoadBalancer=app/a/1", "Average")
    n = 28 * 24
    series = {(req, 3600): _hours(n, 7200.0), (lat, 3600): _hours(n, 0.5)}
    got = compute(_workload("ecs_service"), series, STATIC, now=NOW, tz="UTC")
    # (7200 / 3600) requests a second x 0.5 s = 1 request in flight.
    assert got.concurrency_mean == pytest.approx(1.0) and got.concurrency_p99 == pytest.approx(1.0)
    assert got.busy_share == pytest.approx(1.0)
    # Lambda: ConcurrentExecutions Maximum, not Little's law.
    inv = _key("AWS/Lambda", "Invocations", "FunctionName=f", "Sum")
    dur = _key("AWS/Lambda", "Duration", "FunctionName=f", "Average")
    conc = _key("AWS/Lambda", "ConcurrentExecutions", "FunctionName=f", "Maximum")
    lam = {
        (inv, 3600): _hours(n, 3600.0),
        (dur, 3600): _hours(n, 1000.0),
        (conc, 3600): _hours(n, 7.0),
    }
    got = compute(_workload("lambda_fn"), lam, STATIC, now=NOW, tz="UTC")
    assert got.concurrency_mean == 7.0 and got.latency_avg_s == 1.0


def test_minute_features_end_with_the_frame() -> None:
    """Tier F is read 14 days back to the frame's end, like every window (module docstring). A
    stored minute series that runs on past ``now`` (read by a later run whose profile was not
    written) must not leak into a profile worked out as of ``now``: the same features as the
    minute series cut at the frame's end. Found as the flaky stored-only re-profile test."""
    inv = _key("AWS/Lambda", "Invocations", "FunctionName=f", "Sum")
    minutes = tuple(5.0 if i % 60 else 50.0 for i in range(14 * 1440))
    later = tuple(500.0 for _ in range(1440))  # a day read after now
    seen = Series(END - timedelta(days=14), 60, minutes)
    stored = Series(END - timedelta(days=14), 60, minutes + later)
    hourly = _hours(30 * 24, 5.0)
    want = compute(
        _workload("lambda_fn"), {(inv, 3600): hourly, (inv, 60): seen}, STATIC, now=NOW, tz="UTC"
    )
    got = compute(
        _workload("lambda_fn"), {(inv, 3600): hourly, (inv, 60): stored}, STATIC, now=NOW, tz="UTC"
    )
    assert want.peak_to_mean_m is not None
    assert got == want
    # Older minutes than 14 days before the frame's end are left out too (the store keeps 15).
    early = Series(END - timedelta(days=15), 60, tuple(500.0 for _ in range(1440)) + minutes)
    got = compute(
        _workload("lambda_fn"), {(inv, 3600): hourly, (inv, 60): early}, STATIC, now=NOW, tz="UTC"
    )
    assert got == want


def test_demand_prefers_the_front_door() -> None:
    tg = _key(
        "AWS/ApplicationELB", "RequestCount", "LoadBalancer=app/a/1;TargetGroup=tg/b/2", "Sum"
    )
    sent = _key("AWS/SQS", "NumberOfMessagesSent", "QueueName=q", "Sum")
    series = {(tg, 3600): _hours(48, 5.0), (sent, 3600): _hours(48, 9.0)}
    got = demand(None, series, now=NOW)
    assert got is not None and set(got.values) == {5.0}
    assert demand(None, {(sent, 3600): _hours(48, 9.0)}, now=NOW).values[0] == 9.0  # type: ignore[union-attr]


def test_quiet_share_parameter_and_zero_traffic_list() -> None:
    assert QUIET_SHARE == 0.05
    for metric in (
        "AWS/ApplicationELB/RequestCount",
        "AWS/SQS/NumberOfMessagesSent",
        "ECS/ContainerInsights/RunningTaskCount",
        "AWS/Lambda/Invocations",
        "AWS/ApiGateway/Count",
    ):
        assert metric in ZERO_TRAFFIC_METRICS
    assert "AWS/EC2/CPUUtilization" not in ZERO_TRAFFIC_METRICS


def test_calibration_recovers_known_line() -> None:
    rng = random.Random(20261221)  # noqa: S311 - a seeded synthetic sample
    a, b, units, vcpu = 400.0, 0.06, 3.0, 2.0
    r_h: list[float | None] = []
    cpu: list[float | None] = []
    for _ in range(28 * 24):
        r = rng.uniform(1_000, 50_000)
        used = a + b * r + rng.gauss(0, 60)
        r_h.append(r)
        cpu.append(used / (units * vcpu * 3600) * 100)
    got = calibrate(cpu, [units] * len(r_h), vcpu, r_h)
    assert isinstance(got, Calibration)
    assert got.n == 28 * 24
    assert abs(got.b - b) <= 2 * got.se_b
    assert got.r2 > 0.9


def test_calibration_none_below_min_points() -> None:
    n = MIN_POINTS - 1
    r = [float(i) for i in range(n)]
    assert calibrate([50.0] * n, [1.0] * n, 2.0, r) is None
    # Hours missing any input do not count.
    holes: list[float | None] = [None if i % 2 else 50.0 for i in range(2 * n)]
    assert calibrate(holes, [1.0] * (2 * n), 2.0, [float(i) for i in range(2 * n)]) is None
    assert calibrate([50.0] * 100, [1.0] * 100, None, [float(i) for i in range(100)]) is None
    full = calibrate([50.0] * MIN_POINTS, [1.0] * MIN_POINTS, 2.0, [float(i) for i in range(72)])
    assert full is not None and full.n == MIN_POINTS


def test_calibration_fit_unknown_when_cpu_never_moves() -> None:
    """Review M5: with no variance in CPU there is nothing for the fit to explain, so its R²
    is unknown (None), not a perfect 1.0."""
    flat = calibrate([50.0] * MIN_POINTS, [1.0] * MIN_POINTS, 2.0, [float(i) for i in range(72)])
    assert flat is not None and flat.r2 is None


def test_calibration_for_an_auto_scaling_group() -> None:
    req = _key("AWS/ApplicationELB", "RequestCount", "LoadBalancer=app/a/1", "Sum")
    cpu = _key("AWS/EC2", "CPUUtilization", "AutoScalingGroupName=g", "Average")
    units = _key("AWS/AutoScaling", "GroupInServiceInstances", "AutoScalingGroupName=g", "Average")
    n = 28 * 24
    r = [1000.0 + 100 * (i % 24) for i in range(n)]
    # 2 instances of 2 vCPU: used = 360 + 0.5 r vCPU-seconds -> cpu% = used / 14400 x 100.
    pct = [(360 + 0.5 * x) / (2 * 2 * 3600) * 100 for x in r]
    series = {
        (req, 3600): Series(END - timedelta(hours=n), 3600, tuple(r)),
        (cpu, 3600): Series(END - timedelta(hours=n), 3600, tuple(pct)),
        (units, 3600): _hours(n, 2.0),
    }
    got = cal.calibration_for(_workload("asg"), series, STATIC, now=NOW)
    assert got is not None
    assert got.b == pytest.approx(0.5) and got.a == pytest.approx(360.0)
    assert got.r2 == pytest.approx(1.0)
    assert cal.calibration_for(_workload("lambda_fn"), series, STATIC, now=NOW) is None


#: YEAR-DEMAND: a load balancer added (or replaced by IaC, a new metric key) 10 days ago, in
#: front of instances with CPU for 60 days. Both series as the profile job stores them: from
#: the read's start, with no point for the door before it existed (no creation time is kept).
NEW_DOOR_DAYS, CPU_DAYS = 10, 60


def _new_door() -> dict[SeriesKey, Series]:
    req = _key("AWS/ApplicationELB", "RequestCount", "LoadBalancer=app/new/2", "Sum")
    cpu = _key("AWS/EC2", "CPUUtilization", "AutoScalingGroupName=g", "Average")
    n = CPU_DAYS * 24
    born = n - NEW_DOOR_DAYS * 24
    # The door's minutes: 14 days read, the first 4 before it existed.
    m = 14 * 1440
    m_born = m - NEW_DOOR_DAYS * 1440
    requests = tuple(None if i < born else 100.0 for i in range(n))
    return {
        (req, 3600): Series(END - timedelta(hours=n), 3600, requests),
        (cpu, 3600): _hours(n, 30.0),
        (req, 60): Series(
            END - timedelta(days=14), 60, tuple(None if i < m_born else 2.0 for i in range(m))
        ),
    }


def test_profile_of_a_door_newer_than_the_compute_reads_only_its_own_hours() -> None:
    """YEAR-DEMAND: the hours before the door's first point are unknown, not zero traffic. So
    the month's requests are scaled up from the door's own 10 days (as any short history is),
    no recent hour reads as idle, the 12-week trend has too few whole weeks, the recent hours
    with demand are the door's only, and the minutes before it are not zero."""
    got = compute(_workload("asg"), _new_door(), STATIC, now=NOW, tz="UTC")
    assert got.req_month == pytest.approx(100.0 * 30 * 24)
    assert got.rate_mean_h == pytest.approx(100.0)
    assert got.zero_hour_share == 0.0 and got.quiet_hour_share == 0.0
    assert got.trend_month_pct is None
    assert got.coverage_share == pytest.approx(NEW_DOOR_DAYS / 28)
    assert got.peak_to_mean_m == pytest.approx(1.0) and got.burst_cv_m == pytest.approx(0.0)
    assert got.rate_p50_m == pytest.approx(2.0)
    # The workload itself was first seen with its CPU (unchanged).
    assert got.history_days == CPU_DAYS


def test_calibration_of_a_door_newer_than_the_fit_window_fits_only_its_own_hours() -> None:
    """YEAR-DEMAND: an Auto Scaling group whose CPU follows 360 + 0.5 r vCPU-seconds all along,
    behind a load balancer replaced 10 days ago (the old one's requests are under a key the
    map no longer has). The 18 days before the new door's first point are not hours of zero
    requests at the old CPU: they are left out, and the line is the true one."""
    req = _key("AWS/ApplicationELB", "RequestCount", "LoadBalancer=app/new/2", "Sum")
    cpu = _key("AWS/EC2", "CPUUtilization", "AutoScalingGroupName=g", "Average")
    units = _key("AWS/AutoScaling", "GroupInServiceInstances", "AutoScalingGroupName=g", "Average")
    n = 28 * 24
    born = n - NEW_DOOR_DAYS * 24
    r = [1000.0 + 100 * (i % 24) for i in range(n)]
    pct = [(360 + 0.5 * x) / (2 * 2 * 3600) * 100 for x in r]
    start = END - timedelta(hours=n)
    series = {
        (req, 3600): Series(start, 3600, tuple(None if i < born else x for i, x in enumerate(r))),
        (cpu, 3600): Series(start, 3600, tuple(pct)),
        (units, 3600): _hours(n, 2.0),
    }
    got = cal.calibration_for(_workload("asg"), series, STATIC, now=NOW)
    assert got is not None and got.n == NEW_DOOR_DAYS * 24
    assert got.b == pytest.approx(0.5) and got.a == pytest.approx(360.0)


def test_calibration_of_an_ecs_service_before_container_insights_was_on() -> None:
    """YEAR-DEMAND, the same rule for every count (``features.hourly``): Container Insights
    turned on 10 days ago. ``RunningTaskCount`` has no point before that, and those hours are
    unknown, not hours with no task running at the service's CPU (which would fit as zero
    vCPU-seconds for real requests)."""
    req = _key("AWS/ApplicationELB", "RequestCount", "LoadBalancer=app/a/1", "Sum")
    cpu = _key("AWS/ECS", "CPUUtilization", "ClusterName=c;ServiceName=s", "Average")
    tasks = _key(
        "ECS/ContainerInsights", "RunningTaskCount", "ClusterName=c;ServiceName=s", "Average"
    )
    n = 28 * 24
    on = n - NEW_DOOR_DAYS * 24
    r = [1000.0 + 100 * (i % 24) for i in range(n)]
    pct = [(360 + 0.5 * x) / (2 * 2 * 3600) * 100 for x in r]
    start = END - timedelta(hours=n)
    series = {
        (req, 3600): Series(start, 3600, tuple(r)),
        (cpu, 3600): Series(start, 3600, tuple(pct)),
        (tasks, 3600): Series(start, 3600, tuple(None if i < on else 2.0 for i in range(n))),
    }
    got = cal.calibration_for(_workload("ecs_service"), series, STATIC, now=NOW)
    assert got is not None and got.n == NEW_DOOR_DAYS * 24
    assert got.b == pytest.approx(0.5) and got.a == pytest.approx(360.0)


def test_lambda_concurrency_of_a_function_newer_than_its_api() -> None:
    """YEAR-DEMAND, the same rule for ``ConcurrentExecutions``: a function replaced 10 days
    ago (a new name, so a new metric key) behind an API read for 60 days. Its hours before its
    first point are unknown, not zero in flight, so the mean is over its own hours."""
    api = _key("AWS/ApiGateway", "Count", "ApiId=a1", "Sum")
    conc = _key("AWS/Lambda", "ConcurrentExecutions", "FunctionName=f2", "Maximum")
    n = CPU_DAYS * 24
    born = n - NEW_DOOR_DAYS * 24
    series = {
        (api, 3600): _hours(n, 3600.0),
        (conc, 3600): Series(
            END - timedelta(hours=n), 3600, tuple(None if i < born else 4.0 for i in range(n))
        ),
    }
    got = compute(_workload("lambda_fn"), series, STATIC, now=NOW, tz="UTC")
    assert got.concurrency_mean == pytest.approx(4.0) and got.busy_share == pytest.approx(1.0)


#: The load balancer's ``ConsumedLCUs`` ("Reporting criteria: Always reported", ALB CloudWatch
#: metrics, read 1 Jan 2027), as the profile plan stores it (``plan._alb``).
NEW_DOOR_LCUS = _key("AWS/ApplicationELB", "ConsumedLCUs", "LoadBalancer=app/new/2", "Sum")


def test_profile_of_a_door_that_existed_before_its_first_request_reads_zeros() -> None:
    """YEAR-DEMAND review round 1 S2: the same door as above, but its load balancer's
    always-reported LCUs have points for all 60 days. It existed and no request came, so the
    hours and minutes before its first request are zero traffic, not unknown: the month is the
    door's own 10 days of requests, 18 of the recent 28 days are idle, and the report's demand
    series starts where the load balancer does."""
    series = {**_new_door(), (NEW_DOOR_LCUS, 3600): _hours(CPU_DAYS * 24, 0.01)}
    got = compute(_workload("asg"), series, STATIC, now=NOW, tz="UTC")
    assert got.req_month == pytest.approx(100.0 * 24 * NEW_DOOR_DAYS)
    assert got.zero_hour_share == pytest.approx((28 - NEW_DOOR_DAYS) / 28)
    assert got.coverage_share == pytest.approx(1.0)
    # 14 days of minutes, the first 4 idle: the median minute is the door's 2 a minute.
    assert got.peak_to_mean_m == pytest.approx(14 / NEW_DOOR_DAYS)
    r = demand(None, series, now=NOW)
    assert r is not None and r.start == END - timedelta(days=CPU_DAYS)
    assert r.values[0] == 0.0 and r.values[-1] == 100.0


def test_minutes_of_a_target_group_newer_than_its_load_balancer() -> None:
    """YEAR-DEMAND review round 1 S1 (probe P1): the minutes are the load balancer's (a target
    group has no per-minute read, ``plan._alb``), so the hours a new target group was not there
    do not make the load balancer's quiet minutes unknown. The load balancer served 120 requests
    an hour 09:00-17:00 for 60 days (2 a minute) and none otherwise; a new target group reports
    from 5 days ago. Two thirds of the minutes are idle: median 0, peak 3 x the mean."""
    lb = _key("AWS/ApplicationELB", "RequestCount", "LoadBalancer=app/a/1", "Sum")
    tg = _key(
        "AWS/ApplicationELB",
        "RequestCount",
        "LoadBalancer=app/a/1;TargetGroup=targetgroup/new/2",
        "Sum",
    )
    cpu = _key("AWS/EC2", "CPUUtilization", "AutoScalingGroupName=g", "Average")
    n, m = CPU_DAYS * 24, 14 * 1440
    hs, ms = END - timedelta(hours=n), END - timedelta(days=14)
    born = END - timedelta(days=5)

    def busy(t: datetime) -> bool:
        return 9 <= t.hour < 17

    at = [hs + timedelta(hours=i) for i in range(n)]
    series = {
        (lb, 3600): Series(hs, 3600, tuple(120.0 if busy(t) else None for t in at)),
        (tg, 3600): Series(hs, 3600, tuple(120.0 if busy(t) and t >= born else None for t in at)),
        (cpu, 3600): _hours(n, 30.0),
        (lb, 60): Series(
            ms, 60, tuple(2.0 if busy(ms + timedelta(minutes=i)) else None for i in range(m))
        ),
    }
    got = compute(_workload("asg"), series, STATIC, now=NOW, tz="UTC")
    assert got.rate_p50_m == 0.0
    assert got.peak_to_mean_m == pytest.approx(3.0)
    assert got.burst_cv_m == pytest.approx(2**0.5)
    assert got.ramp_5m_p99 is None


def test_demand_of_a_door_with_no_request_in_the_whole_read_is_zero_from_first_seen() -> None:
    """#261's fallback, kept (review round 1 RM5): a door with no point at all in the read and
    nothing else showing when it began reads zero from the workload's first seen (as a function
    never invoked does), not unknown."""
    req = _key("AWS/ApplicationELB", "RequestCount", "LoadBalancer=app/idle/1", "Sum")
    cpu = _key("AWS/EC2", "CPUUtilization", "AutoScalingGroupName=g", "Average")
    n = 30 * 24
    series = {(req, 3600): _hours(n, None), (cpu, 3600): _hours(n, 30.0)}
    got = demand(None, series, now=NOW)
    assert got is not None and got.start == END - timedelta(hours=n)
    assert set(got.values) == {0.0} and len(got.values) == n


def test_first_hour_reads_counts_only() -> None:
    """#274 review round 1 N4: the hour a count's zeros start comes from counts only. A CPU
    series read with it (none is today, but nothing stops a caller) never starts a count's
    zeros, even carrying a start of its own."""
    early, late = END - timedelta(days=20), END - timedelta(days=5, minutes=30)
    cpu = Parsed(
        parse_key(_key("AWS/EC2", "CPUUtilization", "AutoScalingGroupName=g", "Average")),
        _hours(24, 30.0),
        known_from=early,
    )
    req = Parsed(
        parse_key(_key("AWS/ApplicationELB", "RequestCount", "LoadBalancer=app/a/1", "Sum")),
        _hours(24, 1.0),
        known_from=late,
    )
    assert first_hour([cpu]) is None
    assert first_hour([cpu, req]) == END - timedelta(days=5, hours=1)


ALB_NS, SQS_NS = "AWS/ApplicationELB", "AWS/SQS"
LB_REQ = _key(ALB_NS, "RequestCount", "LoadBalancer=app/a/1", "Sum")
TG_REQ = _key(ALB_NS, "RequestCount", "LoadBalancer=app/a/1;TargetGroup=targetgroup/t/9", "Sum")
TG_HEALTHY = "LoadBalancer=app/a/1;TargetGroup=targetgroup/t/9"
SENT = _key(SQS_NS, "NumberOfMessagesSent", "QueueName=jobs", "Sum")
ACCOUNT_WIDE = _key("AWS/Lambda", "ConcurrentExecutions", "", "Maximum")

#: (a count, another stored series, whether that series shows the count's resource existed).
SAME_RESOURCE = [
    pytest.param(
        LB_REQ, _key(ALB_NS, "ConsumedLCUs", "LoadBalancer=app/a/1", "Sum"), True, id="lb-lcus"
    ),
    pytest.param(
        LB_REQ, _key(ALB_NS, "HealthyHostCount", TG_HEALTHY, "Average"), True, id="lb-by-its-tg"
    ),
    pytest.param(
        LB_REQ,
        _key(ALB_NS, "ConsumedLCUs", "AvailabilityZone=eu-west-2a;LoadBalancer=app/a/1", "Sum"),
        True,
        id="lb-by-an-az-series",
    ),
    pytest.param(
        LB_REQ,
        f"444455556666|{R}|{ALB_NS}|ConsumedLCUs|LoadBalancer=app/a/1|Sum",
        False,
        id="another-account",
    ),
    pytest.param(
        LB_REQ,
        f"{A}|eu-west-1|{ALB_NS}|ConsumedLCUs|LoadBalancer=app/a/1|Sum",
        False,
        id="another-region",
    ),
    pytest.param(
        LB_REQ,
        _key("AWS/NetworkELB", "ProcessedBytes", "LoadBalancer=app/a/1", "Sum"),
        False,
        id="another-namespace",
    ),
    pytest.param(
        LB_REQ,
        _key(ALB_NS, "ConsumedLCUs", "LoadBalancerName=app/a/1", "Sum"),
        False,
        id="another-dimension-name",
    ),
    pytest.param(
        LB_REQ, _key(ALB_NS, "ConsumedLCUs", "LoadBalancer=app/a/2", "Sum"), False, id="another-lb"
    ),
    pytest.param(
        LB_REQ,
        _key(ALB_NS, "ConsumedLCUs", "LoadBalancer=app/a/10", "Sum"),
        False,
        id="a-value-it-prefixes",
    ),
    pytest.param(
        TG_REQ, _key(ALB_NS, "HealthyHostCount", TG_HEALTHY, "Average"), True, id="tg-healthy-hosts"
    ),
    pytest.param(
        TG_REQ,
        _key(ALB_NS, "HealthyHostCount", TG_HEALTHY.replace("t/9", "t/8"), "Average"),
        False,
        id="another-tg",
    ),
    pytest.param(
        TG_REQ,
        _key(ALB_NS, "ConsumedLCUs", "LoadBalancer=app/a/1", "Sum"),
        False,
        id="tg-not-by-its-lb",
    ),
    pytest.param(
        SENT,
        _key(SQS_NS, "ApproximateNumberOfMessagesVisible", "QueueName=jobs", "Maximum"),
        True,
        id="queue-depth",
    ),
    pytest.param(
        SENT,
        _key(SQS_NS, "ApproximateNumberOfMessagesVisible", "QueueName=other", "Maximum"),
        False,
        id="another-queue",
    ),
    pytest.param(
        ACCOUNT_WIDE,
        _key("AWS/Lambda", "ConcurrentExecutions", "FunctionName=f", "Maximum"),
        False,
        id="no-dimensions-another-series",
    ),
    pytest.param(ACCOUNT_WIDE, ACCOUNT_WIDE, True, id="no-dimensions-its-own-series"),
]


@pytest.mark.parametrize(("count", "other", "shows"), SAME_RESOURCE)
def test_a_count_is_known_from_its_own_resources_series_only(
    count: str, other: str, shows: bool
) -> None:
    """#274 round 1 re-verify R1-N1 and R1-N2: the same-resource rule, one check at a time.
    Another series shows that a count's resource existed only with the same account, Region
    and namespace, and every one of the count's dimensions at the same value. Extra dimensions
    are a part of the resource (a target group of the load balancer, an Availability Zone); the
    load balancer's series never show a target group. A count with no dimensions names no
    resource, so only its own series counts."""
    at = datetime(2026, 1, 1, tzinfo=UTC)
    assert exists_from(parse_key(count), [(parse_key(other), at)]) == (at if shows else None)


def test_two_doors_or_two_queues_each_start_with_their_own_series() -> None:
    """R1-N1's real case: a workload with an older and a newer load balancer, and one with an
    older and a newer queue (the old one read all year with nothing sent to it, as a
    dead-letter queue is). Each door's and queue's counts are known from its own series only,
    so the newer one's never start at the older one's first point: the same dimension names,
    other values. The newer queue's demand starts when it does."""
    n = CPU_DAYS * 24
    start, born = END - timedelta(hours=n), END - timedelta(days=NEW_DOOR_DAYS)
    old = _hours(n, 1.0)
    new = Series(start, 3600, tuple(None if i < n - NEW_DOOR_DAYS * 24 else 1.0 for i in range(n)))
    doors = {
        (_key(ALB_NS, "ConsumedLCUs", "LoadBalancer=app/old/1", "Sum"), 3600): old,
        (_key(ALB_NS, "RequestCount", "LoadBalancer=app/old/1", "Sum"), 3600): old,
        (_key(ALB_NS, "ConsumedLCUs", "LoadBalancer=app/new/2", "Sum"), 3600): new,
        (_key(ALB_NS, "RequestCount", "LoadBalancer=app/new/2", "Sum"), 3600): new,
        (_key(ALB_NS, "ActiveConnectionCount", "LoadBalancer=app/new/2", "Sum"), 3600): new,
    }
    queues = {
        (_key(SQS_NS, "ApproximateNumberOfMessagesVisible", "QueueName=old", "Maximum"), 3600): old,
        (_key(SQS_NS, "NumberOfMessagesSent", "QueueName=new", "Sum"), 3600): new,
        (_key(SQS_NS, "ApproximateNumberOfMessagesVisible", "QueueName=new", "Maximum"), 3600): new,
    }
    for series in (doors, queues):
        counts = [p for p in parsed(series, 3600) if p.zero_traffic]
        assert len(counts) == 3  # every series but the LCUs (not a count)
        for p in counts:
            [name] = p.key.dimensions.values()
            assert p.known_from == (born if "new" in name else start), p.key
    assert first_hour(demand_parts(parsed(queues, 3600))) == born


def test_capacity_weighted_cpu_counts_busy_hours_by_their_capacity() -> None:
    """#172 review I5: quiet hours at the group's minimum (1 instance at 10%) and busy hours at
    4 instances at 70%. The plain mean is 40%; weighted by capacity it is
    (10 x 1 + 70 x 4) / 5 = 58%: most instance-hours run at 70%."""
    cpu_h = [10.0, 70.0] * 200
    units = [1.0, 4.0] * 200
    assert cal.capacity_weighted_cpu(cpu_h, units) == pytest.approx(58.0)
    assert cal.capacity_weighted_cpu([None, 50.0], [2.0, None]) is None
    req = _key("AWS/ApplicationELB", "RequestCount", "LoadBalancer=app/a/1", "Sum")
    cpu = _key("AWS/EC2", "CPUUtilization", "AutoScalingGroupName=g", "Average")
    unit_key = _key(
        "AWS/AutoScaling", "GroupInServiceInstances", "AutoScalingGroupName=g", "Average"
    )
    n = 28 * 24
    series = {
        (req, 3600): Series(END - timedelta(hours=n), 3600, tuple([100.0, 900.0] * (n // 2))),
        (cpu, 3600): Series(END - timedelta(hours=n), 3600, tuple(cpu_h[:2] * (n // 2))),
        (unit_key, 3600): Series(END - timedelta(hours=n), 3600, tuple(units[:2] * (n // 2))),
    }
    got = cal.weighted_cpu_for(_workload("asg"), series, now=NOW)
    assert got == pytest.approx(58.0)
    assert cal.weighted_cpu_for(_workload("lambda_fn"), series, now=NOW) is None


def test_weighted_cpu_says_which_series_is_missing() -> None:
    """#172 review round 2 I-3: one reason per cause, never "no CPU readings" when CPU was
    read. No demand series: ``history``; no ``GroupInServiceInstances`` (group metrics
    collection off): ``capacity_history``; no CPU series: ``cpu``."""
    req = _key("AWS/ApplicationELB", "RequestCount", "LoadBalancer=app/a/1", "Sum")
    cpu = _key("AWS/EC2", "CPUUtilization", "AutoScalingGroupName=g", "Average")
    unit_key = _key(
        "AWS/AutoScaling", "GroupInServiceInstances", "AutoScalingGroupName=g", "Average"
    )
    n = 28 * 24
    start = END - timedelta(hours=n)
    full = {
        (req, 3600): Series(start, 3600, tuple([100.0, 900.0] * (n // 2))),
        (cpu, 3600): Series(start, 3600, tuple([10.0, 70.0] * (n // 2))),
        (unit_key, 3600): Series(start, 3600, tuple([1.0, 4.0] * (n // 2))),
    }
    asg = _workload("asg")
    assert cal.weighted_cpu_with_reason(asg, full, now=NOW) == (pytest.approx(58.0), None)

    def without(key: Any) -> dict[Any, Series]:
        return {k: v for k, v in full.items() if k[0] != key}

    assert cal.weighted_cpu_with_reason(asg, without(req), now=NOW) == (None, "history")
    assert cal.weighted_cpu_with_reason(asg, without(unit_key), now=NOW) == (
        None,
        "capacity_history",
    )
    assert cal.weighted_cpu_with_reason(asg, without(cpu), now=NOW) == (None, "cpu")


def _names(path: Path) -> set[str]:
    found: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Name):
            found.add(node.id)
        elif isinstance(node, ast.arg):
            found.add(node.arg)
        elif isinstance(node, ast.Attribute):
            found.add(node.attr)
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            found |= set(node.value.replace("`", " ").replace(",", " ").split())
    return found


def test_units_h_only_in_calibrate() -> None:
    """S43: the observed capacity in service is read only to fit the calibration, so a
    recommendation never inherits today's provisioning."""
    allowed = {"profile/calibrate.py", "profile/plan.py"}
    for folder in ("deploy", "profile"):
        for path in sorted((COSTMAP / folder).rglob("*.py")):
            rel = path.relative_to(COSTMAP).as_posix()
            names = _names(path)
            if rel not in allowed:
                assert "units_h" not in names, rel
                assert "GroupInServiceInstances" not in names, rel
    assert "units_h" in _names(COSTMAP / "profile" / "calibrate.py")
