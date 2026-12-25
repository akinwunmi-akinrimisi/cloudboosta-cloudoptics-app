"""Migrations 0073 and 0082 round trip as the schema owner the managed cluster has: no
superuser, no BYPASSRLS (the drift table's FORCE ROW LEVEL SECURITY then applies to it too)."""

from __future__ import annotations

import secrets
from collections.abc import Iterator
from contextlib import contextmanager

import psycopg
import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from conftest import ADMIN_URL, API_DIR, _with_db
from psycopg import sql
from test_deploy_review_migration import OWN_ALL

from cloudoptics.costmap.deploy.rank import LONG_WINDOW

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


#: 0082 (3d-37b) adds the margin window to the drift rows (it revises 0096, main's head when
#: it was written; the test reads whichever revision it revises once others merge).
WINDOW_REVISION = "0082"


@contextmanager
def plain_owner(previous: str) -> Iterator[tuple[Config, str]]:
    """A throwaway database migrated to ``previous`` as the admin, then owned by a plain role
    (no superuser, no BYPASSRLS): the Alembic config, now as that role, and the database."""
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
        command.upgrade(cfg, previous)
        with psycopg.connect(_with_db(ADMIN_URL, name), autocommit=True) as conn:
            conn.execute("SELECT set_config('mig_test.owner', %s, false)", (owner,))
            conn.execute(OWN_ALL)
        host = url.split("@", 1)[1]
        cfg.set_main_option("sqlalchemy.url", f"postgresql+psycopg://{owner}:{password}@{host}")
        yield cfg, name
    finally:
        admin.execute(
            sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name))
        )
        admin.execute(sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(owner)))
        admin.close()


def window_column(conn: psycopg.Connection) -> tuple[object, ...]:
    row = conn.execute(
        "SELECT (SELECT format_type(atttypid, atttypmod) || ' ' || attnotnull FROM pg_attribute "
        " WHERE attrelid = 'map_drift_state'::regclass AND attname = 'margins' "
        " AND NOT attisdropped), "
        "(SELECT pg_get_expr(adbin, adrelid) FROM pg_attrdef d JOIN pg_attribute a "
        " ON a.attrelid = d.adrelid AND a.attnum = d.adnum "
        " WHERE d.adrelid = 'map_drift_state'::regclass AND a.attname = 'margins'), "
        "(SELECT pg_get_constraintdef(oid) FROM pg_constraint "
        " WHERE conname = 'map_drift_state_margins_window'), "
        "(SELECT version_num FROM alembic_version)"
    ).fetchone()
    assert row is not None
    return tuple(row)


def test_0082_round_trip_as_a_plain_owner() -> None:
    """The window column (``numeric(8, 5)[]``, not null, empty by default, at most
    ``rank.LONG_WINDOW`` (28) margins and none NULL) goes on and off as the plain owner. The
    migrations keep a single head."""
    script = ScriptDirectory.from_config(Config(str(API_DIR / "alembic.ini")))
    assert len(script.get_heads()) == 1, script.get_heads()
    revision = script.get_revision(WINDOW_REVISION)
    assert revision is not None and isinstance(revision.down_revision, str)
    before = revision.down_revision
    with plain_owner(before) as (cfg, name):
        command.upgrade(cfg, WINDOW_REVISION)
        with psycopg.connect(_with_db(ADMIN_URL, name), autocommit=True) as conn:
            up = window_column(conn)
            assert up[:2] == ("numeric(8,5)[] true", "'{}'::numeric[]")
            assert f"cardinality(margins) <= {LONG_WINDOW})" in str(up[2])
            assert "array_position(margins, NULL" in str(up[2])
            assert up[3] == WINDOW_REVISION
            command.downgrade(cfg, before)
            assert window_column(conn) == (None, None, None, before)
            command.upgrade(cfg, WINDOW_REVISION)
            assert window_column(conn) == up
