"""Migration 0073 round trip as the schema owner the managed cluster has: no superuser, no
BYPASSRLS (the drift table's FORCE ROW LEVEL SECURITY then applies to it too)."""

from __future__ import annotations

import secrets

import psycopg
import pytest
from alembic import command
from alembic.config import Config
from conftest import ADMIN_URL, API_DIR, _with_db
from psycopg import sql
from test_deploy_review_migration import OWN_ALL

#: 0073 revises 0074 (#192 merged first).
PREVIOUS = "0074"
REVISION = "0073"


def drift_table(conn: psycopg.Connection) -> tuple[object, ...]:
    row = conn.execute(
        "SELECT to_regclass('public.map_drift_state')::text, "
        "(SELECT relrowsecurity AND relforcerowsecurity FROM pg_class "
        " WHERE relname = 'map_drift_state'), "
        "(SELECT string_agg(policyname || ' ' || qual, ', ') FROM pg_policies "
        " WHERE tablename = 'map_drift_state'), "
        "(SELECT string_agg(privilege_type, ',' ORDER BY privilege_type) "
        " FROM information_schema.role_table_grants "
        " WHERE table_name = 'map_drift_state' AND grantee = 'cloudoptics_app'), "
        "(SELECT version_num FROM alembic_version)"
    ).fetchone()
    assert row is not None
    return tuple(row)


def test_0073_round_trip_as_a_plain_owner() -> None:
    try:
        admin = psycopg.connect(ADMIN_URL, autocommit=True, connect_timeout=3)
    except psycopg.OperationalError as exc:
        pytest.skip(f"PostgreSQL not available: {exc}")
    name = f"cloudoptics_mig_{secrets.token_hex(4)}"
    owner = f"mig_owner_{secrets.token_hex(4)}"
    password = secrets.token_hex(12)
    admin.execute(
        sql.SQL("CREATE ROLE {} LOGIN NOSUPERUSER NOBYPASSRLS PASSWORD {}").format(
            sql.Identifier(owner), sql.Literal(password)
        )
    )
    admin.execute(
        sql.SQL("CREATE DATABASE {} OWNER {}").format(sql.Identifier(name), sql.Identifier(owner))
    )
    try:
        cfg = Config(str(API_DIR / "alembic.ini"))
        url = _with_db(ADMIN_URL, name).replace("postgresql://", "postgresql+psycopg://")
        cfg.set_main_option("sqlalchemy.url", url)
        command.upgrade(cfg, PREVIOUS)
        with psycopg.connect(_with_db(ADMIN_URL, name), autocommit=True) as conn:
            conn.execute("SELECT set_config('mig_test.owner', %s, false)", (owner,))
            conn.execute(OWN_ALL)
        host = url.split("@", 1)[1]
        cfg.set_main_option("sqlalchemy.url", f"postgresql+psycopg://{owner}:{password}@{host}")
        command.upgrade(cfg, REVISION)
        with psycopg.connect(_with_db(ADMIN_URL, name), autocommit=True) as conn:
            up = drift_table(conn)
            assert up == (
                "map_drift_state",
                True,
                "tenant_isolation (tenant_id = app_current_tenant())",
                "DELETE,INSERT,SELECT,UPDATE",
                REVISION,
            )
            command.downgrade(cfg, PREVIOUS)
            assert drift_table(conn) == (None, None, None, None, PREVIOUS)
            command.upgrade(cfg, REVISION)
            assert drift_table(conn) == up
    finally:
        admin.execute(
            sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name))
        )
        admin.execute(sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(owner)))
        admin.close()
