"""Migration 0056 (ADR-023 section 8, cost map stage 3): per-node costs, ALB request counts,
customer split overrides, the snapshot's cost columns and the split-export flag.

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

NEW_TABLES = ("map_cost", "map_metric_sum", "map_split_override")

COST = (
    "INSERT INTO map_cost (tenant_id, snapshot_id, bucket, node_id, usage_type_group, cost_usd) "
    "VALUES (%s, %s, %s, %s, 'compute', 1.5)"
)


def test_cost_tables_exist_with_forced_rls(owner_sql: Sql) -> None:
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
            "WHERE table_name IN ('map_snapshot', 'cloud_connection')"
        )
    }
    assert {
        ("map_snapshot", "cost_version"),
        ("map_snapshot", "costed_at"),
        ("map_snapshot", "cost_period"),
        ("map_snapshot", "cost_total_usd"),
        ("map_snapshot", "cost_reconciled"),
        ("map_snapshot", "cost_stats"),
        ("cloud_connection", "split_export"),
        ("cloud_connection", "split_checked_at"),
    } <= columns
    for table in NEW_TABLES:
        grants = {
            r[0]
            for r in owner_sql(
                "SELECT privilege_type FROM information_schema.role_table_grants "
                "WHERE grantee = 'cloudoptics_app' AND table_name = %s",
                table,
            )
        }
        assert grants == {"SELECT", "INSERT", "UPDATE", "DELETE"}, table


async def _seeded(client: AsyncClient, login, owner_sql: Sql) -> dict[str, str]:  # type: ignore[no-untyped-def]
    """A workspace with an AWS connection, a snapshot, one node and one group membership."""
    tenant, headers = await workspace(client, login, "Map Costs Ltd")
    acct = account_id()
    conn = await connection(client, tenant, headers, acct)
    snap, group = str(uuid.uuid4()), str(uuid.uuid4())
    owner_sql(
        "INSERT INTO map_snapshot (id, tenant_id, connection_id, status, collector_version) "
        "VALUES (%s, %s, %s, 'succeeded', 's3.0')",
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
    owner_sql(
        "INSERT INTO map_group (id, tenant_id, connection_id, seed_key, name, signal, rules, "
        "status) VALUES (%s, %s, %s, 'stack:shop', 'shop', 'stack', '{}', 'suggested')",
        group,
        tenant,
        conn,
    )
    owner_sql(
        "INSERT INTO map_membership (tenant_id, snapshot_id, group_id, node_id, role, reason) "
        "VALUES (%s, %s, %s, 'n-1', 'member', 'stack shop')",
        tenant,
        snap,
        group,
    )
    return {"tenant": tenant, "conn": conn, "snap": snap, "group": group, "account": acct}


async def test_map_cost_node_bucket_needs_node_id(
    client: AsyncClient, login, owner_sql: Sql
) -> None:
    w = await _seeded(client, login, owner_sql)
    owner_sql(COST, w["tenant"], w["snap"], "node", "n-1")
    owner_sql(COST, w["tenant"], w["snap"], "no_resource", None)
    owner_sql(COST, w["tenant"], w["snap"], "costed_not_discovered", None)
    with pytest.raises(psycopg.errors.CheckViolation):
        owner_sql(COST, w["tenant"], w["snap"], "node", None)
    with pytest.raises(psycopg.errors.CheckViolation):
        owner_sql(COST, w["tenant"], w["snap"], "region_unattributed", "n-1")
    with pytest.raises(psycopg.errors.CheckViolation):
        owner_sql(COST, w["tenant"], w["snap"], "elsewhere", None)
    # A node the snapshot does not hold cannot carry a cost.
    with pytest.raises(psycopg.errors.ForeignKeyViolation):
        owner_sql(COST, w["tenant"], w["snap"], "node", "n-2")
    with pytest.raises(psycopg.errors.CheckViolation):
        owner_sql(
            "INSERT INTO map_cost (tenant_id, snapshot_id, bucket, node_id, usage_type_group, "
            "source, cost_usd) VALUES (%s, %s, 'node', 'n-1', 'compute', 'guess', 1)",
            w["tenant"],
            w["snap"],
        )


async def test_map_cost_cannot_point_at_another_workspaces_snapshot(
    client: AsyncClient, login, owner_sql: Sql
) -> None:
    a = await _seeded(client, login, owner_sql)
    b = await _seeded(client, login, owner_sql)
    with pytest.raises(psycopg.errors.ForeignKeyViolation):
        owner_sql(COST, a["tenant"], b["snap"], "no_resource", None)
    # Nor may a request count or an override point at another workspace's connection.
    with pytest.raises(psycopg.errors.ForeignKeyViolation):
        owner_sql(
            "INSERT INTO map_metric_sum (tenant_id, connection_id, target_group_arn, period, "
            "request_count, status) VALUES (%s, %s, 'tg', '[2026-11-01,2026-11-30]', 1, 'ok')",
            a["tenant"],
            b["conn"],
        )
    with pytest.raises(psycopg.errors.ForeignKeyViolation):
        owner_sql(
            "INSERT INTO map_split_override (tenant_id, connection_id, node_id, shares) "
            "VALUES (%s, %s, 'n-1', '{}')",
            a["tenant"],
            b["conn"],
        )


async def test_map_cost_cascades_with_snapshot(client: AsyncClient, login, owner_sql: Sql) -> None:
    w = await _seeded(client, login, owner_sql)
    owner_sql(COST, w["tenant"], w["snap"], "node", "n-1")
    owner_sql(COST, w["tenant"], w["snap"], "no_resource", None)
    owner_sql("DELETE FROM map_snapshot WHERE id = %s", w["snap"])
    assert owner_sql("SELECT count(*) FROM map_cost WHERE snapshot_id = %s", w["snap"]) == [(0,)]


async def test_share_bounds_check(client: AsyncClient, login, owner_sql: Sql) -> None:
    w = await _seeded(client, login, owner_sql)
    update = "UPDATE map_membership SET share = %s, allocation_rule = %s WHERE snapshot_id = %s"
    for value in ("0", "0.25000", "1", None):
        owner_sql(update, value, "even:a1", w["snap"])
    for value in ("-0.00001", "1.00001"):
        with pytest.raises(psycopg.errors.CheckViolation):
            owner_sql(update, value, "even:a1", w["snap"])
    with pytest.raises(psycopg.errors.CheckViolation):
        owner_sql(update, "1", "x" * 65, w["snap"])
    # The rule's note shown on hover (stage 3 Task 6): at most 200 characters.
    note = "UPDATE map_membership SET allocation_note = %s WHERE snapshot_id = %s"
    owner_sql(note, "n" * 200, w["snap"])
    with pytest.raises(psycopg.errors.CheckViolation):
        owner_sql(note, "n" * 201, w["snap"])


async def test_split_export_values(client: AsyncClient, login, owner_sql: Sql) -> None:
    w = await _seeded(client, login, owner_sql)
    update = "UPDATE cloud_connection SET split_export = %s WHERE id = %s"
    for value in ("on", "off", "unknown", None):
        owner_sql(update, value, w["conn"])
    with pytest.raises(psycopg.errors.CheckViolation):
        owner_sql(update, "maybe", w["conn"])
    status = (
        "INSERT INTO map_metric_sum (tenant_id, connection_id, target_group_arn, period, "
        "request_count, status) VALUES (%s, %s, %s, '[2026-11-01,2026-11-30]', NULL, %s)"
    )
    for value in ("ok", "denied", "no_role", "over_budget", "error"):
        owner_sql(status, w["tenant"], w["conn"], f"tg-{value}", value)
    with pytest.raises(psycopg.errors.CheckViolation):
        owner_sql(status, w["tenant"], w["conn"], "tg-x", "missing")
