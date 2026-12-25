# ruff: noqa: N803, N818  (the fake mirrors boto3's keyword names)
"""infra/aws/bootstrap.py: IAM objects are created in an order AWS accepts."""

import importlib.util
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from botocore.exceptions import ClientError

BOOTSTRAP = Path(__file__).resolve().parents[3] / "infra" / "aws" / "bootstrap.py"
spec = importlib.util.spec_from_file_location("bootstrap", BOOTSTRAP)
assert spec and spec.loader
bootstrap = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bootstrap)


class NoSuchEntity(Exception):
    pass


def malformed(message: str) -> ClientError:
    return ClientError({"Error": {"Code": "MalformedPolicyDocument", "Message": message}}, "op")


class FakeIAM:
    """Rejects a trust policy naming a user that does not exist (or is not visible yet)."""

    exceptions = type("E", (), {"NoSuchEntityException": NoSuchEntity})

    def __init__(self, invisible_for: int = 0) -> None:
        self.users: set[str] = set()
        self.roles: dict[str, str] = {}
        self.keys: list[dict[str, Any]] = []
        self.invisible_for = invisible_for

    def _check_principal(self, trust: str) -> None:
        if f"user/{bootstrap.USER}" in trust:
            if bootstrap.USER not in self.users:
                raise malformed("Invalid principal in policy")
            if self.invisible_for:
                self.invisible_for -= 1
                raise malformed("Invalid principal in policy")

    def get_user(self, UserName: str) -> None:
        if UserName not in self.users:
            raise NoSuchEntity

    def create_user(self, UserName: str, Tags: Any) -> None:
        self.users.add(UserName)

    def get_role(self, RoleName: str) -> dict[str, Any]:
        if RoleName not in self.roles:
            raise NoSuchEntity
        return {"Role": {"Arn": self.roles[RoleName]}}

    def create_role(self, RoleName: str, AssumeRolePolicyDocument: str, **_: Any) -> Any:
        self._check_principal(AssumeRolePolicyDocument)
        self.roles[RoleName] = f"arn:aws:iam::1:role/{RoleName}"
        return {"Role": {"Arn": self.roles[RoleName]}}

    def update_assume_role_policy(self, RoleName: str, PolicyDocument: str) -> None:
        self._check_principal(PolicyDocument)

    def put_role_policy(self, **_: Any) -> None: ...

    def put_user_policy(self, **_: Any) -> None: ...

    def list_access_keys(self, UserName: str) -> dict[str, Any]:
        return {"AccessKeyMetadata": list(self.keys)}

    def delete_access_key(self, UserName: str, AccessKeyId: str) -> None:
        self.keys = [k for k in self.keys if k["AccessKeyId"] != AccessKeyId]

    def create_access_key(self, UserName: str) -> dict[str, Any]:
        n = len(self.keys) + 1
        self.keys.append({"AccessKeyId": f"AKIA{n}", "CreateDate": datetime.now(UTC)})
        return {"AccessKey": {"AccessKeyId": f"AKIA{n}", "SecretAccessKey": "s"}}


def run(iam: FakeIAM) -> tuple[str, dict[str, str]]:
    bootstrap.ensure_user(iam)
    arn = bootstrap.ensure_role(iam, "1")
    return arn, bootstrap.rotate_user_key(iam, "1")


def test_first_run_creates_user_before_the_role_that_trusts_it() -> None:
    iam = FakeIAM()
    arn, key = run(iam)
    assert arn.endswith("role/CloudopticsBroker")
    assert key["id"] == "AKIA1"


def test_waits_for_a_new_user_to_become_a_valid_principal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(bootstrap.time, "sleep", lambda _: None)
    arn, _ = run(FakeIAM(invisible_for=3))
    assert arn.endswith("role/CloudopticsBroker")


def test_rerun_keeps_a_single_fresh_key() -> None:
    iam = FakeIAM()
    run(iam)
    _, key = run(iam)
    assert [k["AccessKeyId"] for k in iam.keys] == [key["id"]]


class FakeS3:
    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}

    def put_object(self, Bucket: str, Key: str, Body: bytes, **_: Any) -> None:
        self.objects[Key] = Body


def test_bootstrap_uploads_the_published_template_copies() -> None:
    """Review N1 of #164: a bootstrap rerun before owner action O1 (to rotate the broker key, or
    reapply the bucket policy) must not publish a merged but unpublished template. Where
    infra/cloudformation/published has a copy, that copy is uploaded, as the site serves."""
    s3 = FakeS3()
    urls = bootstrap.upload_templates(s3, "cloudoptics-public-111122223333")
    published = bootstrap.TEMPLATES / "published"
    for name in ("cloudoptics-access.yaml", "resource-role.yaml", "resource-stackset.yaml"):
        assert (published / name).exists(), name
        body = s3.objects[f"{bootstrap.TEMPLATE_PREFIX}/{name}"]
        assert body == (published / name).read_bytes(), name
        assert name in urls
    # Templates without a published copy are uploaded from infra/cloudformation as before.
    billing = s3.objects[f"{bootstrap.TEMPLATE_PREFIX}/billing-role.yaml"]
    assert billing == (bootstrap.TEMPLATES / "billing-role.yaml").read_bytes()


# --- The broker may assume every customer role the app assumes -------------------------------
#
# A cross-account AssumeRole is allowed only when both sides allow it: the customer role's trust
# policy and the broker's own identity policy (AWS IAM, "Cross-account policy evaluation logic").
# The broker's policy is ``broker_permissions()``; the role names come from the code that builds
# the ARNs the app assumes (``connectors.aws``), never from a copied list.

#: A customer account ID for the checks (any 12 digits).
ACCOUNT = "111122223333"


def _iam_resource_match(pattern: str, arn: str) -> bool:
    """IAM's Resource match for these ARNs: ``*`` and ``?`` within each colon-separated segment
    (IAM JSON policy elements: Resource, "Using wildcards in resource ARNs"); names are matched
    case-sensitively."""
    import fnmatch

    want, got = pattern.split(":", 5), arn.split(":", 5)
    return len(want) == len(got) == 6 and all(
        fnmatch.fnmatchcase(g, w) for w, g in zip(want, got, strict=True)
    )


def _broker_allows_assume(arn: str) -> bool:
    for statement in bootstrap.broker_permissions()["Statement"]:
        actions = statement["Action"]
        actions = [actions] if isinstance(actions, str) else actions
        resources = statement["Resource"]
        resources = [resources] if isinstance(resources, str) else resources
        if (
            statement["Effect"] == "Allow"
            and "sts:AssumeRole" in actions
            and any(_iam_resource_match(r, arn) for r in resources)
        ):
            return True
    return False


def _role_arn_builders() -> dict[str, Callable[..., str]]:
    """Every function in ``connectors/aws.py`` that builds a role ARN, found in the module's
    source (each function with a ``:role/`` string), so a new builder is checked without a
    change here. A ``:role/`` string outside a function fails the test."""
    import ast
    import inspect

    from cloudoptics.connectors import aws

    builders, outside = {}, []
    for stmt in ast.parse(inspect.getsource(aws)).body:
        if not any(
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and ":role/" in node.value
            for node in ast.walk(stmt)
        ):
            continue
        if isinstance(stmt, ast.FunctionDef):
            builders[stmt.name] = getattr(aws, stmt.name)
        else:
            outside.append(stmt.lineno)
    assert outside == [], "a role ARN built outside a function in connectors/aws.py"
    return builders


def _assumed_role_arns() -> set[str]:
    """Every customer role ARN the app builds: each builder in ``connectors/aws.py``, for each
    stack it takes (the single stack and the older ones). Today these are the billing and
    resource roles of each stack and the optional map role, which the cost map's discovery,
    scaling reads and access check assume (costmap/discovery.py, costmap/scaling.py,
    connectors/service.py)."""
    import inspect

    from cloudoptics.connectors import aws

    stacks = (None, aws.ACCESS_STACK_NAME, *aws.LEGACY_STACK_NAMES)
    builders = _role_arn_builders()
    assert {"billing_role_arn", "map_role_arn", "resource_role_arn"} <= set(builders)
    arns: set[str] = set()
    for build in builders.values():
        if len(inspect.signature(build).parameters) == 1:
            arns.add(build(ACCOUNT))
        else:
            arns |= {build(ACCOUNT, stack) for stack in stacks}
    return arns


#: Roles the broker must not assume: another name, and names under our prefix that a widened
#: Resource (``role/Cloudoptics*``) would allow. The test adds each customer role's name with a
#: suffix, which a ``role/<name>*`` Resource would allow.
NOT_OURS = ("SomeOtherRole", "CloudopticsAdmin", "CloudopticsBroker")


def test_broker_policy_lists_every_customer_role_the_app_assumes() -> None:
    from cloudoptics.connectors import aws

    names = {v for k, v in vars(aws).items() if k.endswith("_ROLE_NAME") and isinstance(v, str)}
    assert aws.MAP_ROLE_NAME in names and len(names) >= 3
    # The ARNs the app assumes use exactly these names, and nothing else.
    arns = _assumed_role_arns()
    assert {arn.rsplit("/", 1)[1] for arn in arns} == names
    assert names - set(bootstrap.CUSTOMER_ROLES) == set()
    assert [arn for arn in sorted(arns) if not _broker_allows_assume(arn)] == []
    # The match is exact: a role the app never assumes is refused.
    others = [*NOT_OURS, *(f"{name}Admin" for name in sorted(names))]
    allowed = [n for n in others if _broker_allows_assume(f"arn:aws:iam::{ACCOUNT}:role/{n}")]
    assert allowed == []


def test_customer_role_arns_are_built_in_one_place() -> None:
    """Only ``connectors/aws.py`` builds a customer role ARN, so the test above sees them all.
    ``platform/settings.py`` names the broker role in our own account; ``perf/seed.py`` writes
    made-up connections for load tests, which never reach AWS."""
    src = Path(__file__).resolve().parents[1] / "src" / "cloudoptics"
    builders = sorted(
        path.relative_to(src).as_posix()
        for path in src.rglob("*.py")
        if ":role/" in path.read_text(encoding="utf-8")
    )
    assert builders == ["connectors/aws.py", "perf/seed.py", "platform/settings.py"]
