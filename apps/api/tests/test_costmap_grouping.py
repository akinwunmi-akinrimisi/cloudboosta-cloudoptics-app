"""Grouping (ADR-023 section 4; stage 2 Task 5): confirmed rules first, then signals 1-5.

Runs ``grouping.assign`` over the three fixture accounts the real collectors produced. Where a
test needs a different tag or a customer's group, it changes one field of a collected node
(``dataclasses.replace``) or passes a ``GroupState``, never a hand-made account.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import replace
from datetime import UTC, datetime

import pytest
from costmap_accounts import ACCOUNT, REGION, account
from hypothesis import given, settings
from hypothesis import strategies as st

from cloudoptics.costmap.graph import derive
from cloudoptics.costmap.grouping import (
    DEFAULT_SETTINGS,
    Assignment,
    GroupState,
    Settings,
    assign,
)
from cloudoptics.costmap.model import INFRA_KINDS, MapNodeRecord, node_id
from cloudoptics.costmap.rules import GroupRules, Match, StackKey, TagKey, seed_key

SNAP = "0193aaaa-0000-7000-8000-000000000003"
APP = f"arn:aws:servicecatalog:{REGION}:{ACCOUNT}:/applications/0abc1234567890def12345678a"
REASONS = [
    r"tag [^,=]+=[^,]*(, [^,=]+=.*)?",
    r"stack .+",
    r"myApplications .+",
    r"connected via load balancer .+",
    r"connected to .+",
    r"included by you",
    r"attached to .+",
    r"only this application uses it",
    r"used by \d+ applications",
    r"uses shared .+",
]


def run(
    nodes: Sequence[MapNodeRecord],
    groups: Sequence[GroupState] = (),
    cfg: Settings = DEFAULT_SETTINGS,
    coverage: dict | None = None,
) -> Assignment:
    g = derive(nodes, SNAP, coverage if coverage is not None else {"calls": {}})
    return assign(nodes, g, groups, cfg)


def fixture(name: str) -> tuple[list[MapNodeRecord], Assignment]:
    acct = account(name)
    nodes = list(acct.nodes)
    return nodes, run(nodes, coverage=acct.coverage)


def members(a: Assignment, key: str) -> dict[str, str]:
    """node_id -> reason for one group (role member)."""
    return {m.node_id: m.reason for m in a.members if m.group_key == key and m.role == "member"}


def names(nodes: Sequence[MapNodeRecord], ids: Sequence[str] | set[str]) -> set[str]:
    """Names of the given nodes, synthetic (asg) nodes included."""
    synthetic = derive(nodes, SNAP, {"calls": {}}).synthetic
    by_id = {n.node_id: n for n in [*nodes, *synthetic]}
    return {by_id[i].name or by_id[i].native_id for i in ids if i in by_id}


def suggestion(a: Assignment, key: str) -> tuple[str, str]:
    [s] = [s for s in a.suggestions if s.seed_key == key]
    return s.signal, s.name


def nid(native: str) -> str:
    return node_id(ACCOUNT, REGION, native)


def state(
    key: str,
    signal: str,
    match: Match,
    *,
    status: str = "confirmed",
    edited: bool = False,
    include: Sequence[str] = (),
    exclude: Sequence[str] = (),
    at: int = 1,
    gid: str | None = None,
) -> GroupState:
    return GroupState(
        id=gid or f"00000000-0000-7000-8000-{at:012d}",
        seed_key=key,
        signal=signal,
        status=status,
        edited=edited,
        rules=GroupRules(match=match, include=list(include), exclude=list(exclude)),
        confirmed_at=datetime(2026, 12, at, tzinfo=UTC) if status == "confirmed" else None,
        name="named by you",
    )


SHOP = "stack:111122223333:us-east-1:shop-prod"
SHOP_MATCH = Match(stack=StackKey(account_id=ACCOUNT, region=REGION, root_stack_name="shop-prod"))


# Signals over the fixture accounts ----------------------------------------------------------


def test_three_tier_one_stack_group_with_nested_rollup() -> None:
    nodes, a = fixture("three_tier")
    assert [s.seed_key for s in a.suggestions] == [SHOP]
    assert suggestion(a, SHOP) == ("stack", "shop-prod")
    got = members(a, SHOP)
    assert names(nodes, got) == {
        "shop-alb",
        "shop-web-tg",
        "shop-web-1",
        "shop-web-2",
        "shop-web-asg",
        "shop-db",
        "shop-prod-flowlogs",  # in the nested stack shop-prod-Network-ABC: rolled up (T3)
        "vol-0a3tweb0000000001",
        "vol-0a3tweb0000000002",
        # Network infrastructure only this application uses (Task 6), with the NATs' addresses.
        "shop-igw",
        "shop-nat-a",
        "shop-nat-b",
        "eipalloc-0a3tnata0000001",
        "eipalloc-0a3tnatb0000001",
    }
    assert got[nid("vol-0a3tweb0000000001")] == "attached to shop-web-1"
    assert got[next(i for i in got if i.endswith("shop-prod-flowlogs"))] == "stack shop-prod"
    # Network infrastructure is never claimed by a signal: only the shared step adds it.
    assert got[nid("nat-0a3t00000000000a")] == "only this application uses it"
    assert got[nid("igw-0a3t000000000001")] == "only this application uses it"
    assert not a.leftovers
    [rules] = [s.rules for s in a.suggestions]
    assert rules.match == SHOP_MATCH


def test_serverless_awsapplication_claims_first_then_tags() -> None:
    nodes, a = fixture("serverless")
    app_key, tag_key = f"awsApplication:{APP}", "tag:app=orders|env=prod"
    assert {s.seed_key for s in a.suggestions} == {app_key, tag_key}
    assert suggestion(a, app_key) == ("awsApplication", "orders")
    assert suggestion(a, tag_key) == ("tag", "orders (prod)")
    in_app = members(a, app_key)
    assert names(nodes, in_app) == {
        "orders-api",
        "orders-create",
        "orders-jobs",
        "orders",
        "orders-uploads",
    }
    assert set(in_app.values()) == {"myApplications orders"}
    tagged = members(a, tag_key)
    assert names(nodes, tagged) == {
        "orders-worker",
        "orders-indexer",
        "orders-jobs-dlq",
        "E2ORDERS00001",
        "orders-exports",
    }
    assert set(tagged.values()) == {"tag app=orders, env=prod"}
    # Untagged and unconnected to anything unclaimed: not in an application.
    left = set(a.leftovers[(ACCOUNT, REGION)])
    assert names(nodes, left) >= {"orders-replay", "orders-events"}


def test_awsapplication_matches_application_tag_value() -> None:
    nodes, a = fixture("serverless")
    uploads = next(n for n in nodes if n.name == "orders-uploads")
    assert uploads.tags["awsApplication"].startswith("arn:aws:resource-groups:")
    assert uploads.node_id in members(a, f"awsApplication:{APP}")
    # And the application ARN itself.
    api = next(n for n in nodes if n.name == "orders-api")
    assert api.tags["awsApplication"] == APP
    assert api.node_id in members(a, f"awsApplication:{APP}")


def test_cloudoptics_and_cdk_stacks_excluded() -> None:
    nodes, a = fixture("messy")
    assert not [s for s in a.suggestions if s.signal == "stack"]
    stacked = {n.node_id for n in nodes if n.cfn_stack}
    assert names(nodes, stacked) == {
        f"cdk-hnb659fds-assets-{ACCOUNT}-{REGION}",
        "ops-pager",
        "baseline-alerts",
    }
    left = set(a.leftovers[(ACCOUNT, REGION)])
    assert stacked <= left


def test_tag_keys_follow_workspace_order() -> None:
    nodes, _ = fixture("serverless")
    worker = next(n for n in nodes if n.name == "orders-worker")
    changed = [
        replace(n, tags={**n.tags, "service": "checkout", "stage": "beta"}) if n is worker else n
        for n in nodes
    ]
    default = run(changed)
    # Default order: app before service, env before stage.
    assert worker.node_id in members(default, "tag:app=orders|env=prod")
    own = Settings(app_tag_keys=("service", "app"), env_tag_keys=("stage", "env"))
    mine = run(changed, cfg=own)
    assert suggestion(mine, "tag:service=checkout|stage=beta") == ("tag", "checkout (beta)")
    assert members(mine, "tag:service=checkout|stage=beta") == {
        worker.node_id: "tag service=checkout, stage=beta"
    }


def test_shop_prod_and_shop_dev_are_separate() -> None:
    nodes, _ = fixture("serverless")
    exports = next(n for n in nodes if n.name == "orders-exports")
    changed = [replace(n, tags={**n.tags, "env": "dev"}) if n is exports else n for n in nodes]
    a = run(changed)
    assert suggestion(a, "tag:app=orders|env=dev") == ("tag", "orders (dev)")
    assert set(members(a, "tag:app=orders|env=dev")) == {exports.node_id}
    assert exports.node_id not in members(a, "tag:app=orders|env=prod")
    # No env tag at all: just the app.
    bare = [replace(n, tags={"app": "orders"}) if n is exports else n for n in nodes]
    assert suggestion(run(bare), "tag:app=orders") == ("tag", "orders")


def test_messy_components_from_alb_and_sg_links() -> None:
    nodes, a = fixture("messy")
    web_alb = next(n for n in nodes if n.name == "web-alb").node_id
    admin_alb = next(n for n in nodes if n.name == "admin-alb").node_id
    web = members(a, f"component:{web_alb}")
    assert suggestion(a, f"component:{web_alb}") == ("component", "web")
    assert names(nodes, web) == {
        "web-alb",
        "web-tg",
        "web-1",
        "web-2",
        "vol-0c0mweb00000001",
        "vol-0c0mweb00000002",
        "shop-db",  # inferred: the web group may reach it on 3306
        "sessions",  # inferred: the web group may reach it on all ports
        "igw-0c0m000000000001",  # only the web ALB sits in a public subnet (Task 6)
    }
    assert {r for n, r in web.items() if "igw-" not in n} == {"connected via load balancer web-alb"}
    admin = members(a, f"component:{admin_alb}")
    assert suggestion(a, f"component:{admin_alb}") == ("component", "admin-alb")
    assert names(nodes, admin) == {"admin-alb", "admin-tg", "hooks-tg", "admin-api", "admin-hook"}
    # Clusters join their members; a group with no load balancer is named after its seed.
    analytics = [s for s in a.suggestions if s.signal == "component" and "EKS" in s.name]
    assert [s.name for s in analytics] == ["EKS cluster analytics"]
    assert names(nodes, members(a, analytics[0].seed_key)) == {
        "analytics",
        "ng-1",
        "reports-1",
        "reports-cluster",
    }


def test_vpc_infra_never_merges_components() -> None:
    nodes, a = fixture("messy")
    infra = {n.node_id for n in nodes if n.kind in INFRA_KINDS}
    signalled = {
        m.node_id
        for m in a.members
        if m.reason.startswith(("connected", "stack", "tag", "myApplications"))
    }
    assert infra and not infra & signalled
    components = [s for s in a.suggestions if s.signal == "component"]
    assert len(components) == 5  # web, admin, analytics, the dev box, the batch worker
    owners: dict[str, str] = {}
    for m in a.members:
        if m.role == "member":  # one owner each; shared_use rows are extra
            assert owners.setdefault(m.node_id, m.group_key) == m.group_key


def test_singletons_are_leftovers() -> None:
    nodes, a = fixture("messy")
    left = set(a.leftovers[(ACCOUNT, REGION)])
    assert names(nodes, left) >= {"messy-backups", "ops-pager", "baseline-alerts"}
    by_id = {n.node_id: n for n in nodes}
    assert all(by_id[i].kind in ("s3_bucket", "sns_topic") for i in left)
    assert left.isdisjoint({m.node_id for m in a.members})


# Customer decisions -------------------------------------------------------------------------


def test_confirmed_rules_claim_before_signals() -> None:
    nodes, _ = fixture("serverless")
    # A confirmed tag group outranks the unconfirmed myApplications suggestion.
    tag = Match(tag=TagKey(app_key="app", app="orders", env_key="env", env="prod"))
    confirmed = state("tag:app=orders|env=prod", "tag", tag, gid="g-tag")
    a = run(nodes, [confirmed])
    got = members(a, "g-tag")
    api = next(n for n in nodes if n.name == "orders-api").node_id
    assert api in got and got[api] == "tag app=orders, env=prod"
    # Every awsApplication-tagged resource carries app=orders too: nothing is left for it.
    assert not [s for s in a.suggestions if s.signal == "awsApplication"]
    assert not [s for s in a.suggestions if s.seed_key == "tag:app=orders|env=prod"]


def test_include_and_exclude_apply() -> None:
    nodes, _ = fixture("three_tier")
    bucket = next(n for n in nodes if n.name == "shop-prod-flowlogs").node_id
    eip = nid("eipalloc-0a3tnata0000001")
    confirmed = state(SHOP, "stack", SHOP_MATCH, include=[eip], exclude=[bucket], gid="g-shop")
    a = run(nodes, [confirmed])
    got = members(a, "g-shop")
    assert got[eip] == "included by you"
    assert bucket not in got
    # The excluded bucket is not suggested again under the same stack; it is left over.
    assert not [s for s in a.suggestions if s.seed_key == SHOP]
    assert bucket in a.leftovers[(ACCOUNT, REGION)]


def test_edited_suggestion_rules_hold() -> None:
    nodes, _ = fixture("three_tier")
    db = next(n for n in nodes if n.name == "shop-db").node_id
    edited = state(SHOP, "stack", SHOP_MATCH, status="suggested", edited=True, exclude=[db])
    a = run(nodes, [edited])
    assert db not in members(a, edited.id)
    assert members(a, edited.id)
    # The build gets no new suggestion for it, so it cannot overwrite the edit.
    assert not [s for s in a.suggestions if s.seed_key == SHOP]


def test_unedited_suggestion_is_reused_by_id() -> None:
    nodes, _ = fixture("three_tier")
    old = state(SHOP, "stack", SHOP_MATCH, status="suggested", gid="g-old")
    a = run(nodes, [old])
    assert members(a, "g-old")
    assert not members(a, SHOP)
    assert suggestion(a, SHOP) == ("stack", "shop-prod")  # the build refreshes its name


def test_rejected_seed_not_resuggested_and_nodes_fall_through() -> None:
    nodes, _ = fixture("three_tier")
    rejected = state(SHOP, "stack", SHOP_MATCH, status="rejected", gid="g-no")
    a = run(nodes, [rejected])
    assert not [s for s in a.suggestions if s.seed_key == SHOP]
    assert not members(a, "g-no")
    # The stack's resources are claimed by their tag instead.
    tagged = members(a, "tag:app=shop|env=prod")
    assert names(nodes, tagged) >= {"shop-alb", "shop-web-1", "shop-db", "shop-web-asg"}
    # The untagged flow-log bucket falls through to "not in an application".
    bucket = next(n for n in nodes if n.name == "shop-prod-flowlogs").node_id
    assert bucket in a.leftovers[(ACCOUNT, REGION)]


def test_node_matched_by_two_confirmed_groups_is_deterministic() -> None:
    nodes, _ = fixture("three_tier")
    db = next(n for n in nodes if n.name == "shop-db").node_id
    tag = Match(tag=TagKey(app_key="app", app="shop", env_key="env", env="prod"))
    stack_group = state(SHOP, "stack", SHOP_MATCH, at=5, gid="g-stack")
    tag_group = state("tag:app=shop|env=prod", "tag", tag, at=1, gid="g-tag")
    manual = state(f"manual:{'0' * 8}", "manual", Match(), include=[db], at=9, gid="g-manual")
    for order in ([stack_group, tag_group, manual], [manual, tag_group, stack_group]):
        a = run(nodes, order)
        # An explicit include wins, then signal priority (stack before tag).
        assert db in members(a, "g-manual")
        assert db not in members(a, "g-stack")
        assert a.also_matches[db] == ("g-stack", "g-tag")
        alb = next(n for n in nodes if n.name == "shop-alb").node_id
        assert alb in members(a, "g-stack")
        assert a.also_matches[alb] == ("g-tag",)


def test_confirmed_component_rule_follows_its_seed() -> None:
    nodes, first = fixture("messy")
    web_alb = next(n for n in nodes if n.name == "web-alb").node_id
    match = Match(component_seed=web_alb)
    key = seed_key("component", match)
    a = run(
        nodes, [state(key, "component", match, gid="g-web")], coverage=account("messy").coverage
    )
    assert members(a, "g-web") == members(first, key)
    assert set(members(a, "g-web").values()) == {
        "connected via load balancer web-alb",
        "only this application uses it",  # the internet gateway (Task 6)
    }


def test_reasons_use_fixed_templates_only() -> None:
    for name in ("three_tier", "serverless", "messy"):
        _, a = fixture(name)
        for m in a.members:
            assert any(re.fullmatch(p, m.reason) for p in REASONS), m.reason
            assert "arn:" not in m.reason and len(m.reason) <= 200


def test_suggestion_names_fit() -> None:
    nodes, _ = fixture("serverless")
    long = "x" * 300
    changed = [replace(n, tags={"app": long}) if n.name == "orders-exports" else n for n in nodes]
    a = run(changed)
    assert all(1 <= len(s.name) <= 80 for s in a.suggestions)


@pytest.mark.parametrize("name", ["three_tier", "serverless", "messy"])
def test_assign_is_deterministic_under_shuffle(name: str) -> None:
    acct = account(name)
    graph = derive(acct.nodes, SNAP, acct.coverage)
    groups = [state(SHOP, "stack", SHOP_MATCH, status="rejected", gid="g-no")]
    expected = assign(acct.nodes, graph, groups, DEFAULT_SETTINGS)

    @settings(max_examples=30, deadline=None, derandomize=True)
    @given(st.permutations(acct.nodes))
    def check(nodes: list[MapNodeRecord]) -> None:
        assert assign(nodes, derive(nodes, SNAP, acct.coverage), groups, DEFAULT_SETTINGS) == (
            expected
        )

    check()


def test_grouping_makes_no_aws_calls(monkeypatch: pytest.MonkeyPatch) -> None:
    import boto3
    import boto3.session

    def refuse(*_: object, **__: object) -> None:
        raise AssertionError("grouping built a boto3 client")

    monkeypatch.setattr(boto3, "client", refuse)
    monkeypatch.setattr(boto3.session.Session, "client", refuse)
    for name in ("three_tier", "serverless", "messy"):
        fixture(name)
