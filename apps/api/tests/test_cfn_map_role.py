"""Guards for the opt-in application map role in the customer-facing templates (ADR-023).

Template 2.3.0 (ADR-024 section 1, amendment X1) adds the map role's ``ScalingConfiguration``
statement and replaces its ``lambda:GetFunction*`` Deny by exact names.

``tests/data/lambda-service-reference.json`` is the AWS Service Authorization Reference for
Lambda, https://servicereference.us-east-1.amazonaws.com/v1/lambda/lambda.json, fetched on
20 Dec 2026 and stored unchanged (SHA-256
2ed78312191dd86b7be5ad305134e86e5c83bd5e6bcbd84ed2d68c512ea77cae; 164 actions, 8 matching
``GetFunction*``). Refresh it with the catalogue's quarterly check: a new ``GetFunction*`` action
then fails ``test_lambda_getfunction_denied_by_exact_name`` instead of going unnoticed.

``tests/data/policies-2.2.0.json`` holds the billing and resource roles' policies as they were on
main (template 2.2.0, resource-role 1.1.0) before 2.3.0 was written: 2.3.0 changes neither role.
"""

import fnmatch
import json
from pathlib import Path
from typing import Any

import pytest
from test_cloudformation import TEMPLATES, load

from cloudoptics.costmap.permissions import (
    LAMBDA_DENIED_EXACT,
    MAP_ACTIONS,
    MAP_DENIED,
    SCALING_ACTIONS,
)

REPO = TEMPLATES.parents[1]
SITE_COPY = REPO / "apps" / "site" / "public" / "cfn"  # generated and git-ignored
DOC = REPO / "docs" / "aws-map-permissions.md"
BOTH = ("cloudoptics-access.yaml", "resource-role.yaml")
DATA = Path(__file__).parent / "data"
SAR = "https://docs.aws.amazon.com/service-authorization/latest/reference/"
# ADR-024 section 1.3: every action the map role must never be able to call.
SECTION_1_3 = (
    "autoscaling:DescribeLaunchConfigurations",
    "ec2:DescribeLaunchTemplateVersions",
    "ec2:DescribeInstanceAttribute",
    "ec2:GetLaunchTemplateData",
    "ecs:DescribeTaskDefinition",
    "ecs:DescribeTasks",
    "lambda:GetFunction",
    "lambda:GetFunctionConfiguration",
    "lambda:ListFunctions",
    "lambda:GetFunctionCodeSigningConfig",
    "lambda:GetFunctionConcurrency",
    "lambda:GetFunctionEventInvokeConfig",
    "lambda:GetFunctionRecursionConfig",
    "lambda:GetFunctionUrlConfig",
    "lambda:GetLayerVersion",
    "apprunner:DescribeService",
    "amplify:GetApp",
    "batch:DescribeJobDefinitions",
    "elasticbeanstalk:DescribeConfigurationSettings",
    "lightsail:GetContainerServiceDeployments",
    "ssm:GetParameter",
    "ssm:GetParameters",
    "ssm:GetParametersByPath",
    "secretsmanager:GetSecretValue",
    "logs:GetLogEvents",
    "logs:FilterLogEvents",
    "logs:StartQuery",
    "logs:GetQueryResults",
    "eks:AccessKubernetesApi",
)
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
            # The site serves what customers can get: the published copy (review I3 of #164).
            served = TEMPLATES / "published" / name
            source = served if served.exists() else TEMPLATES / name
            assert (SITE_COPY / name).read_bytes() == source.read_bytes()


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


def test_version_is_2_4_0() -> None:
    # The map role came in 2.1.0; 2.2.0 (cost map stage 3) added the optional split cost data
    # parameter; 2.3.0 (stage S5b) adds the map role's scaling reads. The resource role
    # template (and the StackSet that rolls it out) goes to 1.2.0 for the same map-role change.
    # 2.4.0 (PRD v2 GRD, ADR-026) adds one billing-role read and leaves the map role alone.
    template = load("cloudoptics-access.yaml")
    assert template["Metadata"]["cloudoptics"]["templateVersion"] == "2.4.0"
    assert template["Resources"]["Setup"]["Properties"]["TemplateVersion"] == "2.4.0"
    assert template["Outputs"]["TemplateVersion"]["Value"] == "2.4.0"
    for name in ("resource-role.yaml", "resource-stackset.yaml"):
        assert load(name)["Metadata"]["cloudoptics"]["templateVersion"] == "1.2.0", name


@pytest.mark.parametrize("name", BOTH)
def test_scaling_statement_is_exact(name: str) -> None:
    statements = map_statements(name)
    (scaling,) = (s for s in statements if s.get("Sid") == "ScalingConfiguration")
    assert scaling["Effect"] == "Allow"
    assert scaling["Resource"] == "*"  # none of the ten takes a narrower resource (ADR-024 1.2)
    assert sorted(as_list(scaling["Action"])) == sorted(SCALING_ACTIONS)
    assert "Condition" not in scaling
    # Exactly the ten ADR-024 section 1.2 actions, each once in the whole policy.
    assert len(SCALING_ACTIONS) == 10
    everywhere = [a for s in statements if s["Effect"] == "Allow" for a in as_list(s["Action"])]
    assert [a for a in SCALING_ACTIONS if everywhere.count(a) != 1] == []
    assert SCALING_ACTIONS <= MAP_ACTIONS


def _lambda_reference() -> list[str]:
    data = json.loads((DATA / "lambda-service-reference.json").read_text(encoding="utf-8"))
    assert data["Name"] == "lambda"
    return [str(a["Name"]) for a in data["Actions"]]


@pytest.mark.parametrize("name", BOTH)
def test_lambda_getfunction_denied_by_exact_name(name: str) -> None:
    deny = denied(map_statements(name))
    get_function = [a for a in _lambda_reference() if a.startswith("GetFunction")]
    assert "GetFunctionScalingConfig" in get_function
    must = [f"lambda:{a}" for a in get_function if a != "GetFunctionScalingConfig"]
    assert len(must) == 7
    assert [a for a in must if a not in deny] == []
    assert [p for p in deny if p.lower().startswith("lambda:") and "*" in p] == []
    assert "lambda:GetFunctionScalingConfig" not in deny
    assert set(must) | {"lambda:ListFunctions", "lambda:GetLayerVersion"} <= set(
        LAMBDA_DENIED_EXACT
    )
    assert set(LAMBDA_DENIED_EXACT) <= set(deny)


# Lambda durable execution reads, derived from the pinned Service Authorization Reference JSON so
# a new one fails here (review M1/N3 of #164; API reference pages read 20 Dec 2026):
# GetDurableExecution returns "input payload, result or error information";
# GetDurableExecutionHistory "execution data such as step results and callback payloads";
# GetDurableExecutionState operations with InputPayload, Result and Error;
# ListDurableExecutionsByFunction the execution names customers choose; GetDurableExecutionJob
# and ListDurableExecutionJobs a stop job's free-text StopReason and FailureReason.
def _durable_reads() -> list[str]:
    return sorted(
        f"lambda:{a}"
        for a in _lambda_reference()
        if "DurableExecution" in a and a.startswith(("Get", "List"))
    )


@pytest.mark.parametrize("name", BOTH)
def test_lambda_run_data_reads_denied(name: str) -> None:
    deny = denied(map_statements(name))
    reads = _durable_reads()
    assert len(reads) >= 6 and "lambda:GetDurableExecution" in reads
    assert [a for a in reads if a not in deny] == []
    assert set(reads) <= set(LAMBDA_DENIED_EXACT) <= MAP_DENIED
    text = DOC.read_text(encoding="utf-8")
    assert [a for a in reads if f"`{a}`" not in text] == []


@pytest.mark.parametrize("name", BOTH)
def test_section_1_3_actions_denied(name: str) -> None:
    deny = denied(map_statements(name))
    assert [a for a in SECTION_1_3 if not any(matches(a, p) for p in deny)] == []
    assert set(MAP_DENIED) >= {a for a in SECTION_1_3 if not a.startswith("ssm:")}


@pytest.mark.parametrize("name", BOTH)
def test_no_wildcard_deny_matches_an_allow(name: str) -> None:
    statements = map_statements(name)
    allow = allowed(statements)
    clashes = [(a, p) for p in denied(statements) for a in allow if matches(a, p)]
    # apigateway:GET is denied on /apikeys* only (a resource-scoped Deny, NeverApiKeys).
    assert [c for c in clashes if c != ("apigateway:GET", "apigateway:GET")] == []


def test_resource_and_billing_roles_unchanged() -> None:
    # Unchanged since 2.2.0 but for the one statement 2.4.0 adds to the access stack's billing
    # role (BudgetGuardrails, ADR-026), which test_guardrails_aws.py pins exactly.
    before = json.loads((DATA / "policies-2.2.0.json").read_text(encoding="utf-8"))
    now: dict[str, Any] = {}
    for key in before:
        name, logical = key.split("#")
        now[key] = load(name)["Resources"][logical]["Properties"]["Policies"]
    added = []
    for policy in now["cloudoptics-access.yaml#BillingRole"]:
        statements = policy["PolicyDocument"]["Statement"]
        added += [s for s in statements if s.get("Sid") == "BudgetGuardrails"]
        policy["PolicyDocument"]["Statement"] = [
            s for s in statements if s.get("Sid") != "BudgetGuardrails"
        ]
    assert len(added) == 1
    assert json.dumps(now, sort_keys=True) == json.dumps(before, sort_keys=True)


def test_every_scaling_action_documented() -> None:
    text = DOC.read_text(encoding="utf-8")
    lines = [line for line in text.splitlines() if line.startswith("| `")]
    rows = {line.split("|")[1].strip(): line for line in lines}
    for action in sorted(SCALING_ACTIONS):
        row = rows.get(f"`{action}`")
        assert row is not None, action
        assert SAR + "list_" in row, action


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
