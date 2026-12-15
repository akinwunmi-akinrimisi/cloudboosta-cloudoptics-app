"""OPERATION_ACTION is what the collectors' test hook uses to check every call is permitted."""

import botocore.session
import pytest

from cloudoptics.costmap.permissions import MAP_ACTIONS, OPERATION_ACTION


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
    ],
)
def test_special_cases(key: tuple[str, str], action: str) -> None:
    assert OPERATION_ACTION[key] == action


def test_assume_role_is_not_listed() -> None:
    assert not any(service == "sts" for service, _ in OPERATION_ACTION)
