"""The CloudWatch query plan and the packer (ADR-024 §2.2-2.3, plan Task 5, S41)."""

from __future__ import annotations

import math
import random
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from hypothesis import given, settings
from hypothesis import strategies as st

from cloudoptics.costmap.deploy.workloads import Workload, workload_id
from cloudoptics.costmap.model import MapNodeRecord
from cloudoptics.costmap.profile.plan import (
    F_DAYS,
    MAX_DATAPOINTS,
    MAX_QUERIES,
    PERIOD,
    MetricQuery,
    cap_for,
    monthly_metrics,
    pack,
    queries_for,
)

G = uuid.UUID("0190a000-0000-7000-8000-000000000001")
A, R = "111122223333", "us-east-1"
NOW = datetime(2026, 12, 21, 9, 37, 12, tzinfo=UTC)
ALL = frozenset({"H", "F", "D"})
NONE: frozenset[str] = frozenset()
LB_ARN = f"arn:aws:elasticloadbalancing:{R}:{A}:loadbalancer/app/shop/50dc6c495c0c9188"


def _node(kind: str, native: str, **kw: Any) -> MapNodeRecord:
    return MapNodeRecord(
        node_id=f"{A}:{R}:{native}", kind=kind, native_id=native, account_id=A, region=R, **kw
    )


def _w(kind: str, primary: MapNodeRecord, nodes=(), front=(), data=()) -> Workload:  # type: ignore[no-untyped-def]
    return Workload(
        workload_id=workload_id(kind, primary.node_id),
        group_id=G,
        kind=kind,  # type: ignore[arg-type]
        primary_node=primary.node_id,
        node_ids=tuple(sorted({primary.node_id, *(n.node_id for n in nodes)})),
        front_door_ids=tuple(sorted(n.node_id for n in front)),
        data_store_ids=tuple(sorted(n.node_id for n in data)),
        region=R,
        month_cost_usd=Decimal(1),
        month_list_usd=None,
    )


def worked_example() -> tuple[list[Workload], dict[str, MapNodeRecord]]:
    """ADR §2.3: one ALB with two target groups, one ASG, one RDS instance, one SQS queue and one
    Lambda function."""
    alb = _node("alb", LB_ARN, arn=LB_ARN, name="shop")
    tgs = [
        _node(
            "target_group",
            f"arn:aws:elasticloadbalancing:{R}:{A}:targetgroup/{n}/73e2d6bc24d8a06{i}",
            arn=f"arn:aws:elasticloadbalancing:{R}:{A}:targetgroup/{n}/73e2d6bc24d8a06{i}",
            attrs={"LoadBalancerArns": [LB_ARN]},
        )
        for i, n in enumerate(("web", "api"))
    ]
    asg = _node("asg", "shop-web-asg", name="shop-web-asg")
    db = _node("rds_instance", f"arn:aws:rds:{R}:{A}:db:shop-db", name="shop-db")
    queue = _node("sqs_queue", f"arn:aws:sqs:{R}:{A}:jobs", name="jobs")
    fn_arn = f"arn:aws:lambda:{R}:{A}:function:worker"
    fn = _node("lambda", fn_arn, arn=fn_arn, name="worker")
    ws = [
        _w("asg", asg, front=[alb, *tgs], data=[db]),
        _w("db", db),
        _w("lambda_fn", fn, front=[queue]),
    ]
    nodes = {n.node_id: n for n in (alb, *tgs, asg, db, queue, fn)}
    return ws, nodes


def _plan(tiers: frozenset[str] = ALL, **kw: frozenset[str]) -> list[MetricQuery]:
    ws, nodes = worked_example()
    args = {"cwagent": NONE, "container_insights": NONE, "predictive": NONE, **kw}
    return queries_for(ws, nodes, now=NOW, tiers=tiers, **args)


def test_worked_example_counts() -> None:
    qs = _plan(frozenset({"H", "F"}))
    h = [q for q in qs if q.tier == "H"]
    f = [q for q in qs if q.tier == "F"]
    # The ADR's "34" was an estimate; the §2.2 table as written gives 41 tier-H queries
    # (ALB 15, ASG 8, RDS 7, SQS 3, Lambda 8; the ASG's three group counts are #180 round 4
    # N4's). The call counts match the ADR.
    assert (len(h), len(f)) == (41, 5)
    group = {(q.metric, q.stat) for q in h if q.namespace == "AWS/AutoScaling"}
    assert {
        ("GroupTotalInstances", "Maximum"),
        ("GroupStandbyInstances", "Maximum"),
        ("GroupAndWarmPoolTotalCapacity", "Maximum"),
    } <= group
    # First build: 4 tier-H calls (11 a call) and 2 tier-F calls, since the group's CPU is read
    # at 300 s on basic monitoring (review M7; one Period per call). The ADR had one tier-F call.
    assert len(pack(qs)) == 6
    assert len(pack(_plan(frozenset({"D"})))) == 1  # each day
    assert len(pack(_plan(frozenset({"F"})))) == 2  # each week
    assert abs(monthly_metrics(34, 5) - 1080) <= 10.8
    assert monthly_metrics(38, 5) == 1205
    assert cap_for(1080) == 2000 and cap_for(800) == 1000 and cap_for(1205) == 2000


def test_tiers_inside_retention() -> None:
    for q in _plan():
        if q.tier in ("H", "D"):
            assert q.start >= NOW - timedelta(days=455)
            assert q.period_s == 3600 and q.end == datetime(2026, 12, 21, 9, tzinfo=UTC)
        else:
            assert q.start >= NOW - timedelta(days=15)
            assert q.end - q.start == timedelta(days=F_DAYS)
            assert q.period_s == (300 if q.namespace == "AWS/EC2" else 60)
    assert {q.datapoints for q in _plan() if q.tier == "D"} == {48}
    assert {q.datapoints for q in _plan() if q.tier == "H"} == {8760}


def test_tier_f_only_demand_series() -> None:
    lambda_qs = [q for q in _plan() if q.tier == "F"]
    allowed = {
        ("AWS/ApplicationELB", "RequestCount"),
        ("AWS/ApiGateway", "Count"),
        ("AWS/Lambda", "Invocations"),
        ("AWS/Lambda", "ConcurrentExecutions"),
        ("AWS/SQS", "NumberOfMessagesSent"),
        ("AWS/DynamoDB", "ConsumedReadCapacityUnits"),
        ("AWS/DynamoDB", "ConsumedWriteCapacityUnits"),
        ("AWS/EC2", "CPUUtilization"),
    }
    assert {(q.namespace, q.metric) for q in lambda_qs} <= allowed
    for q in lambda_qs:
        if q.namespace == "AWS/ApplicationELB":
            assert [k for k, _ in q.dimensions] == ["LoadBalancer"]
        if q.namespace == "AWS/EC2":
            assert q.stat == "Average" and q.dimensions[0][0] == "AutoScalingGroupName"


def test_cwagent_only_when_listed() -> None:
    assert not [q for q in _plan() if q.namespace == "CWAgent"]
    mem = [q for q in _plan(cwagent=frozenset({"shop-web-asg"})) if q.namespace == "CWAgent"]
    assert {(q.metric, q.stat) for q in mem if q.tier == "H"} == {
        ("mem_used_percent", "Average"),
        ("mem_used_percent", "Maximum"),
    }


def test_container_insights_only_when_listed() -> None:
    svc = _node(
        "ecs_service",
        f"arn:aws:ecs:{R}:{A}:service/jobs/api",
        name="api",
        attrs={"clusterArn": f"arn:aws:ecs:{R}:{A}:cluster/jobs"},
    )
    ws, nodes = [_w("ecs_service", svc)], {svc.node_id: svc}

    def run(ci: frozenset[str]) -> set[str]:
        qs = queries_for(
            ws, nodes, now=NOW, tiers=ALL, cwagent=NONE, container_insights=ci, predictive=NONE
        )
        return {q.namespace for q in qs}

    assert run(NONE) == {"AWS/ECS"}
    assert run(frozenset({"jobs/api"})) == {"AWS/ECS", "ECS/ContainerInsights"}


def test_lambda_dimension_is_function_name() -> None:
    fn = [q for q in _plan() if q.namespace == "AWS/Lambda"]
    assert fn and all(q.dimensions == (("FunctionName", "worker"),) for q in fn)


def test_predictive_forecast_only_for_listed_policy() -> None:
    plain = [q for q in _plan() if q.metric == "PredictiveScalingLoadForecast"]
    listed = _plan(predictive=frozenset({"shop-web-asg|cpu40"}))
    forecast = [q for q in listed if q.metric == "PredictiveScalingLoadForecast"]
    assert not plain and forecast
    assert dict(forecast[0].dimensions)["PolicyName"] == "cpu40"


def test_cloudfront_reads_us_east_1_global() -> None:
    dist = _node("cloudfront", "arn:aws:cloudfront::111122223333:distribution/E2ABC")
    bucket = _node("s3_bucket", "site-bucket")
    ws = [_w("static_site", bucket, front=[dist])]
    nodes = {n.node_id: n for n in (dist, bucket)}
    qs = queries_for(
        ws, nodes, now=NOW, tiers=ALL, cwagent=NONE, container_insights=NONE, predictive=NONE
    )
    assert qs and all(q.region == "us-east-1" for q in qs)
    assert all(dict(q.dimensions) == {"DistributionId": "E2ABC", "Region": "Global"} for q in qs)


def test_young_resource_reads_only_its_age() -> None:
    ws, nodes = worked_example()
    asg = next(n for n in nodes.values() if n.kind == "asg")
    young = MapNodeRecord(**{**asg.__dict__, "attrs": {"LaunchTime": "2026-12-11T09:10:00Z"}})
    nodes[asg.node_id] = young
    qs = queries_for(
        ws,
        nodes,
        now=NOW,
        tiers=frozenset({"H"}),
        cwagent=NONE,
        container_insights=NONE,
        predictive=NONE,
    )
    ec2 = [q for q in qs if q.namespace == "AWS/EC2"]
    assert {q.start for q in ec2} == {datetime(2026, 12, 11, 10, tzinfo=UTC)}


def test_plan_deterministic_under_shuffle() -> None:
    ws, nodes = worked_example()
    expected = pack(_plan())
    rng = random.Random(5)  # noqa: S311 - a seeded test order
    for _ in range(20):
        order = list(ws)
        rng.shuffle(order)
        keys = list(nodes)
        rng.shuffle(keys)
        qs = queries_for(
            order,
            {k: nodes[k] for k in keys},
            now=NOW,
            tiers=ALL,
            cwagent=NONE,
            container_insights=NONE,
            predictive=NONE,
        )
        shuffled = list(qs)
        rng.shuffle(shuffled)
        assert pack(shuffled) == expected


KINDS = ("asg", "ec2_set", "lambda_fn", "ecs_service", "db_rds", "db_ddb", "queue_fn")


@st.composite
def mixes(draw: st.DrawFn) -> tuple[list[Workload], dict[str, MapNodeRecord], datetime]:
    now = NOW - timedelta(minutes=draw(st.integers(0, 60 * 24 * 30)))
    n = draw(st.integers(0, 120))
    ws: list[Workload] = []
    nodes: dict[str, MapNodeRecord] = {}
    for i in range(n):
        kind = draw(st.sampled_from(KINDS))
        age_h = draw(st.one_of(st.none(), st.integers(0, 24 * 500)))
        region = draw(st.sampled_from(("us-east-1", "eu-west-2")))
        attrs: dict[str, object] = {}
        if age_h is not None:
            attrs["LaunchTime"] = (now - timedelta(hours=age_h)).isoformat()
        node_kind = {
            "asg": "asg",
            "ec2_set": "ec2_instance",
            "lambda_fn": "lambda",
            "queue_fn": "lambda",
            "ecs_service": "ecs_service",
            "db_rds": "rds_instance",
            "db_ddb": "dynamodb_table",
        }[kind]
        node = MapNodeRecord(
            node_id=f"{A}:{region}:n{i}",
            kind=node_kind,
            native_id=f"n{i}",
            account_id=A,
            region=region,
            name=f"n{i}",
            attrs={**attrs, "clusterArn": "arn:aws:ecs:x:y:cluster/c"},
        )
        nodes[node.node_id] = node
        front: list[MapNodeRecord] = []
        if kind == "queue_fn":
            q = MapNodeRecord(f"{A}:{region}:q{i}", "sqs_queue", f"q{i}", A, region, name=f"q{i}")
            nodes[q.node_id] = q
            front.append(q)
        wkind = "db" if kind.startswith("db") else ("lambda_fn" if kind == "queue_fn" else kind)
        ws.append(_w(wkind, node, front=front))
    return ws, nodes, now


@settings(max_examples=500, deadline=None)
@given(mixes(), st.sets(st.sampled_from(("H", "F", "D")), min_size=1))
def test_pack_never_exceeds_limits(
    mix: tuple[list[Workload], dict[str, MapNodeRecord], datetime], tiers: set[str]
) -> None:
    ws, nodes, now = mix
    qs = queries_for(
        ws,
        nodes,
        now=now,
        tiers=frozenset(tiers),
        cwagent=NONE,
        container_insights=NONE,
        predictive=NONE,
    )
    calls = pack(qs)
    assert sum(len(c.queries) for c in calls) == len(qs)
    for call in calls:
        assert 0 < len(call.queries) <= MAX_QUERIES
        assert call.datapoints <= MAX_DATAPOINTS
        span = (call.end - call.start).total_seconds()
        assert len(call.queries) * math.ceil(span / call.period_s) <= MAX_DATAPOINTS
        assert call.period_s in (PERIOD[call.tier], 300)
        assert {(q.tier, q.account_id, q.region) for q in call.queries} == {
            (call.tier, call.account_id, call.region)
        }
        for q in call.queries:
            assert q.start >= now - timedelta(days=455 if q.tier != "F" else 15)


def test_call_window_counts_every_query_over_it() -> None:
    """One StartTime/EndTime per GetMetricData call (Task 6): a young resource's query costs
    the call's whole window, so 11 full-year queries and one young one need two calls."""
    end = datetime(2026, 12, 21, 7, tzinfo=UTC)

    def q(i: int, days: int) -> MetricQuery:
        return MetricQuery(
            metric_key=f"{A}|r|AWS/EC2|CPUUtilization|InstanceId=i-{i:02d}|Average",
            namespace="AWS/EC2",
            metric="CPUUtilization",
            dimensions=(("InstanceId", f"i-{i:02d}"),),
            stat="Average",
            tier="H",
            start=end - timedelta(days=days),
            end=end,
            account_id=A,
            region="r",
        )

    qs = [q(i, 365) for i in range(11)] + [q(99, 2)]
    assert sum(x.datapoints for x in qs) <= MAX_DATAPOINTS  # by their own windows: one call
    calls = pack(qs)
    assert [len(c.queries) for c in calls] == [11, 1]
    assert calls[0].start == end - timedelta(days=365) and calls[1].start == end - timedelta(days=2)


def test_daily_reads_from_another_start_get_their_own_call() -> None:
    """Tier D series that read back to a different end (a weekly series, or a workload whose
    reads paused) get their own call, so the others still read 48 hours: billing is per
    metric, so the extra call costs nothing, and it reads fewer points."""
    end = datetime(2026, 12, 24, 5, tzinfo=UTC)

    def q(i: int, hours: int) -> MetricQuery:
        return MetricQuery(
            metric_key=f"{A}|r|AWS/EC2|CPUUtilization|InstanceId=i-{i:02d}|Average",
            namespace="AWS/EC2",
            metric="CPUUtilization",
            dimensions=(("InstanceId", f"i-{i:02d}"),),
            stat="Average",
            tier="D",
            start=end - timedelta(hours=hours),
            end=end,
            account_id=A,
            region="r",
        )

    calls = pack([q(1, 48), q(2, 72), q(3, 48)])
    assert sorted((c.start, len(c.queries)) for c in calls) == [
        (end - timedelta(hours=72), 1),
        (end - timedelta(hours=48), 2),
    ]


def test_asg_cpu_fine_tier_at_five_minutes_on_basic_monitoring() -> None:
    """Review M7. EC2 basic monitoring ("By default, your instance is configured for basic
    monitoring"; "All other default metrics are available in 5-minute periods", read 22 Dec
    2026, https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/manage-detailed-monitoring.html):
    a 60 s read of the group's CPU pays for five points and gets one. Tier F reads it at 300 s
    unless detailed monitoring is known to be on."""
    cpu = [q for q in _plan(frozenset({"F"})) if q.namespace == "AWS/EC2"]
    assert [(q.metric, q.period_s, q.datapoints) for q in cpu] == [
        ("CPUUtilization", 300, F_DAYS * 288)
    ]
    calls = pack(_plan(frozenset({"F"})))
    assert sorted(c.period_s for c in calls) == [60, 300]  # one period per call
    assert all({q.period_s for q in c.queries} == {c.period_s} for c in calls)
    # Detailed monitoring known on (the launch configuration's InstanceMonitoring): 60 s.
    ws, nodes = worked_example()
    asg = next(n for n in nodes.values() if n.kind == "asg")
    nodes[asg.node_id] = MapNodeRecord(
        **{**asg.__dict__, "attrs": {"InstanceMonitoring": {"Enabled": True}}}
    )
    fine = queries_for(
        ws,
        nodes,
        now=NOW,
        tiers=frozenset({"F"}),
        cwagent=NONE,
        container_insights=NONE,
        predictive=NONE,
    )
    assert {q.period_s for q in fine if q.namespace == "AWS/EC2"} == {60}


# --- Judges follow-up A: the back-test's group counts and the read cap ----------------------

GROUP_COUNTS = {"GroupTotalInstances", "GroupStandbyInstances", "GroupAndWarmPoolTotalCapacity"}
WARM_METRIC = "GroupAndWarmPoolTotalCapacity"


def _group_reads(tiers: frozenset[str], **kw: Any) -> set[tuple[str, str]]:
    return {(q.metric, q.tier) for q in _plan(tiers, **kw) if q.metric in GROUP_COUNTS}


def test_warm_pool_capacity_read_daily_only_for_a_group_with_a_pool() -> None:
    """Follow-up A(1) and C: GroupAndWarmPoolTotalCapacity is published only for a group with a
    warm pool. A group with one now reads it daily; any other group reads it in its first build
    (a year back) and then once a week (tier D on the tier-F day), so a pool added or removed
    between reads is still seen (the series is read from where it ends, with no hole)."""
    pool = frozenset({"shop-web-asg"})
    none: frozenset[str] = frozenset()
    first = frozenset({"H", "F"})
    daily, weekly = frozenset({"D"}), frozenset({"D", "F"})
    assert (WARM_METRIC, "H") in _group_reads(first, warm_pools=none)
    assert (WARM_METRIC, "D") in _group_reads(daily, warm_pools=pool)
    assert (WARM_METRIC, "D") not in _group_reads(daily, warm_pools=none)
    assert (WARM_METRIC, "D") in _group_reads(weekly, warm_pools=none)
    # The other two counts are read daily either way.
    for metric in ("GroupTotalInstances", "GroupStandbyInstances"):
        assert (metric, "D") in _group_reads(daily, warm_pools=none)


def test_group_counts_can_be_left_out() -> None:
    """Follow-up A(2): the back-test-only counts are the first reads left out when the plan
    needs more than the accepted cap."""
    assert _group_reads(ALL, backtest_counts=False) == set()
    kept = {q.metric_key for q in _plan(ALL)} - {
        q.metric_key for q in _plan(ALL) if q.metric in GROUP_COUNTS
    }
    assert {q.metric_key for q in _plan(ALL, backtest_counts=False)} == kept


def test_monthly_counts_a_weekly_read_at_its_cadence() -> None:
    """A tier-H query refreshed weekly costs 1 + 4.35 reads a month, not 1 + 30."""
    from cloudoptics.costmap.profile.plan import counts

    qs = _plan(frozenset({"H", "F"}), warm_pools=frozenset())
    got = counts(qs, warm_pools=frozenset())
    assert (got["H"], got["F"], got["W"]) == (41, 5, 1)
    assert monthly_metrics(41, 5, 1) == math.ceil(40 * 30 + 6 * 4.35 + 41 + 5)
    assert monthly_metrics(41, 5) == math.ceil(41 * 30 + 5 * 4.35 + 41 + 5)
    # The pool group's read is daily.
    assert counts(qs, warm_pools=frozenset({"shop-web-asg"}))["W"] == 0
