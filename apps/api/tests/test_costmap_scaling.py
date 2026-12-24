"""Scaling settings from the map role into ``map_scaling_config`` (ADR-024 sections 1 and 9, S5b.1).

The AWS side is real boto3 clients answering from documented response shapes
(tests/fixtures/aws_map/scaling, README there), behind the allow-list guard of ``costmap_stub``:
any call outside the map role's operations fails the test. Each fixture also carries documented
fields that ``scaling.ALLOWED_FIELDS`` leaves out, with ``MARKER`` values, so a field that leaks
into storage is caught by name and by value.
"""

from __future__ import annotations

import json
import uuid
from typing import Any

import pytest
from costmap_stub import load, stubbed
from fake_aws import client_error
from httpx import AsyncClient
from test_costmap_discovery import (
    EU,
    MEMBER,
    US,
    MapFactory,
    MapSession,
    World,
    mapped,
    registered,
)
from test_ingestion import connected

from cloudoptics.connectors import service as connectors
from cloudoptics.costmap.model import MapNodeRecord
from cloudoptics.costmap.permissions import OPERATION_ACTION, SCALING_ACTIONS
from cloudoptics.platform.settings import Settings, get_settings

ACCT = "111122223333"
ASG = MapNodeRecord(
    node_id=f"{ACCT}:{US}:asg:web-asg",
    kind="asg",
    native_id="web-asg",
    account_id=ACCT,
    region=US,
    name="web-asg",
)
ECS = MapNodeRecord(
    node_id=f"{ACCT}:{US}:arn:aws:ecs:{US}:{ACCT}:service/default/sample-webapp",
    kind="ecs_service",
    native_id=f"arn:aws:ecs:{US}:{ACCT}:service/default/sample-webapp",
    account_id=ACCT,
    region=US,
    arn=f"arn:aws:ecs:{US}:{ACCT}:service/default/sample-webapp",
)
TABLE = MapNodeRecord(
    node_id=f"{ACCT}:{US}:arn:aws:dynamodb:{US}:{ACCT}:table/orders",
    kind="dynamodb_table",
    native_id=f"arn:aws:dynamodb:{US}:{ACCT}:table/orders",
    account_id=ACCT,
    region=US,
    arn=f"arn:aws:dynamodb:{US}:{ACCT}:table/orders",
)


def fn(name: str, account: str = ACCT) -> MapNodeRecord:
    arn = f"arn:aws:lambda:{US}:{account}:function:{name}"
    return MapNodeRecord(
        node_id=f"{account}:{US}:{arn}",
        kind="lambda",
        native_id=arn,
        account_id=account,
        region=US,
        arn=arn,
        name=name,
    )


@pytest.fixture
def world():  # type: ignore[no-untyped-def]
    w = World()
    connectors.set_session_factory(MapFactory(w))
    yield w
    connectors.set_session_factory(None)


def scaling() -> Any:
    from cloudoptics.costmap import scaling as module

    return module


def fixture(name: str) -> dict[str, Any]:
    return load(f"scaling/{name}")


def full_world(w: World) -> World:
    """Every scaling read answers with its fixture (ECS targets only for the ecs namespace)."""
    w.answers[("autoscaling", "DescribeAutoScalingGroups")] = fixture(
        "autoscaling_describe_auto_scaling_groups"
    )
    w.answers[("autoscaling", "DescribePolicies")] = fixture("autoscaling_describe_policies")
    w.answers[("autoscaling", "DescribeScheduledActions")] = fixture(
        "autoscaling_describe_scheduled_actions"
    )
    w.answers[("autoscaling", "DescribeWarmPool")] = fixture("autoscaling_describe_warm_pool")
    w.answers[("autoscaling", "DescribeScalingActivities")] = fixture(
        "autoscaling_describe_scaling_activities"
    )

    def ecs_only(name: str) -> Any:
        data = fixture(name)
        return lambda region, params: data if params.get("ServiceNamespace") == "ecs" else {}

    for op, name in (
        ("DescribeScalableTargets", "application_autoscaling_describe_scalable_targets"),
        ("DescribeScalingPolicies", "application_autoscaling_describe_scaling_policies"),
        ("DescribeScheduledActions", "application_autoscaling_describe_scheduled_actions"),
        ("GetPredictiveScalingForecast", "application_autoscaling_get_predictive_scaling_forecast"),
    ):
        w.answers[("application-autoscaling", op)] = ecs_only(name)
    w.answers[("lambda", "GetFunctionScalingConfig")] = fixture(
        "lambda_get_function_scaling_config"
    )
    return w


async def read(w: World, nodes: list[MapNodeRecord], **kw: Any) -> dict[tuple[str, str], Any]:
    kw.setdefault("template_version", "2.3.0")
    rows = await scaling().read_scaling(MapSession(w), [US], nodes, **kw)
    out = {(r.node_id, r.source): r for r in rows}
    assert len(out) == len(rows)  # one row per node and source (the primary key)
    return out


def keys_anywhere(value: Any) -> set[str]:
    if isinstance(value, dict):
        return set(value) | {k for v in value.values() for k in keys_anywhere(v)}
    if isinstance(value, list):
        return {k for v in value for k in keys_anywhere(v)}
    return set()


# The reader ------------------------------------------------------------------------------------


async def test_asg_fields_allow_listed(world: World) -> None:
    rows = await read(full_world(world), [ASG])
    row = rows[(ASG.node_id, "asg")]
    assert row.coverage == "ok"
    assert row.config == {
        "MinSize": 2,
        "MaxSize": 10,
        "DesiredCapacity": 4,
        "DefaultCooldown": 300,
        "DefaultInstanceWarmup": 120,
        "VPCZoneIdentifier": "subnet-0bbb2222EXAMPLE,subnet-0ccc3333EXAMPLE",
        "Instances": [
            {
                "InstanceId": "i-0a1b2c3d4eEXAMPLE",
                "InstanceType": "t3.large",
                "AvailabilityZone": "us-east-1a",
                "LifecycleState": "InService",
            }
        ],
        "LaunchTemplate": {"LaunchTemplateId": "lt-0123456789EXAMPLE", "Version": "$Latest"},
        "CapacityRebalance": False,
        "WarmPoolConfiguration": {
            "MinSize": 1,
            "MaxGroupPreparedCapacity": 3,
            "PoolState": "Stopped",
        },
    }
    stored = json.dumps([r.config for r in rows.values()])
    assert "UserData" not in stored and "bin/bash" not in stored
    assert "Tags" not in keys_anywhere([r.config for r in rows.values()])
    assert "LaunchConfigurationName" not in stored and "MARKER" not in stored


async def test_scaling_denied_per_action_recorded(world: World) -> None:
    full_world(world).answers[("autoscaling", "DescribePolicies")] = "AccessDenied"
    rows = await read(world, [ASG])
    assert rows[(ASG.node_id, "asg_policies")].coverage == "denied"
    assert rows[(ASG.node_id, "asg_policies")].config == {}
    for source in ("asg", "asg_scheduled", "asg_warm_pool", "asg_activities"):
        assert rows[(ASG.node_id, source)].coverage == "ok", source


async def test_template_too_old_makes_no_call(world: World) -> None:
    rows = await read(full_world(world), [ASG, ECS, fn("api")], template_version="2.2.0")
    assert world.calls == [] and world.built == []
    assert rows and {r.coverage for r in rows.values()} == {"template_too_old"}
    assert {r.config for r in rows.values() if r.config} == set()
    # A stack never moved to the single template reports no version at all.
    rows = await read(world, [ASG], template_version=None)
    assert {r.coverage for r in rows.values()} == {"template_too_old"}
    assert world.calls == []


async def test_aas_targets_map_to_ecs_and_ddb_nodes(world: World) -> None:
    ecs = fixture("application_autoscaling_describe_scalable_targets")
    ddb = {
        "ScalableTargets": [
            {
                "ServiceNamespace": "dynamodb",
                "ResourceId": resource,
                "ScalableDimension": dimension,
                "MinCapacity": 5,
                "MaxCapacity": 100,
                "RoleARN": f"arn:aws:iam::{ACCT}:role/MARKER-ddb-role",
                "CreationTime": "2026-11-02T10:15:00Z",
            }
            for resource, dimension in (
                ("table/orders", "dynamodb:table:ReadCapacityUnits"),
                ("table/orders/index/by-date", "dynamodb:index:ReadCapacityUnits"),
                ("table/not-on-the-map", "dynamodb:table:ReadCapacityUnits"),
            )
        ]
    }
    world.answers[("application-autoscaling", "DescribeScalableTargets")] = lambda r, p: (
        ecs
        if p["ServiceNamespace"] == "ecs"
        else ddb
        if p["ServiceNamespace"] == "dynamodb"
        else {}
    )
    rows = await read(world, [ECS, TABLE])
    ecs_row = rows[(ECS.node_id, "aas_targets")]
    assert ecs_row.coverage == "ok"
    assert ecs_row.config == {
        "items": [
            {
                "ServiceNamespace": "ecs",
                "ScalableDimension": "ecs:service:DesiredCount",
                "MinCapacity": 1,
                "MaxCapacity": 10,
                "SuspendedState": {
                    "DynamicScalingInSuspended": False,
                    "DynamicScalingOutSuspended": False,
                    "ScheduledScalingSuspended": False,
                },
            }
        ]
    }
    table_row = rows[(TABLE.node_id, "aas_targets")]
    assert [i["ScalableDimension"] for i in table_row.config["items"]] == [
        "dynamodb:table:ReadCapacityUnits",
        "dynamodb:index:ReadCapacityUnits",  # an index's target belongs to its table
    ]
    assert "MARKER" not in json.dumps([r.config for r in rows.values()])
    namespaces = sorted(
        p["ServiceNamespace"] for _, _, op, p in world.calls if op == "DescribeScalableTargets"
    )
    assert namespaces == ["dynamodb", "ecs"]  # only namespaces with nodes on the map


async def test_lambda_scaling_config_only_for_lmi_functions(world: World) -> None:
    lmi, classic = fn("orders-lmi"), fn("thumbnails")
    rows = await read(full_world(world), [lmi, classic], lambda_qualifiers={lmi.node_id: "7"})
    calls = [p for _, _, op, p in world.calls if op == "GetFunctionScalingConfig"]
    assert calls == [{"FunctionName": lmi.arn, "Qualifier": "7"}]
    assert rows[(lmi.node_id, "lambda_scaling")].config == {
        "AppliedFunctionScalingConfig": {
            "MinExecutionEnvironments": 3,
            "MaxExecutionEnvironments": 30,
        },
        "RequestedFunctionScalingConfig": {
            "MinExecutionEnvironments": 3,
            "MaxExecutionEnvironments": 30,
        },
    }
    # Both still get the Application Auto Scaling reads (provisioned concurrency, M21).
    assert rows[(classic.node_id, "aas_targets")].coverage == "ok"


async def test_every_function_gets_a_lambda_scaling_row_with_a_reason(world: World) -> None:
    """Review I4 of #164 (DC27). The map role cannot tell a Lambda Managed Instances function
    from another (GetFunctionConfiguration and ListFunctions are denied), so without a qualifier
    nothing is called and the row says why. ``Qualifier`` must match
    ``(\\$LATEST\\.PUBLISHED|[0-9]+)``: an alias is not called either."""
    plain, aliased, published = fn("thumbnails"), fn("orders"), fn("billing")
    rows = await read(
        full_world(world),
        [plain, aliased, published],
        lambda_qualifiers={aliased.node_id: "live", published.node_id: "$LATEST.PUBLISHED"},
    )
    calls = [p for _, _, op, p in world.calls if op == "GetFunctionScalingConfig"]
    assert calls == [{"FunctionName": published.arn, "Qualifier": "$LATEST.PUBLISHED"}]
    row = rows[(plain.node_id, "lambda_scaling")]
    assert (row.coverage, row.reason, row.config) == ("not_called", "lmi_unknown", {})
    row = rows[(aliased.node_id, "lambda_scaling")]
    assert (row.coverage, row.reason, row.config) == ("not_called", "qualifier_invalid", {})
    row = rows[(published.node_id, "lambda_scaling")]
    assert (row.coverage, row.reason) == ("ok", None)
    # An older template: the row is there too, saying so.
    rows = await read(world, [plain], template_version="2.2.0")
    assert rows[(plain.node_id, "lambda_scaling")].coverage == "template_too_old"


def in_region(node: MapNodeRecord, region: str) -> MapNodeRecord:
    return MapNodeRecord(
        node_id=node.node_id.replace(US, region),
        kind=node.kind,
        native_id=node.native_id.replace(US, region),
        account_id=node.account_id,
        region=region,
        arn=node.arn.replace(US, region) if node.arn else None,
        name=node.name,
    )


async def test_same_names_in_two_regions_stay_apart(world: World) -> None:
    """A DynamoDB global table, an Auto Scaling group and an ECS service with the same name in
    two Regions: each node gets its own Region's settings, none another's (review B1)."""
    mins = {US: 5, EU: 50}
    world.answers[("autoscaling", "DescribeAutoScalingGroups")] = lambda r, p: {
        "AutoScalingGroups": [
            {
                "AutoScalingGroupName": "web-asg",
                "MinSize": mins[r],
                "MaxSize": 99,
                "DesiredCapacity": mins[r],
                "DefaultCooldown": 300,
                "AvailabilityZones": [],
                "HealthCheckType": "EC2",
                "CreatedTime": "2026-11-02T10:15:00Z",
            }
        ]
    }
    world.answers[("autoscaling", "DescribePolicies")] = lambda r, p: {
        "ScalingPolicies": [
            {
                "AutoScalingGroupName": "web-asg",
                "PolicyType": "SimpleScaling",
                "ScalingAdjustment": mins[r],
            }
        ]
    }

    def targets(r: str, p: dict[str, Any]) -> dict[str, Any]:
        resource = {"dynamodb": "table/Orders", "ecs": "service/default/sample-webapp"}
        ns = p["ServiceNamespace"]
        if ns not in resource:
            return {}
        return {
            "ScalableTargets": [
                {
                    "ServiceNamespace": ns,
                    "ResourceId": resource[ns],
                    "ScalableDimension": f"{ns}:x",
                    "MinCapacity": mins[r],
                    "MaxCapacity": 500,
                    "RoleARN": "arn:aws:iam::111122223333:role/r",
                    "CreationTime": "2026-11-02T10:15:00Z",
                }
            ]
        }

    world.answers[("application-autoscaling", "DescribeScalableTargets")] = targets
    table = MapNodeRecord(
        node_id=f"{ACCT}:{US}:arn:aws:dynamodb:{US}:{ACCT}:table/Orders",
        kind="dynamodb_table",
        native_id=f"arn:aws:dynamodb:{US}:{ACCT}:table/Orders",
        account_id=ACCT,
        region=US,
        arn=f"arn:aws:dynamodb:{US}:{ACCT}:table/Orders",
    )
    nodes = [n for base in (ASG, ECS, table) for n in (base, in_region(base, EU))]
    rows = await scaling().read_scaling(
        MapSession(world), [US, EU], nodes, template_version="2.3.0"
    )
    by = {(r.node_id, r.source): r for r in rows}
    assert len(by) == len(rows)
    for base in (ECS, table):
        for region in (US, EU):
            node = in_region(base, region)
            row = by[(node.node_id, "aas_targets")]
            assert row.coverage == "ok", (node.node_id, region)
            assert [i["MinCapacity"] for i in row.config["items"]] == [mins[region]], node.node_id
    for region in (US, EU):
        node = in_region(ASG, region)
        assert by[(node.node_id, "asg")].config["MinSize"] == mins[region]
        policies = by[(node.node_id, "asg_policies")].config["items"]
        assert [i["ScalingAdjustment"] for i in policies] == [mins[region]]


CUSTOM_METRIC = {
    "MetricName": "MARKER-metric-name",
    "Namespace": "MARKER-namespace",
    "Dimensions": [{"Name": "MARKER-dim", "Value": "MARKER-dim-value"}],
    "Statistic": "Average",
    "Unit": "Percent",
    "Metrics": [
        {"Id": "m1", "Label": "MARKER-label", "Expression": "MARKER-expression", "ReturnData": True}
    ],
}
PREDICTIVE = {
    "MetricSpecifications": [
        {
            "TargetValue": 40.0,
            "PredefinedMetricPairSpecification": {
                "PredefinedMetricType": "ALBRequestCount",
                "ResourceLabel": "app/MARKER-alb/778d41231b141a0f/targetgroup/MARKER-tg/943f017f",
            },
            "CustomizedLoadMetricSpecification": {
                "MetricDataQueries": [
                    {"Id": "load", "Expression": "MARKER-load-expr", "Label": "MARKER-load"}
                ]
            },
        }
    ],
    "Mode": "ForecastAndScale",
    "SchedulingBufferTime": 600,
    "MaxCapacityBreachBehavior": "IncreaseMaxCapacity",
    "MaxCapacityBuffer": 10,
}
KEPT_PREDICTIVE = {
    "MetricSpecifications": [
        {
            "TargetValue": 40.0,
            "PredefinedMetricPairSpecification": {"PredefinedMetricType": "ALBRequestCount"},
        }
    ],
    "Mode": "ForecastAndScale",
    "SchedulingBufferTime": 600,
    "MaxCapacityBreachBehavior": "IncreaseMaxCapacity",
    "MaxCapacityBuffer": 10,
}
STEPS = [
    {"MetricIntervalLowerBound": 0.0, "MetricIntervalUpperBound": 10.0, "ScalingAdjustment": 1}
]


async def test_policy_configurations_keep_numbers_and_enums_only(world: World) -> None:
    """Customized metrics (names, dimension values, labels, math expressions) and ResourceLabel
    (load balancer and target group names) are customer text: never stored (review I1)."""
    tracking = {
        "TargetValue": 50.0,
        "DisableScaleIn": True,
        "PredefinedMetricSpecification": {
            "PredefinedMetricType": "ALBRequestCountPerTarget",
            "ResourceLabel": "app/MARKER-alb/778d41231b141a0f/targetgroup/MARKER-tg/943f017f",
        },
    }
    world.answers[("autoscaling", "DescribePolicies")] = {
        "ScalingPolicies": [
            {
                "AutoScalingGroupName": "web-asg",
                "PolicyType": "TargetTrackingScaling",
                "TargetTrackingConfiguration": tracking,
            },
            {
                "AutoScalingGroupName": "web-asg",
                "PolicyType": "TargetTrackingScaling",
                "TargetTrackingConfiguration": {
                    "TargetValue": 7.0,
                    "CustomizedMetricSpecification": CUSTOM_METRIC,
                },
            },
            {
                "AutoScalingGroupName": "web-asg",
                "PolicyType": "PredictiveScaling",
                "PredictiveScalingConfiguration": PREDICTIVE,
            },
            {
                "AutoScalingGroupName": "web-asg",
                "PolicyType": "StepScaling",
                "StepAdjustments": STEPS,
                "MetricAggregationType": "Average",
            },
        ]
    }
    world.answers[("application-autoscaling", "DescribeScalingPolicies")] = lambda r, p: (
        {
            "ScalingPolicies": [
                {
                    "ResourceId": "service/default/sample-webapp",
                    "PolicyName": "a",
                    "ScalableDimension": "ecs:service:DesiredCount",
                    "PolicyType": "TargetTrackingScaling",
                    "TargetTrackingScalingPolicyConfiguration": {
                        "TargetValue": 75.0,
                        "ScaleOutCooldown": 60,
                        "ScaleInCooldown": 300,
                        "CustomizedMetricSpecification": CUSTOM_METRIC,
                    },
                },
                {
                    "ResourceId": "service/default/sample-webapp",
                    "PolicyName": "b",
                    "ScalableDimension": "ecs:service:DesiredCount",
                    "PolicyType": "StepScaling",
                    "StepScalingPolicyConfiguration": {
                        "AdjustmentType": "ChangeInCapacity",
                        "Cooldown": 60,
                        "MetricAggregationType": "Maximum",
                        "MinAdjustmentMagnitude": 2,
                        "StepAdjustments": STEPS,
                    },
                },
                {
                    "ResourceId": "service/default/sample-webapp",
                    "PolicyName": "c",
                    "ScalableDimension": "ecs:service:DesiredCount",
                    "PolicyType": "PredictiveScaling",
                    "PredictiveScalingPolicyConfiguration": PREDICTIVE,
                },
            ]
        }
        if p["ServiceNamespace"] == "ecs"
        else {}
    )
    rows = await read(world, [ASG, ECS])
    asg = rows[(ASG.node_id, "asg_policies")].config["items"]
    assert asg == [
        {
            "PolicyType": "TargetTrackingScaling",
            "TargetTrackingConfiguration": {
                "TargetValue": 50.0,
                "DisableScaleIn": True,
                "PredefinedMetricSpecification": {
                    "PredefinedMetricType": "ALBRequestCountPerTarget"
                },
            },
        },
        {
            "PolicyType": "TargetTrackingScaling",
            "TargetTrackingConfiguration": {
                "TargetValue": 7.0,
                "CustomizedMetricSpecification": {"Statistic": "Average", "Unit": "Percent"},
            },
        },
        {"PolicyType": "PredictiveScaling", "PredictiveScalingConfiguration": KEPT_PREDICTIVE},
        {"PolicyType": "StepScaling", "StepAdjustments": STEPS, "MetricAggregationType": "Average"},
    ]
    aas = rows[(ECS.node_id, "aas_policies")].config["items"]
    assert [{k: v for k, v in i.items() if k.endswith("Configuration")} for i in aas] == [
        {
            "TargetTrackingScalingPolicyConfiguration": {
                "TargetValue": 75.0,
                "ScaleOutCooldown": 60,
                "ScaleInCooldown": 300,
                "CustomizedMetricSpecification": {"Statistic": "Average", "Unit": "Percent"},
            }
        },
        {
            "StepScalingPolicyConfiguration": {
                "AdjustmentType": "ChangeInCapacity",
                "Cooldown": 60,
                "MetricAggregationType": "Maximum",
                "MinAdjustmentMagnitude": 2,
                "StepAdjustments": STEPS,
            }
        },
        {"PredictiveScalingPolicyConfiguration": KEPT_PREDICTIVE},
    ]
    assert "MARKER" not in json.dumps([r.config for r in rows.values()])


async def test_index_and_qualifier_targets_stay_distinguishable(world: World) -> None:
    """A table's index targets and a function's alias and version targets fold into the parent
    node but keep which index or qualifier they are, so policies match targets (review I2)."""
    api = fn("api")
    resources = {
        "dynamodb": [
            ("table/orders", "dynamodb:table:ReadCapacityUnits", 5),
            ("table/orders/index/by-date", "dynamodb:index:ReadCapacityUnits", 6),
            ("table/orders/index/by-customer", "dynamodb:index:ReadCapacityUnits", 7),
        ],
        "lambda": [
            ("function:api:live", "lambda:function:ProvisionedConcurrency", 8),
            ("function:api:3", "lambda:function:ProvisionedConcurrency", 9),
        ],
    }

    def targets(r: str, p: dict[str, Any]) -> dict[str, Any]:
        ns = p["ServiceNamespace"]
        return {
            "ScalableTargets": [
                {
                    "ServiceNamespace": ns,
                    "ResourceId": rid,
                    "ScalableDimension": dim,
                    "MinCapacity": low,
                    "MaxCapacity": 100,
                }
                for rid, dim, low in resources.get(ns, [])
            ]
        }

    def policies(r: str, p: dict[str, Any]) -> dict[str, Any]:
        ns = p["ServiceNamespace"]
        return {
            "ScalingPolicies": [
                {
                    "ServiceNamespace": ns,
                    "ResourceId": rid,
                    "ScalableDimension": dim,
                    "PolicyName": f"MARKER-{low}",
                    "PolicyType": "TargetTrackingScaling",
                    "TargetTrackingScalingPolicyConfiguration": {"TargetValue": float(low)},
                }
                for rid, dim, low in resources.get(ns, [])
            ]
        }

    world.answers[("application-autoscaling", "DescribeScalableTargets")] = targets
    world.answers[("application-autoscaling", "DescribeScalingPolicies")] = policies
    rows = await read(world, [TABLE, api])
    for node, expected in (
        (TABLE, [(None, 5), ("index/by-date", 6), ("index/by-customer", 7)]),
        (api, [("live", 8), ("3", 9)]),
    ):
        items = rows[(node.node_id, "aas_targets")].config["items"]
        assert [(i.get("ResourceSuffix"), i["MinCapacity"]) for i in items] == expected
        assert all("ScalableDimension" in i for i in items)
        items = rows[(node.node_id, "aas_policies")].config["items"]
        assert [
            (i.get("ResourceSuffix"), i["TargetTrackingScalingPolicyConfiguration"]["TargetValue"])
            for i in items
        ] == [(suffix, float(low)) for suffix, low in expected]
        assert all("ScalableDimension" in i for i in items)


async def test_ecs_service_with_the_old_arn_format_says_why(world: World) -> None:
    """An ECS service with the old short ARN (``service/<name>``, no cluster) cannot be matched
    to its Application Auto Scaling target (``service/<cluster>/<service>``): every read for it
    is ``not_called`` with reason ``ecs_short_arn``, not silently left out (review M2)."""
    arn = f"arn:aws:ecs:{US}:{ACCT}:service/sample-webapp"
    short = MapNodeRecord(
        node_id=f"{ACCT}:{US}:{arn}",
        kind="ecs_service",
        native_id=arn,
        account_id=ACCT,
        region=US,
        arn=arn,
    )
    rows = await read(full_world(world), [short, ECS])
    mine = {source: r for (node, source), r in rows.items() if node == short.node_id}
    assert sorted(mine) == ["aas_forecast", "aas_policies", "aas_scheduled", "aas_targets"]
    assert {(r.coverage, r.reason, json.dumps(r.config)) for r in mine.values()} == {
        ("not_called", "ecs_short_arn", "{}")
    }
    assert rows[(ECS.node_id, "aas_targets")].coverage == "ok"


async def test_old_arn_service_matched_through_its_cluster_arn(world: World) -> None:
    """PR 9b review finding 7: the collector stores the service's ``clusterArn``, so an old
    short-ARN service is matched to ``service/<cluster>/<service>`` and gets real rows; only a
    service without ``clusterArn`` keeps the ``ecs_short_arn`` reason."""
    arn = f"arn:aws:ecs:{US}:{ACCT}:service/sample-webapp"
    old = MapNodeRecord(
        node_id=f"{ACCT}:{US}:{arn}",
        kind="ecs_service",
        native_id=arn,
        account_id=ACCT,
        region=US,
        arn=arn,
        attrs={"clusterArn": f"arn:aws:ecs:{US}:{ACCT}:cluster/default"},
    )
    rows = await read(full_world(world), [old])
    mine = {source: r for (node, source), r in rows.items() if node == old.node_id}
    assert sorted(mine) == ["aas_forecast", "aas_policies", "aas_scheduled", "aas_targets"]
    assert {r.reason for r in mine.values()} == {None}
    assert mine["aas_targets"].coverage == "ok"
    assert [i["ScalableDimension"] for i in mine["aas_targets"].config["items"]] == [
        "ecs:service:DesiredCount"
    ]
    assert scaling()._node_key(old) == "ecs:service/default/sample-webapp"
    # A cluster ARN that is not one (or no name) gives no key: the reason stays.
    bad = MapNodeRecord(**{**old.__dict__, "attrs": {"clusterArn": "default"}})
    assert scaling()._node_key(bad) is None


async def test_forecasts_are_read_for_ecs_only(world: World) -> None:
    """Review N5 of #164: only ECS services get an ``aas_forecast`` row, so a predictive policy
    in another namespace makes no GetPredictiveScalingForecast call (its result would be
    dropped)."""
    policies = fixture("application_autoscaling_describe_scaling_policies")

    def by_namespace(r: str, p: dict[str, Any]) -> dict[str, Any]:
        ns = p["ServiceNamespace"]
        if ns == "ecs":
            return policies
        resource = {"dynamodb": "table/orders", "lambda": "function:api:3"}[ns]
        return {
            "ScalingPolicies": [
                {**item, "ServiceNamespace": ns, "ResourceId": resource}
                for item in policies["ScalingPolicies"]
            ]
        }

    full_world(world).answers[("application-autoscaling", "DescribeScalingPolicies")] = by_namespace
    rows = await read(world, [ECS, TABLE, fn("api")])
    forecasts = [p for _, _, op, p in world.calls if op == "GetPredictiveScalingForecast"]
    assert [p["ServiceNamespace"] for p in forecasts] == ["ecs"]
    assert rows[(ECS.node_id, "aas_forecast")].coverage == "ok"


EXCLUDED: dict[str, tuple[str, ...]] = {
    "asg": (
        "AutoScalingGroupName",
        "AutoScalingGroupARN",
        "LaunchConfigurationName",
        "Tags",
        "LaunchTemplateName",
        "TargetGroupARNs",
        "ServiceLinkedRoleARN",
        "HealthStatus",
    ),
    "asg_policies": ("PolicyName", "PolicyARN", "Alarms", "AutoScalingGroupName"),
    "asg_scheduled": ("ScheduledActionName", "ScheduledActionARN", "AutoScalingGroupName"),
    "asg_warm_pool": ("ImageId", "LaunchTemplate", "HealthStatus"),
    "asg_activities": ("Cause", "Details", "StatusMessage", "ActivityId", "AutoScalingGroupARN"),
    "aas_targets": ("RoleARN", "ResourceId", "ScalableTargetARN", "CreationTime"),
    "aas_policies": ("PolicyName", "PolicyARN", "Alarms", "ResourceId", "CreationTime"),
    "aas_scheduled": ("ScheduledActionName", "ScheduledActionARN", "ResourceId", "CreationTime"),
    "aas_forecast": ("MetricSpecification", "ResourceLabel"),
    "lambda_scaling": ("FunctionArn",),
}


@pytest.mark.parametrize("source", sorted(EXCLUDED))
async def test_fields_outside_allow_list_never_stored(world: World, source: str) -> None:
    lmi = fn("MARKER-lambda-name")
    rows = await read(full_world(world), [ASG, ECS, lmi], lambda_qualifiers={lmi.node_id: "1"})
    found = [r for r in rows.values() if r.source == source]
    assert found and all(r.coverage == "ok" for r in found)
    for row in found:
        if row.node_id != lmi.node_id or source == "lambda_scaling":
            assert row.config.get("items", True), source  # the fixture's fields are kept
        assert not set(EXCLUDED[source]) & keys_anywhere(row.config), source
        assert "MARKER" not in json.dumps(row.config), source
        items = [row.config] if source in scaling().SINGLE else row.config["items"]
        assert all(set(i) <= scaling().allowed_keys(source) for i in items), source
    if source == "asg_activities":
        (activity,) = found[0].config["items"]
        assert len(activity["Description"]) == 200
        assert set(activity) == {"StartTime", "EndTime", "StatusCode", "Description"}


async def test_only_map_role_operations(world: World) -> None:
    lmi = fn("orders-lmi")
    await read(full_world(world), [ASG, ECS, TABLE, lmi], lambda_qualifiers={lmi.node_id: "1"})
    made = {OPERATION_ACTION[(service, op)] for service, _, op, _ in world.calls}
    assert made == set(SCALING_ACTIONS)  # every one of the ten, and nothing else
    client, _ = stubbed("autoscaling")
    with pytest.raises(AssertionError, match="not a map operation"):
        client.describe_launch_configurations()


# Accounts, the job and the flags ---------------------------------------------------------------


async def test_stackset_member_without_map_role(world: World) -> None:
    member = fn("member-fn", MEMBER)
    world.assume_errors[MEMBER] = client_error("AccessDenied", "AssumeRole")
    full_world(world)
    rows = await scaling().read_connection(
        uuid.uuid4(), "external-id", [ASG, member], template_version="2.3.0"
    )
    by = {(r.node_id, r.source): r for r in rows}
    assert {r.coverage for r in rows if r.node_id == member.node_id} == {"not_called"}
    assert by[(ASG.node_id, "asg")].coverage == "ok"
    assert {a for a, _ in world.assumed} == {ACCT, MEMBER}
    assert all(region == US for _, region, _, _ in world.calls)


def test_deploy_enabled_needs_the_flag_and_the_listed_workspace() -> None:
    tenant, other = uuid.uuid4(), uuid.uuid4()
    assert not Settings(costmap_deploy_workspaces=str(tenant)).deploy_enabled(tenant)
    assert not Settings(costmap_deploy=True).deploy_enabled(tenant)  # empty list: nobody
    listed = Settings(costmap_deploy=True, costmap_deploy_workspaces=f" {other}, {tenant} ")
    assert listed.deploy_enabled(tenant) and listed.deploy_enabled(other)
    assert not listed.deploy_enabled(uuid.uuid4())
    defaults = Settings()
    assert (defaults.costmap_deploy, defaults.costmap_deploy_workspaces) == (False, "")
    with pytest.raises(ValueError, match="costmap_deploy_workspaces"):
        Settings(costmap_deploy=True, costmap_deploy_workspaces=f"{tenant},not-an-id")


async def snapshot_with_nodes(owner_sql, tenant: uuid.UUID, connection: uuid.UUID, acct: str):  # type: ignore[no-untyped-def]
    snapshot = uuid.uuid4()
    owner_sql(
        "INSERT INTO map_snapshot (id, tenant_id, connection_id, status, collector_version, "
        "graph_version) VALUES (%s, %s, %s, 'succeeded', 'test', 'test')",
        str(snapshot),
        str(tenant),
        str(connection),
    )
    for node in (ASG, ECS, fn("api")):
        owner_sql(
            "INSERT INTO map_node (tenant_id, snapshot_id, node_id, kind, native_id, account_id, "
            "region, arn) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
            str(tenant),
            str(snapshot),
            node.node_id.replace(ACCT, acct),
            node.kind,
            node.native_id.replace(ACCT, acct),
            acct,
            node.region,
            node.arn.replace(ACCT, acct) if node.arn else None,
        )
    owner_sql(
        "UPDATE cloud_connection SET stack_name = 'cloudoptics-access', stack_version = '2.3.0' "
        "WHERE id = %s",
        str(connection),
    )
    return snapshot


def stored(owner_sql, snapshot: uuid.UUID) -> list[tuple[Any, ...]]:  # type: ignore[no-untyped-def]
    return owner_sql(
        "SELECT node_id, source, coverage, config, fetched_at IS NOT NULL FROM "
        "map_scaling_config WHERE snapshot_id = %s ORDER BY node_id, source",
        str(snapshot),
    )


async def test_job_noop_when_deploy_off(  # type: ignore[no-untyped-def]
    client: AsyncClient,
    login,
    owner_sql,
    world: World,
    monkeypatch,
) -> None:
    tenant, connection, acct = await mapped(client, login, owner_sql)
    snapshot = await snapshot_with_nodes(owner_sql, tenant, connection, acct)
    full_world(world)
    monkeypatch.setattr(get_settings(), "costmap_deploy", False)
    monkeypatch.setattr(get_settings(), "costmap_deploy_workspaces", str(tenant))
    assert await scaling().scale_snapshot(tenant, connection, snapshot) == "skipped"
    monkeypatch.setattr(get_settings(), "costmap_deploy", True)
    monkeypatch.setattr(get_settings(), "costmap_deploy_workspaces", str(uuid.uuid4()))
    assert await scaling().scale_snapshot(tenant, connection, snapshot) == "skipped"
    assert world.assumed == [] and world.calls == []
    assert stored(owner_sql, snapshot) == []


async def test_job_writes_allow_listed_rows(  # type: ignore[no-untyped-def]
    client: AsyncClient,
    login,
    owner_sql,
    world: World,
    monkeypatch,
) -> None:
    tenant, connection, acct = await mapped(client, login, owner_sql)
    snapshot = await snapshot_with_nodes(owner_sql, tenant, connection, acct)
    w = full_world(world)
    for key, answer in list(w.answers.items()):
        if isinstance(answer, dict):
            w.answers[key] = json.loads(json.dumps(answer).replace(ACCT, acct))
    monkeypatch.setattr(get_settings(), "costmap_deploy", True)
    monkeypatch.setattr(get_settings(), "costmap_deploy_workspaces", str(tenant))
    assert await scaling().scale_snapshot(tenant, connection, snapshot) == "succeeded"
    rows = stored(owner_sql, snapshot)
    by = {(n, s): (c, cfg, fetched) for n, s, c, cfg, fetched in rows}
    asg = ASG.node_id.replace(ACCT, acct)
    assert by[(asg, "asg")][0] == "ok" and by[(asg, "asg")][1]["MaxSize"] == 10
    assert all(fetched for _, _, fetched in by.values())
    api = fn("api").node_id.replace(ACCT, acct)
    assert by[(api, "lambda_scaling")][:2] == ("not_called", {})
    reasons = owner_sql(
        "SELECT node_id, source, reason FROM map_scaling_config WHERE snapshot_id = %s "
        "AND reason IS NOT NULL",
        str(snapshot),
    )
    assert reasons == [(api, "lambda_scaling", "lmi_unknown")]
    assert "MARKER" not in json.dumps([cfg for _, cfg, _ in by.values()])
    # Run again: the snapshot's rows are replaced, not duplicated.
    assert await scaling().scale_snapshot(tenant, connection, snapshot) == "succeeded"
    assert len(stored(owner_sql, snapshot)) == len(rows)
    # An older stack: every row says so, and nothing is called.
    owner_sql("UPDATE cloud_connection SET stack_version = '2.2.0' WHERE id = %s", str(connection))
    world.calls.clear()
    assert await scaling().scale_snapshot(tenant, connection, snapshot) == "succeeded"
    assert {c for _, _, c, _, _ in stored(owner_sql, snapshot)} == {"template_too_old"}
    assert world.calls == []


@pytest.mark.parametrize("rebuilt", [True, False])
async def test_snapshot_rebuilt_while_reading_is_superseded(  # type: ignore[no-untyped-def]
    client: AsyncClient,
    login,
    owner_sql,
    world: World,
    monkeypatch,
    rebuilt: bool,
) -> None:
    """Review M3 of #164: the nodes are read, AWS is called outside any transaction, then the
    rows are written. A rebuild in between replaces the Auto Scaling group nodes; the job then
    writes nothing (no error, no partial rows) and says ``superseded``. ``rebuilt=False``: the
    node goes without a rebuild mark, and the foreign-key violation is handled the same way."""
    tenant, connection, acct = await mapped(client, login, owner_sql)
    snapshot = await snapshot_with_nodes(owner_sql, tenant, connection, acct)
    full_world(world)
    monkeypatch.setattr(get_settings(), "costmap_deploy", True)
    monkeypatch.setattr(get_settings(), "costmap_deploy_workspaces", str(tenant))
    module = scaling()
    real = module.read_connection

    async def rebuild_meanwhile(*args: Any, **kwargs: Any) -> Any:
        out = await real(*args, **kwargs)
        owner_sql("DELETE FROM map_node WHERE snapshot_id = %s AND kind = 'asg'", str(snapshot))
        if rebuilt:
            owner_sql(
                "UPDATE map_snapshot SET built_at = now() + interval '1 second' WHERE id = %s",
                str(snapshot),
            )
        return out

    monkeypatch.setattr(module, "read_connection", rebuild_meanwhile)
    assert await module.scale_snapshot(tenant, connection, snapshot) == "superseded"
    assert stored(owner_sql, snapshot) == []


async def test_scaling_update_offered_to_deploy_workspaces_with_the_map_on(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch
) -> None:
    """A 2.2.0 stack is asked to move to 2.3.0 only where deployment advice is on (owner action
    O9, after O1 publishes 2.3.0) and the map is on, with a note saying what it adds."""
    tenant, connection, headers = await connected(client, login, owner_sql)
    owner_sql(
        "UPDATE cloud_connection SET stack_name = 'cloudoptics-access', stack_version = '2.2.0', "
        "map_access = 'on' WHERE id = %s",
        str(connection),
    )

    async def setup() -> dict[str, Any]:
        got = await client.get(
            f"/v1/tenants/{tenant}/connections/{connection}/setup", headers=headers
        )
        assert got.status_code == 200, got.text
        return got.json()  # type: ignore[no-any-return]

    body = await setup()
    assert (body["updateAvailable"], body["updateOptional"], body["updateNote"]) == (
        False,
        False,
        None,
    )
    monkeypatch.setattr(get_settings(), "costmap_deploy", True)
    monkeypatch.setattr(get_settings(), "costmap_deploy_workspaces", str(tenant))
    monkeypatch.setattr(get_settings(), "access_template_published", "2.2.0")  # before O1
    body = await setup()  # 2.3.0 not yet published (owner action O1): nothing to offer
    assert (body["updateAvailable"], body["latestStackVersion"]) == (False, "2.2.0")
    monkeypatch.setattr(get_settings(), "access_template_published", "2.3.0")
    body = await setup()
    assert (body["updateAvailable"], body["updateOptional"]) == (True, True)
    from cloudoptics.connectors import aws

    assert body["updateNote"] == aws.SCALING_UPDATE_NOTE
    owner_sql("UPDATE cloud_connection SET map_access = 'off' WHERE id = %s", str(connection))
    body = await setup()
    assert (body["updateAvailable"], body["updateOptional"]) == (False, False)


async def test_each_snapshot_gets_its_own_queued_read(app, owner_sql, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """Review N4 of #164: the scaling job is per snapshot. A queueing lock per connection would
    drop a newer snapshot's read while an older one waits; the lock is per connection and
    snapshot, and the run lock stays the connection's (one map writer at a time)."""
    from cloudoptics.costmap import jobs
    from cloudoptics.platform.jobs import get_job_app

    monkeypatch.setattr(jobs, "SCALING_TASK", registered(jobs.SCALING_TASK).name)
    tenant, connection = str(uuid.uuid4()), str(uuid.uuid4())
    older, newer = str(uuid.uuid4()), str(uuid.uuid4())
    try:
        await jobs.defer_scaling(get_job_app(), tenant, connection, older)
        await jobs.defer_scaling(get_job_app(), tenant, connection, older)  # queued once
        await jobs.defer_scaling(get_job_app(), tenant, connection, newer)
        rows = owner_sql(
            "SELECT args->>'snapshot_id', queueing_lock, lock FROM procrastinate_jobs "
            "WHERE args->>'tenant_id' = %s ORDER BY id",
            tenant,
        )
        assert rows == [
            (older, f"costmap-scaling:{connection}:{older}", f"costmap:{connection}"),
            (newer, f"costmap-scaling:{connection}:{newer}", f"costmap:{connection}"),
        ]
    finally:
        owner_sql("DELETE FROM procrastinate_jobs WHERE args->>'tenant_id' = %s", tenant)
