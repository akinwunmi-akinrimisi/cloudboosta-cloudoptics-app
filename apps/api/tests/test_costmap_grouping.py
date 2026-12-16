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
        "orders-replay",
    }
    assert set(tagged.values()) == {
        "tag app=orders, env=prod",
        "connected to Queue orders-jobs-dlq",
    }
    # Untagged, but its event source is the orders dead-letter queue: it joins that group.
    replay = next(n for n in nodes if n.name == "orders-replay").node_id
    assert members(a, tag_key)[replay] == "connected to Queue orders-jobs-dlq"
    # Untagged and connected to nothing: not in an application.
    left = set(a.leftovers[(ACCOUNT, REGION)])
    assert names(nodes, left) == {"orders-events"}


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
    assert names(nodes, members(a, analytics[0].seed_key)) == {"analytics", "ng-1"}
    # The database cluster is reached only through its own group's self-reference on 443
    # (low confidence): it is its own component, never part of the EKS one.
    reports = [s for s in a.suggestions if s.name == "Database cluster reports-cluster"]
    assert names(nodes, members(a, reports[0].seed_key)) == {"reports-1", "reports-cluster"}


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
    # web, admin, analytics, the reports database, the dev box, the batch worker
    assert len(components) == 6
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


# Components are structural; data stores join only one (review of PR 145, findings 1 and 3) -


DEFAULT_SG = "sg-0c0mdefault00001"


def default_sg(nodes: Sequence[MapNodeRecord]) -> list[MapNodeRecord]:
    """The messy account with the web instances, the admin service and shop-db all in the VPC's
    default security group, whose only rule admits itself on all traffic (the AWS default)."""
    db_sg = next(n for n in nodes if n.native_id == "sg-0c0mdb0000000001")
    rule = {"IsEgress": False, "IpProtocol": "-1", "ReferencedGroupId": DEFAULT_SG}
    group = replace(
        db_sg,
        node_id=nid(DEFAULT_SG),
        native_id=DEFAULT_SG,
        arn=db_sg.arn.replace("sg-0c0mdb0000000001", DEFAULT_SG) if db_sg.arn else None,
        attrs={"GroupName": "default", "Rules": [rule]},
    )
    out: list[MapNodeRecord] = []
    for n in nodes:
        if n.name in ("web-1", "web-2"):
            n = replace(n, attrs={**n.attrs, "SecurityGroupIds": [DEFAULT_SG]})
        elif n.name == "admin-api":
            net = {
                "awsvpcConfiguration": {
                    **n.attrs["networkConfiguration"]["awsvpcConfiguration"],
                    "securityGroups": [DEFAULT_SG],
                }
            }
            n = replace(n, attrs={**n.attrs, "networkConfiguration": net})
        elif n.name == "shop-db":
            n = replace(n, attrs={**n.attrs, "VpcSecurityGroupIds": [DEFAULT_SG]})
        out.append(n)
    return [*out, group]


def test_default_sg_two_albs_are_two_groups_and_a_shared_db() -> None:
    acct = account("messy")
    nodes = default_sg(list(acct.nodes))
    a = run(nodes, coverage=acct.coverage)
    web_alb = next(n for n in nodes if n.name == "web-alb").node_id
    admin_alb = next(n for n in nodes if n.name == "admin-alb").node_id
    web = members(a, f"component:{web_alb}")
    admin = members(a, f"component:{admin_alb}")
    assert names(nodes, web) >= {"web-alb", "web-1", "web-2"}
    assert names(nodes, admin) >= {"admin-alb", "admin-api"}
    assert not set(web) & set(admin)
    db = next(n for n in nodes if n.name == "shop-db").node_id
    rows = [m for m in a.members if m.node_id == db]
    # Both reach it only through the default group admitting itself (re-review E, final
    # review 2): each records a low-confidence shared use, and the database is not moved to
    # a shared group on that evidence alone.
    assert {m.role for m in rows} == {"shared_use"}
    assert {m.group_key for m in rows} == {f"component:{web_alb}", f"component:{admin_alb}"}
    assert {m.confidence for m in rows} == {"low"}
    assert all(m.reason.endswith("(self-reference only)") for m in rows)
    assert db in a.leftovers[(ACCOUNT, REGION)]


def test_database_stays_with_its_one_medium_user_and_low_users_get_a_row() -> None:
    """Final review 2: app A reaches the database through its own security group (medium);
    app B only through the default group (low). It stays in A; B gets a low shared use."""
    acct = account("messy")
    nodes = default_sg(list(acct.nodes))
    nodes = [  # web keeps its own group (the db rule admits it); shop-db is in both groups
        replace(n, attrs={**n.attrs, "SecurityGroupIds": ["sg-0c0mweb000000001"]})
        if n.name in ("web-1", "web-2")
        else replace(
            n, attrs={**n.attrs, "VpcSecurityGroupIds": ["sg-0c0mdb0000000001", DEFAULT_SG]}
        )
        if n.name == "shop-db"
        else n
        for n in nodes
    ]
    a = run(nodes, coverage=acct.coverage)
    web_alb = next(n for n in nodes if n.name == "web-alb").node_id
    admin_alb = next(n for n in nodes if n.name == "admin-alb").node_id
    db = next(n for n in nodes if n.name == "shop-db").node_id
    rows = {(m.group_key, m.role): m for m in a.members if m.node_id == db}
    assert set(rows) == {
        (f"component:{web_alb}", "member"),
        (f"component:{admin_alb}", "shared_use"),
    }
    assert rows[(f"component:{admin_alb}", "shared_use")].confidence == "low"
    assert not [s for s in a.suggestions if s.signal == "shared" and db in str(s)]


def test_store_owner_shared_use_carries_the_inferred_confidence() -> None:
    """Final review 3: the database sits in its stack, but only another application's
    instances reach it (medium). It is shared; the stack's row is medium, not empty."""
    acct = account("three_tier")
    nodes = [
        replace(n, cfn_stack=None, tags={"app": "checkout", "Name": n.name or ""})
        if n.kind == "ec2_instance"
        else n
        for n in acct.nodes
    ]
    a = run(nodes, coverage=acct.coverage)
    db = next(n for n in nodes if n.name == "shop-db").node_id
    uses = {
        m.group_key: m.confidence for m in a.members if m.node_id == db and m.role == "shared_use"
    }
    assert uses == {SHOP: "medium", "tag:app=checkout": "medium"}


def test_low_confidence_and_self_references_never_join_components() -> None:
    nodes, a = fixture("messy")
    # analytics reaches reports-1 only on a non-default port (low): the database cluster is
    # its own component, not part of the EKS one.
    analytics = [s for s in a.suggestions if s.signal == "component" and "EKS" in s.name]
    assert names(nodes, members(a, analytics[0].seed_key)) == {"analytics", "ng-1"}
    reports = next(n for n in nodes if n.name == "reports-cluster").node_id
    owner = next(m.group_key for m in a.members if m.node_id == reports and m.role == "member")
    assert owner not in (analytics[0].seed_key,)
    # The self-referencing rule on the default group gives a uses edge that says so.
    acct = account("messy")
    g = derive(default_sg(list(acct.nodes)), SNAP, acct.coverage)
    selfref = [e for e in g.edges if e.kind == "uses" and "self-reference" in e.evidence]
    assert any(DEFAULT_SG in e.evidence for e in selfref)
    assert all(e.evidence.startswith("inferred:sg-self-reference(") for e in selfref)


def extra_lb(
    nodes: Sequence[MapNodeRecord], name: str, kind: str, target_type: str, targets: list[str]
) -> list[MapNodeRecord]:
    """The messy account plus a load balancer ``name`` (copied from web-alb) with one target
    group (copied from web-tg) of ``target_type`` sending to ``targets``."""
    alb = next(n for n in nodes if n.name == "web-alb")
    tg = next(n for n in nodes if n.name == "web-tg")
    lb_type = "net" if kind == "nlb" else "app"
    lb_arn = str(alb.arn).replace("app/web-alb/1111aaaa2222bbbb", f"{lb_type}/{name}/9999aaaa")
    tg_arn = str(tg.arn).replace("web-tg/", f"{name}-tg/")
    lb = replace(
        alb,
        node_id=nid(lb_arn),
        native_id=lb_arn,
        arn=lb_arn,
        name=name,
        kind=kind,
        attrs={**alb.attrs, "Type": "network" if kind == "nlb" else "application"},
    )
    group = replace(
        tg,
        node_id=nid(tg_arn),
        native_id=tg_arn,
        arn=tg_arn,
        name=f"{name}-tg",
        attrs={
            **tg.attrs,
            "TargetType": target_type,
            "LoadBalancerArns": [lb_arn],
            "Targets": [{"Id": t, "Port": 80} for t in targets],
        },
    )
    return [*nodes, lb, group]


def test_nlb_in_front_of_an_alb_is_one_application() -> None:
    """Re-review A: an NLB whose ALB-type target group sends to the web ALB."""
    nodes, _ = fixture("messy")
    web_alb = next(n for n in nodes if n.name == "web-alb")
    changed = extra_lb(nodes, "edge-nlb", "nlb", "alb", [str(web_alb.arn)])
    a = run(changed, coverage=account("messy").coverage)
    nlb = next(n for n in changed if n.name == "edge-nlb").node_id
    owners = {m.node_id: m.group_key for m in a.members if m.role == "member"}
    assert owners[nlb] == owners[web_alb.node_id]
    assert names(changed, members(a, owners[nlb])) >= {
        "edge-nlb",
        "edge-nlb-tg",
        "web-alb",
        "web-1",
    }
    assert len([s for s in a.suggestions if s.signal == "component"]) == 6  # no extra one


def test_public_and_internal_alb_on_the_same_instances_are_one_application() -> None:
    nodes, _ = fixture("messy")
    web = [n.native_id for n in nodes if n.name in ("web-1", "web-2")]
    changed = extra_lb(nodes, "web-internal", "alb", "instance", web)
    a = run(changed, coverage=account("messy").coverage)
    lbs = [n.node_id for n in changed if n.name in ("web-alb", "web-internal")]
    owners = {m.node_id: m.group_key for m in a.members if m.role == "member"}
    assert owners[lbs[0]] == owners[lbs[1]]
    assert owners[lbs[0]].startswith("component:")
    assert len([s for s in a.suggestions if s.signal == "component"]) == 6


def test_untagged_asg_behind_tagged_alb_joins_its_group() -> None:
    acct = account("three_tier")
    keep = ("aws:autoscaling:groupName", "Name")
    nodes = [
        replace(n, cfn_stack=None, tags={k: v for k, v in n.tags.items() if k in keep})
        if n.kind == "ec2_instance"
        else n
        for n in acct.nodes
    ]
    a = run(nodes, coverage=acct.coverage)
    assert [s.seed_key for s in a.suggestions] == [SHOP]
    got = members(a, SHOP)
    assert names(nodes, got) >= {"shop-web-1", "shop-web-2", "shop-web-asg"}
    assert got[nid("i-0a3tweb00000000001")] == "connected to Target group shop-web-tg"
    assert not [s for s in a.suggestions if s.signal == "component"]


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


def test_excluded_nodes_are_never_linked_back() -> None:
    """Re-review B: the customer took nodes out of a confirmed group. Linking, the dependants
    step and the one-user infrastructure step must not put them back."""
    acct = account("three_tier")
    keep = ("aws:autoscaling:groupName", "Name")
    nodes = [  # untagged instances behind the stack's target group (linked, finding 3)
        replace(n, cfn_stack=None, tags={k: v for k, v in n.tags.items() if k in keep})
        if n.kind == "ec2_instance"
        else n
        for n in acct.nodes
    ]
    web_1, vol_2, nat = (
        nid("i-0a3tweb00000000001"),
        nid("vol-0a3tweb0000000002"),
        nid("nat-0a3t00000000000a"),
    )
    plain = run(nodes, [state(SHOP, "stack", SHOP_MATCH, gid="g-shop")], coverage=acct.coverage)
    assert {web_1, vol_2, nat} <= set(members(plain, "g-shop"))  # all three come back unexcluded
    shop = state(SHOP, "stack", SHOP_MATCH, exclude=[web_1, vol_2, nat], gid="g-shop")
    a = run(nodes, [shop], coverage=acct.coverage)
    got = members(a, "g-shop")
    assert not {web_1, vol_2, nat} & set(got)
    assert nid("i-0a3tweb00000000002") in got  # the rest still links
    assert {web_1, vol_2, nat} <= set(a.leftovers[(ACCOUNT, REGION)])


def test_included_node_is_never_moved_to_shared() -> None:
    """Review finding 7: a database a customer added by hand stays where they put it, even
    when another application uses it too."""
    nodes, _ = fixture("three_tier")
    db = next(n for n in nodes if n.name == "shop-db").node_id
    manual = state(
        "manual:00000000-0000-7000-8000-00000000000a",
        "manual",
        Match(),
        include=[db],
        gid="g-manual",
    )
    a = run(nodes, [manual], coverage=account("three_tier").coverage)
    assert members(a, "g-manual") == {db: "included by you"}
    assert not [m for m in a.members if m.node_id == db and m.role == "shared_use"]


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


def with_dev_alb(nodes: Sequence[MapNodeRecord]) -> list[MapNodeRecord]:
    """The messy account plus a load balancer and target group in front of the dev box."""
    alb = next(n for n in nodes if n.name == "web-alb")
    tg = next(n for n in nodes if n.name == "web-tg")
    dev = next(n for n in nodes if n.kind == "ec2_instance" and "dev" in n.native_id)
    alb_arn = str(alb.arn).replace("web-alb/1111aaaa2222bbbb", "dev-alb/5555eeee6666ffff")
    tg_arn = str(tg.arn).replace("web-tg/", "dev-tg/")
    new_alb = replace(alb, node_id=nid(alb_arn), native_id=alb_arn, arn=alb_arn, name="dev-alb")
    new_tg = replace(
        tg,
        node_id=nid(tg_arn),
        native_id=tg_arn,
        arn=tg_arn,
        name="dev-tg",
        attrs={
            **tg.attrs,
            "TargetType": "instance",
            "LoadBalancerArns": [alb_arn],
            "Targets": [{"Id": dev.native_id, "Port": 22}],
        },
    )
    return [*nodes, new_alb, new_tg]


def test_rejected_component_stays_rejected_when_its_seed_changes() -> None:
    """Review finding 2: a node that outranks the old seed joins the rejected component."""
    nodes, first = fixture("messy")
    dev = [s for s in first.suggestions if s.signal == "component" and "dev" in s.seed_key]
    [old] = dev
    rejected = state(old.seed_key, "component", old.rules.match, status="rejected", gid="g-no")
    changed = with_dev_alb(nodes)
    plain = run(changed, coverage=account("messy").coverage)
    dev_alb = next(n for n in changed if n.name == "dev-alb").node_id
    assert f"component:{dev_alb}" in {s.seed_key for s in plain.suggestions}  # the new seed
    a = run(changed, [rejected], coverage=account("messy").coverage)
    assert f"component:{dev_alb}" not in {s.seed_key for s in a.suggestions}
    assert not members(a, "g-no")
    dev_node = old.rules.match.component_seed
    assert dev_node in a.leftovers[(ACCOUNT, REGION)]


def test_rejected_component_holds_when_its_seed_node_disappears() -> None:
    """Re-review D: the seed (the load balancer) was deleted; the rest of the component is
    matched to the rejected group by its last members, so it is not suggested again."""
    nodes, first = fixture("messy")
    web_alb = next(n for n in nodes if n.name == "web-alb").node_id
    key = f"component:{web_alb}"
    last = frozenset(members(first, key))
    rejected = replace(
        state(key, "component", Match(component_seed=web_alb), status="rejected", gid="g-no"),
        last_members=last,
    )
    gone = [n for n in nodes if n.node_id != web_alb]
    coverage = account("messy").coverage
    web_1 = next(n for n in nodes if n.name == "web-1").node_id
    before = run(gone, [replace(rejected, last_members=frozenset())], coverage=coverage)
    assert f"component:{web_1}" in {s.seed_key for s in before.suggestions}  # new seed
    a = run(gone, [rejected], coverage=coverage)
    assert not [s for s in a.suggestions if s.signal == "component" and web_1 in s.seed_key]
    assert web_1 in a.leftovers[(ACCOUNT, REGION)]


def test_unedited_component_suggestion_keeps_its_id_when_its_seed_changes() -> None:
    nodes, first = fixture("messy")
    [old] = [s for s in first.suggestions if s.signal == "component" and "dev" in s.seed_key]
    kept = state(old.seed_key, "component", old.rules.match, status="suggested", gid="g-dev")
    changed = with_dev_alb(nodes)
    a = run(changed, [kept], coverage=account("messy").coverage)
    dev_alb = next(n for n in changed if n.name == "dev-alb").node_id
    assert dev_alb in members(a, "g-dev")
    assert f"component:{dev_alb}" not in {s.seed_key for s in a.suggestions}
    [again] = [s for s in a.suggestions if s.seed_key == old.seed_key]
    # Same identity (seed key, id); its rules now name the current seed (final review 1).
    assert again.rules.match == Match(component_seed=dev_alb)


def confirmed_without_seed(status: str, edited: bool) -> tuple[list[MapNodeRecord], Assignment]:
    """The web component, decided on, then its load balancer (the seed) deleted."""
    nodes, first = fixture("messy")
    web_alb = next(n for n in nodes if n.name == "web-alb").node_id
    key = f"component:{web_alb}"
    web_1 = next(n for n in nodes if n.name == "web-1").node_id
    decided = replace(
        state(
            key,
            "component",
            Match(component_seed=web_alb),
            status=status,
            edited=edited,
            exclude=[web_1],
            gid="g-web",
        ),
        last_members=frozenset(members(first, key)),
    )
    gone = [n for n in nodes if n.node_id != web_alb]
    return gone, run(gone, [decided], coverage=account("messy").coverage)


@pytest.mark.parametrize(("status", "edited"), [("confirmed", False), ("suggested", True)])
def test_decided_component_keeps_the_rest_when_its_seed_node_is_deleted(
    status: str, edited: bool
) -> None:
    """Final review 1: the confirmed (or edited) web application lost its load balancer; the
    rest stays in it, its excludes still hold, and nothing is suggested in its place."""
    nodes, a = confirmed_without_seed(status, edited)
    got = members(a, "g-web")
    assert names(nodes, got) >= {"web-tg", "web-2", "vol-0c0mweb00000002"}
    web_1 = next(n for n in nodes if n.name == "web-1").node_id
    assert web_1 not in got  # excluded by the customer
    web_nodes = set(got) | {web_1}
    assert not [
        s
        for s in a.suggestions
        if s.signal == "component" and (s.rules.match.component_seed or "") in web_nodes
    ]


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


def test_decided_component_whose_seed_is_gone_is_reseeded_to_a_live_member() -> None:
    """PR B: a confirmed (or rejected) component group whose seed node was deleted gets a
    live seed, so it no longer depends on its last memberships, which retention prunes."""
    nodes, first = fixture("messy")
    web_alb = next(n for n in nodes if n.name == "web-alb").node_id
    key = f"component:{web_alb}"
    last = frozenset(members(first, key))
    gone = [n for n in nodes if n.node_id != web_alb]
    coverage = account("messy").coverage
    for status in ("confirmed", "rejected"):
        group = replace(
            state(key, "component", Match(component_seed=web_alb), status=status, gid="g-1"),
            last_members=last,
        )
        a = run(gone, [group], coverage=coverage)
        [(gid, seed)] = a.reseeds.items()
        assert gid == "g-1" and seed in last and seed != web_alb
        if status == "confirmed":
            assert seed in members(a, "g-1")
        # With the new seed and no last members, the same nodes are found.
        again = run(
            gone,
            [
                replace(
                    group,
                    rules=GroupRules(match=Match(component_seed=seed)),
                    last_members=frozenset(),
                )
            ],
            coverage=coverage,
        )
        assert again.reseeds == {}
        assert members(again, "g-1") == members(a, "g-1")
    # A live seed, or an unedited suggestion (refreshed by the build instead): no reseed.
    assert run(nodes, [replace(group, last_members=last)], coverage=coverage).reseeds == {}
    fresh = state(key, "component", Match(component_seed=web_alb), status="suggested", gid="g-2")
    assert run(gone, [replace(fresh, last_members=last)], coverage=coverage).reseeds == {}


def test_merged_component_whose_seed_is_gone_is_reseeded_to_a_live_member() -> None:
    """Review finding 10: a component merged into a decided group (an ``any_of`` entry) whose
    seed node was deleted takes a live seed, found by the group's last members; it keeps its
    resources instead of turning back into a new suggestion."""
    nodes, first = fixture("messy")
    by_name = {n.name: n.node_id for n in nodes if n.name}
    admin_alb, web_alb = by_name["admin-alb"], by_name["web-alb"]
    web_key = f"component:{web_alb}"
    web_members = frozenset(members(first, web_key))
    last = frozenset(members(first, f"component:{admin_alb}")) | web_members
    match = Match(component_seed=admin_alb, any_of=[Match(component_seed=web_alb)])
    merged = replace(
        state(f"component:{admin_alb}", "component", match, edited=True, gid="g-1"),
        last_members=last,
    )
    gone = [n for n in nodes if n.node_id != web_alb]
    a = run(gone, [merged], coverage=account("messy").coverage)
    [(gid, entries)] = a.any_of_reseeds.items()
    [(index, seed)] = entries.items()
    assert (gid, index) == ("g-1", 0) and seed in web_members and seed != web_alb
    assert {by_name["web-1"], by_name["web-2"], by_name["web-tg"]} <= set(members(a, "g-1"))
    assert not any(s.signal == "component" and seed in s.seed_key for s in a.suggestions)
    # A live merged seed, or a rejected group: nothing to reseed.
    assert run(nodes, [merged], coverage=account("messy").coverage).any_of_reseeds == {}
    rejected = replace(merged, status="rejected")
    assert run(gone, [rejected], coverage=account("messy").coverage).any_of_reseeds == {}
