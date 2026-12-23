"""The budgeted CloudWatch reader for the workload profile (plan Task 6, ADR-024 §2.3, S41).

CloudWatch answers through real boto3 clients with a Stubber, so request parameters and
responses are checked against botocore's model, and the ``costmap_stub`` guard
(``role="resource"``) fails any call the resource role is not meant to make. Response shapes
follow the GetMetricData API reference (MetricDataResults with Id, Label, Timestamps, Values,
StatusCode ``Complete | InternalError | PartialData | Forbidden``; NextToken; Messages) and the
ListMetrics API reference (Metrics with Namespace, MetricName, Dimensions; NextToken), both read
21 Dec 2026. Budget rows are deleted in ``finally``.
"""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest
from costmap_accounts import ACCOUNT, REGION
from costmap_stub import stubbed
from httpx import AsyncClient
from test_costmap_discovery import mapped

from cloudoptics.costmap import cw_reader
from cloudoptics.costmap.cw_reader import (
    BudgetExhausted,
    PlanError,
    Series,
    SeriesKey,
    TokenBucket,
)
from cloudoptics.costmap.profile.plan import Call, MetricQuery, series_key
from cloudoptics.metrics.puller import BUDGET_API
from cloudoptics.platform.db import get_sessionmaker, scope
from cloudoptics.platform.settings import get_settings

NOW = datetime(2026, 12, 21, 7, 30, tzinfo=UTC)
END = datetime(2026, 12, 21, 7, tzinfo=UTC)
MONTH = date(2026, 12, 1)


class Aws:
    """Stands for an ``AssumedSession`` of the resource role: one stubbed client per service."""

    def __init__(self, role: Any = "resource") -> None:
        self.role = role
        self.clients: dict[tuple[str, str], tuple[Any, Any]] = {}
        self.calls = 0

    def stub(self, service: str = "cloudwatch", region: str = REGION) -> Any:
        if (service, region) not in self.clients:
            client, stub = stubbed(service, region, role=self.role)

            def seen(**_: Any) -> None:
                self.calls += 1

            client.meta.events.register_first("before-call.*.*", seen)
            stub.activate()
            self.clients[(service, region)] = (client, stub)
        return self.clients[(service, region)][1]

    def client(self, service: str, region: str = REGION) -> Any:
        self.stub(service, region)
        return self.clients[(service, region)][0]


def _query(i: int, tier: str = "H", hours: int = 4) -> MetricQuery:
    dims = (("InstanceId", f"i-{i:017x}"),)
    period = 3600 if tier == "H" else 60
    return MetricQuery(
        metric_key=series_key(ACCOUNT, REGION, "AWS/EC2", "CPUUtilization", dict(dims), "Average"),
        namespace="AWS/EC2",
        metric="CPUUtilization",
        dimensions=dims,
        stat="Average",
        tier=tier,  # type: ignore[arg-type]
        start=END - timedelta(seconds=hours * period),
        end=END,
        account_id=ACCOUNT,
        region=REGION,
    )


def _request(call: Call) -> dict[str, Any]:
    return {
        "MetricDataQueries": cw_reader.metric_data_queries(call),
        "StartTime": call.start,
        "EndTime": call.end,
        "ScanBy": "TimestampAscending",
    }


def _result(qid: str, points: list[tuple[datetime, float]], status: str = "Complete") -> Any:
    return {
        "Id": qid,
        "Label": "CPUUtilization",
        "Timestamps": [t for t, _ in points],
        "Values": [v for _, v in points],
        "StatusCode": status,
    }


async def _budget(owner_sql, tenant, connection, cap: int, used: int = 0, paused: bool = False):  # type: ignore[no-untyped-def]
    owner_sql(
        "INSERT INTO map_cw_budget (tenant_id, connection_id, month, cap_metrics, used_metrics, "
        "paused_at) VALUES (%s, %s, %s, %s, %s, CASE WHEN %s THEN now() END)",
        str(tenant),
        str(connection),
        MONTH,
        cap,
        used,
        paused,
    )


def _counters(owner_sql, tenant, connection) -> tuple[int, int]:  # type: ignore[no-untyped-def]
    [(month,)] = owner_sql(
        "SELECT used_metrics FROM map_cw_budget WHERE connection_id = %s AND month = %s",
        str(connection),
        MONTH,
    )
    day = owner_sql(
        "SELECT units FROM aws_api_usage WHERE tenant_id = %s AND day = %s AND api = %s",
        str(tenant),
        NOW.date(),
        BUDGET_API,
    )
    return int(month), int(day[0][0]) if day else 0


def _clear(owner_sql, tenant) -> None:  # type: ignore[no-untyped-def]
    owner_sql("DELETE FROM aws_api_usage WHERE tenant_id = %s", str(tenant))
    owner_sql("DELETE FROM map_cw_budget WHERE tenant_id = %s", str(tenant))


async def _reserve(tenant: uuid.UUID, connection: uuid.UUID, n: int) -> None:
    async with get_sessionmaker()() as db:
        await cw_reader.reserve(db, tenant, connection, n, now=NOW)


async def test_reservation_counts_both_budgets_atomically(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch
) -> None:
    tenant, connection, _ = await mapped(client, login, owner_sql)
    try:
        await _budget(owner_sql, tenant, connection, cap=10)
        monkeypatch.setattr(get_settings(), "metrics_daily_budget", 5)
        await _reserve(tenant, connection, 3)
        assert _counters(owner_sql, tenant, connection) == (3, 3)
        # The day refuses (3 + 3 > 5): the month must not keep the 3 either.
        with pytest.raises(BudgetExhausted) as day:
            await _reserve(tenant, connection, 3)
        assert day.value.reason == "day"
        assert _counters(owner_sql, tenant, connection) == (3, 3)
        # A day row that another connection filled after the month row was read: still refused.
        monkeypatch.setattr(get_settings(), "metrics_daily_budget", 100)
        owner_sql(
            "UPDATE aws_api_usage SET units = 99 WHERE tenant_id = %s AND api = %s",
            str(tenant),
            BUDGET_API,
        )
        with pytest.raises(BudgetExhausted):
            await _reserve(tenant, connection, 2)
        assert _counters(owner_sql, tenant, connection) == (3, 99)
        # The month refuses (3 + 8 > 10): nothing added to the day.
        with pytest.raises(BudgetExhausted) as month:
            await _reserve(tenant, connection, 8)
        assert month.value.reason == "month"
        assert _counters(owner_sql, tenant, connection) == (3, 99)
    finally:
        _clear(owner_sql, tenant)


async def test_no_budget_row_or_paused_is_exhausted(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql
) -> None:
    tenant, connection, _ = await mapped(client, login, owner_sql)
    try:
        with pytest.raises(BudgetExhausted) as none:
            await _reserve(tenant, connection, 1)
        assert none.value.reason == "month"
        await _budget(owner_sql, tenant, connection, cap=10, paused=True)
        with pytest.raises(BudgetExhausted):
            await _reserve(tenant, connection, 1)
        assert _counters(owner_sql, tenant, connection) == (0, 0)
    finally:
        _clear(owner_sql, tenant)


async def test_budget_exhausted_stops_before_call(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql
) -> None:
    tenant, connection, _ = await mapped(client, login, owner_sql)
    aws = Aws()
    try:
        await _budget(owner_sql, tenant, connection, cap=2, used=1)
        call = Call("H", (_query(1), _query(2)), ACCOUNT, REGION)
        aws.stub()
        async with get_sessionmaker()() as db:
            with pytest.raises(BudgetExhausted):
                await cw_reader.run_calls(db, aws, connection, [call], tenant_id=tenant, now=NOW)  # type: ignore[arg-type]
        assert aws.calls == 0
        assert _counters(owner_sql, tenant, connection) == (1, 0)
    finally:
        _clear(owner_sql, tenant)


async def test_run_calls_reserves_then_reads(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql
) -> None:
    tenant, connection, _ = await mapped(client, login, owner_sql)
    aws = Aws()
    try:
        await _budget(owner_sql, tenant, connection, cap=10)
        q1, q2 = _query(1), _query(2)
        call = Call("H", (q1, q2), ACCOUNT, REGION)
        reserved: list[tuple[int, int]] = []
        aws.client("cloudwatch").meta.events.register_first(
            "before-call.*.*", lambda **_: reserved.append(_counters(owner_sql, tenant, connection))
        )
        aws.stub().add_response(
            "get_metric_data",
            {
                "MetricDataResults": [
                    _result("q0", [(q1.start, 1.0)]),
                    _result("q1", [(q2.start, 2.0)]),
                ],
                "Messages": [],
            },
            _request(call),
        )
        async with get_sessionmaker()() as db:
            got = await cw_reader.run_calls(db, aws, connection, [call], tenant_id=tenant, now=NOW)  # type: ignore[arg-type]
        assert reserved == [(2, 2)]  # both counters before the call
        assert got[(q1.metric_key, 3600)] == Series(q1.start, 3600, (1.0, None, None, None))
        assert got[(q2.metric_key, 3600)] == Series(q2.start, 3600, (2.0, None, None, None))
        aws.stub().assert_no_pending_responses()
    finally:
        _clear(owner_sql, tenant)


async def test_token_bucket_three_per_second() -> None:
    clock = [0.0]
    slept: list[float] = []

    async def sleep(s: float) -> None:
        slept.append(round(s, 9))
        clock[0] += s

    bucket = TokenBucket(clock=lambda: clock[0], sleep=sleep)
    assert (bucket.rate, bucket.burst) == (3.0, 3)
    for _ in range(6):
        await bucket.take()
    assert slept == [round(1 / 3, 9)] * 3  # three at once, then one every third of a second
    assert clock[0] == pytest.approx(1.0)


def test_one_bucket_per_session_and_region() -> None:
    a, b = Aws(), Aws()
    assert cw_reader.bucket(a, "us-east-1") is cw_reader.bucket(a, "us-east-1")  # type: ignore[arg-type]
    assert cw_reader.bucket(a, "us-east-1") is not cw_reader.bucket(a, "eu-west-2")  # type: ignore[arg-type]
    assert cw_reader.bucket(a, "us-east-1") is not cw_reader.bucket(b, "us-east-1")  # type: ignore[arg-type]


def _read(aws: Aws, call: Call, response: dict[str, Any]) -> dict[SeriesKey, Series]:
    aws.stub().add_response("get_metric_data", response, _request(call))
    return cw_reader.read_call(aws.client("cloudwatch", REGION), call)


def test_next_token_is_a_plan_error() -> None:
    q = _query(1)
    call = Call("H", (q,), ACCOUNT, REGION)
    with pytest.raises(PlanError, match="NextToken"):
        _read(Aws(), call, {"MetricDataResults": [_result("q0", [])], "NextToken": "more"})
    with pytest.raises(PlanError, match="PartialData"):
        _read(Aws(), call, {"MetricDataResults": [_result("q0", [], "PartialData")]})
    with pytest.raises(PlanError, match="missing"):
        _read(Aws(), call, {"MetricDataResults": []})


def test_missing_points_are_none_not_zero() -> None:
    q = _query(1, hours=4)
    call = Call("H", (q,), ACCOUNT, REGION)
    h = timedelta(hours=1)
    got = _read(
        Aws(),
        call,
        {"MetricDataResults": [_result("q0", [(q.start, 0.0), (q.start + 2 * h, 7.5)])]},
    )
    assert got == {(q.metric_key, 3600): Series(q.start, 3600, (0.0, None, 7.5, None))}


def test_queries_follow_the_documented_shape() -> None:
    q = _query(1)
    assert cw_reader.metric_data_queries(Call("H", (q,), ACCOUNT, REGION)) == [
        {
            "Id": "q0",
            "MetricStat": {
                "Metric": {
                    "Namespace": "AWS/EC2",
                    "MetricName": "CPUUtilization",
                    "Dimensions": [{"Name": "InstanceId", "Value": "i-00000000000000001"}],
                },
                "Period": 3600,
                "Stat": "Average",
            },
            "ReturnData": True,
        }
    ]


def test_resource_role_only() -> None:
    q = _query(1)
    call = Call("H", (q,), ACCOUNT, REGION)
    with pytest.raises(AssertionError, match="not a map operation"):
        _read(Aws(role="map"), call, {"MetricDataResults": [_result("q0", [])]})
    other, _ = stubbed("cloudwatch", REGION, role="resource")
    with pytest.raises(AssertionError, match="not a resource operation"):
        other.describe_alarms()


async def test_list_metrics_finds_agent_and_container_insights() -> None:
    aws = Aws()
    aws.stub().add_response(
        "list_metrics",
        {
            "Metrics": [
                {
                    "Namespace": "CWAgent",
                    "MetricName": "mem_used_percent",
                    "Dimensions": [{"Name": "InstanceId", "Value": "i-0aaa"}],
                }
            ],
            "NextToken": "page2",
        },
        {"Namespace": "CWAgent", "MetricName": "mem_used_percent"},
    )
    aws.stub().add_response(
        "list_metrics",
        {
            "Metrics": [
                {
                    "Namespace": "CWAgent",
                    "MetricName": "mem_used_percent",
                    "Dimensions": [{"Name": "AutoScalingGroupName", "Value": "web-asg"}],
                }
            ]
        },
        {"Namespace": "CWAgent", "MetricName": "mem_used_percent", "NextToken": "page2"},
    )
    assert await cw_reader.list_metrics(aws, REGION, "CWAgent") == {"i-0aaa", "web-asg"}  # type: ignore[arg-type]
    aws.stub().add_response(
        "list_metrics",
        {
            "Metrics": [
                {
                    "Namespace": "ECS/ContainerInsights",
                    "MetricName": "RunningTaskCount",
                    "Dimensions": [
                        {"Name": "ServiceName", "Value": "api"},
                        {"Name": "ClusterName", "Value": "prod"},
                    ],
                },
                {
                    "Namespace": "ECS/ContainerInsights",
                    "MetricName": "RunningTaskCount",
                    "Dimensions": [{"Name": "ClusterName", "Value": "prod"}],
                },
            ]
        },
        {"Namespace": "ECS/ContainerInsights", "MetricName": "RunningTaskCount"},
    )
    got = await cw_reader.list_metrics(aws, REGION, "ECS/ContainerInsights")  # type: ignore[arg-type]
    assert got == {"prod/api"}
    aws.stub().assert_no_pending_responses()


def _stored(owner_sql, connection) -> dict[tuple[str, int], tuple[datetime, list[Any]]]:  # type: ignore[no-untyped-def]
    rows = owner_sql(
        "SELECT metric_key, period_s, start_at, values FROM map_metric_series "
        "WHERE connection_id = %s",
        str(connection),
    )
    return {(r[0], r[1]): (r[2], list(r[3])) for r in rows}


async def _store(tenant: uuid.UUID, connection: uuid.UUID, series: dict[SeriesKey, Series]) -> None:
    async with get_sessionmaker()() as db, db.begin():
        await scope(db, tenant_id=tenant)
        await cw_reader.store_series(db, connection, series, now=NOW)


async def test_series_trimmed_on_write(client: AsyncClient, login, owner_sql) -> None:  # type: ignore[no-untyped-def]
    tenant, connection, _ = await mapped(client, login, owner_sql)
    h_start = END - timedelta(days=410)
    f_start = END - timedelta(days=16)
    h = Series(h_start, 3600, tuple(float(i) for i in range(410 * 24)))
    f = Series(f_start, 60, tuple(1.0 for _ in range(16 * 1440)))
    await _store(tenant, connection, {("k", 3600): h, ("k", 60): f})
    got = _stored(owner_sql, connection)
    h_at, h_values = got[("k", 3600)]
    assert h_at == END - timedelta(days=400) and len(h_values) == 400 * 24
    assert h_values[0] == float(10 * 24)  # the first ten days dropped
    f_at, f_values = got[("k", 60)]
    # Kept from 15 days before now (07:30), on the minute grid, to the last point (06:59).
    assert f_at == NOW - timedelta(days=15) and len(f_values) == 15 * 1440 - 30


async def test_store_merges_by_timestamp(client: AsyncClient, login, owner_sql) -> None:  # type: ignore[no-untyped-def]
    tenant, connection, _ = await mapped(client, login, owner_sql)
    hr = timedelta(hours=1)
    first = Series(END - 4 * hr, 3600, (1.0, 2.0, None, 4.0))
    await _store(tenant, connection, {("k", 3600): first})
    # Tier D re-reads the last two hours and one more: a new point wins, a missing one does not.
    again = Series(END - 2 * hr, 3600, (30.0, None, 50.0))
    await _store(tenant, connection, {("k", 3600): again})
    assert _stored(owner_sql, connection)[("k", 3600)] == (
        END - 4 * hr,
        [1.0, 2.0, 30.0, 4.0, 50.0],
    )


def test_cw_reader_has_no_price_or_rate() -> None:
    """DC2: the reader counts metrics; the charge comes from the rate card, never a literal."""
    import inspect

    source = inspect.getsource(cw_reader)
    assert "0.00001" not in source and "0.01" not in source
