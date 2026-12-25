"""Shared resources, the build job and the hourly re-check (stage 2 Task 6).

The shared-detection tests run ``grouping.assign`` over the fixture accounts the real
collectors produced (``costmap_accounts``), changing one field of a collected node where a
case needs it. The build tests store a fixture account as a snapshot of a real connection in
the test database (row-level security on), run ``build.derive_snapshot`` and read the rows
back. Procrastinate job rows a test queues are deleted in ``finally``.
"""

from __future__ import annotations

import json
import time
import uuid
from collections.abc import Sequence
from dataclasses import replace
from typing import Any

import pytest
from costmap_accounts import ACCOUNT, REGION, account
from httpx import AsyncClient
from test_costmap_discovery import World, mapped, registered, snapshots
from test_costmap_discovery import world as world

from cloudoptics.costmap import build
from cloudoptics.costmap import snapshots as snapshot_store
from cloudoptics.costmap.graph import GRAPH_VERSION, derive
from cloudoptics.costmap.grouping import (
    DEFAULT_SETTINGS,
    ONLY_USER,
    SHARED_NAME,
    Assignment,
    assign,
)
from cloudoptics.costmap.model import MapNodeRecord, node_id
from cloudoptics.costmap.rules import seed_key
from cloudoptics.platform.db import get_sessionmaker, scope

SNAP = "0193aaaa-0000-7000-8000-000000000006"
VPC = "vpc-0c0m000000000001"
SHARED = seed_key("shared", vpc=(ACCOUNT, REGION, VPC))


def run(nodes: Sequence[MapNodeRecord], coverage: dict[str, Any]) -> Assignment:
    return assign(nodes, derive(nodes, SNAP, coverage), [], DEFAULT_SETTINGS)


def named(nodes: Sequence[MapNodeRecord], name: str) -> MapNodeRecord:
    return next(n for n in nodes if n.name == name or n.tags.get("Name") == name)


def roles(a: Assignment, node: str) -> dict[str, set[str]]:
    """role -> group keys holding the node."""
    out: dict[str, set[str]] = {}
    for m in a.members:
        if m.node_id == node:
            out.setdefault(m.role, set()).add(m.group_key)
    return out


def retagged(nodes: list[MapNodeRecord], name: str, tags: dict[str, str]) -> list[MapNodeRecord]:
    """The node named ``name`` out of its stack, with ``tags`` instead of its own."""
    target = named(nodes, name)
    return [replace(n, cfn_stack=None, tags=tags) if n is target else n for n in nodes]


# Shared detection (pure) --------------------------------------------------------------------


def test_nat_used_by_two_apps_is_shared() -> None:
    acct = account("messy")
    nodes = list(acct.nodes)
    a = run(nodes, acct.coverage)
    nat = next(n for n in nodes if n.kind == "nat_gateway").node_id
    got = roles(a, nat)
    assert got["member"] == {SHARED}
    assert len(got["shared_use"]) >= 2 and SHARED not in got["shared_use"]
    [shared] = [s for s in a.suggestions if s.signal == "shared"]
    assert (shared.seed_key, shared.name) == (SHARED, SHARED_NAME.format(vpc=VPC))
    # Its Elastic IP follows it; the members' reasons say how many applications use it.
    eip = next(n for n in nodes if n.kind == "elastic_ip" and "nat" in n.native_id).node_id
    assert roles(a, eip) == {"member": {SHARED}}
    reasons = {m.reason for m in a.members if m.node_id == nat}
    assert f"used by {len(got['shared_use'])} applications" in reasons
    assert "uses shared NAT gateway nat-0c0m000000000001" in reasons


def test_nat_used_by_one_app_is_its_member() -> None:
    acct = account("three_tier")
    nodes = list(acct.nodes)
    a = run(nodes, acct.coverage)
    shop = "stack:111122223333:us-east-1:shop-prod"
    for kind in ("nat_gateway", "igw"):
        for infra in (n for n in nodes if n.kind == kind):
            assert roles(a, infra.node_id) == {"member": {shop}}
            [m] = [m for m in a.members if m.node_id == infra.node_id]
            assert m.reason == ONLY_USER
    assert not [s for s in a.suggestions if s.signal == "shared"]
    # Route tables unreadable: no route is known, so no group is known to use the NATs.
    blind = run(nodes, {"calls": {}})
    nats = {n.node_id for n in nodes if n.kind == "nat_gateway"}
    assert nats <= set(blind.leftovers[(ACCOUNT, REGION)])


def test_alb_with_targets_in_two_groups_is_shared() -> None:
    acct = account("three_tier")
    nodes = retagged(list(acct.nodes), "shop-web-2", {"app": "checkout"})
    a = run(nodes, acct.coverage)
    alb = named(nodes, "shop-alb").node_id
    shop = "stack:111122223333:us-east-1:shop-prod"
    vpc = named(nodes, "shop-alb").vpc_id
    shared = seed_key("shared", vpc=(ACCOUNT, REGION, vpc))
    assert roles(a, alb) == {"member": {shared}, "shared_use": {shop, "tag:app=checkout"}}
    assert named(nodes, "shop-web-2").node_id in {
        m.node_id for m in a.members if m.group_key == "tag:app=checkout"
    }
    # The unchanged account keeps its load balancer in its stack.
    plain = run(list(acct.nodes), acct.coverage)
    assert roles(plain, alb) == {"member": {shop}}


def test_db_reached_from_two_groups_is_shared() -> None:
    acct = account("messy")
    nodes = list(acct.nodes)
    for name in ("web-alb", "web-tg", "web-1"):
        nodes = retagged(nodes, name, {"app": "web"})
    nodes = retagged(nodes, "web-2", {"app": "checkout"})
    a = run(nodes, acct.coverage)
    for store in ("shop-db", "sessions"):
        got = roles(a, named(nodes, store).node_id)
        assert got["member"] == {SHARED}
        assert got["shared_use"] == {"tag:app=web", "tag:app=checkout"}
        node = named(nodes, store).node_id
        uses = [m for m in a.members if m.node_id == node and m.role == "shared_use"]
        assert {m.confidence for m in uses} == {"medium"}  # referenced groups, default ports
    # Reached from one group only (the account as collected): it stays in that group.
    plain = run(list(acct.nodes), acct.coverage)
    assert SHARED not in roles(plain, named(nodes, "shop-db").node_id)["member"]


# The build (database) -----------------------------------------------------------------------


async def stored(
    tenant: uuid.UUID, connection: uuid.UUID, name: str, nodes: Sequence[MapNodeRecord] = ()
) -> uuid.UUID:
    """A good snapshot of ``connection`` holding a fixture account, not built yet."""
    acct = account(name)
    async with get_sessionmaker()() as session, session.begin():
        await scope(session, tenant_id=tenant)
        snap = await snapshot_store.start(session, tenant, connection, "s2.0")
    await snapshot_store.finish(
        tenant,
        connection,
        snap,
        nodes=list(nodes or acct.nodes),
        status="succeeded",
        regions=[REGION],
        coverage={"accounts": {ACCOUNT: "ok"}, **acct.coverage},
    )
    return snap


def groups(owner_sql, connection: uuid.UUID) -> dict[str, tuple[Any, ...]]:  # type: ignore[no-untyped-def]
    """seed_key -> (id, name, signal, status, shared, edited, version, confirmed_by, last_seen)."""
    rows = owner_sql(
        "SELECT seed_key, id, name, signal, status, shared, edited, version, confirmed_by, "
        "last_seen_snapshot_id FROM map_group WHERE connection_id = %s",
        str(connection),
    )
    return {r[0]: r[1:] for r in rows}


def memberships(owner_sql, snap: uuid.UUID) -> set[tuple[Any, ...]]:  # type: ignore[no-untyped-def]
    rows = owner_sql(
        "SELECT g.seed_key, m.node_id, m.role, m.reason, m.tenant_id FROM map_membership m "
        "JOIN map_group g ON g.id = m.group_id WHERE m.snapshot_id = %s",
        str(snap),
    )
    return {tuple(r) for r in rows}


async def test_build_writes_edges_subnet_types_and_suggestions(
    client: AsyncClient, login, owner_sql
) -> None:
    tenant, connection, _ = await mapped(client, login, owner_sql)
    snap = await stored(tenant, connection, "three_tier")
    assert await build.derive_snapshot(tenant, snap) == "built"
    [(version, built)] = owner_sql(
        "SELECT graph_version, built_at FROM map_snapshot WHERE id = %s", str(snap)
    )
    assert version == GRAPH_VERSION and built is not None
    acct = account("three_tier")
    graph = derive(list(acct.nodes), str(snap), acct.coverage)
    edges = owner_sql(
        "SELECT src, dst, kind, provenance, evidence, confidence, tenant_id FROM map_edge "
        "WHERE snapshot_id = %s",
        str(snap),
    )
    assert {e[:6] for e in edges} == {
        (e.src, e.dst, e.kind, e.provenance, e.evidence, e.confidence) for e in graph.edges
    }
    assert {str(e[6]) for e in edges} == {str(tenant)}
    types = dict(
        owner_sql(
            "SELECT node_id, subnet_type FROM map_node WHERE snapshot_id = %s AND kind = 'subnet'",
            str(snap),
        )
    )
    assert types == dict(graph.subnet_types) and set(types.values()) == {"public", "private"}
    asg = owner_sql(
        "SELECT node_id, name FROM map_node WHERE snapshot_id = %s AND kind = 'asg'", str(snap)
    )
    assert [n for _, n in asg] == ["shop-web-asg"]
    found = groups(owner_sql, connection)
    shop = "stack:111122223333:us-east-1:shop-prod"
    assert set(found) == {shop}
    gid, name, signal, status, shared, edited, version_, _, seen = found[shop]
    assert (name, signal, status, shared, edited, version_) == (
        "shop-prod",
        "stack",
        "suggested",
        False,
        False,
        1,
    )
    assert seen == snap and uuid.UUID(str(gid)).version == 7
    rows = memberships(owner_sql, snap)
    assert {r[0] for r in rows} == {shop}
    assert {str(r[4]) for r in rows} == {str(tenant)}
    assert (shop, node_id(ACCOUNT, REGION, "nat-0a3t00000000000a"), "member", ONLY_USER) in {
        r[:4] for r in rows
    }


async def test_build_is_idempotent(client: AsyncClient, login, owner_sql) -> None:
    tenant, connection, _ = await mapped(client, login, owner_sql)
    snap = await stored(tenant, connection, "messy")
    assert await build.derive_snapshot(tenant, snap) == "built"
    edges = "SELECT src, dst, kind, evidence FROM map_edge WHERE snapshot_id = %s ORDER BY 1, 2, 3"
    first = (owner_sql(edges, str(snap)), groups(owner_sql, connection))
    members = memberships(owner_sql, snap)
    assert await build.derive_snapshot(tenant, snap) == "skipped"
    # Forced again (as after a GRAPH_VERSION bump), and regrouped again (as a route does).
    owner_sql("UPDATE map_snapshot SET graph_version = NULL WHERE id = %s", str(snap))
    assert await build.derive_snapshot(tenant, snap) == "built"
    async with get_sessionmaker()() as session, session.begin():
        await scope(session, tenant_id=tenant)
        assert await build.regroup(session, tenant, snap)
    assert (owner_sql(edges, str(snap)), groups(owner_sql, connection)) == first
    assert memberships(owner_sql, snap) == members
    assert {g[6] for g in first[1].values()} == {1}  # no version bumped


async def test_shared_groups_need_no_confirmation_and_have_no_answers(
    client: AsyncClient, login, owner_sql
) -> None:
    tenant, connection, _ = await mapped(client, login, owner_sql)
    snap = await stored(tenant, connection, "messy")
    assert await build.derive_snapshot(tenant, snap) == "built"
    found = groups(owner_sql, connection)
    gid, name, signal, status, shared, edited, _, confirmed_by, _ = found[SHARED]
    assert (name, signal, status, shared, edited, confirmed_by) == (
        SHARED_NAME.format(vpc=VPC),
        "shared",
        "confirmed",
        True,
        False,
        None,
    )
    [(confirmed_at, without_edit)] = owner_sql(
        "SELECT confirmed_at, confirmed_without_edit FROM map_group WHERE id = %s", str(gid)
    )
    assert confirmed_at is not None and without_edit is None
    assert owner_sql("SELECT count(*) FROM map_group_answer WHERE group_id = %s", str(gid)) == [
        (0,)
    ]
    # Everything else is still a suggestion for the customer to review.
    assert {g[3] for k, g in found.items() if k != SHARED} == {"suggested"}
    rows = memberships(owner_sql, snap)
    nat = node_id(ACCOUNT, REGION, "nat-0c0m000000000001")
    assert (SHARED, nat, "member") in {r[:3] for r in rows}
    assert len({r[0] for r in rows if r[1] == nat and r[2] == "shared_use"}) >= 2


async def test_build_never_overwrites_an_edited_suggestion(
    client: AsyncClient, login, owner_sql
) -> None:
    """Review Focus 1: the customer's edit landed between two builds."""
    tenant, connection, _ = await mapped(client, login, owner_sql)
    first = await stored(tenant, connection, "three_tier")
    assert await build.derive_snapshot(tenant, first) == "built"
    shop = "stack:111122223333:us-east-1:shop-prod"
    owner_sql(
        "UPDATE map_group SET name = 'Shop', edited = true, version = version + 1, "
        "rules = jsonb_set(rules, '{exclude}', %s::jsonb) WHERE seed_key = %s "
        "AND connection_id = %s",
        json.dumps([node_id(ACCOUNT, REGION, "i-0a3tweb00000000002")]),
        shop,
        str(connection),
    )
    mine = "SELECT name, rules, version FROM map_group WHERE seed_key = %s AND connection_id = %s"
    before = owner_sql(mine, shop, str(connection))
    assert before[0][0] == "Shop" and before[0][2] == 2
    second = await stored(tenant, connection, "three_tier")
    assert await build.derive_snapshot(tenant, second) == "built"
    assert owner_sql(mine, shop, str(connection)) == before
    rows = memberships(owner_sql, second)
    nodes = {r[1] for r in rows if r[0] == shop and r[2] == "member"}
    assert node_id(ACCOUNT, REGION, "i-0a3tweb00000000001") in nodes
    assert node_id(ACCOUNT, REGION, "i-0a3tweb00000000002") not in nodes  # the edit holds


async def test_confirmed_group_without_members_is_kept(
    client: AsyncClient, login, owner_sql
) -> None:
    """Review Focus 5: the confirmed application's stack was deleted."""
    tenant, connection, _ = await mapped(client, login, owner_sql)
    first = await stored(tenant, connection, "three_tier")
    assert await build.derive_snapshot(tenant, first) == "built"
    shop = "stack:111122223333:us-east-1:shop-prod"
    [(gid,)] = owner_sql(
        "SELECT id FROM map_group WHERE seed_key = %s AND connection_id = %s", shop, str(connection)
    )
    owner_sql(
        "UPDATE map_group SET status = 'confirmed', confirmed_at = now(), "
        "confirmed_without_edit = true WHERE id = %s",
        str(gid),
    )
    owner_sql(
        "INSERT INTO map_group_answer (group_id, tenant_id, live) VALUES (%s, %s, 'live')",
        str(gid),
        str(tenant),
    )
    second = await stored(tenant, connection, "serverless")  # the shop is gone
    assert await build.derive_snapshot(tenant, second) == "built"
    [(status, version, seen)] = owner_sql(
        "SELECT status, version, last_seen_snapshot_id FROM map_group WHERE id = %s", str(gid)
    )
    assert (status, version, seen) == ("confirmed", 1, first)
    assert not [r for r in memberships(owner_sql, second) if r[0] == shop]
    assert owner_sql("SELECT live FROM map_group_answer WHERE group_id = %s", str(gid)) == [
        ("live",)
    ]


async def test_regroup_only_on_newest_good_snapshot(client: AsyncClient, login, owner_sql) -> None:
    tenant, connection, _ = await mapped(client, login, owner_sql)
    older = await stored(tenant, connection, "three_tier")
    newer = await stored(tenant, connection, "serverless")
    assert await build.derive_snapshot(tenant, older) == "built"  # its graph, no groups
    assert owner_sql("SELECT graph_version FROM map_snapshot WHERE id = %s", str(older)) == [
        (GRAPH_VERSION,)
    ]
    assert groups(owner_sql, connection) == {}
    assert owner_sql("SELECT count(*) FROM map_membership WHERE snapshot_id = %s", str(older)) == [
        (0,)
    ]
    assert await build.derive_snapshot(tenant, newer) == "built"
    assert set(groups(owner_sql, connection)) == {
        f"awsApplication:arn:aws:servicecatalog:{REGION}:{ACCOUNT}:/applications/"
        "0abc1234567890def12345678a",
        "tag:app=orders|env=prod",
    }
    # A failed newer run does not make the older good one regroup.
    async with get_sessionmaker()() as session, session.begin():
        await scope(session, tenant_id=tenant)
        failed = await snapshot_store.start(session, tenant, connection, "s2.0")
    await snapshot_store.fail(tenant, failed)
    async with get_sessionmaker()() as session, session.begin():
        await scope(session, tenant_id=tenant)
        assert await build.newest_good_snapshot(session, connection) == newer
    assert await build.derive_snapshot(tenant, failed) == "skipped"


async def test_build_of_deleted_snapshot_is_gone(client: AsyncClient, login, owner_sql) -> None:
    tenant, connection, _ = await mapped(client, login, owner_sql)
    snap = await stored(tenant, connection, "serverless")
    owner_sql("DELETE FROM map_snapshot WHERE id = %s", str(snap))
    assert await build.derive_snapshot(tenant, snap) == "gone"
    # Another workspace's snapshot is gone too, as far as this workspace can see.
    other, other_connection, _ = await mapped(client, login, owner_sql)
    theirs = await stored(other, other_connection, "serverless")
    assert await build.derive_snapshot(tenant, theirs) == "gone"
    assert owner_sql("SELECT graph_version FROM map_snapshot WHERE id = %s", str(theirs)) == [
        (None,)
    ]


async def test_sweep_rebuilds_unbuilt_newest_snapshot(
    client: AsyncClient, login, owner_sql, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review Focus 4: the build failed; the S1 screens still read the snapshot."""
    import cloudoptics.platform.jobs as platform_jobs
    from cloudoptics.costmap import jobs

    tenant, connection, _ = await mapped(client, login, owner_sql)
    old = await stored(tenant, connection, "three_tier")
    unbuilt = await stored(tenant, connection, "serverless")
    done_tenant, done_connection, _ = await mapped(client, login, owner_sql)
    done = await stored(done_tenant, done_connection, "three_tier")
    assert await build.derive_snapshot(done_tenant, done) == "built"
    queued: list[tuple[str, str, str]] = []

    async def fake_defer(app: Any, tenant_id: str, connection_id: str, snapshot_id: str) -> None:
        queued.append((tenant_id, connection_id, snapshot_id))

    monkeypatch.setattr(build, "defer_build", fake_defer)
    regroups: list[str] = []

    async def fake_regroup(app: Any, tenant_id: str, connection_id: str) -> None:
        regroups.append(connection_id)  # settings newer than a map (other tests' workspaces)

    monkeypatch.setattr(jobs, "defer_regroup", fake_regroup)
    costs: list[str] = []

    async def fake_cost(app: Any, tenant_id: str, connection_id: str) -> None:
        costs.append(connection_id)  # stage 3: maps with newer bills (other tests' workspaces)

    monkeypatch.setattr(jobs, "defer_cost", fake_cost)
    monkeypatch.setattr(platform_jobs, "get_job_app", lambda: None)
    assert await jobs.build_sweep(0) == len(queued) + len(regroups) + len(costs)
    assert (str(tenant), str(connection), str(unbuilt)) in queued
    assert not [q for q in queued if q[2] in (str(old), str(done))]
    # The queued build then builds it.
    assert await build.derive_snapshot(tenant, unbuilt) == "built"


async def test_discovery_starts_build_and_build_failure_keeps_snapshot_status(
    client: AsyncClient, login, owner_sql, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cloudoptics.costmap import discovery

    tenant, connection, _ = await mapped(client, login, owner_sql)
    assert await discovery.discover_connection(tenant, connection) == "succeeded"
    [(snap, *_)] = snapshots(owner_sql, connection)
    assert owner_sql("SELECT graph_version FROM map_snapshot WHERE id = %s", str(snap)) == [
        (GRAPH_VERSION,)
    ]

    async def broken(tenant_id: uuid.UUID, snapshot_id: uuid.UUID) -> str:
        raise RuntimeError("boom")

    monkeypatch.setattr(build, "derive_snapshot", broken)
    assert await discovery.discover_connection(tenant, connection) == "succeeded"
    newest = snapshots(owner_sql, connection)[0]
    assert newest[1] == "succeeded"
    assert owner_sql("SELECT graph_version FROM map_snapshot WHERE id = %s", str(newest[0])) == [
        (None,)
    ]


async def test_build_and_discovery_share_run_lock(app, owner_sql, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    from cloudoptics.costmap.jobs import defer_discover
    from cloudoptics.platform.jobs import get_job_app

    monkeypatch.setattr(build, "BUILD_TASK", registered(build.BUILD_TASK).name)
    from cloudoptics.costmap import jobs

    monkeypatch.setattr(jobs, "DISCOVER_TASK", registered(jobs.DISCOVER_TASK).name)
    tenant, connection, snap = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
    try:
        await defer_discover(get_job_app(), tenant, connection)
        await build.defer_build(get_job_app(), tenant, connection, snap)
        await build.defer_build(get_job_app(), tenant, connection, snap)  # queued once
        rows = owner_sql(
            "SELECT queue_name, queueing_lock, lock FROM procrastinate_jobs "
            "WHERE args->>'tenant_id' = %s ORDER BY id",
            tenant,
        )
        assert rows == [
            ("costmap", f"costmap:{connection}", f"costmap:{connection}"),
            ("costmap", f"costmap-build:{snap}", f"costmap:{connection}"),
        ]
    finally:
        owner_sql("DELETE FROM procrastinate_jobs WHERE args->>'tenant_id' = %s", tenant)


async def test_queue_mode_defers_the_build(
    app, client: AsyncClient, login, owner_sql, monkeypatch: pytest.MonkeyPatch
) -> None:  # type: ignore[no-untyped-def]
    from cloudoptics.platform.settings import get_settings

    monkeypatch.setattr(build, "BUILD_TASK", registered(build.BUILD_TASK).name)
    tenant, connection, _ = await mapped(client, login, owner_sql)
    snap = await stored(tenant, connection, "serverless")
    monkeypatch.setattr(get_settings(), "jobs_mode", "queue")
    try:
        assert await build.start_build(tenant, connection, snap) == "queued"
        rows = owner_sql(
            "SELECT args->>'snapshot_id', lock FROM procrastinate_jobs "
            "WHERE args->>'tenant_id' = %s",
            str(tenant),
        )
        assert rows == [(str(snap), f"costmap:{connection}")]
    finally:
        owner_sql("DELETE FROM procrastinate_jobs WHERE args->>'tenant_id' = %s", str(tenant))
    assert owner_sql("SELECT graph_version FROM map_snapshot WHERE id = %s", str(snap)) == [(None,)]


def clones(count: int, tagged: bool = False) -> list[MapNodeRecord]:
    """``count`` copies of the messy account, each under its own account id; ``tagged`` gives
    copy i's instances the tag app=app-<i>."""
    source = json.dumps([n.__dict__ for n in account("messy").nodes])
    out: list[MapNodeRecord] = []
    for i in range(count):
        copy = [
            MapNodeRecord(**n)
            for n in json.loads(source.replace(ACCOUNT, f"{900000000000 + i:012d}"))
        ]
        if tagged:
            copy = [
                replace(n, tags={**n.tags, "app": f"app-{i}"}) if n.kind == "ec2_instance" else n
                for n in copy
            ]
        out += copy
    return out


async def regroup_timed(tenant: uuid.UUID, snap: uuid.UUID) -> float:
    started = time.perf_counter()
    async with get_sessionmaker()() as session, session.begin():
        await scope(session, tenant_id=tenant)
        assert await build.regroup(session, tenant, snap)
    return time.perf_counter() - started


@pytest.mark.timing
async def test_regroup_5000_nodes_under_budget(client: AsyncClient, login, owner_sql) -> None:
    """S23: a regroup of 5,000 nodes takes under 2 s locally; CI asserts under 5 s."""
    tenant, connection, _ = await mapped(client, login, owner_sql)
    nodes = clones(67)  # 75 nodes each
    assert len(nodes) >= 5000
    snap = await stored(tenant, connection, "messy", nodes)
    assert await build.derive_snapshot(tenant, snap) == "built"
    elapsed = await regroup_timed(tenant, snap)
    assert elapsed < 5, elapsed
    count = owner_sql("SELECT count(*) FROM map_membership WHERE snapshot_id = %s", str(snap))
    one = account("messy")
    assert count == [(67 * len(run(list(one.nodes), one.coverage).members),)]
    assert len(groups(owner_sql, connection)) == 67 * len(
        run(list(one.nodes), one.coverage).suggestions
    )


@pytest.mark.timing
async def test_regroup_5000_nodes_and_400_confirmed_groups_under_budget(
    client: AsyncClient, login, owner_sql
) -> None:
    """S23 with a workspace that has confirmed 400 tag applications (review finding 9): each
    rule is looked up, never matched by scanning every node."""
    tenant, connection, _ = await mapped(client, login, owner_sql)
    snap = await stored(tenant, connection, "messy", clones(67, tagged=True))
    for i in range(400):
        rules = {"schema": 1, "match": {"tag": {"app_key": "app", "app": f"app-{i}"}}}
        owner_sql(
            "INSERT INTO map_group (id, tenant_id, connection_id, seed_key, name, signal, rules, "
            "status, confirmed_at) VALUES (gen_random_uuid(), %s, %s, %s, %s, 'tag', %s, "
            "'confirmed', now())",
            str(tenant),
            str(connection),
            f"tag:app=app-{i}",
            f"app-{i}",
            json.dumps(rules),
        )
    assert await build.derive_snapshot(tenant, snap) == "built"
    elapsed = await regroup_timed(tenant, snap)
    assert elapsed < 5, elapsed
    per_group = owner_sql(
        "SELECT g.seed_key, count(*) FROM map_membership m JOIN map_group g ON g.id = m.group_id "
        "WHERE m.snapshot_id = %s AND g.signal = 'tag' GROUP BY 1",
        str(snap),
    )
    assert len(per_group) == 67  # one per tagged copy; the other 333 match nothing
    assert len({c for _, c in per_group}) == 1


# Review fixes 4 and 8 -----------------------------------------------------------------------


async def test_invalid_stored_rules_skip_that_group_only(
    client: AsyncClient, login, owner_sql, caplog: pytest.LogCaptureFixture
) -> None:
    tenant, connection, _ = await mapped(client, login, owner_sql)
    shop = "stack:111122223333:us-east-1:shop-prod"
    [(bad,)] = owner_sql(
        "INSERT INTO map_group (id, tenant_id, connection_id, seed_key, name, signal, rules, "
        "status, confirmed_at) VALUES (gen_random_uuid(), %s, %s, %s, 'Shop', 'stack', "
        '\'{"schema": 1, "match": {"bogus": true}}\', \'confirmed\', now()) RETURNING id',
        str(tenant),
        str(connection),
        shop,
    )
    snap = await stored(tenant, connection, "three_tier")
    with caplog.at_level("WARNING"):
        assert await build.derive_snapshot(tenant, snap) == "built"
    assert str(bad) in caplog.text and "bogus" not in caplog.text  # ids only (S13)
    # The broken group is left alone and claims nothing; its seed is not suggested again.
    found = groups(owner_sql, connection)
    assert found[shop][1:4] == ("Shop", "stack", "confirmed")
    assert not [r for r in memberships(owner_sql, snap) if r[0] == shop]
    assert "tag:app=shop|env=prod" in found  # the rest of the build went on


async def test_failed_build_is_counted_and_the_sweep_backs_off(
    client: AsyncClient, login, owner_sql, monkeypatch: pytest.MonkeyPatch
) -> None:
    import cloudoptics.platform.jobs as platform_jobs
    from cloudoptics.costmap import jobs

    tenant, connection, _ = await mapped(client, login, owner_sql)
    snap = await stored(tenant, connection, "serverless")

    async def broken(*_: Any) -> None:
        raise RuntimeError("boom: secret detail")

    monkeypatch.setattr(build, "_write_graph", broken)
    for attempt in range(1, build.MAX_BUILD_ATTEMPTS + 1):
        with pytest.raises(RuntimeError):
            await build.derive_snapshot(tenant, snap)
        [(attempts, error, version, graph)] = owner_sql(
            "SELECT build_attempts, build_error, build_attempted_version, graph_version "
            "FROM map_snapshot WHERE id = %s",
            str(snap),
        )
        assert (attempts, error, version, graph) == (attempt, "RuntimeError", GRAPH_VERSION, None)
    queued: list[str] = []

    async def fake_defer(app: Any, tenant_id: str, connection_id: str, snapshot_id: str) -> None:
        queued.append(snapshot_id)

    monkeypatch.setattr(build, "defer_build", fake_defer)
    regroups: list[str] = []

    async def fake_regroup(app: Any, tenant_id: str, connection_id: str) -> None:
        regroups.append(connection_id)  # settings newer than a map (other tests' workspaces)

    monkeypatch.setattr(jobs, "defer_regroup", fake_regroup)
    monkeypatch.setattr(jobs, "defer_cost", fake_regroup)  # stage 3 re-costs (others' maps)
    monkeypatch.setattr(platform_jobs, "get_job_app", lambda: None)
    await jobs.build_sweep(0)
    assert str(snap) not in queued  # given up on this graph version
    monkeypatch.setattr(jobs, "GRAPH_VERSION", "g-next")
    await jobs.build_sweep(0)
    assert str(snap) in queued  # a new graph version tries again
    monkeypatch.undo()
    assert await build.derive_snapshot(tenant, snap) == "built"
    assert owner_sql("SELECT build_error FROM map_snapshot WHERE id = %s", str(snap)) == [(None,)]


async def test_also_matches_are_stored(client: AsyncClient, login, owner_sql) -> None:
    """Review Focus 6 / finding 8: the node a second confirmed group also matches says so."""
    tenant, connection, _ = await mapped(client, login, owner_sql)
    ids = {}
    for seed, signal, rules, day in (
        (
            "stack:111122223333:us-east-1:shop-prod",
            "stack",
            {"stack": {"account_id": ACCOUNT, "region": REGION, "root_stack_name": "shop-prod"}},
            1,
        ),
        (
            "tag:app=shop|env=prod",
            "tag",
            {"tag": {"app_key": "app", "app": "shop", "env_key": "env", "env": "prod"}},
            2,
        ),
    ):
        [(gid,)] = owner_sql(
            "INSERT INTO map_group (id, tenant_id, connection_id, seed_key, name, signal, rules, "
            "status, confirmed_at) VALUES (gen_random_uuid(), %s, %s, %s, %s, %s, %s, "
            "'confirmed', now() + make_interval(days => %s)) RETURNING id",
            str(tenant),
            str(connection),
            seed,
            seed,
            signal,
            json.dumps({"schema": 1, "match": rules}),
            day,
        )
        ids[signal] = gid
    snap = await stored(tenant, connection, "three_tier")
    assert await build.derive_snapshot(tenant, snap) == "built"
    alb = named(account("three_tier").nodes, "shop-alb").node_id
    rows = owner_sql(
        "SELECT group_id, also_matches FROM map_membership WHERE snapshot_id = %s "
        "AND node_id = %s AND role = 'member'",
        str(snap),
        alb,
    )
    assert rows == [(ids["stack"], [ids["tag"]])]
    plain = owner_sql(
        "SELECT count(*) FROM map_membership WHERE snapshot_id = %s AND also_matches <> '{}'",
        str(snap),
    )
    assert plain[0][0] >= 1


async def test_sweep_skips_connections_with_the_map_off_or_unusable(
    client: AsyncClient, login, owner_sql, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review finding 5: only connections the daily discovery would also run."""
    import cloudoptics.platform.jobs as platform_jobs
    from cloudoptics.costmap import jobs

    on_tenant, on, _ = await mapped(client, login, owner_sql)
    on_snap = await stored(on_tenant, on, "serverless")
    skipped: list[uuid.UUID] = []
    for change in (
        "UPDATE cloud_connection SET map_access = 'requested' WHERE id = %s",
        "UPDATE cloud_connection SET status = 'disconnected' WHERE id = %s",
    ):
        tenant, connection, _ = await mapped(client, login, owner_sql)
        skipped.append(await stored(tenant, connection, "serverless"))
        owner_sql(change, str(connection))
    queued: list[str] = []

    async def fake_defer(app: Any, tenant_id: str, connection_id: str, snapshot_id: str) -> None:
        queued.append(snapshot_id)

    monkeypatch.setattr(build, "defer_build", fake_defer)
    regroups: list[str] = []

    async def fake_regroup(app: Any, tenant_id: str, connection_id: str) -> None:
        regroups.append(connection_id)  # settings newer than a map (other tests' workspaces)

    monkeypatch.setattr(jobs, "defer_regroup", fake_regroup)
    monkeypatch.setattr(jobs, "defer_cost", fake_regroup)  # stage 3 re-costs (others' maps)
    monkeypatch.setattr(platform_jobs, "get_job_app", lambda: None)
    await jobs.build_sweep(0)
    assert str(on_snap) in queued
    assert not {str(s) for s in skipped} & set(queued)


async def test_refresh_never_touches_a_stale_or_edited_suggestion(
    client: AsyncClient, login, owner_sql
) -> None:
    """Review finding 10: the compare-and-set itself, at the SQL level."""
    tenant, connection, _ = await mapped(client, login, owner_sql)
    snap = await stored(tenant, connection, "three_tier")
    assert await build.derive_snapshot(tenant, snap) == "built"
    shop = "stack:111122223333:us-east-1:shop-prod"
    read = "SELECT name, rules, version, edited, status FROM map_group WHERE id = %s"
    [(gid,)] = owner_sql(
        "SELECT id FROM map_group WHERE seed_key = %s AND connection_id = %s",
        shop,
        str(connection),
    )
    new_rules = json.dumps({"schema": 1, "match": {"component_seed": "x"}})

    async def refresh(version: int) -> int:
        async with get_sessionmaker()() as session, session.begin():
            await scope(session, tenant_id=tenant)
            done = await session.execute(
                build.REFRESH_SUGGESTION,
                {"id": gid, "v": version, "name": "renamed", "rules": new_rules},
            )
            return int(done.rowcount)  # type: ignore[attr-defined]

    before = owner_sql(read, str(gid))
    assert before[0][2:] == (1, False, "suggested")
    assert await refresh(version=0) == 0  # stale version
    assert owner_sql(read, str(gid)) == before
    owner_sql("UPDATE map_group SET edited = true WHERE id = %s", str(gid))
    edited = owner_sql(read, str(gid))
    assert await refresh(version=1) == 0  # the customer edited it
    assert owner_sql(read, str(gid)) == edited
    owner_sql(
        "UPDATE map_group SET edited = false, status = 'confirmed', confirmed_at = now() "
        "WHERE id = %s",
        str(gid),
    )
    confirmed = owner_sql(read, str(gid))
    assert await refresh(version=1) == 0  # decided
    assert owner_sql(read, str(gid)) == confirmed
    owner_sql("UPDATE map_group SET status = 'suggested' WHERE id = %s", str(gid))
    assert await refresh(version=1) == 1  # the one case it writes
    name, _, version, _, _ = owner_sql(read, str(gid))[0]
    assert (name, version) == ("renamed", 2)
    assert await refresh(version=2) == 0  # nothing changed: no version bump


async def test_cancelled_build_counts_and_recording_never_masks_the_error(
    client: AsyncClient, login, owner_sql, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Re-review C: a job deadline cancels the build; that is a failed attempt too. And when
    recording the failure itself fails, the build's own error is what is raised."""
    import asyncio

    tenant, connection, _ = await mapped(client, login, owner_sql)
    snap = await stored(tenant, connection, "serverless")

    async def cancelled(*_: Any) -> None:
        raise asyncio.CancelledError

    monkeypatch.setattr(build, "_write_graph", cancelled)
    with pytest.raises(asyncio.CancelledError):
        await build.derive_snapshot(tenant, snap)
    assert owner_sql(
        "SELECT build_attempts, build_error FROM map_snapshot WHERE id = %s", str(snap)
    ) == [(1, "CancelledError")]

    async def broken(*_: Any) -> None:
        raise ValueError("the build's own error")

    async def unrecordable(*_: Any) -> None:
        raise RuntimeError("the database went away")

    monkeypatch.setattr(build, "_write_graph", broken)
    monkeypatch.setattr(build, "_record_failure", unrecordable)
    with pytest.raises(ValueError, match="own error"):
        await build.derive_snapshot(tenant, snap)


async def test_rejected_component_holds_across_builds_when_its_seed_is_gone(
    client: AsyncClient, login, owner_sql
) -> None:
    """Re-review D at the database: the last memberships are read back for the match."""
    tenant, connection, _ = await mapped(client, login, owner_sql)
    first = await stored(tenant, connection, "messy")
    assert await build.derive_snapshot(tenant, first) == "built"
    nodes = list(account("messy").nodes)
    web_alb = named(nodes, "web-alb").node_id
    owner_sql(
        "UPDATE map_group SET status = 'rejected', rejected_at = now() "
        "WHERE connection_id = %s AND seed_key = %s",
        str(connection),
        f"component:{web_alb}",
    )
    second = await stored(tenant, connection, "messy", [n for n in nodes if n.node_id != web_alb])
    assert await build.derive_snapshot(tenant, second) == "built"
    web_1 = named(nodes, "web-1").node_id
    assert not [k for k in groups(owner_sql, connection) if k == f"component:{web_1}"]
    assert not [r for r in memberships(owner_sql, second) if r[1] == web_1]


async def test_shared_use_confidence_is_stored(client: AsyncClient, login, owner_sql) -> None:
    """Re-review E at the database: a self-reference-only shared use is stored as low."""
    from test_costmap_grouping import default_sg

    tenant, connection, _ = await mapped(client, login, owner_sql)
    nodes = default_sg(list(account("messy").nodes))
    snap = await stored(tenant, connection, "messy", nodes)
    assert await build.derive_snapshot(tenant, snap) == "built"
    db = named(nodes, "shop-db").node_id
    rows = owner_sql(
        "SELECT role, confidence, reason FROM map_membership WHERE snapshot_id = %s "
        "AND node_id = %s ORDER BY role",
        str(snap),
        db,
    )
    assert [r[:2] for r in rows] == [("shared_use", "low"), ("shared_use", "low")]
    nat = node_id(ACCOUNT, REGION, "nat-0c0m000000000001")
    infra = owner_sql(
        "SELECT DISTINCT confidence FROM map_membership WHERE snapshot_id = %s AND node_id = %s",
        str(snap),
        nat,
    )
    assert infra == [(None,)]  # configuration, not inference


async def test_confirmed_component_keeps_its_resources_when_its_seed_is_deleted(
    client: AsyncClient, login, owner_sql
) -> None:
    """Final review 1 at the database: confirm, delete the seed node, rebuild."""
    tenant, connection, _ = await mapped(client, login, owner_sql)
    first = await stored(tenant, connection, "messy")
    assert await build.derive_snapshot(tenant, first) == "built"
    nodes = list(account("messy").nodes)
    web_alb = named(nodes, "web-alb").node_id
    [(gid,)] = owner_sql(
        "UPDATE map_group SET status = 'confirmed', confirmed_at = now(), "
        "confirmed_without_edit = true WHERE connection_id = %s AND seed_key = %s RETURNING id",
        str(connection),
        f"component:{web_alb}",
    )
    second = await stored(tenant, connection, "messy", [n for n in nodes if n.node_id != web_alb])
    assert await build.derive_snapshot(tenant, second) == "built"
    held = owner_sql(
        "SELECT node_id FROM map_membership WHERE snapshot_id = %s AND group_id = %s "
        "AND role = 'member'",
        str(second),
        str(gid),
    )
    assert {named(nodes, "web-1").node_id, named(nodes, "web-tg").node_id} <= {r[0] for r in held}
    [(seen,)] = owner_sql("SELECT last_seen_snapshot_id FROM map_group WHERE id = %s", str(gid))
    assert seen == second


async def test_unedited_component_suggestion_follows_its_current_seed(
    client: AsyncClient, login, owner_sql
) -> None:
    """Final review 1: the stored rules of an unedited suggestion name the current seed."""
    from test_costmap_grouping import with_dev_alb

    tenant, connection, _ = await mapped(client, login, owner_sql)
    first = await stored(tenant, connection, "messy")
    assert await build.derive_snapshot(tenant, first) == "built"
    nodes = list(account("messy").nodes)
    dev = next(n for n in nodes if n.kind == "ec2_instance" and "dev" in n.native_id).node_id
    key = f"component:{dev}"
    changed = with_dev_alb(nodes)
    second = await stored(tenant, connection, "messy", changed)
    assert await build.derive_snapshot(tenant, second) == "built"
    dev_alb = named(changed, "dev-alb").node_id
    [(rules, version)] = owner_sql(
        "SELECT rules, version FROM map_group WHERE connection_id = %s AND seed_key = %s",
        str(connection),
        key,
    )
    assert rules["match"]["component_seed"] == dev_alb
    assert version == 2


async def test_confirmed_component_is_reseeded_and_holds_once_old_snapshots_are_pruned(
    client: AsyncClient, login, owner_sql
) -> None:
    """PR B (TODO from PR A): the stored component_seed moves to a live member, so the group
    keeps its resources after retention deletes the snapshot it was last seen in."""
    tenant, connection, _ = await mapped(client, login, owner_sql)
    first = await stored(tenant, connection, "messy")
    assert await build.derive_snapshot(tenant, first) == "built"
    nodes = list(account("messy").nodes)
    web_alb = named(nodes, "web-alb").node_id
    [(gid, version)] = owner_sql(
        "UPDATE map_group SET status = 'confirmed', confirmed_at = now(), "
        "confirmed_without_edit = true WHERE connection_id = %s AND seed_key = %s "
        "RETURNING id, version",
        str(connection),
        f"component:{web_alb}",
    )
    gone = [n for n in nodes if n.node_id != web_alb]
    second = await stored(tenant, connection, "messy", gone)
    assert await build.derive_snapshot(tenant, second) == "built"
    [(rules, after, key)] = owner_sql(
        "SELECT rules, version, seed_key FROM map_group WHERE id = %s", str(gid)
    )
    seed = rules["match"]["component_seed"]
    assert seed != web_alb and seed in {n.node_id for n in gone}
    assert (after, key) == (version, f"component:{web_alb}")  # identity and version kept
    # Retention prunes both older snapshots; the next build still finds the group's nodes.
    owner_sql("DELETE FROM map_snapshot WHERE id IN (%s, %s)", str(first), str(second))
    third = await stored(tenant, connection, "messy", gone)
    assert await build.derive_snapshot(tenant, third) == "built"
    held = owner_sql(
        "SELECT node_id FROM map_membership WHERE snapshot_id = %s AND group_id = %s "
        "AND role = 'member'",
        str(third),
        str(gid),
    )
    assert {named(nodes, "web-1").node_id, named(nodes, "web-tg").node_id} <= {r[0] for r in held}


async def test_merged_component_is_reseeded_and_holds_once_old_snapshots_are_pruned(
    client: AsyncClient, login, owner_sql
) -> None:
    """Review finding 10: the build stores the live seed of a merged-in component (any_of)."""
    tenant, connection, _ = await mapped(client, login, owner_sql)
    first = await stored(tenant, connection, "messy")
    assert await build.derive_snapshot(tenant, first) == "built"
    nodes = list(account("messy").nodes)
    admin_alb, web_alb = named(nodes, "admin-alb").node_id, named(nodes, "web-alb").node_id
    rules = {"match": {"component_seed": admin_alb, "any_of": [{"component_seed": web_alb}]}}
    [(gid, version)] = owner_sql(
        "UPDATE map_group SET status = 'confirmed', confirmed_at = now(), edited = true, "
        "rules = %s::jsonb WHERE connection_id = %s AND seed_key = %s RETURNING id, version",
        json.dumps(rules),
        str(connection),
        f"component:{admin_alb}",
    )
    owner_sql(
        "UPDATE map_group SET status = 'rejected', merged_into = %s WHERE connection_id = %s "
        "AND seed_key = %s",
        str(gid),
        str(connection),
        f"component:{web_alb}",
    )
    assert await build.derive_snapshot(tenant, await stored(tenant, connection, "messy")) == "built"
    gone = [n for n in nodes if n.node_id != web_alb]
    second = await stored(tenant, connection, "messy", gone)
    assert await build.derive_snapshot(tenant, second) == "built"
    [(after, now_version)] = owner_sql(
        "SELECT rules, version FROM map_group WHERE id = %s", str(gid)
    )
    seed = after["match"]["any_of"][0]["component_seed"]
    assert seed != web_alb and seed in {n.node_id for n in gone}
    assert after["match"]["component_seed"] == admin_alb and now_version == version
    owner_sql("DELETE FROM map_snapshot WHERE connection_id = %s", str(connection))  # retention
    third = await stored(tenant, connection, "messy", gone)
    assert await build.derive_snapshot(tenant, third) == "built"
    held = owner_sql(
        "SELECT node_id FROM map_membership WHERE snapshot_id = %s AND group_id = %s "
        "AND role = 'member'",
        str(third),
        str(gid),
    )
    assert {named(nodes, "web-1").node_id, admin_alb} <= {r[0] for r in held}
