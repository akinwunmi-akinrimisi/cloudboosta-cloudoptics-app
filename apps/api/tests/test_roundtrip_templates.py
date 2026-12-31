"""T25 staging round trip (ADR-024 s8 judge (a2), plan Task 39 PR 12b-1): the CloudFormation stacks
the owner deploys in the staging account on 4 Jan 2027 and that tear themselves down on 11 Jan.

The cost guards are checked here: every resource carries cloudoptics:roundtrip=t25, capacity has a
ceiling, the load and the stacks have an end time, a budget alerts before the approved US$70, and
nothing is retained after teardown. Sources (read 20 Dec 2026) are quoted in
infra/roundtrip/README.md.
"""

from __future__ import annotations

import json
from functools import cache
from pathlib import Path
from typing import Any

import pytest
import yaml
from cfnlint.api import ManualArgs, lint_file
from test_cloudformation import CfnLoader

ROUNDTRIP = Path(__file__).resolve().parents[3] / "infra" / "roundtrip"
TEMPLATES = [
    "base.yaml",
    "asg-alb.yaml",
    "lambda-alb.yaml",
    "fargate-alb.yaml",
    "loadgen/loadgen.yaml",
]
# The stacks the teardown schedules delete, by template (base.yaml is deleted by hand, last).
RUN_STACKS = {
    "asg-alb.yaml": "cloudoptics-rt-asg",
    "lambda-alb.yaml": "cloudoptics-rt-lambda",
    "fargate-alb.yaml": "cloudoptics-rt-fargate",
    "loadgen/loadgen.yaml": "cloudoptics-rt-loadgen",
}
TAG_KEY, TAG_VALUE = "cloudoptics:roundtrip", "t25"
SCHEMAS = Path(__import__("cfnlint").__file__).parent / "data" / "schemas"


def load(name: str) -> dict[str, Any]:
    return yaml.load((ROUNDTRIP / name).read_text("utf-8"), Loader=CfnLoader)  # noqa: S506


def resources(name: str, kind: str | None = None) -> dict[str, dict[str, Any]]:
    found = load(name)["Resources"]
    return {k: v for k, v in found.items() if kind is None or v["Type"] == kind}


@cache
def _schema(kind: str) -> dict[str, Any]:
    index = json.loads((SCHEMAS / "providers" / "us-east-1.json").read_text("utf-8"))
    ref = index[kind]
    return (
        ref
        if isinstance(ref, dict)
        else json.loads((SCHEMAS / "resources" / f"{ref}.json").read_text("utf-8"))
    )


def _has_tag(tags: Any) -> bool:
    if isinstance(tags, dict):  # map-shaped Tags (Lambda, ECS use lists; Scheduler groups use maps)
        return tags.get(TAG_KEY) == TAG_VALUE
    return any(t.get("Key") == TAG_KEY and t.get("Value") == TAG_VALUE for t in tags or [])


# --- Lint and structure ------------------------------------------------------------------------


@pytest.mark.parametrize("name", TEMPLATES)
def test_cfn_lint_passes(name: str) -> None:
    matches = lint_file(ROUNDTRIP / name, config=ManualArgs(regions=["us-east-1", "eu-west-2"]))
    assert [str(m) for m in matches] == []


@pytest.mark.parametrize("name", TEMPLATES)
def test_every_taggable_resource_carries_the_roundtrip_tag(name: str) -> None:
    """Cost allocation (WA COST03-BP02): the bill lines judge (a2) reads are found by this tag.
    The deploy commands add it as a stack tag too; this checks the template on its own."""
    for logical_id, resource in resources(name).items():
        tagging = _schema(resource["Type"]).get("tagging", {})
        if not tagging.get("taggable"):
            continue
        prop = tagging["tagProperty"].rsplit("/", 1)[-1]
        tags = resource.get("Properties", {}).get(prop)
        assert _has_tag(tags), (
            f"{name}: {logical_id} ({resource['Type']}) lacks {TAG_KEY}={TAG_VALUE}"
        )


def test_instances_volumes_and_tasks_are_tagged_at_launch() -> None:
    template = resources("asg-alb.yaml", "AWS::EC2::LaunchTemplate")
    (lt,) = template.values()
    specs = lt["Properties"]["LaunchTemplateData"]["TagSpecifications"]
    tagged = {s["ResourceType"] for s in specs if _has_tag(s["Tags"])}
    assert {"instance", "volume", "network-interface"} <= tagged
    (asg,) = resources("asg-alb.yaml", "AWS::AutoScaling::AutoScalingGroup").values()
    assert all(t["PropagateAtLaunch"] for t in asg["Properties"]["Tags"])
    (svc,) = resources("fargate-alb.yaml", "AWS::ECS::Service").values()
    assert svc["Properties"]["PropagateTags"] == "SERVICE"


@pytest.mark.parametrize("name", TEMPLATES)
def test_no_iam_user_access_key_or_bucket(name: str) -> None:
    kinds = {r["Type"] for r in resources(name).values()}
    assert not kinds & {"AWS::IAM::User", "AWS::IAM::AccessKey", "AWS::IAM::Group"}
    assert not {k for k in kinds if k.startswith("AWS::S3::")}


@pytest.mark.parametrize("name", TEMPLATES)
def test_teardown_leaves_nothing_behind(name: str) -> None:
    """CloudFormation deletes a resource with no DeletionPolicy; only RDS defaults to Snapshot."""
    for logical_id, resource in resources(name).items():
        assert "DeletionPolicy" not in resource, logical_id
        assert resource.get("UpdateReplacePolicy", "Delete") == "Delete", logical_id
        assert not resource["Type"].startswith("AWS::RDS::"), logical_id


@pytest.mark.parametrize("name", list(RUN_STACKS))
def test_run_stacks_import_only_from_base(name: str) -> None:
    """No run stack exports to another, so the teardown can delete them in any order."""
    text = (ROUNDTRIP / name).read_text("utf-8")
    assert "Export:" not in text
    for line in text.splitlines():
        if "ImportValue" in line:
            assert "cloudoptics-rt-base-" in line, line


# --- Network exposure --------------------------------------------------------------------------


@pytest.mark.parametrize("name", ["asg-alb.yaml", "lambda-alb.yaml", "fargate-alb.yaml"])
def test_load_balancers_are_internal(name: str) -> None:
    """Internal ALBs: nothing on the internet, and no public IPv4 address to pay for."""
    (alb,) = resources(name, "AWS::ElasticLoadBalancingV2::LoadBalancer").values()
    props = alb["Properties"]
    assert props["Scheme"] == "internal"
    attrs = {a["Key"]: a["Value"] for a in props["LoadBalancerAttributes"]}
    assert attrs["routing.http.drop_invalid_header_fields.enabled"] == "true"


@pytest.mark.parametrize("name", TEMPLATES)
def test_no_ingress_from_the_internet(name: str) -> None:
    for logical_id, sg in resources(name, "AWS::EC2::SecurityGroup").items():
        for rule in sg["Properties"].get("SecurityGroupIngress", []):
            assert rule.get("CidrIp") != "0.0.0.0/0", logical_id
            assert rule.get("CidrIpv6") != "::/0", logical_id
        assert sg["Properties"].get("SecurityGroupEgress"), f"{logical_id}: egress must be explicit"


def test_instances_require_imdsv2_and_encrypt_volumes() -> None:
    (lt,) = resources("asg-alb.yaml", "AWS::EC2::LaunchTemplate").values()
    data = lt["Properties"]["LaunchTemplateData"]
    assert data["MetadataOptions"]["HttpTokens"] == "required"
    assert all(b["Ebs"]["Encrypted"] for b in data["BlockDeviceMappings"])
    assert all(b["Ebs"]["DeleteOnTermination"] for b in data["BlockDeviceMappings"])


# --- Cost guards -------------------------------------------------------------------------------


def test_capacity_has_a_ceiling() -> None:
    """Bounded capacity x bounded time keeps the run under the approved US$70 (README sums it)."""
    (asg,) = resources("asg-alb.yaml", "AWS::AutoScaling::AutoScalingGroup").values()
    assert int(asg["Properties"]["MaxSize"]) <= 4
    (lt,) = resources("asg-alb.yaml", "AWS::EC2::LaunchTemplate").values()
    # Review I2: unlimited, so new instances aren't throttled; the surplus it can bill is bounded
    # by the CPU the load needs (README), and capacity by MaxSize.
    credits = lt["Properties"]["LaunchTemplateData"]["CreditSpecification"]["CpuCredits"]
    assert credits == "unlimited"
    instance_type = load("asg-alb.yaml")["Parameters"]["InstanceType"]
    assert set(instance_type["AllowedValues"]) <= {"t4g.small", "t4g.medium"}
    (target,) = resources(
        "fargate-alb.yaml", "AWS::ApplicationAutoScaling::ScalableTarget"
    ).values()
    assert int(target["Properties"]["MaxCapacity"]) <= 4
    for name in ["lambda-alb.yaml", "loadgen/loadgen.yaml"]:
        for fn in resources(name, "AWS::Lambda::Function").values():
            assert int(fn["Properties"]["Timeout"]) <= 90


def test_scaling_tracks_fifty_percent_cpu() -> None:
    (policy,) = resources("asg-alb.yaml", "AWS::AutoScaling::ScalingPolicy").values()
    config = policy["Properties"]["TargetTrackingConfiguration"]
    assert (
        config["PredefinedMetricSpecification"]["PredefinedMetricType"]
        == "ASGAverageCPUUtilization"
    )
    assert float(config["TargetValue"]) == 50.0
    (ecs,) = resources("fargate-alb.yaml", "AWS::ApplicationAutoScaling::ScalingPolicy").values()
    config = ecs["Properties"]["TargetTrackingScalingPolicyConfiguration"]
    assert (
        config["PredefinedMetricSpecification"]["PredefinedMetricType"]
        == "ECSServiceAverageCPUUtilization"
    )
    assert float(config["TargetValue"]) == 50.0


def test_load_has_an_end_time_and_never_retries() -> None:
    (schedule,) = resources("loadgen/loadgen.yaml", "AWS::Scheduler::Schedule").values()
    props = schedule["Properties"]
    assert props["ScheduleExpression"] == "rate(1 minute)"
    assert props["FlexibleTimeWindow"] == {"Mode": "OFF"}
    assert props["StartDate"] == {"Ref": "RunStart"}
    assert props["EndDate"] == {"Ref": "RunEnd"}
    # A retry would send a minute twice and break "the same requests to each".
    assert props["Target"]["RetryPolicy"]["MaximumRetryAttempts"] == 0
    assert "<aws.scheduler.scheduled-time>" in props["Target"]["Input"]
    params = load("loadgen/loadgen.yaml")["Parameters"]
    assert params["RunEnd"]["Default"] == "2027-01-11T08:00:00Z"


def test_teardown_schedules_delete_every_run_stack() -> None:
    """WA COST04-BP04: decommission by automation. Each run stack is deleted at TeardownAt even if
    nobody remembers; CloudFormation uses the stack's service role to delete it."""
    schedules = resources("base.yaml", "AWS::Scheduler::Schedule").values()
    deleted = set()
    for schedule in schedules:
        props = schedule["Properties"]
        target = props["Target"]
        if target["Arn"] != "arn:aws:scheduler:::aws-sdk:cloudformation:deleteStack":
            continue
        assert props["ScheduleExpression"] == {"Sub": "at(${TeardownAt})"}
        assert props["ScheduleExpressionTimezone"] == "UTC"
        deleted.add(json.loads(target["Input"])["StackName"])
    assert deleted == set(RUN_STACKS.values())
    assert load("base.yaml")["Parameters"]["TeardownAt"]["Default"] == "2027-01-11T09:00:00"


def _statements(role: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        s for p in role["Properties"].get("Policies", []) for s in p["PolicyDocument"]["Statement"]
    ]


def _as_list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else [value]


def test_teardown_role_can_only_delete_the_run_stacks() -> None:
    role = resources("base.yaml")["TeardownSchedulerRole"]
    (stmt,) = _statements(role)
    assert _as_list(stmt["Action"]) == ["cloudformation:DeleteStack"]
    arns = json.dumps(stmt["Resource"])
    for stack in RUN_STACKS.values():
        assert f"stack/{stack}/*" in arns
    assert "cloudoptics-rt-base" not in arns


def test_budget_alerts_before_the_approved_ceiling() -> None:
    (budget,) = resources("base.yaml", "AWS::Budgets::Budget").values()
    params = load("base.yaml")["Parameters"]
    assert params["BudgetLimitUsd"]["Default"] == 70
    data = budget["Properties"]["Budget"]
    assert data["BudgetType"] == "COST"
    assert data["BudgetLimit"] == {"Amount": {"Ref": "BudgetLimitUsd"}, "Unit": "USD"}
    alerts = {
        (n["Notification"]["NotificationType"], n["Notification"]["Threshold"])
        for n in budget["Properties"]["NotificationsWithSubscribers"]
    }
    assert alerts == {("ACTUAL", 50), ("ACTUAL", 80), ("FORECASTED", 100)}


# --- Least privilege ---------------------------------------------------------------------------


def test_loadgen_role_has_only_the_vpc_execution_policy() -> None:
    """The load generator calls no AWS API: logs and its VPC network interfaces only."""
    role = resources("base.yaml")["LoadgenFunctionRole"]
    policy = "arn:${AWS::Partition}:iam::aws:policy/service-role/AWSLambdaVPCAccessExecutionRole"
    assert role["Properties"]["ManagedPolicyArns"] == [{"Sub": policy}]
    assert "Policies" not in role["Properties"]


def test_loadgen_scheduler_can_only_invoke_the_loadgen() -> None:
    role = resources("base.yaml")["LoadgenSchedulerRole"]
    (stmt,) = _statements(role)
    assert _as_list(stmt["Action"]) == ["lambda:InvokeFunction"]
    assert "function:cloudoptics-rt-loadgen" in json.dumps(stmt["Resource"])
    trust = role["Properties"]["AssumeRolePolicyDocument"]["Statement"][0]
    assert trust["Condition"]["StringEquals"]["aws:SourceAccount"] == {"Ref": "AWS::AccountId"}


def test_service_role_cannot_write_iam() -> None:
    """The run stacks create no IAM role (base.yaml holds them all), so the CloudFormation service
    role gets no iam:Create*/Put*/Attach* and can pass only the round-trip roles."""
    role = resources("base.yaml")["CfnServiceRole"]
    assert "ManagedPolicyArns" not in role["Properties"]
    for stmt in _statements(role):
        assert stmt["Effect"] == "Allow"
        for action in _as_list(stmt["Action"]):
            service, verb = action.split(":")
            if service != "iam":
                continue
            assert verb in {"PassRole", "GetRole", "CreateServiceLinkedRole"}, action
            if verb == "PassRole":  # one of this stack's own cloudoptics-rt-* roles
                logical = stmt["Resource"]["GetAtt"].split(".")[0]
                role_name = resources("base.yaml")[logical]["Properties"]["RoleName"]
                assert role_name.startswith("cloudoptics-rt-"), role_name
            if verb == "CreateServiceLinkedRole":
                assert "iam:AWSServiceName" in stmt["Condition"]["StringEquals"]
    for name in RUN_STACKS:
        kinds = {r["Type"] for r in resources(name).values()}
        assert not {k for k in kinds if k.startswith("AWS::IAM::")}, name


# --- The same code everywhere ------------------------------------------------------------------


def _embedded(name: str) -> list[str]:
    """Every block that embed.py fills, in file order."""
    lines = (ROUNDTRIP / name).read_text("utf-8").splitlines(keepends=True)
    blocks: list[str] = []
    for i, line in enumerate(lines):
        if "# embed: " not in line:
            continue
        indent = len(line) - len(line.lstrip())
        body = []
        for nxt in lines[i + 1 :]:
            if nxt.strip() and len(nxt) - len(nxt.lstrip()) <= indent:
                break
            body.append(nxt)
        width = min(len(b) - len(b.lstrip()) for b in body if b.strip())
        blocks.append("".join(b[width:] if b.strip() else "\n" for b in body).rstrip("\n") + "\n")
    return blocks


@pytest.mark.parametrize(
    ("name", "source", "count"),
    [
        ("asg-alb.yaml", "service.py", 1),
        ("lambda-alb.yaml", "service.py", 1),
        ("fargate-alb.yaml", "service.py", 1),
        ("loadgen/loadgen.yaml", "loadgen/handler.py", 1),
    ],
)
def test_templates_embed_the_same_code(name: str, source: str, count: int) -> None:
    code = (ROUNDTRIP / source).read_text("utf-8")
    blocks = _embedded(name)
    assert len(blocks) == count
    assert all(b == code for b in blocks), "run: python infra/roundtrip/embed.py"


def test_fargate_image_is_pinned_by_digest() -> None:
    image = load("fargate-alb.yaml")["Parameters"]["ContainerImage"]["Default"]
    assert image.startswith("public.ecr.aws/docker/library/python:3.13-slim@sha256:")


# --- The owner's runbook -----------------------------------------------------------------------


def test_readme_runbook() -> None:
    readme = (ROUNDTRIP / "README.md").read_text("utf-8")
    assert f"{TAG_KEY}={TAG_VALUE}" in readme
    assert "our estimate" in readme
    assert "3,630,767" in readme  # tests/test_roundtrip_loadgen.py PLANNED_WEEK_TOTAL
    for name, stack in RUN_STACKS.items():
        deploy = next(
            line
            for line in readme.splitlines()
            if f"--stack-name {stack} " in line and "deploy" in line
        )
        assert "--role-arn" in deploy, stack  # the teardown relies on the stack's service role
        assert name.split("/")[-1] in deploy


# --- Review B1 ---------------------------------------------------------------------------------


def test_lambda_never_retries_a_minute_on_its_own() -> None:
    """Scheduler's retry policy doesn't cover Lambda's own async retries (two by default); a
    retried minute would replay its load. The event invoke config turns them off."""
    (config,) = resources("loadgen/loadgen.yaml", "AWS::Lambda::EventInvokeConfig").values()
    props = config["Properties"]
    assert props["FunctionName"] == {"Ref": "Function"}
    assert props["Qualifier"] == "$LATEST"
    assert props["MaximumRetryAttempts"] == 0
    assert props["MaximumEventAgeInSeconds"] == 60


def test_loadgen_has_enough_cpu_to_time_requests() -> None:
    (fn,) = resources("loadgen/loadgen.yaml", "AWS::Lambda::Function").values()
    assert 512 <= int(fn["Properties"]["MemorySize"]) <= 1024


@pytest.mark.parametrize("source", ["service.py", "loadgen/handler.py"])
def test_inline_code_fits_the_zipfile_limit(source: str) -> None:
    assert len((ROUNDTRIP / source).read_text("utf-8")) <= 4096


def test_budget_counts_spend_before_credits_and_refunds() -> None:
    """Review I1: credits (on by default) would hide the run's spend from the alarm."""
    (budget,) = resources("base.yaml", "AWS::Budgets::Budget").values()
    cost_types = budget["Properties"]["Budget"]["CostTypes"]
    assert cost_types["IncludeCredit"] is False
    assert cost_types["IncludeRefund"] is False


# --- Review I2 ---------------------------------------------------------------------------------


def test_a_runs_one_service_process_per_vcpu() -> None:
    (lt,) = resources("asg-alb.yaml", "AWS::EC2::LaunchTemplate").values()
    parts = lt["Properties"]["LaunchTemplateData"]["UserData"]["Fn::Base64"]["Fn::Join"][1]
    script = "".join(parts)
    assert 'echo "PROCS=$(nproc)" > /etc/rt-service.env' in script
    assert "EnvironmentFile=/etc/rt-service.env" in script


def test_a_has_detailed_monitoring() -> None:
    (lt,) = resources("asg-alb.yaml", "AWS::EC2::LaunchTemplate").values()
    assert lt["Properties"]["LaunchTemplateData"]["Monitoring"] == {"Enabled": True}


def test_fargate_tasks_have_half_a_vcpu() -> None:
    (task,) = resources("fargate-alb.yaml", "AWS::ECS::TaskDefinition").values()
    assert task["Properties"]["Cpu"] == "512"
    assert task["Properties"]["Memory"] == "1024"


def test_readme_has_the_calibration_step_and_no_false_scaling_claim() -> None:
    readme = (ROUNDTRIP / "README.md").read_text("utf-8")
    assert "Calibrate WorkN" in readme
    assert "spikes that exercise target tracking on A and C" not in readme


# --- Review I3: which deployment a bill line belongs to ----------------------------------------

DEPLOYMENT = {
    "base.yaml": "base",
    "asg-alb.yaml": "asg",
    "lambda-alb.yaml": "lambda",
    "fargate-alb.yaml": "fargate",
    "loadgen/loadgen.yaml": "loadgen",
}


def _has(tags: Any, key: str, value: str) -> bool:
    if isinstance(tags, dict):
        return tags.get(key) == value
    return any(t.get("Key") == key and t.get("Value") == value for t in tags or [])


@pytest.mark.parametrize("name", TEMPLATES)
def test_every_taggable_resource_names_its_deployment(name: str) -> None:
    value = DEPLOYMENT[name]
    for logical_id, resource in resources(name).items():
        tagging = _schema(resource["Type"]).get("tagging", {})
        if not tagging.get("taggable"):
            continue
        prop = tagging["tagProperty"].rsplit("/", 1)[-1]
        tags = resource.get("Properties", {}).get(prop)
        assert _has(tags, "cloudoptics:deployment", value), f"{name}: {logical_id}"


def test_launched_instances_and_volumes_name_their_deployment() -> None:
    (lt,) = resources("asg-alb.yaml", "AWS::EC2::LaunchTemplate").values()
    for spec in lt["Properties"]["LaunchTemplateData"]["TagSpecifications"]:
        assert _has(spec["Tags"], "cloudoptics:deployment", "asg"), spec["ResourceType"]
    (asg,) = resources("asg-alb.yaml", "AWS::AutoScaling::AutoScalingGroup").values()
    assert _has(asg["Properties"]["Tags"], "cloudoptics:deployment", "asg")


def test_readme_tags_each_stack_with_its_deployment_and_activates_both_keys() -> None:
    readme = (ROUNDTRIP / "README.md").read_text("utf-8")
    for name, stack in {**RUN_STACKS, "base.yaml": "cloudoptics-rt-base"}.items():
        lines = [x for x in readme.splitlines() if f"--stack-name {stack} " in x and "deploy" in x]
        assert lines, stack
        for line in lines:
            assert f"cloudoptics:deployment={DEPLOYMENT[name]}" in line, line
    assert "user-defined tags `cloudoptics:roundtrip` and `cloudoptics:deployment`" in readme


# --- Review I4 (X16): the comparison is compute only -------------------------------------------


def test_readme_states_which_bill_lines_the_comparison_uses() -> None:
    readme = (ROUNDTRIP / "README.md").read_text("utf-8")
    section = readme.split("## What the comparison measures (X16)", 1)[1].split("\n## ", 1)[0]
    for included in (
        "cloudoptics:deployment=asg",
        "BoxUsage:t4g",
        "CPUCredits:t4g",
        "EBS:VolumeUsage.gp3",
        "cloudoptics:deployment=lambda",
        "Request-ARM",
        "Lambda-GB-Second-ARM",
        "cloudoptics:deployment=fargate",
        "Fargate-ARM-vCPU-Hours:perCPU",
        "Fargate-ARM-GB-Hours",
    ):
        assert included in section, included
    for excluded in ("LoadBalancerUsage", "LCUUsage", "PublicIPv4", "DataTransfer", "CloudWatch"):
        assert excluded in section, excluded


# --- Review I5: a failed teardown is reported -------------------------------------------------


def test_a_failed_delete_emails_the_owner() -> None:
    base = resources("base.yaml")
    (rule,) = resources("base.yaml", "AWS::Events::Rule").values()
    pattern = rule["Properties"]["EventPattern"]
    assert pattern["source"] == ["aws.cloudformation"]
    assert pattern["detail-type"] == ["CloudFormation Stack Status Change"]
    assert "DELETE_FAILED" in pattern["detail"]["status-details"]["status"]
    (prefix,) = pattern["detail"]["stack-id"]
    assert "stack/cloudoptics-rt-" in json.dumps(prefix["prefix"])
    (target,) = rule["Properties"]["Targets"]
    assert target["Arn"] == {"Ref": "AlertTopic"}
    topic = base["AlertTopic"]
    assert topic["Type"] == "AWS::SNS::Topic"
    (sub,) = topic["Properties"]["Subscription"]
    assert sub == {"Protocol": "email", "Endpoint": {"Ref": "AlertEmail"}}
    (policy,) = resources("base.yaml", "AWS::SNS::TopicPolicy").values()
    (stmt,) = policy["Properties"]["PolicyDocument"]["Statement"]
    assert stmt["Principal"] == {"Service": "events.amazonaws.com"}
    assert stmt["Action"] == "sns:Publish"
    assert stmt["Condition"]["ArnEquals"]["aws:SourceArn"] == {"GetAtt": "DeleteFailedRule.Arn"}


def test_runbook_checks_each_run_stack_uses_the_service_role() -> None:
    readme = (ROUNDTRIP / "README.md").read_text("utf-8")
    assert '--query "Stacks[0].RoleARN"' in readme


# --- Review minor: the service role is the handlers' own list, minus what these stacks don't use --

# Handler permissions (cfn-lint's copies of the CloudFormation resource schemas) that these stacks
# never need, with the reason. Anything else a handler lists must be allowed, and nothing else is.
NOT_NEEDED = {
    "kms:": "no customer managed KMS keys",
    "s3:": "function code is inline, no S3 objects",
    "ecr:": "zip functions, no container images for Lambda",
    "elasticfilesystem:": "no file systems",
    "s3files:": "no file systems",
    "cognito-idp:": "no Cognito listener actions",
    "firehose:": "no log delivery to Firehose",
    "managed-fleets:": "plain ASG",
    "vpc-lattice:": "no VPC Lattice target groups",
    # cfn-lint 1.64.0's schemas (2026-12-17): ELB keeps a QUIC target group's connection-ID key
    # in a secret it creates (QuicCidEncryptionEnabled, QUIC and TCP_QUIC only).
    "secretsmanager:CreateSecret": "no QUIC target groups",
    "lambda:PutFunctionConcurrency": "no reserved concurrency",
    "lambda:DeleteFunctionConcurrency": "no reserved concurrency",
    "lambda:GetProvisionedConcurrencyConfig": "no provisioned concurrency",
    "lambda:PutProvisionedConcurrencyConfig": "no provisioned concurrency",
    "lambda:DeleteProvisionedConcurrencyConfig": "no provisioned concurrency",
    "lambda:PutFunctionCodeSigningConfig": "no code signing",
    "lambda:DeleteFunctionCodeSigningConfig": "no code signing",
    "lambda:GetCodeSigningConfig": "no code signing",
    "lambda:GetLayerVersion": "no layers",
    "lambda:PublishVersion": "no versions",
    "lambda:PassCapacityProvider": "no capacity provider",
    "lambda:PutFunctionScalingConfig": "no capacity provider",
    "lambda:AssociateRuntimeAlias": "no runtime alias",
    "lambda:PutRuntimeManagementConfig": "default runtime updates",
    "lambda:PutFunctionRecursionConfig": "default recursion setting",
    "logs:AssociateKmsKey": "no KMS",
    "logs:DisassociateKmsKey": "no KMS",
    "logs:PutDataProtectionPolicy": "no data protection policy",
    "logs:DeleteDataProtectionPolicy": "no data protection policy",
    "logs:CreateLogDelivery": "no log delivery",
    "logs:PutResourcePolicy": "no resource policy",
    "logs:DeleteResourcePolicy": "no resource policy",
    "logs:PutIndexPolicy": "no index policy",
    "logs:DeleteIndexPolicy": "no index policy",
    "logs:PutBearerTokenAuthentication": "no bearer tokens",
    "logs:PutLogGroupDeletionProtection": "no deletion protection",
    "ecs:PutAccountSetting": "account-wide settings stay as they are",
    "ecs:PutAccountSettingDefault": "account-wide settings stay as they are",
    "ecs:PutClusterCapacityProviders": "no capacity providers",
    "ecs:StopServiceDeployment": "no deployment stops",
    "autoscaling:PutNotificationConfiguration": "no ASG notifications",
    "autoscaling:DeleteNotificationConfiguration": "no ASG notifications",
    "autoscaling:PutLifecycleHook": "no lifecycle hooks",
    "autoscaling:DeleteLifecycleHook": "no lifecycle hooks",
    "autoscaling:StartInstanceRefresh": "no instance refresh",
    "autoscaling:CancelInstanceRefresh": "no instance refresh",
    "autoscaling:AttachLoadBalancers": "no Classic Load Balancers",
    "autoscaling:DetachLoadBalancers": "no Classic Load Balancers",
    "autoscaling:AttachTrafficSources": "target groups are attached directly",
    "autoscaling:DetachTrafficSources": "target groups are attached directly",
    "elasticloadbalancing:ModifyIpPools": "no IPAM pools",
    "application-autoscaling:PutScheduledAction": "no scheduled actions",
    "application-autoscaling:DeleteScheduledAction": "no scheduled actions",
    "ssm:Get*": "replaced by ssm:GetParameters on the Amazon Linux path (EXTRA)",
    # Listed by the security group handler but not actions in the Service Authorization
    # Reference (cfn-lint W3037 rejects them).
    "ec2:ModifySecurityGroupAttribute": "not an IAM action (W3037)",
    "ec2:ResetSecurityGroupAttribute": "not an IAM action (W3037)",
}
# Allowed beyond the handlers' lists, with the reason.
EXTRA = {
    "ssm:GetParameters": "CloudFormation resolves the AWS::SSM::Parameter::Value ImageId",
}


def _run_stack_types() -> set[str]:
    return {r["Type"] for name in RUN_STACKS for r in resources(name).values()}


def _handler_permissions(kind: str) -> set[str]:
    handlers = _schema(kind).get("handlers", {})
    return {
        p
        for op in ("create", "read", "update", "delete")
        for p in handlers.get(op, {}).get("permissions", [])
    }


def _not_needed(action: str) -> bool:
    return any(action == k or (k.endswith(":") and action.startswith(k)) for k in NOT_NEEDED)


def _service_role_actions() -> list[str]:
    role = resources("base.yaml")["CfnServiceRole"]
    return [a for s in _statements(role) for a in _as_list(s["Action"])]


def test_service_role_is_exactly_what_the_handlers_need() -> None:
    required = {
        p for kind in _run_stack_types() for p in _handler_permissions(kind) if not _not_needed(p)
    }
    allowed = set(_service_role_actions())
    assert sorted(required - allowed) == [], "handler permissions missing from the role"
    assert sorted(allowed - required - set(EXTRA)) == [], "role allows more than the handlers need"


def test_service_role_has_no_service_wide_wildcards() -> None:
    for action in _service_role_actions():
        assert not action.endswith(":*"), action


def test_service_role_runs_only_the_allowed_instance_types() -> None:
    role = resources("base.yaml")["CfnServiceRole"]
    runs = [s for s in _statements(role) if "ec2:RunInstances" in _as_list(s["Action"])]
    on_instances = [s for s in runs if "instance/*" in json.dumps(s["Resource"])]
    (stmt,) = on_instances
    assert stmt["Condition"]["StringEquals"]["ec2:InstanceType"] == ["t4g.small", "t4g.medium"]
    for other in runs:
        if other is not stmt:
            assert "instance/*" not in json.dumps(other["Resource"])


def test_service_role_passes_each_role_only_to_its_service() -> None:
    role = resources("base.yaml")["CfnServiceRole"]
    passes = [s for s in _statements(role) if "iam:PassRole" in _as_list(s["Action"])]
    seen = {}
    for stmt in passes:
        (arn,) = _as_list(stmt["Resource"])
        assert "*" not in json.dumps(arn), arn
        seen[json.dumps(arn)] = stmt["Condition"]["StringEquals"]["iam:PassedToService"]
    assert sorted(seen.values()) == sorted(
        [
            "ecs-tasks.amazonaws.com",
            "lambda.amazonaws.com",
            "lambda.amazonaws.com",
            "scheduler.amazonaws.com",
        ]
    )
    gets = [s for s in _statements(role) if "iam:GetRole" in _as_list(s["Action"])]
    (get,) = gets
    assert "role/cloudoptics-rt-*" in json.dumps(get["Resource"])


def test_service_role_scopes_functions_logs_and_schedules_by_name() -> None:
    role = resources("base.yaml")["CfnServiceRole"]
    for stmt in _statements(role):
        actions = _as_list(stmt["Action"])
        resource = json.dumps(stmt["Resource"])
        if all(a.startswith("lambda:") for a in actions) and "lambda:ListFunctions" not in actions:
            assert "function:cloudoptics-rt-" in resource, actions
        if all(a.startswith("scheduler:") for a in actions):
            assert "schedule/default/cloudoptics-rt-" in resource, actions


def test_runbook_waits_for_deletes_and_checks_the_first_log_line() -> None:
    readme = (ROUNDTRIP / "README.md").read_text("utf-8")
    assert "aws cloudformation wait stack-delete-complete" in readme
    assert '"scheduled"' in readme
