"""Guards for the opt-in application map role in the customer-facing templates (ADR-023)."""

import fnmatch
from typing import Any

import pytest
from test_cloudformation import TEMPLATES, load

from cloudoptics.costmap.permissions import MAP_ACTIONS, MAP_DENIED

REPO = TEMPLATES.parents[1]
SITE_COPY = REPO / "apps" / "site" / "public" / "cfn"  # generated and git-ignored
DOC = REPO / "docs" / "aws-map-permissions.md"
BOTH = ("cloudoptics-access.yaml", "resource-role.yaml")
# Calls whose responses can carry secrets or personal data (ADR-023 section 1, "Not called").
NEVER_CALLED = (
    "lambda:ListFunctions",
    "lambda:GetFunction",
    "lambda:GetFunctionConfiguration",
    "ecs:DescribeTaskDefinition",
    "ec2:DescribeInstanceAttribute",
    "ec2:DescribeLaunchTemplateVersions",
    "ec2:GetLaunchTemplateData",
    "cloudfront:ListDistributions",
    "cloudfront:GetDistribution",
    "cloudfront:GetDistributionConfig",
    "route53:ListResourceRecordSets",
    "sns:ListSubscriptions",
    "sns:ListSubscriptionsByTopic",
    "cloudformation:DescribeStacks",
    "cloudformation:GetTemplate",
)


def map_statements(name: str) -> list[dict[str, Any]]:
    role = load(name)["Resources"]["MapRole"]["Properties"]
    (policy,) = role["Policies"]
    assert policy["PolicyName"] == "cloudoptics-map-read"
    return policy["PolicyDocument"]["Statement"]  # type: ignore[no-any-return]


def as_list(value: str | list[str]) -> list[str]:
    return [value] if isinstance(value, str) else value


def allowed(statements: list[dict[str, Any]]) -> set[str]:
    return {a for s in statements if s["Effect"] == "Allow" for a in as_list(s["Action"])}


def denied(statements: list[dict[str, Any]]) -> list[str]:
    return [a for s in statements if s["Effect"] == "Deny" for a in as_list(s["Action"])]


def matches(action: str, pattern: str) -> bool:
    return fnmatch.fnmatchcase(action.lower(), pattern.lower())


@pytest.mark.parametrize("name", BOTH)
def test_parameter_defaults_to_off(name: str) -> None:
    param = load(name)["Parameters"]["EnableApplicationMap"]
    assert param["Default"] == "false"
    assert param["AllowedValues"] == ["true", "false"]


@pytest.mark.parametrize("name", BOTH)
def test_map_role_is_conditional_and_named(name: str) -> None:
    template = load(name)
    role = template["Resources"]["MapRole"]
    props = role["Properties"]
    assert role["Condition"] == "MapEnabled"
    assert template["Conditions"]["MapEnabled"] == {
        "Equals": [{"Ref": "EnableApplicationMap"}, "true"]
    }
    assert props["RoleName"] == "CloudopticsMapReader"
    assert props["MaxSessionDuration"] == 3600
    resource = template["Resources"]["ResourceRole"]["Properties"]
    assert props["AssumeRolePolicyDocument"] == resource["AssumeRolePolicyDocument"]


def test_access_map_role_waits_for_cleanup() -> None:
    assert load("cloudoptics-access.yaml")["Resources"]["MapRole"]["DependsOn"] == "CleanUp"


def test_map_policy_matches_everywhere() -> None:
    access = map_statements("cloudoptics-access.yaml")
    assert map_statements("resource-role.yaml") == access
    if SITE_COPY.exists():  # `pnpm --filter @cloudoptics/site build` writes the copies
        for name in BOTH:
            assert (SITE_COPY / name).read_bytes() == (TEMPLATES / name).read_bytes()


def test_allow_list_equals_permissions_module() -> None:
    assert allowed(map_statements("cloudoptics-access.yaml")) == set(MAP_ACTIONS)


def test_deny_list_equals_permissions_module() -> None:
    statements = map_statements("cloudoptics-access.yaml")
    assert set(denied(statements)) - {"apigateway:GET"} == set(MAP_DENIED)


def test_no_allowed_action_matches_a_deny() -> None:
    assert [a for a in MAP_ACTIONS if any(matches(a, p) for p in MAP_DENIED)] == []


def test_no_wildcard_verbs_in_allow() -> None:
    assert [a for a in allowed(map_statements("cloudoptics-access.yaml")) if "*" in a] == []


def test_every_action_is_documented() -> None:
    text = DOC.read_text(encoding="utf-8")
    assert [a for a in MAP_ACTIONS if f"`{a}`" not in text] == []
    assert [p for p in MAP_DENIED if f"`{p}`" not in text] == []
    assert "service-authorization/latest/reference/list_" in text


def test_never_called_actions_are_denied() -> None:
    statements = map_statements("cloudoptics-access.yaml")
    uncovered = [a for a in NEVER_CALLED if not any(matches(a, p) for p in denied(statements))]
    assert uncovered == []
    api_keys = [s for s in statements if s["Effect"] == "Deny" and s["Action"] == "apigateway:GET"]
    (stmt,) = api_keys
    assert "/apikeys*" in str(stmt["Resource"])
    # The allowed API Gateway paths never include API keys.
    (gateway,) = (s for s in statements if s.get("Sid") == "ApiGatewayListsOnly")
    assert all("apikeys" not in str(r) for r in gateway["Resource"])


def test_version_is_2_2_0() -> None:
    # The map role came in 2.1.0; 2.2.0 (cost map stage 3) only adds the optional split cost
    # data parameter to the export (tests/test_costmap_split_data.py).
    template = load("cloudoptics-access.yaml")
    assert template["Metadata"]["cloudoptics"]["templateVersion"] == "2.2.0"
    assert template["Resources"]["Setup"]["Properties"]["TemplateVersion"] == "2.2.0"
    assert template["Outputs"]["TemplateVersion"]["Value"] == "2.2.0"


def test_setup_waits_for_the_map_role_only_when_the_map_is_on() -> None:
    setup = load("cloudoptics-access.yaml")["Resources"]["Setup"]["Properties"]
    assert setup["MapRoleArn"] == {
        "If": ["MapEnabled", {"GetAtt": "MapRole.Arn"}, ""]
    }  # an implicit dependency, so the callback comes after the role exists


def test_callback_reports_map_flag() -> None:
    template = load("cloudoptics-access.yaml")
    setup = template["Resources"]["Setup"]["Properties"]
    assert setup["MapEnabled"] == {"Ref": "EnableApplicationMap"}
    source = template["Resources"]["SetupFunction"]["Properties"]["Code"]["ZipFile"]
    assert '"mapEnabled": props.get("MapEnabled") == "true"' in source
    assert '"ParameterKey": "EnableApplicationMap"' in source
    assert '"mapRoleArn"' in source
    assert template["Outputs"]["MapRoleArn"]["Condition"] == "MapEnabled"
