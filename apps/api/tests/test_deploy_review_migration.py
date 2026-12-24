"""Migrations 0071, 0072, 0074 and 0077 round trip: reviews, build requests, the pack and the
narrative switches (0072: Claude's wording is opt-in), each option row's review and the report's
label legend (0074), and each move row's decision key (0077)."""

from __future__ import annotations

import secrets
from collections.abc import Iterator

import psycopg
import pytest
from alembic import command
from alembic.config import Config
from conftest import ADMIN_URL, API_DIR, _with_db
from psycopg import sql


@pytest.fixture(scope="module")
def migrated() -> Iterator[tuple[Config, psycopg.Connection]]:
    try:
        admin = psycopg.connect(ADMIN_URL, autocommit=True, connect_timeout=3)
    except psycopg.OperationalError as exc:
        pytest.skip(f"PostgreSQL not available: {exc}")
    name = f"cloudoptics_mig_{secrets.token_hex(4)}"
    admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    cfg = Config(str(API_DIR / "alembic.ini"))
    url = _with_db(ADMIN_URL, name).replace("postgresql://", "postgresql+psycopg://")
    cfg.set_main_option("sqlalchemy.url", url)
    command.upgrade(cfg, "head")
    conn = psycopg.connect(_with_db(ADMIN_URL, name), autocommit=True)
    try:
        yield cfg, conn
    finally:
        conn.close()
        admin.execute(
            sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name))
        )
        admin.close()


def state(conn: psycopg.Connection) -> dict[str, object]:
    def one(query: str) -> object:
        row = conn.execute(query).fetchone()
        return None if row is None else row[0]

    return {
        "review": one("SELECT to_regclass('public.map_review')::text"),
        "request": one("SELECT to_regclass('public.map_build_request')::text"),
        "function": one("SELECT to_regprocedure('app_deploy_reviewer()')::text"),
        "pack": one(
            "SELECT data_type FROM information_schema.columns "
            "WHERE table_name = 'map_report' AND column_name = 'pack'"
        ),
        "narrative": one(
            "SELECT string_agg(column_name || ' ' || column_default, ', ' ORDER BY column_name) "
            "FROM information_schema.columns WHERE table_name = 'tenant' "
            "AND column_name LIKE 'narrative_%'"
        ),
        "policies": one("SELECT count(*) FROM pg_policies WHERE policyname LIKE 'deploy_review_%'"),
    }


def test_0071_round_trip(migrated: tuple[Config, psycopg.Connection]) -> None:
    cfg, conn = migrated
    up = state(conn)
    assert up == {
        "review": "map_review",
        "request": "map_build_request",
        "function": "app_deploy_reviewer()",
        "pack": "jsonb",
        "narrative": "narrative_enabled false, narrative_real_names false",
        "policies": 10,
    }
    command.downgrade(cfg, "0071")
    assert state(conn)["narrative"] == "narrative_enabled true, narrative_real_names false"
    command.downgrade(cfg, "0070")
    assert state(conn) == {
        "review": None,
        "request": None,
        "function": None,
        "pack": None,
        "narrative": None,
        "policies": 0,
    }
    command.upgrade(cfg, "head")
    assert state(conn) == up


def option_review_state(conn: psycopg.Connection) -> dict[str, object]:
    def one(query: str) -> object:
        row = conn.execute(query).fetchone()
        return None if row is None else row[0]

    return {
        "columns": one(
            "SELECT string_agg(column_name || ' ' || data_type, ', ' ORDER BY column_name) "
            "FROM information_schema.columns WHERE (table_name = 'map_option_eval' "
            "AND column_name IN ('decision_key', 'review')) OR (table_name = 'map_report' "
            "AND column_name = 'legend')"
        ),
        "update": one(
            "SELECT string_agg(column_name, ', ' ORDER BY column_name) "
            "FROM information_schema.column_privileges WHERE table_name = 'map_option_eval' "
            "AND grantee = 'cloudoptics_app' AND privilege_type = 'UPDATE'"
        ),
    }


def test_0074_round_trip(migrated: tuple[Config, psycopg.Connection]) -> None:
    """The app role may update a report row's review and key only (no other column)."""
    cfg, conn = migrated
    up = option_review_state(conn)
    assert up == {
        "columns": "decision_key bytea, legend jsonb, review text",
        "update": "decision_key, review",
    }
    command.downgrade(cfg, "0072")
    assert option_review_state(conn) == {"columns": None, "update": None}
    command.upgrade(cfg, "head")
    assert option_review_state(conn) == up


def move_key_state(conn: psycopg.Connection) -> dict[str, object]:
    def one(query: str) -> object:
        row = conn.execute(query).fetchone()
        return None if row is None else row[0]

    return {
        "column": one(
            "SELECT data_type FROM information_schema.columns WHERE table_name = 'map_move_eval' "
            "AND column_name = 'decision_key'"
        ),
        "update": one(
            "SELECT string_agg(column_name, ', ' ORDER BY column_name) "
            "FROM information_schema.column_privileges WHERE table_name = 'map_move_eval' "
            "AND grantee = 'cloudoptics_app' AND privilege_type = 'UPDATE'"
        ),
        "one_open": one(
            "SELECT indexdef FROM pg_indexes WHERE indexname = 'map_build_request_one_open'"
        ),
    }


def test_0077_round_trip(migrated: tuple[Config, psycopg.Connection]) -> None:
    """The app role may update a move row's key only, and an item has one request that isn't
    closed (plan Task 28; the route's dedupe rule)."""
    cfg, conn = migrated
    up = move_key_state(conn)
    assert (up["column"], up["update"]) == ("bytea", "decision_key")
    one_open = str(up["one_open"])
    assert "UNIQUE INDEX map_build_request_one_open" in one_open
    assert "(tenant_id, group_id, workload_id, item_id)" in one_open
    assert "WHERE (status <> 'closed'::text)" in one_open
    command.downgrade(cfg, "0074")
    assert move_key_state(conn) == {"column": None, "update": None, "one_open": None}
    command.upgrade(cfg, "head")
    assert move_key_state(conn) == up


OWN_ALL = """
DO $$ DECLARE r record; BEGIN
  FOR r IN SELECT tablename FROM pg_tables WHERE schemaname = 'public' LOOP
    EXECUTE format('ALTER TABLE public.%I OWNER TO %I', r.tablename,
                   current_setting('mig_test.owner'));
  END LOOP;
  FOR r IN SELECT p.oid::regprocedure AS fn FROM pg_proc p
           JOIN pg_namespace n ON n.oid = p.pronamespace
           WHERE n.nspname = 'public' AND NOT EXISTS (
             SELECT 1 FROM pg_depend d WHERE d.objid = p.oid AND d.deptype = 'e') LOOP
    EXECUTE format('ALTER FUNCTION %s OWNER TO %I', r.fn, current_setting('mig_test.owner'));
  END LOOP;
END $$
"""
INSERT_TENANT = (
    "INSERT INTO tenant (id, name, country_code, display_currency) "
    "VALUES (gen_random_uuid(), %s, 'NG', 'NGN') RETURNING narrative_enabled"
)


def test_0072_turns_wording_off_for_every_workspace_as_a_plain_owner() -> None:
    """0072, and every migration after it to head, runs as the database owner, which on the
    managed cluster (doadmin) is no superuser and has no BYPASSRLS, so ``tenant``'s FORCE ROW
    LEVEL SECURITY applies to it (review #187 fix round 2: the UPDATE saw no rows). Workspaces
    made under 0071 had the switch on by default: 0072 turns it off for every one of them, and a
    new one starts off."""
    try:
        admin = psycopg.connect(ADMIN_URL, autocommit=True, connect_timeout=3)
    except psycopg.OperationalError as exc:
        pytest.skip(f"PostgreSQL not available: {exc}")
    name = f"cloudoptics_mig_{secrets.token_hex(4)}"
    owner = f"mig_owner_{secrets.token_hex(4)}"
    password = secrets.token_hex(12)
    admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    admin.execute(
        sql.SQL("CREATE ROLE {} LOGIN NOSUPERUSER NOBYPASSRLS PASSWORD {}").format(
            sql.Identifier(owner), sql.Literal(password)
        )
    )
    try:
        cfg = Config(str(API_DIR / "alembic.ini"))
        url = _with_db(ADMIN_URL, name).replace("postgresql://", "postgresql+psycopg://")
        cfg.set_main_option("sqlalchemy.url", url)
        command.upgrade(cfg, "0071")
        old = [secrets.token_hex(8), secrets.token_hex(8)]
        with psycopg.connect(_with_db(ADMIN_URL, name), autocommit=True) as conn:
            for n in old:
                row = conn.execute(INSERT_TENANT, (n,)).fetchone()
                assert row is not None and row[0] is True
            conn.execute("SELECT set_config('mig_test.owner', %s, false)", (owner,))
            conn.execute(OWN_ALL)
        # The database too, as on the managed cluster (doadmin owns it): from PostgreSQL 15
        # ``public`` belongs to pg_database_owner, so the owner may create in it, which later
        # migrations need (0077's index).
        admin.execute(
            sql.SQL("ALTER DATABASE {} OWNER TO {}").format(
                sql.Identifier(name), sql.Identifier(owner)
            )
        )
        host = url.split("@", 1)[1]
        cfg.set_main_option("sqlalchemy.url", f"postgresql+psycopg://{owner}:{password}@{host}")
        command.upgrade(cfg, "head")
        new = secrets.token_hex(8)
        with psycopg.connect(_with_db(ADMIN_URL, name), autocommit=True) as conn:
            row = conn.execute(INSERT_TENANT, (new,)).fetchone()
            assert row is not None and row[0] is False
            rows = conn.execute(
                "SELECT narrative_enabled, narrative_real_names FROM tenant WHERE name = ANY(%s)",
                ([*old, new],),
            ).fetchall()
            assert rows == [(False, False)] * 3
            forced = conn.execute(
                "SELECT relforcerowsecurity FROM pg_class WHERE relname = 'tenant'"
            ).fetchone()
            assert forced == (True,)
    finally:
        admin.execute(
            sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name))
        )
        admin.execute(sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(owner)))
        admin.close()
