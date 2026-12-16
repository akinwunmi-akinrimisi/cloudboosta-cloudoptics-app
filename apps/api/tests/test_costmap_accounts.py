"""Stage 2 nodes: the kind sets, tag-only Lambda and CloudFront nodes, and the three fixture
accounts of ADR-023 section 12 run through the real collectors (``costmap_accounts``)."""

from __future__ import annotations

from collections import Counter

import pytest
from costmap_accounts import ACCOUNT, NAMES, REGION, account, fixture_files

from cloudoptics.costmap import discovery
from cloudoptics.costmap.model import (
    INFRA_KINDS,
    KINDS,
    MEMBER_KINDS,
    STRUCTURAL_KINDS,
    function_arn,
)

FN = f"arn:aws:lambda:{REGION}:{ACCOUNT}:function:"


def test_kind_sets_partition_kinds() -> None:
    sets = (MEMBER_KINDS, INFRA_KINDS, STRUCTURAL_KINDS)
    assert frozenset().union(*sets) == KINDS
    assert sum(len(s) for s in sets) == len(KINDS)
    assert "asg" in KINDS and "asg" in MEMBER_KINDS
    assert {"nat_gateway", "igw", "vpce_interface"} <= INFRA_KINDS
    assert {"eni", "subnet", "cfn_stack", "aws_application"} <= STRUCTURAL_KINDS


def test_tagged_lambda_becomes_a_node_without_lambda_calls() -> None:
    acct = account("serverless")
    node = acct.named("lambda", "orders-create")
    assert node.native_id == node.arn == f"{FN}orders-create"
    assert node.node_id == f"{ACCOUNT}:{REGION}:{FN}orders-create"
    assert (node.region, node.account_id) == (REGION, ACCOUNT)
    assert node.attrs == {"seenVia": "tagging"}
    assert node.tags["app"] == "orders"
    # The only Lambda operation made is the event source list (Q2 = no; the allow-list guard
    # of costmap_stub fails any other call).
    assert {op for service, op in acct.calls if service == "lambda"} == {"ListEventSourceMappings"}


def test_qualified_function_arn_is_normalised() -> None:
    assert function_arn(f"{FN}orders-worker:live") == f"{FN}orders-worker"
    assert function_arn(f"{FN}orders-worker:7") == f"{FN}orders-worker"
    assert function_arn(f"{FN}orders-worker") == f"{FN}orders-worker"
    other = f"arn:aws:sqs:{REGION}:{ACCOUNT}:orders:jobs"
    assert function_arn(other) == other
    # The event source mapping names the alias; tagging names the function: one node.
    acct = account("serverless")
    [worker] = [n for n in acct.by_kind("lambda") if n.name == "orders-worker"]
    assert worker.native_id == f"{FN}orders-worker"
    assert worker.attrs == {"seenVia": "tagging"}
    assert worker.tags == {"app": "orders", "env": "prod"}


def test_esm_and_target_health_functions_become_nodes() -> None:
    replay = account("serverless").named("lambda", "orders-replay")
    assert replay.attrs == {"seenVia": "event_source_mapping"}
    assert replay.tags == {}
    hook = account("messy").named("lambda", "admin-hook")
    assert hook.attrs == {"seenVia": "target_group"}
    assert hook.native_id == f"{FN}admin-hook"


def test_cloudfront_from_tagging_is_global() -> None:
    [cf] = account("serverless").by_kind("cloudfront")
    arn = f"arn:aws:cloudfront::{ACCOUNT}:distribution/E2ORDERS00001"
    assert (cf.arn, cf.native_id, cf.name) == (arn, arn, "E2ORDERS00001")
    assert cf.region is None
    assert cf.node_id == f"{ACCOUNT}:global:{arn}"
    assert cf.attrs == {"seenVia": "tagging"}
    assert cf.tags == {"app": "orders", "env": "prod"}


def test_other_tag_only_arns_are_not_nodes() -> None:
    for name in NAMES:
        acct = account(name)
        arns = {n.arn for n in acct.nodes} | {n.native_id for n in acct.nodes}
        assert not any(":logs:" in a or ":events:" in a for a in arns if a)


def test_tag_only_lambda_gets_its_stack_by_function_name() -> None:
    # ListStackResources gives a function's name as its physical id, keyed by Region.
    from cloudoptics.costmap.collectors.account import AccountCollected

    whole = AccountCollected()
    whole.tags_by_arn[f"{FN}orders-create"] = {"app": "orders"}
    whole.stack_of[(REGION, "orders-create")] = "orders-stack"
    run = discovery.Run()
    discovery._merge_account(run, whole, [])
    [node] = run.nodes
    assert (node.kind, node.cfn_stack) == ("lambda", "orders-stack")


EXPECTED: dict[str, dict[str, int]] = {
    "three_tier": {
        "alb": 1,
        "az": 2,
        "cfn_stack": 2,
        "db_subnet_group": 1,
        "ebs_volume": 2,
        "ec2_instance": 2,
        "elastic_ip": 2,
        "eni": 4,
        "igw": 1,
        "listener": 1,
        "listener_rule": 1,
        "nat_gateway": 2,
        "rds_instance": 1,
        "route_table": 4,
        "s3_bucket": 1,
        "security_group": 3,
        "subnet": 4,
        "target_group": 1,
        "vpc": 1,
    },
    "serverless": {
        "apigw_rest": 1,
        "aws_application": 1,
        "cloudfront": 1,
        "dynamodb_table": 1,
        "event_source_mapping": 3,
        "lambda": 4,
        "s3_bucket": 2,
        "sns_topic": 1,
        "sqs_queue": 2,
    },
    "messy": {
        "alb": 2,
        "az": 3,
        "cfn_stack": 3,
        "ebs_volume": 4,
        "ec2_instance": 4,
        "ecs_service": 1,
        "eigw": 1,
        "eks_cluster": 1,
        "eks_nodegroup": 1,
        "elastic_ip": 2,
        "elasticache": 1,
        "eni": 7,
        "igw": 1,
        "lambda": 1,
        "listener": 2,
        "listener_rule": 3,
        "nat_gateway": 1,
        "rds_cluster": 1,
        "rds_instance": 2,
        "route_table": 6,
        "s3_bucket": 2,
        "security_group": 7,
        "sns_topic": 2,
        "subnet": 8,
        "target_group": 3,
        "tgw_attachment": 1,
        "vpc": 2,
        "vpc_peering": 1,
        "vpce_gateway": 1,
        "vpce_interface": 1,
    },
}


@pytest.mark.parametrize("name", NAMES)
def test_fixture_accounts_load(name: str) -> None:
    acct = account(name)
    assert dict(sorted(Counter(n.kind for n in acct.nodes).items())) == EXPECTED[name]
    assert len({n.node_id for n in acct.nodes}) == len(acct.nodes)
    # Every call the collectors made answered "ok": the fixtures are complete and valid.
    failing = {
        action: verdicts
        for action, verdicts in acct.coverage["calls"].items()
        if set(verdicts.values()) - {"ok"}
    }
    assert failing == {}
    assert discovery.COLLECTOR_VERSION == "s3.0"


def test_fixture_files_are_cited_in_the_readme() -> None:
    readme = (fixture_files()[0].parents[2] / "README.md").read_text(encoding="utf-8")
    for path in fixture_files():
        assert path.name in readme, path.name
