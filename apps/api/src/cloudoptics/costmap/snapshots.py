"""Map snapshot storage (ADR-023 section 8): one immutable snapshot per discovery run.

A snapshot is inserted as ``running``, then gets its nodes and verdict in one transaction with
retention (S15). Readers use the newest ``succeeded`` or ``partial`` snapshot, so a running or
failed one never replaces a good map, and retention never deletes that one.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Sequence
from typing import Any, cast

from sqlalchemy import CursorResult, text
from sqlalchemy.ext.asyncio import AsyncSession

from cloudoptics.costmap.model import MapNodeRecord
from cloudoptics.platform.db import get_sessionmaker, scope
from cloudoptics.platform.ids import uuid7

NODE_BATCH = 500
KEEP_SNAPSHOTS = 3
INTERRUPTED = json.dumps({"note": "interrupted"})

MARK_INTERRUPTED = text(
    "UPDATE map_snapshot SET status = 'failed', finished_at = now(), "
    "coverage = coverage || CAST(:note AS jsonb) WHERE connection_id = :c "
    "AND status = 'running' AND started_at < now() - make_interval(secs => :secs)"
)
MARK_FAILED = text(
    "UPDATE map_snapshot SET status = 'failed', finished_at = now(), "
    "coverage = coverage || CAST(:note AS jsonb) WHERE id = :id AND status = 'running'"
)
INSERT_SNAPSHOT = text(
    "INSERT INTO map_snapshot (id, tenant_id, connection_id, status, collector_version) "
    "VALUES (:id, :t, :c, 'running', :v)"
)
INSERT_NODE = text(
    "INSERT INTO map_node (tenant_id, snapshot_id, node_id, kind, arn, native_id, account_id, "
    "region, az, vpc_id, subnet_id, name, tags, cfn_stack, attrs) VALUES (:t, :s, :node_id, "
    ":kind, :arn, :native_id, :account_id, :region, :az, :vpc_id, :subnet_id, :name, "
    "CAST(:tags AS jsonb), :cfn_stack, CAST(:attrs AS jsonb))"
)
FINISH_SNAPSHOT = text(
    "UPDATE map_snapshot SET status = :status, finished_at = now(), regions = :regions, "
    "node_count = :count, coverage = CAST(:coverage AS jsonb) "
    "WHERE id = :id AND status = 'running'"
)
# Everything beyond the newest three, except the newest good snapshot (readers fall back to it)
# and any snapshot a deployment-advice report points to (ADR-023 §8 retention; migration 0066).
RETENTION = text(
    "DELETE FROM map_snapshot WHERE connection_id = :c AND id NOT IN (SELECT id FROM "
    "map_snapshot WHERE connection_id = :c ORDER BY started_at DESC, id DESC LIMIT :keep) "
    "AND id IS DISTINCT FROM (SELECT id FROM map_snapshot WHERE connection_id = :c "
    "AND status IN ('succeeded', 'partial') ORDER BY started_at DESC, id DESC LIMIT 1) "
    "AND NOT EXISTS (SELECT 1 FROM map_report r WHERE r.snapshot_id = map_snapshot.id)"
)


async def mark_interrupted(
    session: AsyncSession, connection_id: uuid.UUID, older_than_s: float
) -> None:
    """Runs still ``running`` after ``older_than_s`` died with their worker (S8, S16)."""
    await session.execute(
        MARK_INTERRUPTED, {"c": connection_id, "secs": older_than_s, "note": INTERRUPTED}
    )


async def start(
    session: AsyncSession, tenant_id: uuid.UUID, connection_id: uuid.UUID, version: str
) -> uuid.UUID:
    snapshot_id = uuid7()
    await session.execute(
        INSERT_SNAPSHOT, {"id": snapshot_id, "t": tenant_id, "c": connection_id, "v": version}
    )
    return snapshot_id


async def fail(tenant_id: uuid.UUID, snapshot_id: uuid.UUID) -> None:
    """The run stopped (cancelled, or a bug): say so now rather than at the next run."""
    async with get_sessionmaker()() as session, session.begin():
        await scope(session, tenant_id=tenant_id)
        await session.execute(MARK_FAILED, {"id": snapshot_id, "note": INTERRUPTED})


def node_rows(
    tenant_id: uuid.UUID, snapshot_id: uuid.UUID, nodes: Sequence[MapNodeRecord]
) -> list[dict[str, Any]]:
    return [
        {
            "t": tenant_id,
            "s": snapshot_id,
            "node_id": n.node_id,
            "kind": n.kind,
            "arn": n.arn,
            "native_id": n.native_id,
            "account_id": n.account_id,
            "region": n.region,
            "az": n.az,
            "vpc_id": n.vpc_id,
            "subnet_id": n.subnet_id,
            "name": n.name,
            "tags": json.dumps(n.tags),
            "cfn_stack": n.cfn_stack,
            "attrs": json.dumps(n.attrs, default=str),
        }
        for n in nodes
    ]


class _AlreadyFailedError(Exception):
    """The run was marked failed before it finished: its transaction rolls back."""


async def finish(
    tenant_id: uuid.UUID,
    connection_id: uuid.UUID,
    snapshot_id: uuid.UUID,
    *,
    nodes: Sequence[MapNodeRecord],
    status: str,
    regions: Sequence[str],
    coverage: dict[str, Any],
) -> None:
    """Nodes (in batches), the verdict and retention, in one transaction (S15). The
    connection's group lock is taken after the node batches, just before the verdict and
    retention (#172 review I4; round 2: not held through thousands of node inserts), and before
    the snapshot row's update, as in builds and regroups: retention must not run while a report
    is being inserted for a snapshot it would delete."""
    from cloudoptics.costmap import build  # build imports this module

    try:
        async with get_sessionmaker()() as session, session.begin():
            await scope(session, tenant_id=tenant_id)
            for start_at in range(0, len(nodes), NODE_BATCH):
                batch = nodes[start_at : start_at + NODE_BATCH]
                await session.execute(INSERT_NODE, node_rows(tenant_id, snapshot_id, batch))
            await build.lock_connection(session, connection_id)
            done = await session.execute(
                FINISH_SNAPSHOT,
                {
                    "id": snapshot_id,
                    "status": status,
                    "regions": sorted(regions),
                    "count": len(nodes),
                    "coverage": json.dumps(coverage),
                },
            )
            if cast(CursorResult[Any], done).rowcount == 0:
                # The run was already marked failed (stale clean-up): roll the nodes back.
                raise _AlreadyFailedError
            await session.execute(RETENTION, {"c": connection_id, "keep": KEEP_SNAPSHOTS})
    except _AlreadyFailedError:
        return
