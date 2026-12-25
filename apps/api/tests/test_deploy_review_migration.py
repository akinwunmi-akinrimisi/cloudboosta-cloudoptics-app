"""Migrations 0071, 0072, 0074, 0077 and 0096 round trip: reviews, build requests, the pack and the
narrative switches (0072: Claude's wording is opt-in), each option row's review and the report's
label legend (0074), each move row's decision key (0077), and when a build request was contacted
and closed, and by whom (0096)."""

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
    command.downgrade(cfg, "0073")
    assert move_key_state(conn) == {"column": None, "update": None, "one_open": None}
    command.upgrade(cfg, "head")
    assert move_key_state(conn) == up


def request_times_state(conn: psycopg.Connection) -> dict[str, object]:
    def one(query: str) -> object:
        row = conn.execute(query).fetchone()
        return None if row is None else row[0]

    return {
        "columns": one(
            "SELECT string_agg(column_name || ' ' || data_type || ' ' || is_nullable, ', ' "
            "ORDER BY column_name) FROM information_schema.columns "
            "WHERE table_name = 'map_build_request' "
            "AND column_name IN ('contacted_at', 'closed_at', 'closed_by_email')"
        ),
        # Column-level grants (pg_attribute.attacl; information_schema's column_privileges also
        # lists 0071's table-level UPDATE for every column). 0096 adds none: 0071's table-level
        # UPDATE covers the new columns, and a column grant beside it would limit nothing.
        "column_update": one(
            "SELECT string_agg(a.attname, ', ' ORDER BY a.attname) FROM pg_attribute a, "
            "aclexplode(a.attacl) x WHERE a.attrelid = 'map_build_request'::regclass "
            "AND NOT a.attisdropped AND x.grantee = 'cloudoptics_app'::regrole "
            "AND x.privilege_type = 'UPDATE'"
        ),
        "checks": one(
            "SELECT string_agg(conname || ': ' || pg_get_constraintdef(oid), '; ' "
            "ORDER BY conname) FROM pg_constraint WHERE conrelid = 'map_build_request'::regclass "
            "AND contype = 'c' AND (conname LIKE '%contacted%' OR conname LIKE '%closed%')"
        ),
        # 0071's table-level grant, which covers the new columns and neither direction touches.
        "table_update": one(
            "SELECT has_table_privilege('cloudoptics_app', 'map_build_request', 'UPDATE')"
        ),
    }


LEGACY_REQUEST = (
    "INSERT INTO map_build_request (id, tenant_id, group_id, workload_id, item_id, kind, status) "
    "VALUES (gen_random_uuid(), gen_random_uuid(), gen_random_uuid(), 'w-0123456789abcdef', "
    "'M13', 'move', %s) RETURNING id"
)


def test_0096_round_trip(migrated: tuple[Config, psycopg.Connection]) -> None:
    """When a build request was contacted and closed, and who closed it: three nullable columns
    the app role may update (0071's table-level UPDATE; no column grant), no backfill, and checks
    that hold for requests closed before 0096 (their times stay NULL) while refusing a time on a
    request that never reached its status, or a close before the contact."""
    cfg, conn = migrated
    up = request_times_state(conn)
    assert up["columns"] == (
        "closed_at timestamp with time zone YES, closed_by_email text YES, "
        "contacted_at timestamp with time zone YES"
    )
    assert up["column_update"] is None
    assert up["table_update"] is True
    checks = str(up["checks"])
    assert "map_build_request_closed_at_status: CHECK (((closed_at IS NULL) OR " in checks
    assert (
        "map_build_request_closed_by_email_check: CHECK ((char_length(closed_by_email) <= 320))"
        in checks
    )
    assert (
        "map_build_request_closed_after_contacted: CHECK (((closed_at IS NULL) OR "
        "(contacted_at IS NULL) OR (closed_at >= contacted_at)))" in checks
    )
    command.downgrade(cfg, "0081")
    assert request_times_state(conn) == {
        "columns": None,
        "column_update": None,
        "checks": None,
        "table_update": True,
    }
    # Requests made before 0096, in every status (owner session, foreign keys off for the
    # made-up workspace): the upgrade keeps them as they are, every time NULL.
    conn.execute("SET session_replication_role = replica")
    try:
        legacy = {
            s: conn.execute(LEGACY_REQUEST, (s,)).fetchone()[0]  # type: ignore[index]
            for s in ("open", "contacted", "closed")
        }
        command.upgrade(cfg, "head")
        assert request_times_state(conn) == up
        rows = conn.execute(
            "SELECT status, contacted_at, closed_at, closed_by_email FROM map_build_request "
            "WHERE id = ANY(%s) ORDER BY status",
            (list(legacy.values()),),
        ).fetchall()
        assert rows == [
            ("closed", None, None, None),
            ("contacted", None, None, None),
            ("open", None, None, None),
        ]
        # A time only with its status, and who closed it only with when.
        for status, change in (
            ("open", "contacted_at = now()"),
            ("open", "closed_at = now()"),
            ("contacted", "closed_at = now()"),
            ("closed", "closed_by_email = 'staff@example.com'"),
            ("closed", "closed_by_email = repeat('a', 321), closed_at = now()"),
            ("closed", "contacted_at = now(), closed_at = now() - interval '1 second'"),
        ):
            with pytest.raises(psycopg.errors.CheckViolation):
                conn.execute(
                    f"UPDATE map_build_request SET {change} WHERE id = %s",  # noqa: S608
                    (legacy[status],),
                )
        conn.execute(
            "UPDATE map_build_request SET contacted_at = now() WHERE id = %s",
            (legacy["contacted"],),
        )
        conn.execute(
            "UPDATE map_build_request SET closed_at = now(), "
            "closed_by_email = 'staff@example.com' WHERE id = %s",
            (legacy["closed"],),
        )
        # Closed in the same instant it was contacted, or later: fine.
        conn.execute(
            "UPDATE map_build_request SET contacted_at = closed_at WHERE id = %s",
            (legacy["closed"],),
        )
    finally:
        conn.execute("DELETE FROM map_build_request WHERE item_id = 'M13'")
        conn.execute("RESET session_replication_role")
    command.downgrade(cfg, "0081")
    command.upgrade(cfg, "head")
    assert request_times_state(conn) == up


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
