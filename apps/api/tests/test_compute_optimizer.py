"""Compute Optimizer reads for judge (c) (ADR-024 §8; plan Task 38, DC33).

``cw_reader.co_recommendations(aws, region, arns)`` asks ``GetEnrollmentStatus`` first; an
account that is not ``Active`` is skipped and counted, and nothing else is called for it. The
reads go through the customer's resource role only (``ROLE_OPERATIONS["resource"]``), which the
access template already allows with ``compute-optimizer:Get*``: the map role may not make them.

Responses are the documented shapes (``tests/fixtures/aws_map/compute_optimizer``, see the
README), checked against botocore's service model by ``Stubber``.
"""

from __future__ import annotations

from typing import Any

import pytest
from costmap_stub import load, stubbed

from cloudoptics.costmap import cw_reader
from cloudoptics.costmap.deploy.judges import CoRecommendation
from cloudoptics.costmap.permissions import MAP_ACTIONS, OPERATION_ACTION, ROLE_OPERATIONS

REGION = "us-east-1"
EC2 = "arn:aws:ec2:us-east-1:111122223333:instance/i-0abcdef1234567890"
ASG = (
    "arn:aws:autoscaling:us-east-1:111122223333:autoScalingGroup:"
    "12345678-1234-1234-1234-123456789012:autoScalingGroupName/web-asg"
)
ECS = "arn:aws:ecs:us-east-1:111122223333:service/shop/api"
LAMBDA = "arn:aws:lambda:us-east-1:111122223333:function:resize"
CO_OPERATIONS = {
    ("compute-optimizer", "GetEnrollmentStatus"): "compute-optimizer:GetEnrollmentStatus",
    ("compute-optimizer", "GetEC2InstanceRecommendations"): (
        "compute-optimizer:GetEC2InstanceRecommendations"
    ),
    ("compute-optimizer", "GetECSServiceRecommendations"): (
        "compute-optimizer:GetECSServiceRecommendations"
    ),
}
# Service Authorization Reference, Compute Optimizer (fetched 22 Dec 2026), "Dependent actions":
# each Get*Recommendations call also needs these on the caller. The resource role has the EC2 and
# ECS ones; it lacks the Auto Scaling and Lambda ones (lambda:ListFunctions returns environment
# variables and is kept off on purpose), so those two kinds are not read.
DEPENDENT = {
    "ec2": ("ec2:DescribeInstances",),
    "ecs": ("ecs:ListClusters", "ecs:ListServices"),
    "asg": ("autoscaling:DescribeAutoScalingGroups",),
    "lambda": ("lambda:ListFunctions", "lambda:ListProvisionedConcurrencyConfigs"),
}


def fixture(name: str) -> dict[str, Any]:
    return load(f"compute_optimizer/{name}")


class Session:
    """An assumed session whose Compute Optimizer client is stubbed with the given answers, in
    call order; every call made is recorded."""

    def __init__(self, answers: list[tuple[str, Any]], role: Any = "resource") -> None:
        self.answers = answers
        self.role = role
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def client(self, service: str, region: str = REGION) -> Any:
        assert service == "compute-optimizer"
        client, stub = stubbed(service, region, role=self.role)

        def record(params: dict[str, Any], model: Any, **_: Any) -> None:
            self.calls.append((model.name, dict(params)))

        client.meta.events.register_first("before-parameter-build.*.*", record)
        for method, answer in self.answers:
            if isinstance(answer, str):
                stub.add_client_error(method, answer, answer, 400)
            else:
                stub.add_response(method, answer)
        stub.activate()
        return client


async def test_co_skips_accounts_not_opted_in() -> None:
    aws = Session([("get_enrollment_status", fixture("get_enrollment_status_inactive"))])
    got = await cw_reader.co_recommendations(aws, REGION, [EC2, ASG, ECS, LAMBDA])  # type: ignore[arg-type]
    assert got.enrolment == "Inactive"
    assert got.skipped_not_opted_in == 1
    assert got.recommendations == ()
    # Enrolment first, and nothing else for an account that is not opted in.
    assert [name for name, _ in aws.calls] == ["GetEnrollmentStatus"]


async def test_co_enrolment_unknown_when_the_call_fails() -> None:
    aws = Session([("get_enrollment_status", "AccessDeniedException")])
    got = await cw_reader.co_recommendations(aws, REGION, [EC2])  # type: ignore[arg-type]
    assert (got.enrolment, got.skipped_not_opted_in, got.recommendations) == ("unknown", 0, ())
    assert got.unread == (EC2,)


async def test_co_reads_each_kind_with_its_arns() -> None:
    aws = Session(
        [
            ("get_enrollment_status", fixture("get_enrollment_status_active")),
            ("get_ec2_instance_recommendations", fixture("get_ec2_instance_recommendations")),
            ("get_ecs_service_recommendations", fixture("get_ecs_service_recommendations")),
        ]
    )
    got = await cw_reader.co_recommendations(aws, REGION, [LAMBDA, ECS, ASG, EC2])  # type: ignore[arg-type]
    assert got.enrolment == "Active" and got.skipped_not_opted_in == 0
    names = [name for name, _ in aws.calls]
    assert names == [
        "GetEnrollmentStatus",
        "GetEC2InstanceRecommendations",
        "GetECSServiceRecommendations",
    ]
    params = dict(aws.calls[1:])
    assert params["GetEC2InstanceRecommendations"]["instanceArns"] == [EC2]
    assert params["GetECSServiceRecommendations"]["serviceArns"] == [ECS]
    # Auto Scaling groups and Lambda functions are never asked for: the resource role lacks
    # their dependent actions. They count as not read.
    assert set(got.unread) == {ASG, LAMBDA}
    by = {r.arn: r for r in got.recommendations}
    assert by[EC2] == CoRecommendation(
        arn=EC2,
        kind="ec2",
        finding="Overprovisioned",
        reasons=("CPUOverprovisioned",),
        direction="down",
        lookback_days=14,
        cpu_max=31.5,
        memory_seen=False,
    )
    assert (by[ECS].direction, by[ECS].reasons) == ("down", ("MemoryOverprovisioned",))


def test_co_parses_the_kinds_not_yet_read() -> None:
    # Ready for when a template grants their dependent actions: the documented shapes parse.
    asg = fixture("get_auto_scaling_group_recommendations")["autoScalingGroupRecommendations"][0]
    got = cw_reader.co_item("asg", "autoScalingGroupArn", asg)
    assert (got.arn, got.direction, got.cpu_max, got.memory_seen) == (ASG, "up", 96.0, True)
    fn = fixture("get_lambda_function_recommendations")["lambdaFunctionRecommendations"][0]
    got = cw_reader.co_item("lambda", "functionArn", fn)
    # Above 1,792 MB Compute Optimizer gives no recommendation: outside its coverage.
    assert (got.arn, got.direction, got.reasons) == (LAMBDA, "unavailable", ("Inconclusive",))


async def test_co_opt_in_required_on_a_read_counts_as_not_opted_in() -> None:
    aws = Session(
        [
            ("get_enrollment_status", fixture("get_enrollment_status_active")),
            ("get_ec2_instance_recommendations", "OptInRequiredException"),
        ]
    )
    got = await cw_reader.co_recommendations(aws, REGION, [EC2])  # type: ignore[arg-type]
    assert (got.enrolment, got.skipped_not_opted_in, got.recommendations) == ("Inactive", 1, ())


async def test_co_a_failed_read_leaves_its_arns_unread() -> None:
    aws = Session(
        [
            ("get_enrollment_status", fixture("get_enrollment_status_active")),
            ("get_ec2_instance_recommendations", "ThrottlingException"),
            ("get_ecs_service_recommendations", fixture("get_ecs_service_recommendations")),
        ]
    )
    got = await cw_reader.co_recommendations(aws, REGION, [EC2, ECS])  # type: ignore[arg-type]
    assert got.unread == (EC2,)
    assert [r.arn for r in got.recommendations] == [ECS]


def test_co_resource_role_only() -> None:
    # Every Compute Optimizer call is a resource-role operation, and none is the map role's.
    resource = ROLE_OPERATIONS["resource"]
    for key, action in CO_OPERATIONS.items():
        assert resource[key] == action
        assert key not in OPERATION_ACTION and action not in MAP_ACTIONS
    for role in ("map", "billing", "ours"):
        assert not set(CO_OPERATIONS) & set(ROLE_OPERATIONS[role])  # type: ignore[index]
    # The guard refuses them on the map role before any request is built.
    client, _ = stubbed("compute-optimizer", REGION, role="map")
    with pytest.raises(AssertionError, match="not a map operation"):
        client.get_enrollment_status()


def test_co_actions_are_granted_by_the_resource_template() -> None:
    """``compute-optimizer:Get*`` in the resource statements of both templates covers every
    action used: no new IAM action (plan Task 38)."""
    from pathlib import Path

    root = Path(__file__).resolve().parents[3] / "infra" / "cloudformation"
    for name in ("resource-role.yaml", "cloudoptics-access.yaml"):
        assert "- compute-optimizer:Get*" in (root / name).read_text(encoding="utf-8")
    for action in CO_OPERATIONS.values():
        assert action.startswith("compute-optimizer:Get")


def test_co_reads_only_kinds_whose_dependent_actions_are_granted() -> None:
    """Both templates' resource roles grant the dependent actions of every kind read, and none
    of the kinds left out (plan Task 38: no new IAM action)."""
    from fnmatch import fnmatchcase

    from test_cloudformation import load as load_template

    for name in ("resource-role.yaml", "cloudoptics-access.yaml"):
        doc = load_template(name)
        granted: set[str] = set()
        for policy in doc["Resources"]["ResourceRole"]["Properties"]["Policies"]:
            for statement in policy["PolicyDocument"]["Statement"]:
                if statement["Effect"] == "Allow":
                    action = statement["Action"]
                    granted |= {action} if isinstance(action, str) else set(action)

        def allowed(action: str, granted: set[str] = granted) -> bool:
            return any(fnmatchcase(action, pattern) for pattern in granted)

        for kind, needs in DEPENDENT.items():
            readable = all(allowed(a) for a in needs)
            assert (kind in cw_reader.CO_READABLE) == readable, (name, kind)
        for action in CO_OPERATIONS.values():
            assert allowed(action), (name, action)


@pytest.mark.parametrize(
    ("code", "failure"),
    [
        # The resource role of a template before 2.0.4 has no compute-optimizer:Get*.
        ("AccessDeniedException", "access_denied"),
        ("ThrottlingException", "throttled"),
        ("InternalServerException", "read_failed"),
    ],
)
async def test_co_enrolment_failure_says_why(code: str, failure: str) -> None:
    """#180 review I4: a failed GetEnrollmentStatus carries its kind, so the fix text can say
    "update the stack" or "we try again next month"."""
    aws = Session([("get_enrollment_status", code)])
    got = await cw_reader.co_recommendations(aws, REGION, [EC2])  # type: ignore[arg-type]
    assert (got.enrolment, got.failure, got.unread) == ("unknown", failure, (EC2,))


class _NoClient:
    """An assumed session whose Compute Optimizer client can't be made (a BotoCoreError, as
    botocore raises for an unknown Region or a missing endpoint)."""

    def client(self, service: str, region: str = REGION) -> Any:
        from botocore.exceptions import NoRegionError

        raise NoRegionError()


async def test_co_client_error_is_a_read_failure_not_internal() -> None:
    """Judges follow-up D: a BotoCoreError while making the client is the account's
    ``read_failed``, like one from GetEnrollmentStatus, never an internal error."""
    got = await cw_reader.co_recommendations(_NoClient(), REGION, [EC2, ECS])  # type: ignore[arg-type]
    assert (got.enrolment, got.failure, got.unread) == ("unknown", "read_failed", (EC2, ECS))
