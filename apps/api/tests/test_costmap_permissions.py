"""OPERATION_ACTION is what the collectors' test hook uses to check every call is permitted."""

import botocore.session
import pytest

from cloudoptics.costmap.permissions import (
    LAMBDA_DENIED_EXACT,
    MAP_ACTIONS,
    MAP_DENIED,
    OPERATION_ACTION,
    SCALING_ACTIONS,
)


def test_every_operation_action_is_an_allowed_action() -> None:
    assert [k for k, v in OPERATION_ACTION.items() if v not in MAP_ACTIONS] == []


def test_every_operation_exists_in_botocore() -> None:
    session = botocore.session.get_session()
    models: dict[str, set[str]] = {}
    missing = []
    for service, operation in OPERATION_ACTION:
        if service not in models:
            models[service] = set(session.get_service_model(service).operation_names)
        if operation not in models[service]:
            missing.append((service, operation))
    assert missing == []


@pytest.mark.parametrize(
    ("key", "action"),
    [
        (("s3", "ListBuckets"), "s3:ListAllMyBuckets"),
        (("apigateway", "GetRestApis"), "apigateway:GET"),
        (("apigateway", "GetVpcLinks"), "apigateway:GET"),
        (("apigatewayv2", "GetApis"), "apigateway:GET"),
        (("resourcegroupstaggingapi", "GetResources"), "tag:GetResources"),
        (("servicecatalog-appregistry", "ListApplications"), "servicecatalog:ListApplications"),
        (("resource-explorer-2", "ListResources"), "resource-explorer-2:ListResources"),
        (("elbv2", "DescribeLoadBalancers"), "elasticloadbalancing:DescribeLoadBalancers"),
        (("autoscaling", "DescribeAutoScalingGroups"), "autoscaling:DescribeAutoScalingGroups"),
        (
            ("application-autoscaling", "GetPredictiveScalingForecast"),
            "application-autoscaling:GetPredictiveScalingForecast",
        ),
        (("lambda", "GetFunctionScalingConfig"), "lambda:GetFunctionScalingConfig"),
    ],
)
def test_special_cases(key: tuple[str, str], action: str) -> None:
    assert OPERATION_ACTION[key] == action


def test_assume_role_is_not_listed() -> None:
    assert not any(service == "sts" for service, _ in OPERATION_ACTION)


def test_scaling_actions_are_the_ten_of_adr_024() -> None:
    assert {
        "autoscaling:DescribeAutoScalingGroups",
        "autoscaling:DescribePolicies",
        "autoscaling:DescribeScheduledActions",
        "autoscaling:DescribeWarmPool",
        "autoscaling:DescribeScalingActivities",
        "application-autoscaling:DescribeScalableTargets",
        "application-autoscaling:DescribeScalingPolicies",
        "application-autoscaling:DescribeScheduledActions",
        "application-autoscaling:GetPredictiveScalingForecast",
        "lambda:GetFunctionScalingConfig",
    } == SCALING_ACTIONS
    assert SCALING_ACTIONS <= MAP_ACTIONS
    # Each has exactly one botocore operation the scaling reader may call.
    assert sorted(v for v in OPERATION_ACTION.values() if v in SCALING_ACTIONS) == sorted(
        SCALING_ACTIONS
    )


def test_lambda_denied_by_exact_names_only() -> None:
    assert "lambda:GetFunction*" not in MAP_DENIED
    assert set(LAMBDA_DENIED_EXACT) <= MAP_DENIED
    assert "lambda:GetFunctionScalingConfig" not in LAMBDA_DENIED_EXACT
    assert [p for p in MAP_DENIED if p.startswith("lambda:") and "*" in p] == []
