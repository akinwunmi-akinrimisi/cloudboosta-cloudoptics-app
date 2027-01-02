"""What the map adds to the stored series (DEMAND-TG-SWAP, DEMAND-RECREATE; ADR-024 §2.4).

**DEMAND-TG-SWAP.** A target group replaced under an older load balancer has no point before it
existed, so its hours are unknown (#274). Where the map shows the load balancer forwards every
request it sends to a target to that one group (its listeners' default actions and every rule,
read in full), the load balancer's own ``RequestCount`` is the group's before the group's first
point: "The number of requests processed over IPv4 and IPv6. This metric is only incremented for
requests where the load balancer node was able to choose a target", reported for the dimensions
``LoadBalancer`` and ``LoadBalancer, TargetGroup`` (ALB CloudWatch metrics, read 1 Jan 2027). Two
groups, a rule to another group, or a layout we did not read in full stay unknown.

**DEMAND-RECREATE.** CloudWatch keeps one metric per namespace, name and dimensions ("CloudWatch
treats each unique combination of dimensions as a separate metric"), so a queue, service or REST
API deleted and created again under the same name continues the old one's series. Where AWS gives
the resource's creation time (SQS ``CreatedTimestamp``, "the time when the queue was created in
seconds (epoch time)"; ECS ``createdAt``, "The Unix timestamp for the time when the service was
created"; API Gateway ``createdDate``, "The timestamp when the API was created"; read 1 Jan 2027),
the hours before it are unknown, never zero and never the old resource's. Lambda gives none
(``LastModified`` is "The date and time that the function was last updated"). A map with no
creation time reads exactly as before.
"""

from __future__ import annotations

import json
import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

import pytest
from botocore.utils import parse_timestamp

from cloudoptics.costmap import profile_jobs, snapshots
from cloudoptics.costmap.deploy.workloads import Workload, workload_id
from cloudoptics.costmap.model import MapNodeRecord
from cloudoptics.costmap.profile import calibrate as cal
from cloudoptics.costmap.profile import plan
from cloudoptics.costmap.profile.features import (
    Known,
    StaticFacts,
    compute,
    demand,
    parsed,
)
from cloudoptics.costmap.profile.series import Series, SeriesKey

G = uuid.UUID("0190a000-0000-7000-8000-000000000001")
A, R = "111122223333", "eu-west-2"
NOW = datetime(2026, 12, 21, 0, 30, tzinfo=UTC)
END = datetime(2026, 12, 21, tzinfo=UTC)
DAYS = 60
N = DAYS * 24
START = END - timedelta(hours=N)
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

LB_ARN = f"arn:aws:elasticloadbalancing:{R}:{A}:loadbalancer/app/shop/50dc6c495c0c9188"
LB_DIM = "app/shop/50dc6c495c0c9188"
TG_WEB = f"arn:aws:elasticloadbalancing:{R}:{A}:targetgroup/web/73e2d6bc24d8a067"
TG_API = f"arn:aws:elasticloadbalancing:{R}:{A}:targetgroup/api/73e2d6bc24d8a068"
WEB_DIM = "targetgroup/web/73e2d6bc24d8a067"
LISTENER = LB_ARN.replace(":loadbalancer/", ":listener/") + "/f2f7dc8efc522ab2"
PLAIN = LB_ARN.replace(":loadbalancer/", ":listener/") + "/0467ef3c8400ae65"
#: The Regions whose load balancers, listeners, rules and target groups the snapshot read in
#: full (``plan.elb_read_regions`` of its coverage).
READ = frozenset({R})


def _key(namespace: str, metric: str, dims: str, stat: str) -> str:
    return f"{A}|{R}|{namespace}|{metric}|{dims}|{stat}"


def _node(kind: str, native: str, **kw: Any) -> MapNodeRecord:
    return MapNodeRecord(
        node_id=f"{A}:{R}:{native}", kind=kind, native_id=native, account_id=A, region=R, **kw
    )


def _w(kind: str, primary: MapNodeRecord, front: tuple[MapNodeRecord, ...] = ()) -> Workload:
    return Workload(
        workload_id=workload_id(kind, primary.node_id),
        group_id=G,
        kind=kind,  # type: ignore[arg-type]
        primary_node=primary.node_id,
        node_ids=(primary.node_id,),
        front_door_ids=tuple(sorted(n.node_id for n in front)),
        data_store_ids=(),
        region=R,
        month_cost_usd=Decimal(1),
        month_list_usd=None,
    )


def _forward(*arns: str) -> list[dict[str, Any]]:
    """An action as the compute collector keeps it (``collectors.compute._actions``)."""
    return [{"Type": "forward", "TargetGroupArns": list(arns)}]


def _listener(arn: str, actions: list[dict[str, Any]], port: int = 443) -> MapNodeRecord:
    attrs = {"LoadBalancerArn": LB_ARN, "Port": port, "Protocol": "HTTPS", "Actions": actions}
    return _node("listener", arn, arn=arn, attrs=attrs)


def _rule(listener: str, n: str, actions: list[dict[str, Any]], default: bool) -> MapNodeRecord:
    """A rule as the collector keeps it. DescribeRules' output "includes the default rule and
    any other rules that you've defined" (ELB API Reference, DescribeRules, read 1 Jan 2027)."""
    arn = listener.replace(":listener/", ":listener-rule/") + f"/{n}"
    attrs = {
        "Priority": "default" if default else n,
        "IsDefault": default,
        "ListenerArn": listener,
        "Conditions": [] if default else [{"Field": "path-pattern", "Values": ["/api/*"]}],
        "Actions": actions,
    }
    return _node("listener_rule", arn, arn=arn, attrs=attrs)


def _layout(*extra: MapNodeRecord) -> tuple[Workload, dict[str, MapNodeRecord]]:
    """An Auto Scaling group behind one ALB whose one HTTPS listener forwards to one target
    group (its default rule), plus ``extra`` nodes."""
    alb = _node("alb", LB_ARN, arn=LB_ARN, name="shop")
    web = _node("target_group", TG_WEB, arn=TG_WEB, attrs={"LoadBalancerArns": [LB_ARN]})
    asg = _node("asg", "shop-web", name="shop-web")
    base = (
        alb,
        web,
        asg,
        _listener(LISTENER, _forward(TG_WEB)),
        _rule(LISTENER, "d1", _forward(TG_WEB), default=True),
    )
    nodes = {n.node_id: n for n in (*base, *extra)}
    return _w("asg", asg, front=(alb, web)), nodes


# --- DEMAND-TG-SWAP: when the map shows the load balancer serves only this target group -------


def test_sole_group_of_a_load_balancer_with_one_forward_path() -> None:
    """One listener, its default rule forwarding to the door's target group: the load balancer
    stands in for that group. A port-80 listener that only redirects (no target is chosen, so
    its requests are not in ``RequestCount``; they are ``HTTP_Redirect_Count``) keeps it so."""
    w, nodes = _layout()
    assert plan.sole_groups([w], nodes, read=READ) == {LB_DIM: WEB_DIM}
    redirect = [{"Type": "redirect", "TargetGroupArns": []}]
    w, nodes = _layout(
        _listener(PLAIN, redirect, port=80), _rule(PLAIN, "d2", redirect, default=True)
    )
    assert plan.sole_groups([w], nodes, read=READ) == {LB_DIM: WEB_DIM}


def test_no_sole_group_when_the_load_balancer_serves_another_group() -> None:
    """Two target groups (a rule to another group, a weighted forward to two, or another group
    that names this load balancer): the load balancer's requests are not this door's."""
    w, _ = _layout()
    api = _node("target_group", TG_API, arn=TG_API, attrs={"LoadBalancerArns": [LB_ARN]})
    for extra in (
        (_rule(LISTENER, "r1", _forward(TG_API), default=False),),
        (_rule(LISTENER, "r1", _forward(TG_WEB, TG_API), default=False),),
        (api,),
    ):
        _, nodes = _layout(*extra)
        assert plan.sole_groups([w], nodes, read=READ) == {}, extra


def test_no_sole_group_when_the_layout_was_not_read_in_full() -> None:
    """A listener with no default rule in the map (its rules weren't read: DescribeRules always
    returns the default rule), or a load balancer with no listener in the map (DescribeListeners
    wasn't read): not known, so the hours stay unknown."""
    w, nodes = _layout()
    no_rules = {k: n for k, n in nodes.items() if n.kind != "listener_rule"}
    assert plan.sole_groups([w], no_rules, read=READ) == {}
    no_listeners = {k: n for k, n in no_rules.items() if n.kind != "listener"}
    assert plan.sole_groups([w], no_listeners, read=READ) == {}
    # A second listener whose rules weren't read: the first one's alone don't show the layout.
    _, more = _layout(_listener(PLAIN, _forward(TG_WEB), port=80))
    assert plan.sole_groups([w], more, read=READ) == {}


def test_no_sole_group_when_a_forward_names_no_group() -> None:
    """Review round 1 N4: a forward action kept with no target group (not read in full) is not
    "no group": the layout is unknown, whatever the other paths and groups say."""
    w, _ = _layout()
    blank = [{"Type": "forward", "TargetGroupArns": []}]
    _, nodes = _layout(
        _listener(PLAIN, _forward(TG_WEB), port=80), _rule(PLAIN, "d2", blank, default=True)
    )
    assert plan.sole_groups([w], nodes, read=READ) == {}
    _, nodes = _layout(_rule(LISTENER, "r1", blank, default=False))
    assert plan.sole_groups([w], nodes, read=READ) == {}


def test_no_sole_group_unless_the_collection_read_every_load_balancer_call() -> None:
    """Review round 1 N1: the layout must have been read in full, as the snapshot's coverage
    says. A DescribeRules page lost (throttled, denied, an error) can hide a rule to another
    group and that group's ``LoadBalancerArns`` with it; "one group" is then not known."""
    w, nodes = _layout()
    assert plan.sole_groups([w], nodes, read=frozenset()) == {}
    assert plan.sole_groups([w], nodes, read=frozenset({"us-east-1"})) == {}
    # The four calls the collector records for the layout (collectors/compute.py), written out
    # here so that dropping one from the plan's list cannot pass unseen.
    layout = (
        "elasticloadbalancing:DescribeLoadBalancers",
        "elasticloadbalancing:DescribeListeners",
        "elasticloadbalancing:DescribeRules",
        "elasticloadbalancing:DescribeTargetGroups",
    )
    ok = {"calls": {a: {R: "ok", "us-east-1": "ok"} for a in layout}}
    assert plan.elb_read_regions(ok) == {R, "us-east-1"}
    for action in layout:
        for verdict in ("throttled", "denied", "error", "not_called"):
            calls = {a: {R: verdict if a == action else "ok"} for a in layout}
            assert plan.elb_read_regions({"calls": calls}) == frozenset(), (action, verdict)
        missing = {a: {R: "ok"} for a in layout if a != action}
        assert plan.elb_read_regions({"calls": missing}) == frozenset(), action
    assert plan.elb_read_regions({}) == frozenset()
    # The job's own path: the map's facts carry no stand-in without the read.
    qs = plan.queries_for(
        [w],
        nodes,
        now=NOW,
        tiers=frozenset({"H"}),
        cwagent=frozenset(),
        container_insights=frozenset(),
        predictive=frozenset(),
    )
    assert profile_jobs.map_facts(w, nodes, qs, frozenset()).sole == {}
    assert profile_jobs.map_facts(w, nodes, qs, READ).sole == {LB_DIM: WEB_DIM}


LB_REQ = _key("AWS/ApplicationELB", "RequestCount", "LoadBalancer=app/a/1", "Sum")
LCUS = _key("AWS/ApplicationELB", "ConsumedLCUs", "LoadBalancer=app/a/1", "Sum")
TG_REQ = _key(
    "AWS/ApplicationELB", "RequestCount", "LoadBalancer=app/a/1;TargetGroup=targetgroup/t/9", "Sum"
)
TG2_REQ = TG_REQ.replace("targetgroup/t/9", "targetgroup/u/8")
TG_HEALTHY = _key(
    "AWS/ApplicationELB",
    "HealthyHostCount",
    "LoadBalancer=app/a/1;TargetGroup=targetgroup/t/9",
    "Minimum",
)
CPU = _key("AWS/EC2", "CPUUtilization", "AutoScalingGroupName=g", "Average")
UNITS = _key("AWS/AutoScaling", "GroupInServiceInstances", "AutoScalingGroupName=g", "Average")
SOLE = Known(sole={"app/a/1": "targetgroup/t/9"})
#: The target group's first point: 10 days before the end, under a load balancer read 60 days.
SWAP = N - 10 * 24


def _swapped(lb_after: float = 120.0) -> dict[SeriesKey, Series]:
    """The load balancer 80 an hour before the group's first point; after it, the group 100 an
    hour and the load balancer ``lb_after`` (made different, so a stand-in used after the group's
    first point shows)."""
    lb = tuple(80.0 if i < SWAP else lb_after for i in range(N))
    tg = tuple(None if i < SWAP else 100.0 for i in range(N))
    return {
        (LB_REQ, 3600): Series(START, 3600, lb),
        (LCUS, 3600): Series(START, 3600, (0.5,) * N),
        (TG_REQ, 3600): Series(START, 3600, tg),
        (CPU, 3600): Series(START, 3600, (30.0,) * N),
    }


def test_load_balancer_stands_in_for_its_one_group_before_the_groups_first_point() -> None:
    """DEMAND-TG-SWAP: the demand reaches back to the load balancer's first point, its requests
    before the group's first hour, the group's own from that hour on (never both)."""
    got = demand(None, _swapped(), now=NOW, known=SOLE)
    assert got is not None and got.start == START
    assert list(got.values[:SWAP]) == [80.0] * SWAP
    assert list(got.values[SWAP:]) == [100.0] * (N - SWAP)
    # With nothing from the map (an old snapshot), as before: unknown before the group.
    old = demand(None, _swapped(), now=NOW)
    assert old is not None and old.start == START + timedelta(hours=SWAP)
    assert demand(None, _swapped(), now=NOW, known=Known()) == old


def test_load_balancer_does_not_stand_in_for_one_of_two_groups() -> None:
    """Two target groups' series under the load balancer: whatever the map says, its requests
    are not one group's, so the hours before the groups' first points stay unknown."""
    series = {**_swapped(), (TG2_REQ, 3600): _swapped()[(TG_REQ, 3600)]}
    got = demand(None, series, now=NOW, known=SOLE)
    assert got is not None and got.start == START + timedelta(hours=SWAP)
    # Nor for a group the map doesn't name.
    other = Known(sole={"app/a/1": "targetgroup/u/8"})
    got = demand(None, _swapped(), now=NOW, known=other)
    assert got is not None and got.start == START + timedelta(hours=SWAP)


def test_stand_in_ends_at_the_groups_first_request_not_its_registration() -> None:
    """Review round 1 T1 (blue/green): the new group's targets were registered 12 days ago (its
    ``HealthyHostCount``, "Reported if there are registered targets", starts then), its first
    request came 10 days ago, and the load balancer sent 100 an hour to the app all along (the
    old group, then the new one). Between registration and the first request the group is
    quiet, and the load balancer's requests are the app's: no phantom idle hours."""
    registered, first = N - 12 * 24, N - 10 * 24
    series = {
        (LB_REQ, 3600): Series(START, 3600, (100.0,) * N),
        (LCUS, 3600): Series(START, 3600, (0.5,) * N),
        # A stored zero at the registration is no request.
        (TG_REQ, 3600): Series(
            START,
            3600,
            tuple(0.0 if i == registered else None if i < first else 100.0 for i in range(N)),
        ),
        (TG_HEALTHY, 3600): Series(
            START, 3600, tuple(None if i < registered else 2.0 for i in range(N))
        ),
        (CPU, 3600): Series(START, 3600, (30.0,) * N),
    }
    got = demand(None, series, now=NOW, known=SOLE)
    assert got is not None and got.start == START
    assert set(got.values) == {100.0}
    w = _w("asg", _node("asg", "g", name="g"))
    feats = compute(w, series, STATIC, now=NOW, tz="UTC", known=SOLE)
    assert feats.zero_hour_share == 0
    assert feats.req_month == pytest.approx(100.0 * 30 * 24)
    # Without the map, as before: unknown before the group's registration, quiet after it.
    old = compute(w, series, STATIC, now=NOW, tz="UTC")
    assert old.zero_hour_share == pytest.approx(48 / (12 * 24))


def _served_another_app() -> tuple[dict[SeriesKey, Series], list[float]]:
    """Review round 1 T2, the known gap: the load balancer also served another app's group at
    9,000 an hour until 20 days ago (the map, today's layout, no longer shows it); this app's
    group was replaced 10 days ago. The app's requests swing 1,000-3,300 an hour and its CPU
    follows them only: 360 + 0.5 r vCPU-seconds on 2 instances of 2 vCPU."""
    gone = N - 20 * 24
    r = [1000.0 + 100 * (i % 24) for i in range(N)]
    other = [9000.0 if i < gone else 0.0 for i in range(N)]
    pct = tuple((360 + 0.5 * x) / (2 * 2 * 3600) * 100 for x in r)
    series = {
        (LB_REQ, 3600): Series(START, 3600, tuple(x + y for x, y in zip(r, other, strict=True))),
        (LCUS, 3600): Series(START, 3600, (0.5,) * N),
        (TG_REQ, 3600): Series(
            START, 3600, tuple(None if i < SWAP else x for i, x in enumerate(r))
        ),
        (CPU, 3600): Series(START, 3600, pct),
        (UNITS, 3600): Series(START, 3600, (2.0,) * N),
    }
    return series, r


def test_calibration_fits_the_groups_own_hours_never_the_stand_in() -> None:
    """Review round 1 T2: the stand-in can hold another app's requests (too many), which makes
    the CPU per request too low, the unsafe side for sizing. So the calibration never reads
    it: it fits the group's own 240 hours, exactly as with no map. The profile's features may
    keep it: too many requests there only makes a move look dearer (conservative)."""
    series, r = _served_another_app()
    w = _w("asg", _node("asg", "g", name="g"))
    got = cal.calibration_for(w, series, STATIC, now=NOW, known=SOLE)
    assert got is not None and got.n == 10 * 24
    assert got.b == pytest.approx(0.5) and got.a == pytest.approx(360.0)
    assert got == cal.calibration_for(w, series, STATIC, now=NOW)
    feats = compute(w, series, STATIC, now=NOW, tz="UTC", known=SOLE)
    assert feats.req_month > sum(r[-30 * 24 :])
    assert feats.coverage_share == pytest.approx(1.0)
    # The profile job's own path reads the same calibration.
    _, calibration = profile_jobs.profile_of(w, series, STATIC, now=NOW, tz="UTC", known=SOLE)
    assert calibration == got


def test_a_group_with_fewer_than_72_own_hours_calibrates_as_on_main() -> None:
    """A group replaced 48 hours ago: 48 of its own hours are not enough, and the load
    balancer's year does not make up the rest. The calibration and its reason are exactly what
    a new group gets with no map."""
    series, _ = _served_another_app()
    late = N - 48
    series[(TG_REQ, 3600)] = Series(
        START,
        3600,
        tuple(None if i < late else v for i, v in enumerate(series[(LB_REQ, 3600)].values)),
    )
    w = _w("asg", _node("asg", "g", name="g"))
    got = cal.calibration_with_reason(w, series, STATIC, now=NOW, known=SOLE)
    assert got == cal.calibration_with_reason(w, series, STATIC, now=NOW)
    assert got == (None, None)


# --- DEMAND-RECREATE: hours before the resource was created are unknown ----------------------

SENT = _key("AWS/SQS", "NumberOfMessagesSent", "QueueName=jobs", "Sum")
DEPTH = _key("AWS/SQS", "ApproximateNumberOfMessagesVisible", "QueueName=jobs", "Maximum")
DURATION = _key("AWS/Lambda", "Duration", "FunctionName=worker", "Average")
#: The old queue was deleted 30 days ago; one of the same name was created 20 days ago, at
#: 10:25 (so its first whole hour is 11:00).
GONE = N - 30 * 24
CREATED = END - timedelta(days=20) + timedelta(minutes=25)
BORN = N - 20 * 24 + 1


def _recreated() -> dict[SeriesKey, Series]:
    """The old queue sent 40 messages an hour until it was deleted; the new one sends 50 in
    even hours and none in odd ones. Its depth series is reported while a queue is active."""
    sent = tuple(40.0 if i < GONE else None if i < BORN or i % 2 else 50.0 for i in range(N))
    depth = tuple(3.0 if i < GONE or i >= BORN else None for i in range(N))
    return {
        (SENT, 3600): Series(START, 3600, sent),
        (DEPTH, 3600): Series(START, 3600, depth),
    }


def test_recreated_queue_reads_unknown_before_it_was_created() -> None:
    """DEMAND-RECREATE: the queue's hours before its creation (the gap and the old queue's
    months) are unknown: the demand starts at its first whole hour, and its quiet hours after
    that are zero."""
    known = Known(born={SENT: CREATED, DEPTH: CREATED})
    got = demand(None, _recreated(), now=NOW, known=known)
    assert got is not None and got.start == START + timedelta(hours=BORN)
    assert got.values[:2] == (0.0, 50.0) and None not in got.values
    [sent] = [p for p in parsed(_recreated(), 3600, known) if p.key.metric.startswith("Number")]
    assert sent.known_from == START + timedelta(hours=BORN)
    assert sent.series.start == START + timedelta(hours=BORN)


def test_recreated_queue_is_quiet_from_its_creation() -> None:
    """The creation time is when the queue is known to exist, not its first point: a queue made
    20 days ago whose first message and first depth point come 5 days later had those 5 days
    with nothing sent (zero), and nothing before its creation (unknown). The function it feeds
    reports its duration all 60 days, so the workload is seen from then."""
    late = BORN + 5 * 24
    quiet = {
        sk: Series(
            s.start, s.period_s, tuple(None if i < late else v for i, v in enumerate(s.values))
        )
        for sk, s in _recreated().items()
    }
    quiet[(DURATION, 3600)] = Series(START, 3600, (120.0,) * N)
    known = Known(born={SENT: CREATED, DEPTH: CREATED})
    got = demand(None, quiet, now=NOW, known=known)
    assert got is not None and got.start == START + timedelta(hours=BORN)
    assert set(got.values[: 5 * 24]) == {0.0} and 50.0 in got.values[5 * 24 :]


def test_recreated_queue_profile_has_no_zero_gap() -> None:
    """The profile of a function fed by the queue (``demand_parts`` reads the queue's messages):
    the recent hours with demand are the new queue's only, about half of them idle, and its
    history starts with the queue's creation."""
    w = _w("lambda_fn", _node("lambda", "worker", name="worker"))
    known = Known(born={SENT: CREATED, DEPTH: CREATED})
    got = compute(w, _recreated(), STATIC, now=NOW, tz="UTC", known=known)
    # From its first whole hour (odd) to the end: 479 hours, 240 of them idle.
    assert got.zero_hour_share == pytest.approx(240 / 479)
    assert got.history_days == 19
    # The old snapshot, as today: the recent 28 days' 193 gap hours read as idle too.
    old = compute(w, _recreated(), STATIC, now=NOW, tz="UTC")
    assert old.zero_hour_share == pytest.approx((193 + 240) / 672)
    assert old.history_days == DAYS
    assert compute(w, _recreated(), STATIC, now=NOW, tz="UTC", known=Known()) == old


def test_old_snapshot_without_creation_times_reads_as_before() -> None:
    """A map with no creation time: every parsed series and the demand are exactly today's,
    gap hours zero from the queue's first point."""
    series = _recreated()
    assert parsed(series, 3600, Known()) == parsed(series, 3600)
    got = demand(None, series, now=NOW, known=Known())
    assert got is not None and got.start == START
    assert set(got.values[GONE:BORN]) == {0.0}


def _recreatable() -> tuple[list[Workload], dict[str, MapNodeRecord]]:
    """A queue, an ECS service and a REST API, each with AWS's creation time as the collectors
    keep it (the queue's epoch seconds as AWS sends them, the service's and API's timestamps as
    the map stores them: ``json.dumps(attrs, default=str)``), a Lambda function (no creation
    time) and an ALB with a target group (none kept)."""
    queue = _node(
        "sqs_queue", f"arn:aws:sqs:{R}:{A}:jobs", name="jobs",
        attrs={"CreatedTimestamp": str(int(CREATED.timestamp()))},
    )  # fmt: skip
    svc = _node(
        "ecs_service", f"arn:aws:ecs:{R}:{A}:service/main/web", name="web",
        attrs={"clusterArn": f"arn:aws:ecs:{R}:{A}:cluster/main", "createdAt": str(CREATED)},
    )  # fmt: skip
    api = _node("apigw_rest", "a1b2c3d4e5", name="orders-api", attrs={"createdDate": CREATED})
    fn_arn = f"arn:aws:lambda:{R}:{A}:function:worker"
    fn = _node("lambda", fn_arn, arn=fn_arn, name="worker", attrs={"LastModified": str(CREATED)})
    w, nodes = _layout()
    ws = [
        _w("lambda_fn", fn, front=(queue, api)),
        _w("ecs_service", svc),
        w,
    ]
    return ws, {**nodes, **{n.node_id: n for n in (queue, svc, api, fn)}}


def test_plan_keeps_each_series_own_resources_creation_time() -> None:
    """``plan.born_of``: the creation time of every series of the queue, the service (its
    ``AWS/ECS`` series) and the API; none for the function (Lambda gives none), the load
    balancer or its target group (a target group's series are planned on its load balancer,
    whose creation time is not the group's), nor the service's Container Insights series
    (review round 1 E1: "Metrics do not appear before Container Insights has been set up
    completely", CloudWatch User Guide, read 1 Jan 2027; the service's creation is not when
    Container Insights was turned on)."""
    ws, nodes = _recreatable()
    qs = plan.queries_for(
        ws,
        nodes,
        now=NOW,
        tiers=frozenset({"H"}),
        cwagent=frozenset(),
        container_insights=frozenset({"main/web"}),
        predictive=frozenset(),
    )
    born = plan.born_of(qs)
    assert set(born.values()) == {CREATED}
    assert {k.split("|")[2] for k in born} == {"AWS/SQS", "AWS/ECS", "AWS/ApiGateway"}
    everything = {q.metric_key.split("|")[2] for q in qs}
    assert {"AWS/Lambda", "AWS/ApplicationELB", "ECS/ContainerInsights"} <= everything - {
        k.split("|")[2] for k in born
    }
    # Each queue, service and API series has it.
    for q in qs:
        if q.namespace in ("AWS/SQS", "AWS/ECS", "AWS/ApiGateway"):
            assert born[q.metric_key] == CREATED, q.metric_key


SVC_DIMS = "ClusterName=main;ServiceName=web"
ECS_CPU = _key("AWS/ECS", "CPUUtilization", SVC_DIMS, "Average")
ECS_MEM = _key("AWS/ECS", "MemoryUtilization", SVC_DIMS, "Average")
ECS_LB = _key("AWS/ApplicationELB", "RequestCount", "LoadBalancer=app/web/1", "Sum")
ECS_LCUS = _key("AWS/ApplicationELB", "ConsumedLCUs", "LoadBalancer=app/web/1", "Sum")
TASKS = _key("ECS/ContainerInsights", "RunningTaskCount", SVC_DIMS, "Average")
CPU_RESERVED = _key("ECS/ContainerInsights", "CpuReserved", SVC_DIMS, "Average")


def _ecs(insights_hours: int) -> dict[SeriesKey, Series]:
    """An ECS service with 2 tasks of 2 vCPU all 60 days behind a load balancer; CPU follows
    360 + 0.5 r vCPU-seconds an hour. Container Insights was turned on ``insights_hours`` ago:
    its series have no point before ("Metrics do not appear before Container Insights has been
    set up completely")."""
    r = [1000.0 + 100 * (i % 24) for i in range(N)]
    pct = tuple((360 + 0.5 * x) / (2 * 2 * 3600) * 100 for x in r)

    def on(v: float) -> Series:
        return Series(START, 3600, tuple(None if i < N - insights_hours else v for i in range(N)))

    return {
        (ECS_LB, 3600): Series(START, 3600, tuple(r)),
        (ECS_LCUS, 3600): Series(START, 3600, (0.5,) * N),
        (ECS_CPU, 3600): Series(START, 3600, pct),
        (TASKS, 3600): on(2.0),
        (CPU_RESERVED, 3600): on(4096.0),
    }


def test_container_insights_is_known_from_its_own_first_point_not_the_service() -> None:
    """Review round 1 E1: a service created a year ago whose Container Insights was turned on
    10 days ago. Its running tasks are known from the later of the service's creation and the
    count's own first point, never from the creation alone: not 1,200 hours of zero tasks (a
    line 3x too flat), but the 240 Container Insights hours, exactly as with no map. Whether
    the map hands the count the creation time (the plan no longer does) or not."""
    created = END - timedelta(days=365)
    w = _w("ecs_service", _node("ecs_service", "web", name="web"))
    with_map = (
        Known(born={ECS_CPU: created, ECS_MEM: created}),
        Known(born={ECS_CPU: created, ECS_MEM: created, TASKS: created, CPU_RESERVED: created}),
    )
    truth = cal.calibration_with_reason(w, _ecs(10 * 24), STATIC, now=NOW)
    assert truth[0] is not None and truth[0].n == 240 and truth[1] is None
    assert truth[0].a == pytest.approx(360.0) and truth[0].b == pytest.approx(0.5)
    for known in with_map:
        assert cal.calibration_with_reason(w, _ecs(10 * 24), STATIC, now=NOW, known=known) == truth
        [tasks] = [p for p in parsed(_ecs(10 * 24), 3600, known) if p.key.metric.startswith("Run")]
        assert tasks.known_from == START + timedelta(hours=N - 10 * 24)
        # On for 48 hours: the 72-hour words, not a line fitted on zero tasks.
        got = cal.calibration_with_reason(w, _ecs(48), STATIC, now=NOW, known=known)
        assert got == (None, cal.CI_NEW)
        # Read but no point yet (the series stored with nothing in it): unknown, never zero
        # tasks from the creation on, so the words say it is off, as with no map.
        [tasks] = [p for p in parsed(_ecs(0), 3600, known) if p.key.metric.startswith("Run")]
        assert tasks.known_from is None
        got = cal.calibration_with_reason(w, _ecs(0), STATIC, now=NOW, known=known)
        assert got == cal.calibration_with_reason(w, _ecs(0), STATIC, now=NOW)
        assert got == (None, cal.CI_OFF)
    # A service made again 48 hours ago keeps its cut: no count before its creation.
    fresh = END - timedelta(hours=48)
    known = Known(born={ECS_CPU: fresh, TASKS: fresh})
    [tasks] = [p for p in parsed(_ecs(N), 3600, known) if p.key.metric.startswith("Run")]
    assert tasks.known_from == START + timedelta(hours=N - 48)
    assert tasks.series.start == START + timedelta(hours=N - 48)


def test_the_plan_and_the_map_read_container_insights_from_when_it_was_on() -> None:
    """E1 end to end: the map's ``createdAt`` through ``plan.queries_for`` and ``born_of`` (as
    the jobs build ``Known``) gives the 240-hour line."""
    created = END - timedelta(days=365)
    svc = _node(
        "ecs_service", f"arn:aws:ecs:{R}:{A}:service/main/web", name="web",
        attrs={"clusterArn": f"arn:aws:ecs:{R}:{A}:cluster/main", "createdAt": str(created)},
    )  # fmt: skip
    w = _w("ecs_service", svc)
    qs = plan.queries_for(
        [w],
        {svc.node_id: svc},
        now=NOW,
        tiers=frozenset({"H"}),
        cwagent=frozenset(),
        container_insights=frozenset({"main/web"}),
        predictive=frozenset(),
    )
    known = profile_jobs.map_facts(w, {svc.node_id: svc}, qs, READ)
    assert ECS_CPU in known.born and TASKS not in known.born
    got, why = cal.calibration_with_reason(w, _ecs(10 * 24), STATIC, now=NOW, known=known)
    assert got is not None and why is None and got.n == 240
    assert got.b == pytest.approx(0.5)


def test_a_boto3_timestamp_survives_the_snapshot() -> None:
    """Review round 1 N2: ECS ``createdAt`` is "Type: Timestamp" (ECS API Reference, Service,
    read 1 Jan 2027), which boto3 gives as a ``datetime`` in the local time zone
    (``botocore.utils.parse_timestamp``). The snapshot stores the node's attributes with
    ``json.dumps(attrs, default=str)`` (``snapshots.node_rows``); read back, the plan finds the
    same instant in UTC."""
    made = parse_timestamp(1781515800.123)
    assert isinstance(made, datetime) and made.tzinfo is not None
    for at in (made, made.astimezone(timezone(timedelta(hours=-5)))):
        svc = _node(
            "ecs_service", f"arn:aws:ecs:{R}:{A}:service/main/web", name="web",
            attrs={"clusterArn": f"arn:aws:ecs:{R}:{A}:cluster/main", "createdAt": at},
        )  # fmt: skip
        [row] = snapshots.node_rows(uuid.uuid4(), uuid.uuid4(), [svc])
        back = replace(svc, attrs=json.loads(row["attrs"]))
        assert isinstance(back.attrs["createdAt"], str)
        assert plan._born(back) == datetime(2026, 6, 15, 9, 30, 0, 123000, tzinfo=UTC)


def test_plan_without_creation_times_has_none() -> None:
    """An old snapshot: no creation time anywhere, so nothing is bounded."""
    ws, nodes = _recreatable()
    made = ("CreatedTimestamp", "createdAt", "createdDate")
    bare = {
        k: replace(n, attrs={a: v for a, v in n.attrs.items() if a not in made})
        for k, n in nodes.items()
    }
    qs = plan.queries_for(
        ws,
        bare,
        now=NOW,
        tiers=frozenset({"H"}),
        cwagent=frozenset(),
        container_insights=frozenset({"main/web"}),
        predictive=frozenset(),
    )
    assert plan.born_of(qs) == {}
