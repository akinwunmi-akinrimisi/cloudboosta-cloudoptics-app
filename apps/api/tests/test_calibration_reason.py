"""CALIB-REASON: why the CPU-per-request line wasn't fitted, in the options' own words.

The calibration of an ECS service counts the tasks running each hour from Container Insights'
``RunningTaskCount`` ("Metrics do not appear before Container Insights has been set up
completely", CloudWatch User Guide, Container Insights metrics for Amazon ECS, read 1 Jan 2027).
With Container Insights off there is no count at all; on for less than 72 hours there are fewer
than ``MIN_POINTS`` complete hours. Neither is "less than 28 days of this app's traffic", and
neither clears when 28 days are in. Each reason goes the real way: the profile job's features
(``profile_jobs.profile_of``), stored as JSON and read back by the report (``features_of``), the
re-platform options (``evaluate_replatform``) and the sentence the options screen shows
(``deploy_views._option_reason``).
"""

from __future__ import annotations

import json
import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from deploy_helpers import TODAY
from test_deploy_replatform import PASS, asg_config, ctx, shared

from cloudoptics.costmap import deploy_jobs, profile_jobs
from cloudoptics.costmap.deploy.replatform import evaluate_replatform
from cloudoptics.costmap.deploy.types import UnitSize
from cloudoptics.costmap.deploy.workloads import Workload
from cloudoptics.costmap.deploy_views import _option_reason
from cloudoptics.costmap.profile import calibrate as cal
from cloudoptics.costmap.profile.features import Known, StaticFacts
from cloudoptics.costmap.profile.series import Series, SeriesKey
from cloudoptics.costmap.report.copy import REASON_TEXT, REPLATFORM_COULDNT_CHECK

A, R = "111122223333", "us-east-1"
NOW = datetime(2026, 12, 21, 0, 30, tzinfo=UTC)
END = datetime(2026, 12, 21, tzinfo=UTC)
N = 60 * 24
START = END - timedelta(hours=N)
STATIC = StaticFacts(
    vcpu=2.0,
    memory_gib=8.0,
    platform="Linux/UNIX",
    arch="x86_64",
    gpu_family=None,
    nonroot_volumes=0,
    single_instance=False,
    in_asg=False,
    ami_owner=None,
    idle_timeout_s=60,
    lb_scheme="internet-facing",
    nlb_present=False,
    apigw_websocket_on_bill=False,
    region=R,
    eks_version=None,
    rds_proxy_attached=None,
)
REQ = f"{A}|{R}|AWS/ApplicationELB|RequestCount|LoadBalancer=app/web/1|Sum"
LCUS = f"{A}|{R}|AWS/ApplicationELB|ConsumedLCUs|LoadBalancer=app/web/1|Sum"
SVC = "ClusterName=main;ServiceName=web"
CPU = f"{A}|{R}|AWS/ECS|CPUUtilization|{SVC}|Average"
TASKS = f"{A}|{R}|ECS/ContainerInsights|RunningTaskCount|{SVC}|Average"
ASG_CPU = f"{A}|{R}|AWS/EC2|CPUUtilization|AutoScalingGroupName=web|Average"


def _workload(kind: str) -> Workload:
    return Workload(
        workload_id=f"w-{kind}",
        group_id=uuid.UUID("0190a000-0000-7000-8000-000000000001"),
        kind=kind,  # type: ignore[arg-type]
        primary_node=f"{A}:{R}:web",
        node_ids=(f"{A}:{R}:web",),
        front_door_ids=(),
        data_store_ids=(),
        region=R,
        month_cost_usd=Decimal("10"),
        month_list_usd=None,
    )


def _from(hours_back: int, values: list[float]) -> Series:
    """``values`` over the 60 days, with no point before the last ``hours_back`` hours."""
    return Series(
        START, 3600, tuple(None if i < N - hours_back else v for i, v in enumerate(values))
    )


def _series(tasks_hours: int | None, requests_hours: int = N) -> dict[SeriesKey, Series]:
    """Requests that swing by the hour, CPU that follows them, and Container Insights'
    running tasks for the last ``tasks_hours`` hours (None: Container Insights off, so the
    profile plan never reads it and nothing is stored)."""
    r = [1000.0 + 100 * (i % 24) for i in range(N)]
    pct = [(360 + 0.5 * x) / (2 * 2 * 3600) * 100 for x in r]
    out = {
        (REQ, 3600): _from(requests_hours, r),
        (LCUS, 3600): _from(requests_hours, [0.5] * N),
        (CPU, 3600): Series(START, 3600, tuple(pct)),
    }
    if tasks_hours is not None:
        out[(TASKS, 3600)] = _from(tasks_hours, [2.0] * N)
    return out


def _options_text(
    kind: str, series: dict[SeriesKey, Series], known: Known | None = None
) -> set[str]:
    """The profile job's features and calibration for the series, stored and read back as the
    report does, then the sentences of the options that couldn't be checked for want of the
    calibration."""
    features, calib = profile_jobs.profile_of(
        _workload(kind), series, STATIC, now=NOW, tz="UTC", known=known
    )
    assert calib is None
    stored = json.loads(json.dumps(profile_jobs._features_json(features), sort_keys=True))
    back = deploy_jobs.features_of(stored)
    if kind == "ecs_service":
        c = ctx(
            "ecs_service",
            present=asg_config(
                option_id="ecs_fargate",
                variant="x86_64",
                unit=UnitSize(2.0, 8.0, "task"),
                floor_how=(2,) * 168,
                min_units=2,
                ceiling=20,
                price_context=(),
            ),
            extra={"workload.launch_type": "fargate", "workload.singleton_task": False},
        )
    else:
        c = ctx()
    c = replace(c, features=replace(c.features, calibration_missing=back.calibration_missing))
    c = replace(c, calib=None)
    texts = set()
    for e in evaluate_replatform(c, c.present, PASS, shared(c), today=TODAY):
        key = e.reason_key or ""
        if key == "not_enough_history" or (
            key.startswith("couldnt_check:") and key.split(":", 1)[1] in cal.REFUSALS
        ):
            row = {"status": e.status, "reason_key": e.reason_key, "vetoes": []}
            text = _option_reason(row)
            assert text is not None
            texts.add(text)
    return texts


def test_calibration_says_container_insights_is_off() -> None:
    """No ``RunningTaskCount`` stored (the plan reads it only where Container Insights is on):
    the options say Container Insights is off and how to turn it on, not "28 days"."""
    got, why = cal.calibration_with_reason(_workload("ecs_service"), _series(None), STATIC, now=NOW)
    assert got is None and why == "container_insights_off"
    text = REPLATFORM_COULDNT_CHECK["container_insights_off"]
    assert _options_text("ecs_service", _series(None)) == {text}
    assert "Container Insights" in text and "Use Container Insights" in text
    assert "28 days" not in text


def test_calibration_says_container_insights_is_new() -> None:
    """Container Insights on for 48 hours: fewer than 72 complete hours; it clears after 72
    hours of its data, not 28 days."""
    series = _series(48)
    got, why = cal.calibration_with_reason(_workload("ecs_service"), series, STATIC, now=NOW)
    assert got is None and why == "container_insights_new"
    text = REPLATFORM_COULDNT_CHECK["container_insights_new"]
    assert _options_text("ecs_service", series) == {text}
    assert "72 hours" in text and "28 days" not in text
    # 72 hours of it are enough.
    done, why = cal.calibration_with_reason(_workload("ecs_service"), _series(72), STATIC, now=NOW)
    assert done is not None and done.n == 72 and why is None


def test_calibration_keeps_the_28_day_words_for_short_traffic() -> None:
    """The real short-history case: Container Insights on all along, but the app's requests
    only in the last 48 hours. The old words stay."""
    series = _series(N, requests_hours=48)
    got, why = cal.calibration_with_reason(_workload("ecs_service"), series, STATIC, now=NOW)
    assert got is None and why is None
    assert _options_text("ecs_service", series) == {REASON_TEXT["not_enough_history"]}


def test_calibration_of_a_group_without_group_metrics_names_the_fix() -> None:
    """The same rule for an Auto Scaling group with group metrics collection off (no
    ``GroupInServiceInstances``): the words that name that fix, not "28 days"."""
    series = {k: v for k, v in _series(None).items() if k[0] != CPU}
    series[(ASG_CPU, 3600)] = _series(None)[(CPU, 3600)]
    got, why = cal.calibration_with_reason(_workload("asg"), series, STATIC, now=NOW)
    assert got is None and why == "capacity_history"
    assert _options_text("asg", series) == {REASON_TEXT["capacity_history"]}


def test_a_profile_from_before_the_reason_reads_as_before() -> None:
    """A profile stored before the reason existed has no ``calibration_missing``: the options
    keep the old words."""
    assert deploy_jobs.features_of({"req_month": 1.0}).calibration_missing is None
    c = replace(ctx(), calib=None)
    keys = {
        e.reason_key
        for e in evaluate_replatform(c, c.present, PASS, shared(c), today=TODAY)
        if e.status == "couldnt_check"
    }
    assert "not_enough_history" in keys
    assert not any("container_insights" in (k or "") for k in keys)


def _young(hours: int) -> dict[SeriesKey, Series]:
    """A service that started ``hours`` ago on a cluster with Container Insights on for a year:
    its own CPU and running tasks only from then (the load balancer is older)."""
    out = _series(hours)
    cpu = out[(CPU, 3600)]
    out[(CPU, 3600)] = _from(hours, [v or 0.0 for v in cpu.values])
    return out


def test_a_new_service_says_the_service_is_new() -> None:
    """Review round 1 E2: a service 48 hours old on a cluster whose Container Insights has been
    on for a year has 48 hours of running tasks, like a service whose Container Insights was
    turned on 48 hours ago, but the cause is the service's age. The words say the service is
    new, not that Container Insights was turned on."""
    series = _young(48)
    got, why = cal.calibration_with_reason(_workload("ecs_service"), series, STATIC, now=NOW)
    assert got is None and why == cal.SERVICE_NEW
    text = REPLATFORM_COULDNT_CHECK[cal.SERVICE_NEW]
    assert _options_text("ecs_service", series) == {text}
    assert "72 hours" in text and "turned on" not in text and "28 days" not in text
    # A same-name service made again 48 hours ago: the map's createdAt cuts its AWS/ECS
    # series (the plan gives Container Insights' series none, so the old service's running
    # tasks stay): still the service's age.
    created = END - timedelta(hours=48)
    for born in ({CPU: created}, {CPU: created, TASKS: created}):
        known = Known(born=born)
        got, why = cal.calibration_with_reason(
            _workload("ecs_service"), _series(N), STATIC, now=NOW, known=known
        )
        assert got is None and why == cal.SERVICE_NEW, born
        assert _options_text("ecs_service", _series(N), known) == {text}


def test_container_insights_new_needs_72_hours_of_the_service() -> None:
    """``container_insights_new`` only where the service's own ``AWS/ECS`` hours reach 72 and
    its running tasks don't; 72 hours of the service and of Container Insights fit."""
    series = _young(72)
    got, why = cal.calibration_with_reason(_workload("ecs_service"), series, STATIC, now=NOW)
    assert got is not None and got.n == 72 and why is None
    series = _young(72)
    series[(TASKS, 3600)] = _from(48, [2.0] * N)
    got, why = cal.calibration_with_reason(_workload("ecs_service"), series, STATIC, now=NOW)
    assert got is None and why == cal.CI_NEW
    series = _young(71)
    got, why = cal.calibration_with_reason(_workload("ecs_service"), series, STATIC, now=NOW)
    assert got is None and why == cal.SERVICE_NEW


def test_a_service_that_rarely_ran_is_not_told_about_container_insights() -> None:
    """An ECS service first seen 40 days ago that ran tasks in only 24 of the 28 days' hours
    (scaled to zero the rest): "The metrics only reflect the resources with running tasks"
    (ECS Developer Guide, Container Insights, read 1 Jan 2027), so no running tasks does not
    show Container Insights is off, and the service is not new. No reason of its own: the old
    words."""
    series = _series(None)
    cpu = series[(CPU, 3600)].values
    ran = range(N - 40 * 24, N - 40 * 24 + 24)
    late = range(N - 48 + 24, N)
    series[(CPU, 3600)] = Series(
        START, 3600, tuple(v if i in ran or i in late else None for i, v in enumerate(cpu))
    )
    got = cal.calibration_with_reason(_workload("ecs_service"), series, STATIC, now=NOW)
    assert got == (None, None)
    series[(TASKS, 3600)] = _from(24, [2.0] * N)
    got = cal.calibration_with_reason(_workload("ecs_service"), series, STATIC, now=NOW)
    assert got == (None, None)


def test_no_container_insights_words_when_the_size_is_unknown() -> None:
    """Review round 1 N5 (X19): with the task size unknown, turning Container Insights on would
    not give a line, so the words must not ask the customer to turn it on (and pay for it)."""
    unsized = replace(STATIC, vcpu=None)
    for series in (_series(None), _series(48), _young(48)):
        got = cal.calibration_with_reason(_workload("ecs_service"), series, unsized, now=NOW)
        assert got == (None, None)


def test_container_insights_turned_off_long_ago_says_off() -> None:
    """Review round 1 N5 (X20): running tasks stored only from before the 28 days (Container
    Insights turned off 30 days ago, so the store's series ends then): off, not new and not
    short history."""
    series = _series(None)
    series[(TASKS, 3600)] = Series(START, 3600, (2.0,) * (N - 30 * 24))
    got, why = cal.calibration_with_reason(_workload("ecs_service"), series, STATIC, now=NOW)
    assert got is None and why == cal.CI_OFF
    assert _options_text("ecs_service", series) == {REPLATFORM_COULDNT_CHECK[cal.CI_OFF]}


@pytest.mark.parametrize("key", ["container_insights_off", "container_insights_new", "service_new"])
def test_reason_words_are_plain(key: str) -> None:
    text = REPLATFORM_COULDNT_CHECK[key].lower()
    for banned in ("finops", "calibration", "regression", "p50", "metric key"):
        assert banned not in text
