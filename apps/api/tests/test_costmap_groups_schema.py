"""Migration 0054 (ADR-023 section 8, cost map stage 2): edges, groups, memberships, answers
and the per-workspace tag keys, with the constraints that keep each row honest.

Rows are written as the schema owner (superuser), which bypasses RLS but not foreign keys or
checks: these tests prove the constraints alone keep a row from pointing across workspaces.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from typing import Any

import psycopg
import pytest
from httpx import AsyncClient
from test_data_deletion import account_id, connection, workspace

Sql = Callable[..., list[tuple[Any, ...]]]

NEW_TABLES = ("map_edge", "map_group", "map_membership", "map_group_answer", "map_setting")


def test_tables_exist_with_forced_rls(owner_sql: Sql) -> None:
    rows = owner_sql(
        "SELECT relname, relrowsecurity, relforcerowsecurity FROM pg_class "
        "WHERE relname = ANY(%s) AND relkind = 'r'",
        list(NEW_TABLES),
    )
    assert {r[0]: (r[1], r[2]) for r in rows} == {t: (True, True) for t in NEW_TABLES}
    policies = owner_sql(
        "SELECT tablename, qual, with_check FROM pg_policies "
        "WHERE policyname = 'tenant_isolation' AND tablename = ANY(%s)",
        list(NEW_TABLES),
    )
    assert {p[0] for p in policies} == set(NEW_TABLES)
    for _, using, check in policies:
        assert "app_current_tenant()" in using and "app_current_tenant()" in check
    columns = {
        (r[0], r[1])
        for r in owner_sql(
            "SELECT table_name, column_name FROM information_schema.columns "
            "WHERE table_name IN ('map_snapshot', 'map_node')"
        )
    }
    assert {
        ("map_snapshot", "graph_version"),
        ("map_snapshot", "built_at"),
        ("map_node", "subnet_type"),
    } <= columns
    # The app role may not delete the workspace's tag keys, only read and change them.
    grants = {
        r[0]
        for r in owner_sql(
            "SELECT privilege_type FROM information_schema.role_table_grants "
            "WHERE grantee = 'cloudoptics_app' AND table_name = 'map_setting'"
        )
    }
    assert grants == {"SELECT", "INSERT", "UPDATE"}


async def _seeded(client: AsyncClient, login, owner_sql: Sql) -> dict[str, str]:  # type: ignore[no-untyped-def]
    """A workspace with an AWS connection, a snapshot and one node."""
    tenant, headers = await workspace(client, login, "Map Groups Ltd")
    acct = account_id()
    conn = await connection(client, tenant, headers, acct)
    snap = str(uuid.uuid4())
    owner_sql(
        "INSERT INTO map_snapshot (id, tenant_id, connection_id, status, collector_version) "
        "VALUES (%s, %s, %s, 'succeeded', 's2.0')",
        snap,
        tenant,
        conn,
    )
    owner_sql(
        "INSERT INTO map_node (tenant_id, snapshot_id, node_id, kind, native_id, account_id) "
        "VALUES (%s, %s, 'n-1', 'ec2_instance', 'i-1', %s)",
        tenant,
        snap,
        acct,
    )
    return {"tenant": tenant, "conn": conn, "snap": snap, "account": acct}


GROUP = (
    "INSERT INTO map_group (id, tenant_id, connection_id, seed_key, name, signal, rules, status, "
    "shared, confirmed_at, confirmed_without_edit) VALUES (%s, %s, %s, %s, %s, %s, '{}', %s, %s, "
    "%s, %s)"
)


def _group(
    owner_sql: Sql,
    w: dict[str, str],
    *,
    signal: str = "stack",
    status: str = "suggested",
    shared: bool = False,
    confirmed: bool = False,
    without_edit: bool | None = None,
) -> str:
    gid = str(uuid.uuid4())
    owner_sql(
        GROUP,
        gid,
        w["tenant"],
        w["conn"],
        f"{signal}:{gid}",
        "shop",
        signal,
        status,
        shared,
        "2026-12-16T10:00:00Z" if confirmed else None,
        without_edit,
    )
    return gid


async def test_membership_cannot_point_at_another_workspaces_group(
    client: AsyncClient, login, owner_sql: Sql
) -> None:
    a = await _seeded(client, login, owner_sql)
    b = await _seeded(client, login, owner_sql)
    own, foreign = _group(owner_sql, a), _group(owner_sql, b)
    insert = (
        "INSERT INTO map_membership (tenant_id, snapshot_id, group_id, node_id, role, reason) "
        "VALUES (%s, %s, %s, 'n-1', 'member', 'stack shop-prod')"
    )
    owner_sql(insert, a["tenant"], a["snap"], own)  # its own group is fine
    with pytest.raises(psycopg.errors.ForeignKeyViolation):
        owner_sql(insert, a["tenant"], a["snap"], foreign)
    # Nor at another workspace's snapshot, nor at a node the snapshot does not hold.
    with pytest.raises(psycopg.errors.ForeignKeyViolation):
        owner_sql(insert.replace("'n-1'", "'n-2'"), a["tenant"], a["snap"], own)
    with pytest.raises(psycopg.errors.ForeignKeyViolation):
        owner_sql(insert, a["tenant"], b["snap"], own)
    # An edge and an answer are held to their own workspace the same way.
    with pytest.raises(psycopg.errors.ForeignKeyViolation):
        owner_sql(
            "INSERT INTO map_edge (tenant_id, snapshot_id, src, dst, kind, provenance, evidence) "
            "VALUES (%s, %s, 'a', 'b', 'targets', 'config', 'x')",
            a["tenant"],
            b["snap"],
        )
    with pytest.raises(psycopg.errors.ForeignKeyViolation):
        owner_sql(
            "INSERT INTO map_group_answer (group_id, tenant_id, live) VALUES (%s, %s, 'live')",
            foreign,
            a["tenant"],
        )
    # A group cannot be folded into another workspace's group.
    with pytest.raises(psycopg.errors.ForeignKeyViolation):
        owner_sql("UPDATE map_group SET merged_into = %s WHERE id = %s", foreign, own)


async def test_merged_into_cleared_when_target_deleted(
    client: AsyncClient, login, owner_sql: Sql
) -> None:
    w = await _seeded(client, login, owner_sql)
    target, folded = _group(owner_sql, w), _group(owner_sql, w)
    owner_sql("UPDATE map_group SET merged_into = %s WHERE id = %s", target, folded)
    owner_sql("DELETE FROM map_group WHERE id = %s", target)
    [(merged, tenant)] = owner_sql(
        "SELECT merged_into, tenant_id FROM map_group WHERE id = %s", folded
    )
    assert merged is None and str(tenant) == w["tenant"]


async def test_shared_flag_matches_signal(client: AsyncClient, login, owner_sql: Sql) -> None:
    w = await _seeded(client, login, owner_sql)
    _group(owner_sql, w, signal="shared", shared=True, status="confirmed", confirmed=True)
    with pytest.raises(psycopg.errors.CheckViolation):
        _group(owner_sql, w, signal="shared", shared=False)
    with pytest.raises(psycopg.errors.CheckViolation):
        _group(owner_sql, w, signal="stack", shared=True)
    with pytest.raises(psycopg.errors.CheckViolation):
        _group(owner_sql, w, signal="guess")


async def test_confirmed_without_edit_only_on_confirmed_suggestions(
    client: AsyncClient, login, owner_sql: Sql
) -> None:
    w = await _seeded(client, login, owner_sql)
    _group(owner_sql, w, status="confirmed", confirmed=True, without_edit=True)
    _group(owner_sql, w, signal="manual", status="confirmed", confirmed=True)
    for bad in (
        {"status": "suggested", "without_edit": True},
        {"status": "confirmed", "confirmed": True, "signal": "manual", "without_edit": False},
        {
            "status": "confirmed",
            "confirmed": True,
            "signal": "shared",
            "shared": True,
            "without_edit": True,
        },
        {"status": "confirmed"},  # confirmed needs confirmed_at
    ):
        with pytest.raises(psycopg.errors.CheckViolation):
            _group(owner_sql, w, **bad)  # type: ignore[arg-type]


async def test_business_hours_needs_time_zone(client: AsyncClient, login, owner_sql: Sql) -> None:
    w = await _seeded(client, login, owner_sql)
    insert = (
        "INSERT INTO map_group_answer (group_id, tenant_id, busiest, busiest_tz) "
        "VALUES (%s, %s, %s, %s)"
    )
    owner_sql(insert, _group(owner_sql, w), w["tenant"], "business_hours", "Africa/Lagos")
    owner_sql(insert, _group(owner_sql, w), w["tenant"], "evenings", None)
    owner_sql(insert, _group(owner_sql, w), w["tenant"], None, None)  # not answered yet
    with pytest.raises(psycopg.errors.CheckViolation):
        owner_sql(insert, _group(owner_sql, w), w["tenant"], "business_hours", None)
    with pytest.raises(psycopg.errors.CheckViolation):
        owner_sql(insert, _group(owner_sql, w), w["tenant"], "sometimes", None)


async def test_default_tag_keys(client: AsyncClient, login, owner_sql: Sql) -> None:
    w = await _seeded(client, login, owner_sql)
    owner_sql("INSERT INTO map_setting (tenant_id) VALUES (%s)", w["tenant"])
    [(apps, envs)] = owner_sql(
        "SELECT app_tag_keys, env_tag_keys FROM map_setting WHERE tenant_id = %s", w["tenant"]
    )
    # ADR-023 section 4, in its order.
    assert apps == ["app", "application", "service", "project", "product"]
    assert envs == ["env", "environment", "stage"]
    with pytest.raises(psycopg.errors.CheckViolation):
        owner_sql("UPDATE map_setting SET app_tag_keys = '{}' WHERE tenant_id = %s", w["tenant"])


async def test_subnet_type_values(client: AsyncClient, login, owner_sql: Sql) -> None:
    w = await _seeded(client, login, owner_sql)
    update = "UPDATE map_node SET subnet_type = %s WHERE snapshot_id = %s"
    for value in ("public", "private", "isolated", None):
        owner_sql(update, value, w["snap"])
    with pytest.raises(psycopg.errors.CheckViolation):
        owner_sql(update, "dmz", w["snap"])
