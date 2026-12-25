"""ALB request counts per target group through the customer's resource role (stage 3 Task 5).

CloudWatch answers through real boto3 clients with a Stubber, so request parameters and responses
are checked against botocore's model, and the ``costmap_stub`` guard (``role="resource"``) fails
any call the resource role is not meant to make. Response shapes follow the GetMetricData API
reference (MetricDataResults with Id, Label, Timestamps, Values, StatusCode; NextToken), and the
dimension values follow "CloudWatch metrics for your Application Load Balancer" (LoadBalancer
``app/my-load-balancer/50dc6c495c0c9188``, TargetGroup ``targetgroup/my-targets/73e2d6bc24d8a067``;
both read 16 Dec 2026). Budget rows are deleted in ``finally``.
"""

from __future__ import annotations

import re
import threading
import uuid
from datetime import UTC, date, datetime
from typing import Any

import pytest
from costmap_accounts import ACCOUNT, REGION
from costmap_stub import stubbed
from fake_aws import client_error
from httpx import AsyncClient
from test_cfn_map_role import map_statements
from test_cloudformation import TEMPLATES, load
from test_costmap_build import stored
from test_costmap_discovery import mapped

from cloudoptics.connectors import aws
from cloudoptics.connectors import service as connectors
from cloudoptics.costmap import alb_metrics, build
from cloudoptics.costmap.permissions import (
    MAP_ACTIONS,
    MAP_DENIED,
    OPERATION_ACTION,
    ROLE_OPERATIONS,
)
from cloudoptics.platform.db import get_sessionmaker, scope
from cloudoptics.platform.settings import get_settings

ELB = f"arn:aws:elasticloadbalancing:{REGION}:{ACCOUNT}:"
WEB_ALB = ELB + "loadbalancer/app/web-alb/1111aaaa2222bbbb"
ADMIN_ALB = ELB + "loadbalancer/app/admin-alb/3333cccc4444dddd"
WEB_TG = ELB + "targetgroup/web-tg/0000aaaa00000001"
ADMIN_TG = ELB + "targetgroup/admin-tg/0000aaaa00000002"
HOOKS_TG = ELB + "targetgroup/hooks-tg/0000aaaa00000003"
NODE = f"{ACCOUNT}:{REGION}:"
PERIOD = (date(2026, 11, 1), date(2026, 11, 30))


def test_dimension_values_from_arns() -> None:
    elb = "arn:aws:elasticloadbalancing:us-west-2:123456789012:"
    lb = elb + "loadbalancer/app/my-load-balancer/50dc6c495c0c9188"
    tg = elb + "targetgroup/my-targets/73e2d6bc24d8a067"
    assert alb_metrics.lb_dimension(lb) == "app/my-load-balancer/50dc6c495c0c9188"
    assert alb_metrics.tg_dimension(tg) == "targetgroup/my-targets/73e2d6bc24d8a067"


def test_queries_use_documented_dimensions_and_sum() -> None:
    queries, ids = alb_metrics.queries([(WEB_ALB, WEB_TG)])
    assert ids == {"q0": WEB_TG}
    assert queries == [
        {
            "Id": "q0",
            "MetricStat": {
                "Metric": {
                    "Namespace": "AWS/ApplicationELB",
                    "MetricName": "RequestCount",
                    "Dimensions": [
                        {"Name": "LoadBalancer", "Value": "app/web-alb/1111aaaa2222bbbb"},
                        {"Name": "TargetGroup", "Value": "targetgroup/web-tg/0000aaaa00000001"},
                    ],
                },
                "Period": 86400,
                "Stat": "Sum",
            },
            "ReturnData": True,
        }
    ]
    # And botocore accepts the shape.
    client, stub = stubbed("cloudwatch", REGION, role="resource")
    stub.add_response(
        "get_metric_data",
        {"MetricDataResults": []},
        {
            "MetricDataQueries": queries,
            "StartTime": datetime(2026, 11, 1, tzinfo=UTC),
            "EndTime": datetime(2026, 12, 1, tzinfo=UTC),
            "ScanBy": "TimestampAscending",
        },
    )
    with stub:
        alb_metrics.fetch(client, [(WEB_ALB, WEB_TG)], PERIOD)
    stub.assert_no_pending_responses()


def test_queries_batched_at_500() -> None:
    pairs = [(WEB_ALB, f"{ELB}targetgroup/t{i}/{i:016x}") for i in range(1001)]
    batches = alb_metrics.batches(pairs)
    assert [len(q) for q, _ in batches] == [500, 500, 1]
    assert sorted(t for _, ids in batches for t in ids.values()) == sorted(t for _, t in pairs)
    with pytest.raises(ValueError, match="500"):
        alb_metrics.queries(pairs)


def test_nlb_not_queried() -> None:
    nlb = ELB + "loadbalancer/net/my-nlb/0000bbbb00000001"
    assert alb_metrics.application_pairs(
        [("application", WEB_ALB, WEB_TG), ("network", nlb, WEB_TG)]
    ) == [(WEB_ALB, WEB_TG)]


def test_role_operations_guard() -> None:
    client, _ = stubbed("cloudwatch", REGION, role="resource")
    with pytest.raises(AssertionError, match="not a resource operation"):
        client.describe_alarms()
    billing, _ = stubbed("bcm-data-exports", "us-east-1", role="billing")
    with pytest.raises(AssertionError, match="not a billing operation"):
        billing.update_export(
            ExportArn="arn:aws:bcm-data-exports:us-east-1:111122223333:export/x",
            Export={
                "Name": "x",
                "DataQuery": {"QueryStatement": "SELECT 1"},
                "DestinationConfigurations": {
                    "S3Destination": {
                        "S3Bucket": "b",
                        "S3Prefix": "p",
                        "S3Region": "us-east-1",
                        "S3OutputConfigurations": {
                            "OutputType": "CUSTOM",
                            "Format": "PARQUET",
                            "Compression": "PARQUET",
                            "Overwrite": "OVERWRITE_REPORT",
                        },
                    }
                },
                "RefreshCadence": {"Frequency": "SYNCHRONOUS"},
            },
        )
    # The map role's operations are unchanged.
    assert ROLE_OPERATIONS["map"] is OPERATION_ACTION


def role_actions(template: str, role: str) -> set[str]:
    out: set[str] = set()
    for policy in load(template)["Resources"][role]["Properties"].get("Policies", []):
        for statement in policy["PolicyDocument"]["Statement"]:
            if statement["Effect"] == "Allow":
                action = statement["Action"]
                out |= {action} if isinstance(action, str) else set(action)
    return out


def iam_pattern(pattern: str) -> re.Pattern[str]:
    """An IAM Action pattern as a regex: ``*`` any run of characters, ``?`` one character, every
    other character literal (no ``[...]`` classes: that is fnmatch, not IAM)."""
    return re.compile(
        "".join(".*" if c == "*" else "." if c == "?" else re.escape(c) for c in pattern)
    )


def granted(action: str, actions: set[str]) -> bool:
    # An IAM Action may hold * and ? wildcards (compute-optimizer:Get* covers judge (c)'s calls).
    # IAM ignores case; the templates use the documented case, so a case-sensitive match is
    # the stricter check.
    return any(iam_pattern(pattern).fullmatch(action) for pattern in actions)


def test_granted_matches_like_iam() -> None:
    """IAM action wildcards are ``*`` (any run of characters) and ``?`` (one character); nothing
    else is special (fnmatch's ``[...]`` classes are not IAM syntax, #180 review M6)."""
    assert granted("compute-optimizer:GetEnrollmentStatus", {"compute-optimizer:Get*"})
    assert granted("ec2:DescribeInstances", {"ec2:Describe?nstances"})
    assert not granted("compute-optimizer:PutRecommendationPreferences", {"compute-optimizer:Get*"})
    assert not granted("ec2:DescribeInstances", {"ec2:Describe[I]nstances"})
    assert not granted("ec2:Describe[I]nstances", {"ec2:DescribeInstances"})
    assert granted("ec2:Describe[I]nstances", {"ec2:Describe[I]nstances"})
    assert not granted("ec2:DescribeInstancesX", {"ec2:Describe?nstances"})


#: Every wildcard action the templates grant, per role (#180 review M6). A new or broader
#: wildcard fails here first: it widens what the role-operation guard above accepts.
WILDCARDS = {
    "ResourceRole": {
        "compute-optimizer:Describe*",
        "compute-optimizer:Get*",
        "cost-optimization-hub:Get*",
        "cost-optimization-hub:List*",
        "elasticloadbalancing:Describe*",
        "rds:Describe*",
    },
    "BillingRole": {"ce:Describe*", "ce:Get*", "ce:List*", "savingsplans:Describe*"},
    "MapRole": set(),
}


@pytest.mark.parametrize(
    ("template", "role"),
    [
        ("cloudoptics-access.yaml", "ResourceRole"),
        ("cloudoptics-access.yaml", "BillingRole"),
        ("cloudoptics-access.yaml", "MapRole"),
        ("resource-role.yaml", "ResourceRole"),
        ("resource-role.yaml", "MapRole"),
    ],
)
def test_template_wildcard_actions_pinned(template: str, role: str) -> None:
    actions = role_actions(template, role)
    assert {a for a in actions if "*" in a or "?" in a} == WILDCARDS[role]


@pytest.mark.parametrize("template", ["cloudoptics-access.yaml", "resource-role.yaml"])
def test_resource_and_billing_templates_grant_role_operations(template: str) -> None:
    resource = role_actions(template, "ResourceRole")
    assert all(granted(a, resource) for a in ROLE_OPERATIONS["resource"].values())
    if template == "cloudoptics-access.yaml":
        billing = role_actions(template, "BillingRole")
        assert all(granted(a, billing) for a in ROLE_OPERATIONS["billing"].values())


def test_role_operations_documented() -> None:
    doc = (TEMPLATES.parents[1] / "docs" / "aws-map-permissions.md").read_text(encoding="utf-8")
    section = doc.split("## Calls the map makes with your other Cloudoptics roles", 1)[1]
    for role in ("resource", "billing"):
        for action in ROLE_OPERATIONS[role].values():  # type: ignore[index]
            assert f"`{action}`" in section


def test_map_actions_unchanged_and_q2_denies_kept() -> None:
    # Stage 3 adds no map-role permission; the Q2 calls stay denied.
    statements = map_statements("cloudoptics-access.yaml")
    allowed = {
        a
        for s in statements
        if s["Effect"] == "Allow"
        for a in ([s["Action"]] if isinstance(s["Action"], str) else s["Action"])
    }
    assert allowed == set(MAP_ACTIONS)
    assert not any(a.startswith("cloudwatch:") for a in MAP_ACTIONS)
    for action in (
        "lambda:ListFunctions",
        "cloudfront:ListDistributions",
        "cloudformation:DescribeStacks",
    ):
        assert action in MAP_DENIED


# Pulling (database) -------------------------------------------------------------------------


class CloudWatch:
    """What CloudWatch answers: ``days[tg dimension] = [(day, value)]``, or an error code."""

    def __init__(self) -> None:
        self.days: dict[str, list[tuple[date, float]]] = {}
        self.error: str | None = None
        self.assume_error: str | Exception | None = None
        self.page_size = 2  # results per page, so NextToken is followed
        self.calls: list[dict[str, Any]] = []
        self.assumed: list[tuple[str, str]] = []
        self.lock = threading.Lock()

    def client(self, region: str) -> Any:
        client, stub = stubbed("cloudwatch", region, role="resource")

        def remember(params: dict[str, Any], **_: Any) -> None:
            with self.lock:
                self.calls.append(dict(params))
            queue(params)

        def queue(params: dict[str, Any]) -> None:
            if self.error:
                stub.add_client_error("get_metric_data", self.error, self.error, 400)
                return
            results = []
            for q in params["MetricDataQueries"]:
                dims = {d["Name"]: d["Value"] for d in q["MetricStat"]["Metric"]["Dimensions"]}
                values = self.days.get(dims["TargetGroup"], [])
                results.append(
                    {
                        "Id": q["Id"],
                        "Label": "RequestCount",
                        "Timestamps": [
                            datetime(d.year, d.month, d.day, tzinfo=UTC) for d, _ in values
                        ],
                        "Values": [v for _, v in values],
                        "StatusCode": "Complete",
                    }
                )
            start = int(params.get("NextToken") or 0)
            page = results[start : start + self.page_size]
            more = start + self.page_size < len(results)
            stub.add_response(
                "get_metric_data",
                {
                    "MetricDataResults": page,
                    **({"NextToken": str(start + self.page_size)} if more else {}),
                },
            )

        # First, so the answer is queued before the Stubber looks for it.
        client.meta.events.register_first("before-parameter-build.*.*", remember)
        stub.activate()
        return client


class Session:
    def __init__(self, cw: CloudWatch) -> None:
        self.cw = cw

    def client(self, service: str, region: str = REGION) -> Any:
        assert service == "cloudwatch"
        return self.cw.client(region)


class Factory:
    def __init__(self, cw: CloudWatch) -> None:
        self.cw = cw

    def assume(self, role_arn: str, external_id: str, name: str) -> Session:
        self.cw.assumed.append((role_arn, name))
        if isinstance(self.cw.assume_error, Exception):
            raise self.cw.assume_error
        if self.cw.assume_error:
            raise client_error(self.cw.assume_error)
        return Session(self.cw)


@pytest.fixture
def cw():  # type: ignore[no-untyped-def]
    w = CloudWatch()
    connectors.set_session_factory(Factory(w))
    yield w
    connectors.set_session_factory(None)


async def messy_snapshot(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, *, access: bool = True
) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
    tenant, connection, _ = await mapped(client, login, owner_sql)
    owner_sql(
        "INSERT INTO cloud_account (id, tenant_id, connection_id, provider_account_id, "
        "account_type, resource_access) VALUES (gen_random_uuid(), %s, %s, %s, 'member', %s)",
        str(tenant),
        str(connection),
        ACCOUNT,
        access,
    )
    snap = await stored(tenant, connection, "messy")
    await build.derive_snapshot(tenant, snap)
    return tenant, connection, snap


def sums(owner_sql, connection: uuid.UUID) -> dict[str, tuple[Any, ...]]:  # type: ignore[no-untyped-def]
    rows = owner_sql(
        "SELECT target_group_arn, request_count, status, lower(period), upper(period) "
        "FROM map_metric_sum WHERE connection_id = %s",
        str(connection),
    )
    return {r[0]: tuple(r[1:]) for r in rows}


def used(owner_sql, tenant: uuid.UUID) -> int:  # type: ignore[no-untyped-def]
    rows = owner_sql(
        "SELECT coalesce(sum(units), 0) FROM aws_api_usage WHERE tenant_id = %s AND api = %s",
        str(tenant),
        alb_metrics.BUDGET_API,
    )
    return int(rows[0][0])


def clear_budget(owner_sql, tenant: uuid.UUID) -> None:  # type: ignore[no-untyped-def]
    owner_sql("DELETE FROM aws_api_usage WHERE tenant_id = %s", str(tenant))


async def counts(tenant: uuid.UUID, connection: uuid.UUID, snap: uuid.UUID) -> Any:
    async with get_sessionmaker()() as session, session.begin():
        await scope(session, tenant_id=tenant)
        return await alb_metrics.request_counts(session, connection, snap, PERIOD)


async def test_pull_sums_days_and_stores(client: AsyncClient, login, owner_sql, cw) -> None:  # type: ignore[no-untyped-def]
    tenant, connection, snap = await messy_snapshot(client, login, owner_sql)
    try:
        cw.days = {
            "targetgroup/web-tg/0000aaaa00000001": [
                (date(2026, 11, 1), 400.0),
                (date(2026, 11, 2), 200.0),
            ],
            "targetgroup/admin-tg/0000aaaa00000002": [(date(2026, 11, 5), 300.0)],
        }
        assert await alb_metrics.pull_requests(tenant, connection, snap, PERIOD) == "ok"
        assert cw.assumed == [
            (aws.resource_role_arn(ACCOUNT), aws.session_name(tenant, "map-cost"))
        ]
        call = cw.calls[0]
        assert call["StartTime"] == datetime(2026, 11, 1, tzinfo=UTC)
        assert call["EndTime"] == datetime(2026, 12, 1, tzinfo=UTC)
        assert call["ScanBy"] == "TimestampAscending"
        assert len(cw.calls) == 2  # three queries, two per page
        assert sums(owner_sql, connection) == {
            WEB_TG: (600, "ok", date(2026, 11, 1), date(2026, 12, 1)),
            ADMIN_TG: (300, "ok", date(2026, 11, 1), date(2026, 12, 1)),
            HOOKS_TG: (0, "ok", date(2026, 11, 1), date(2026, 12, 1)),
        }
        assert used(owner_sql, tenant) == 3
        got = await counts(tenant, connection, snap)
        assert got.status == "ok"
        assert dict(got.by_target_group) == {
            NODE + WEB_TG: 600,
            NODE + ADMIN_TG: 300,
            NODE + HOOKS_TG: 0,
        }
    finally:
        clear_budget(owner_sql, tenant)


async def test_no_resource_access_is_no_role_without_call(
    client: AsyncClient, login, owner_sql, cw
) -> None:  # type: ignore[no-untyped-def]
    tenant, connection, snap = await messy_snapshot(client, login, owner_sql, access=False)
    try:
        assert await alb_metrics.pull_requests(tenant, connection, snap, PERIOD) == "partial"
        assert cw.assumed == [] and cw.calls == []
        assert {v[:2] for v in sums(owner_sql, connection).values()} == {(None, "no_role")}
        assert used(owner_sql, tenant) == 0
        got = await counts(tenant, connection, snap)
        assert got.status == "no_role" and dict(got.by_target_group) == {}
    finally:
        clear_budget(owner_sql, tenant)


async def test_budget_reserved_before_call_and_over_budget_skips(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, cw, monkeypatch
) -> None:
    tenant, connection, snap = await messy_snapshot(client, login, owner_sql)
    try:
        monkeypatch.setattr(get_settings(), "metrics_daily_budget", 2)
        reserved: list[int] = []

        def seen(**_: Any) -> None:
            reserved.append(used(owner_sql, tenant))

        cw_client = cw.client

        def client_with_check(region: str) -> Any:
            c = cw_client(region)
            c.meta.events.register_first("before-call.*.*", seen)
            return c

        cw.client = client_with_check  # type: ignore[method-assign]
        assert await alb_metrics.pull_requests(tenant, connection, snap, PERIOD) == "partial"
        assert cw.calls == []  # three queries in one Region, two units left: nothing called
        assert {v[:2] for v in sums(owner_sql, connection).values()} == {(None, "over_budget")}
        monkeypatch.setattr(get_settings(), "metrics_daily_budget", 10)
        assert await alb_metrics.pull_requests(tenant, connection, snap, PERIOD) == "ok"
        assert reserved and reserved[0] == 3  # the units were reserved before the first call
    finally:
        clear_budget(owner_sql, tenant)


async def test_budget_reservation_is_atomic_under_a_stale_read(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, cw, monkeypatch
) -> None:
    """Review of #148: two pulls running at once each read the units used, then both added
    theirs. The reservation itself now checks the budget (one statement), so a pull that read
    a stale count still cannot go over it. The stale read is simulated: the usage row is
    already at the budget while the pull is told nothing was used."""
    tenant, connection, snap = await messy_snapshot(client, login, owner_sql)
    today = datetime.now(UTC).date()
    try:
        monkeypatch.setattr(get_settings(), "metrics_daily_budget", 10)
        owner_sql(
            "INSERT INTO aws_api_usage (tenant_id, day, api, units) VALUES (%s, %s, %s, 9)",
            str(tenant),
            today,
            alb_metrics.BUDGET_API,
        )
        stale = (
            "SELECT 0 WHERE CAST(:t AS uuid) IS NOT NULL AND CAST(:d AS date) IS NOT NULL "
            "AND CAST(:api AS text) IS NOT NULL"
        )
        monkeypatch.setattr(alb_metrics, "USED_SQL", stale)
        assert await alb_metrics.pull_requests(tenant, connection, snap, PERIOD) == "partial"
        assert cw.calls == []  # three queries, one unit left: nothing called
        assert used(owner_sql, tenant) == 9  # and nothing reserved
        assert {v[:2] for v in sums(owner_sql, connection).values()} == {(None, "over_budget")}
    finally:
        clear_budget(owner_sql, tenant)


@pytest.mark.parametrize("code", ["AccessDenied", "AccessDeniedException"])
async def test_access_denied_recorded_as_denied(
    client: AsyncClient, login, owner_sql, cw, code
) -> None:  # type: ignore[no-untyped-def]
    tenant, connection, snap = await messy_snapshot(client, login, owner_sql)
    try:
        cw.error = code
        assert await alb_metrics.pull_requests(tenant, connection, snap, PERIOD) == "partial"
        assert {v[:2] for v in sums(owner_sql, connection).values()} == {(None, "denied")}
        got = await counts(tenant, connection, snap)
        assert got.status == "denied"
    finally:
        clear_budget(owner_sql, tenant)


async def test_other_errors_recorded_as_error(client: AsyncClient, login, owner_sql, cw) -> None:  # type: ignore[no-untyped-def]
    tenant, connection, snap = await messy_snapshot(client, login, owner_sql)
    try:
        cw.error = "InternalServiceFault"
        assert await alb_metrics.pull_requests(tenant, connection, snap, PERIOD) == "partial"
        assert {v[:2] for v in sums(owner_sql, connection).values()} == {(None, "error")}
        cw.error = None
        cw.assume_error = "AccessDenied"
        assert await alb_metrics.pull_requests(tenant, connection, snap, PERIOD) == "partial"
        assert {v[:2] for v in sums(owner_sql, connection).values()} == {(None, "denied")}
    finally:
        clear_budget(owner_sql, tenant)


async def test_3a_3_our_refused_renewal_is_an_error_not_denied(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, cw
) -> None:
    """The broker's renewal refused (``BrokerRenewalError`` keeps AWS's AccessDenied) says
    nothing about the customer's resource role: an error, read again next time, never
    "denied", which the map shows as access denied and offers a stack update for (ADR-029
    §8)."""
    tenant, connection, snap = await messy_snapshot(client, login, owner_sql)
    try:
        denied = client_error("AccessDenied")
        cw.assume_error = aws.BrokerRenewalError(denied.response, "AssumeRole")
        assert await alb_metrics.pull_requests(tenant, connection, snap, PERIOD) == "partial"
        assert {v[:2] for v in sums(owner_sql, connection).values()} == {(None, "error")}
    finally:
        clear_budget(owner_sql, tenant)


async def test_cached_period_makes_no_call(client: AsyncClient, login, owner_sql, cw) -> None:  # type: ignore[no-untyped-def]
    tenant, connection, snap = await messy_snapshot(client, login, owner_sql)
    try:
        assert await alb_metrics.pull_requests(tenant, connection, snap, PERIOD) == "ok"
        calls, units = len(cw.calls), used(owner_sql, tenant)
        assert await alb_metrics.pull_requests(tenant, connection, snap, PERIOD) == "ok"
        assert (len(cw.calls), used(owner_sql, tenant)) == (calls, units)
        # Another period is read again.
        other = (date(2026, 11, 2), date(2026, 12, 1))
        assert await alb_metrics.pull_requests(tenant, connection, snap, other) == "ok"
        assert len(cw.calls) > calls
    finally:
        clear_budget(owner_sql, tenant)


async def test_request_counts_missing_before_any_pull(
    client: AsyncClient, login, owner_sql, cw
) -> None:  # type: ignore[no-untyped-def]
    tenant, connection, snap = await messy_snapshot(client, login, owner_sql)
    got = await counts(tenant, connection, snap)
    assert got.status == "missing" and dict(got.by_target_group) == {}
