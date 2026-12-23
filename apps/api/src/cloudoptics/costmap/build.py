"""Build a snapshot's graph and applications (ADR-023 sections 3, 4 and 8; cost map stage 2).

``derive_snapshot`` runs once per good snapshot, after discovery stored it: it writes the
snapshot's edges, its synthetic ``asg`` nodes and its subnets' types, marks the snapshot built
with ``GRAPH_VERSION``, and, when the snapshot is its connection's newest good one, regroups.

``regroup`` assigns the newest snapshot's nodes to applications (``grouping.assign``) and stores
the result: new suggestions, refreshed unedited suggestions (compare-and-set on ``version``),
``last_seen_snapshot_id``, and the snapshot's memberships. The group routes (stage 2 Task 7)
call it too, after a customer's decision.

Both take the connection's advisory lock (``lock_connection``) first, then the snapshot row lock
(``FOR UPDATE``), as the routes do, so a build never interleaves with a customer's edit of the
same connection's groups, even when the two work on different snapshots: the edit either lands
first (the build then reads its rules) or waits. A confirmed, edited or rejected group is never
changed here, and a confirmed group that matches nothing is kept with no members.

Reads the database only: no AWS calls (S1). Every statement is a module constant (S7).
"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from collections.abc import Sequence
from dataclasses import replace
from typing import Any, Literal, cast

import procrastinate
from pydantic import ValidationError
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from cloudoptics.costmap import snapshots
from cloudoptics.costmap.graph import GRAPH_VERSION, Edge, Graph, derive
from cloudoptics.costmap.grouping import (
    DEFAULT_SETTINGS,
    Assignment,
    GroupState,
    Settings,
    assign,
)
from cloudoptics.costmap.model import MapNodeRecord
from cloudoptics.costmap.rules import GroupRules, Match
from cloudoptics.platform.db import get_sessionmaker, scope
from cloudoptics.platform.ids import uuid7
from cloudoptics.platform.jobs import defer_once
from cloudoptics.platform.settings import get_settings

log = logging.getLogger(__name__)

BATCH = 500
#: Failed builds of one snapshot for one GRAPH_VERSION before the sweep stops queueing it.
MAX_BUILD_ATTEMPTS = 3
BUILD_TASK = "costmap:costmap.build"
BuildResult = Literal["built", "gone", "skipped"]
GOOD = ("succeeded", "partial")

# One writer of a connection's groups at a time (S21), taken before any snapshot or group row
# lock: a route locks the snapshot it regroups, and a build of a newer one would otherwise read
# the groups before the route's decision commits.
LOCK_CONNECTION = text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))")
SNAPSHOT_CONNECTION = text("SELECT connection_id FROM map_snapshot WHERE id = :s")
LOCK_SNAPSHOT = text(
    "SELECT id, connection_id, status, graph_version, coverage FROM map_snapshot "
    "WHERE id = :s FOR UPDATE"
)
# The same order as the S1 screens' LATEST: the newest good snapshot is what they show.
NEWEST_GOOD = text(
    "SELECT id FROM map_snapshot WHERE connection_id = :c "
    "AND status IN ('succeeded', 'partial') ORDER BY started_at DESC, id DESC LIMIT 1"
)
# What a regroup works on: the newest good snapshot, or, when its build failed, the newest
# built one (what the screens show).
NEWEST_GOOD_STATE = text(
    "SELECT id, graph_version, build_error FROM map_snapshot WHERE connection_id = :c "
    "AND status IN ('succeeded', 'partial') ORDER BY started_at DESC, id DESC LIMIT 1"
)
NEWEST_BUILT_GOOD = text(
    "SELECT id FROM map_snapshot WHERE connection_id = :c AND status IN ('succeeded', 'partial') "
    "AND graph_version IS NOT NULL ORDER BY started_at DESC, id DESC LIMIT 1"
)
MARK_REGROUPED = text("UPDATE map_snapshot SET regrouped_at = now() WHERE id = :s")
SELECT_NODES = text(
    "SELECT node_id, kind, arn, native_id, account_id, region, az, vpc_id, subnet_id, name, "
    "tags, cfn_stack, attrs, subnet_type FROM map_node WHERE snapshot_id = :s ORDER BY node_id"
)
DELETE_EDGES = text("DELETE FROM map_edge WHERE snapshot_id = :s")
# Synthetic nodes only: the collectors never produce an asg node (stage 2 Task 2).
DELETE_SYNTHETIC = text("DELETE FROM map_node WHERE snapshot_id = :s AND kind = 'asg'")
INSERT_EDGE = text(
    "INSERT INTO map_edge (tenant_id, snapshot_id, src, dst, kind, provenance, evidence, "
    "confidence) VALUES (:t, :s, :src, :dst, :kind, :provenance, :evidence, :confidence)"
)
SET_SUBNET_TYPE = text(
    "UPDATE map_node SET subnet_type = :type WHERE snapshot_id = :s AND node_id = :n"
)
MARK_BUILT = text(
    "UPDATE map_snapshot SET graph_version = :v, built_at = now(), build_error = NULL WHERE id = :s"
)
# In its own transaction after the build's rolled back; the error type only (S13).
MARK_BUILD_FAILED = text(
    "UPDATE map_snapshot SET build_attempts = CASE WHEN build_attempted_version = :v "
    "THEN build_attempts + 1 ELSE 1 END, build_attempted_version = :v, build_error = :e "
    "WHERE id = :s"
)
SELECT_EDGES = text(
    "SELECT src, dst, kind, provenance, evidence, confidence FROM map_edge "
    "WHERE snapshot_id = :s ORDER BY src, dst, kind"
)
SELECT_GROUPS = text(
    "SELECT id, seed_key, signal, status, edited, rules, confirmed_at, name, version "
    "FROM map_group WHERE connection_id = :c ORDER BY id"
)
# What each component group, or group with merged-in criteria, last held: its members in the
# snapshot it was last seen in (kept while retention keeps that snapshot), and its baseline.
SELECT_LAST_MEMBERS = text(
    "SELECT g.id, m.node_id FROM map_group g JOIN map_membership m ON m.group_id = g.id "
    "AND m.snapshot_id = g.last_seen_snapshot_id AND m.role = 'member' "
    "WHERE g.connection_id = :c AND (g.signal = 'component' OR jsonb_array_length("
    "COALESCE(g.rules->'match'->'any_of', '[]'::jsonb)) > 0) "
    "UNION SELECT g.id, b.node_id FROM map_group g, unnest(g.baseline) AS b(node_id) "
    "WHERE g.connection_id = :c AND (g.signal = 'component' OR jsonb_array_length("
    "COALESCE(g.rules->'match'->'any_of', '[]'::jsonb)) > 0)"
)
SELECT_SETTINGS = text("SELECT app_tag_keys, env_tag_keys FROM map_setting WHERE tenant_id = :t")
INSERT_GROUP = text(
    "INSERT INTO map_group (id, tenant_id, connection_id, seed_key, name, suggested_name, "
    "signal, rules, status, shared, confirmed_at, last_seen_snapshot_id) VALUES (:id, :t, :c, "
    ":seed, :name, :name, :signal, CAST(:rules AS jsonb), :status, :shared, "
    "CASE WHEN :shared THEN now() END, :s) "
    "ON CONFLICT (connection_id, seed_key) DO NOTHING RETURNING id"
)
SELECT_GROUP_ID = text("SELECT id FROM map_group WHERE connection_id = :c AND seed_key = :seed")
# Compare-and-set: a suggestion the customer has edited, confirmed or rejected since it was read
# (or that a route changed: version) is left alone.
REFRESH_SUGGESTION = text(
    "UPDATE map_group SET name = :name, suggested_name = :name, rules = CAST(:rules AS jsonb), "
    "version = version + 1, updated_at = now() WHERE id = :id AND status = 'suggested' "
    "AND edited = false AND version = :v AND (name IS DISTINCT FROM :name "
    "OR suggested_name IS DISTINCT FROM :name OR rules IS DISTINCT FROM CAST(:rules AS jsonb))"
)
MARK_SEEN = text(
    "UPDATE map_group SET last_seen_snapshot_id = :s WHERE id = ANY(:ids) "
    "AND last_seen_snapshot_id IS DISTINCT FROM :s"
)
# A decided component group whose seed node is gone takes a live one (grouping reseeds). Its
# seed key (identity) and version stay: the component it selects is the same, so a customer's
# open page is not made stale, and a route reads the rules afresh under the snapshot lock.
RESEED = text(
    "UPDATE map_group SET rules = jsonb_set(rules, '{match,component_seed}', to_jsonb("
    "CAST(:seed AS text))), updated_at = now() WHERE id = :id AND signal = 'component' "
    "AND rules->'match'->>'component_seed' IS DISTINCT FROM :seed"
)
# The same for a component merged into the group (``any_of`` entry :path).
RESEED_ANY_OF = text(
    "UPDATE map_group SET rules = jsonb_set(rules, CAST(:path AS text[]), to_jsonb("
    "CAST(:seed AS text))), updated_at = now() WHERE id = :id "
    "AND rules #>> CAST(:path AS text[]) IS NOT NULL "
    "AND rules #>> CAST(:path AS text[]) IS DISTINCT FROM :seed"
)
DELETE_MEMBERSHIPS = text("DELETE FROM map_membership WHERE snapshot_id = :s")
INSERT_MEMBERSHIP = text(
    "INSERT INTO map_membership (tenant_id, snapshot_id, group_id, node_id, role, reason, "
    "also_matches, confidence) VALUES (:t, :s, :g, :n, :role, :reason, "
    "CAST(:also AS uuid[]), :confidence)"
)


def _record(row: Any) -> MapNodeRecord:
    return MapNodeRecord(
        node_id=row.node_id,
        kind=row.kind,
        native_id=row.native_id,
        account_id=str(row.account_id).strip(),
        region=row.region,
        arn=row.arn,
        az=row.az,
        vpc_id=row.vpc_id,
        subnet_id=row.subnet_id,
        name=row.name,
        tags=dict(row.tags or {}),
        cfn_stack=row.cfn_stack,
        attrs=dict(row.attrs or {}),
    )


async def _batches(session: AsyncSession, statement: Any, rows: Sequence[dict[str, Any]]) -> None:
    for start in range(0, len(rows), BATCH):
        await session.execute(statement, list(rows[start : start + BATCH]))


async def lock_connection(session: AsyncSession, connection_id: uuid.UUID) -> None:
    """Hold the connection's group lock until the transaction ends (re-entrant)."""
    await session.execute(LOCK_CONNECTION, {"k": f"costmap-groups:{connection_id}"})


async def _lock_snapshot(session: AsyncSession, snapshot_id: uuid.UUID) -> Any:
    """The connection lock, then the snapshot row lock; None when the snapshot is gone."""
    connection_id = (await session.execute(SNAPSHOT_CONNECTION, {"s": snapshot_id})).scalar()
    if connection_id is None:
        return None
    await lock_connection(session, connection_id)
    return (await session.execute(LOCK_SNAPSHOT, {"s": snapshot_id})).first()


async def newest_good_snapshot(session: AsyncSession, connection_id: uuid.UUID) -> uuid.UUID | None:
    found = (await session.execute(NEWEST_GOOD, {"c": connection_id})).scalar()
    return cast(uuid.UUID | None, found)


TargetState = Literal["ready", "none", "building", "failed"]


async def regroup_target(
    session: AsyncSession, connection_id: uuid.UUID
) -> tuple[uuid.UUID | None, TargetState]:
    """The snapshot a regroup of the connection works on, for decisions and settings alike.

    ``ready``: the newest good snapshot is built; or its build failed and an older one is (the
    hourly re-check rebuilds the failed one with the change in place). ``building``: the newest
    is being built and its build regroups. ``failed``: its build failed and nothing is built.
    ``none``: no good snapshot. Call it under the connection lock.
    """
    newest = (await session.execute(NEWEST_GOOD_STATE, {"c": connection_id})).first()
    if newest is None:
        return None, "none"
    if newest.graph_version is not None:
        return newest.id, "ready"
    if newest.build_error is None:
        return None, "building"
    built = (await session.execute(NEWEST_BUILT_GOOD, {"c": connection_id})).scalar()
    return (built, "ready") if built is not None else (None, "failed")


async def _write_graph(
    session: AsyncSession, tenant_id: uuid.UUID, snapshot_id: uuid.UUID, coverage: Any
) -> None:
    await session.execute(DELETE_EDGES, {"s": snapshot_id})
    await session.execute(DELETE_SYNTHETIC, {"s": snapshot_id})
    rows = (await session.execute(SELECT_NODES, {"s": snapshot_id})).all()
    nodes = [_record(r) for r in rows]
    graph = derive(nodes, str(snapshot_id), coverage or {})
    if graph.synthetic:
        await _batches(
            session,
            snapshots.INSERT_NODE,
            snapshots.node_rows(tenant_id, snapshot_id, graph.synthetic),
        )
    edges = [
        {
            "t": tenant_id,
            "s": snapshot_id,
            "src": e.src,
            "dst": e.dst,
            "kind": e.kind,
            "provenance": e.provenance,
            "evidence": e.evidence,
            "confidence": e.confidence,
        }
        for e in graph.edges
    ]
    await _batches(session, INSERT_EDGE, edges)
    types = [
        {"s": snapshot_id, "n": node, "type": kind} for node, kind in graph.subnet_types.items()
    ]
    await _batches(session, SET_SUBNET_TYPE, types)
    await session.execute(MARK_BUILT, {"s": snapshot_id, "v": GRAPH_VERSION})


async def derive_snapshot(tenant_id: uuid.UUID, snapshot_id: uuid.UUID) -> BuildResult:
    """Build one snapshot's graph, then regroup when it is its connection's newest good one.

    ``gone``: retention deleted it before the build ran. ``skipped``: not a good snapshot, or
    already built with this ``GRAPH_VERSION``.
    """
    try:
        async with get_sessionmaker()() as session, session.begin():
            await scope(session, tenant_id=tenant_id)
            snap = await _lock_snapshot(session, snapshot_id)
            if snap is None:
                return "gone"
            if snap.status not in GOOD or snap.graph_version == GRAPH_VERSION:
                return "skipped"
            await _write_graph(session, tenant_id, snapshot_id, snap.coverage)
            connection_id = snap.connection_id
            newest = await newest_good_snapshot(session, connection_id) == snapshot_id
            if newest:
                await regroup(session, tenant_id, snapshot_id)
    except (Exception, asyncio.CancelledError) as exc:  # a job deadline cancels: count it too
        try:
            await _record_failure(tenant_id, snapshot_id, type(exc).__name__)
        except Exception as record_exc:  # never mask the build's own error; ids only (S13)
            log.warning(
                "costmap snapshot %s: failed build not recorded (%s)",
                snapshot_id,
                type(record_exc).__name__,
            )
        raise
    log.info("costmap snapshot %s built (%s)", snapshot_id, GRAPH_VERSION)
    if newest:
        await _start_cost(tenant_id, connection_id)
        await _start_scaling(tenant_id, connection_id, snapshot_id)
    return "built"


async def _start_cost(tenant_id: uuid.UUID, connection_id: uuid.UUID) -> None:
    """Cost the newly built map (stage 3). A failure never fails the build: the hourly sweep
    costs a visible map that is not costed with this COST_VERSION."""
    from cloudoptics.costmap import jobs

    try:
        await jobs.start_cost(tenant_id, connection_id)
    except Exception as exc:  # ids and the error type only (S13)
        log.warning(
            "costmap costs of connection %s not computed (%s)", connection_id, type(exc).__name__
        )


async def _start_scaling(
    tenant_id: uuid.UUID, connection_id: uuid.UUID, snapshot_id: uuid.UUID
) -> None:
    """Read the built map's scaling settings (S5b.1) after the build, which made its Auto
    Scaling group nodes. A failure never fails the build: the next daily build reads them."""
    from cloudoptics.costmap import jobs

    try:
        await jobs.start_scaling(tenant_id, connection_id, snapshot_id)
    except Exception as exc:  # ids and the error type only (S13)
        log.warning(
            "costmap scaling of snapshot %s (connection %s) not read (%s)",
            snapshot_id,
            connection_id,
            type(exc).__name__,
        )


async def _record_failure(tenant_id: uuid.UUID, snapshot_id: uuid.UUID, error: str) -> None:
    """Count a failed build for this GRAPH_VERSION (the sweep backs off), in a transaction of
    its own: the build's own rolled back."""
    async with get_sessionmaker()() as session, session.begin():
        await scope(session, tenant_id=tenant_id)
        await session.execute(
            MARK_BUILD_FAILED, {"s": snapshot_id, "v": GRAPH_VERSION, "e": error[:200]}
        )


def _state(row: Any) -> GroupState:
    """The stored group; one whose rules no longer validate holds its seed and claims nothing
    (it is logged by id, never fails the build for every other group)."""
    try:
        rules = GroupRules.model_validate(row.rules)
    except ValidationError as exc:
        log.warning(
            "costmap group %s has rules that do not validate (%s): left as it is",
            row.id,
            type(exc).__name__,
        )
        return GroupState(
            id=str(row.id),
            seed_key=row.seed_key,
            signal=row.signal,
            status="rejected",  # in this assignment only: nothing is written back
            edited=True,
            rules=GroupRules(match=Match()),
            confirmed_at=row.confirmed_at,
            name=row.name,
        )
    return GroupState(
        id=str(row.id),
        seed_key=row.seed_key,
        signal=row.signal,
        status=row.status,
        edited=row.edited,
        rules=rules,
        confirmed_at=row.confirmed_at,
        name=row.name,
    )


async def _settings(session: AsyncSession, tenant_id: uuid.UUID) -> Settings:
    row = (await session.execute(SELECT_SETTINGS, {"t": tenant_id})).first()
    if row is None:
        return DEFAULT_SETTINGS
    return Settings(app_tag_keys=tuple(row.app_tag_keys), env_tag_keys=tuple(row.env_tag_keys))


async def _load(
    session: AsyncSession, tenant_id: uuid.UUID, snapshot_id: uuid.UUID, connection_id: uuid.UUID
) -> tuple[Assignment, list[Any]]:
    rows = (await session.execute(SELECT_NODES, {"s": snapshot_id})).all()
    nodes = [_record(r) for r in rows]
    edges = tuple(
        Edge(r.src, r.dst, r.kind, r.provenance, r.evidence, r.confidence)
        for r in (await session.execute(SELECT_EDGES, {"s": snapshot_id})).all()
    )
    # Stored asg nodes are ordinary nodes here: the graph was built with them.
    graph = Graph(
        edges=edges,
        subnet_types={r.node_id: r.subnet_type for r in rows if r.kind == "subnet"},
        synthetic=(),
        unknown=frozenset(),
    )
    groups = (await session.execute(SELECT_GROUPS, {"c": connection_id})).all()
    last: dict[str, set[str]] = {}
    for gid, node in (await session.execute(SELECT_LAST_MEMBERS, {"c": connection_id})).all():
        last.setdefault(str(gid), set()).add(node)
    states = [_state(g) for g in groups]
    states = [replace(s, last_members=frozenset(last.get(s.id, ()))) for s in states]
    settings = await _settings(session, tenant_id)
    return assign(nodes, graph, states, settings), list(groups)


async def regroup(session: AsyncSession, tenant_id: uuid.UUID, snapshot_id: uuid.UUID) -> bool:
    """Assign the snapshot's nodes to applications and store it; False when it is gone.

    Runs in the caller's transaction, scoped to ``tenant_id``. Takes the connection lock, then
    the snapshot row lock (both held already when a route or a build calls it).
    """
    snap = await _lock_snapshot(session, snapshot_id)
    if snap is None:
        return False
    connection_id = snap.connection_id
    result, groups = await _load(session, tenant_id, snapshot_id, connection_id)
    stored = {g.seed_key: g for g in groups}
    ids: dict[str, uuid.UUID] = {str(g.id): g.id for g in groups}
    for s in result.suggestions:
        rules = json.dumps(s.rules.dump(), sort_keys=True)
        group = stored.get(s.seed_key)
        if group is None:
            shared = s.signal == "shared"
            params = {
                "id": uuid7(),
                "t": tenant_id,
                "c": connection_id,
                "seed": s.seed_key,
                "name": s.name,
                "signal": s.signal,
                "rules": rules,
                "status": "confirmed" if shared else "suggested",
                "shared": shared,
                "s": snapshot_id,
            }
            new_id = (await session.execute(INSERT_GROUP, params)).scalar()
            if new_id is None:  # another regroup of this connection stored it first
                new_id = (
                    await session.execute(SELECT_GROUP_ID, {"c": connection_id, "seed": s.seed_key})
                ).scalar_one()
            ids[s.seed_key] = new_id
        elif group.status == "suggested" and not group.edited:
            await session.execute(
                REFRESH_SUGGESTION,
                {"id": group.id, "v": group.version, "name": s.name, "rules": rules},
            )
    members = [
        {
            "t": tenant_id,
            "s": snapshot_id,
            "g": ids[m.group_key],
            "n": m.node_id,
            "role": m.role,
            "reason": m.reason,
            "confidence": m.confidence or None,
            # Review Focus 6: the other confirmed groups that also match, kept for the detail.
            "also": [
                uuid.UUID(g) for g in result.also_matches.get(m.node_id, ()) if m.role == "member"
            ],
        }
        for m in result.members
    ]
    for gid, seed in result.reseeds.items():
        await session.execute(RESEED, {"id": uuid.UUID(gid), "seed": seed})
    for gid, entries in result.any_of_reseeds.items():
        for index, seed in entries.items():
            path = ["match", "any_of", str(index), "component_seed"]
            await session.execute(RESEED_ANY_OF, {"id": uuid.UUID(gid), "path": path, "seed": seed})
    seen = sorted({cast(uuid.UUID, m["g"]) for m in members}, key=str)
    if seen:
        await session.execute(MARK_SEEN, {"s": snapshot_id, "ids": seen})
    await session.execute(DELETE_MEMBERSHIPS, {"s": snapshot_id})
    await _batches(session, INSERT_MEMBERSHIP, members)
    # With the settings of this transaction: the sweep compares it with map_setting.updated_at.
    await session.execute(MARK_REGROUPED, {"s": snapshot_id})
    # Stage 3: a decision re-splits shared costs in the same transaction (no-op before costs).
    from cloudoptics.costmap import costs

    await costs.apply_shares(session, tenant_id, snapshot_id)
    return True


async def regroup_connection(tenant_id: uuid.UUID, connection_id: uuid.UUID) -> bool:
    """Regroup the connection in a transaction of its own (after the map settings changed), on
    the snapshot ``regroup_target`` names. False when there is nothing to regroup: no good
    snapshot, the newest is being built (its build regroups with the current settings), or
    its build failed with nothing built before it."""
    async with get_sessionmaker()() as session, session.begin():
        await scope(session, tenant_id=tenant_id)
        await lock_connection(session, connection_id)
        target, _ = await regroup_target(session, connection_id)
        if target is None:
            return False
        return await regroup(session, tenant_id, target)


async def defer_build(
    app: procrastinate.App, tenant_id: str, connection_id: str, snapshot_id: str
) -> None:
    """Queue one build per snapshot. It shares the discovery's run lock, so it never runs while
    the same connection is discovered, and retention cannot delete the snapshot under it."""
    await defer_once(
        app,
        BUILD_TASK,
        f"costmap-build:{snapshot_id}",
        run_lock=f"costmap:{connection_id}",
        tenant_id=tenant_id,
        snapshot_id=snapshot_id,
    )


async def start_build(
    tenant_id: uuid.UUID, connection_id: uuid.UUID, snapshot_id: uuid.UUID
) -> str:
    """Build now (inline jobs: the build's result) or queue it (``queued``), as
    ``jobs.start_discover`` does for discoveries."""
    if get_settings().jobs_mode == "inline":
        return await derive_snapshot(tenant_id, snapshot_id)
    from cloudoptics.platform.jobs import get_job_app

    await defer_build(get_job_app(), str(tenant_id), str(connection_id), str(snapshot_id))
    return "queued"
