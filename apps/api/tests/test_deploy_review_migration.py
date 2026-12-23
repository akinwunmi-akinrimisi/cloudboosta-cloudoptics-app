"""Migrations 0071 and 0072 round trip: reviews, build requests, the pack and the narrative
switches (0072: Claude's wording is opt-in)."""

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


def test_0072_turns_wording_off_for_every_workspace(
    migrated: tuple[Config, psycopg.Connection],
) -> None:
    """A workspace made under 0071 had the switch on by default: 0072 turns it off, and a new
    one starts off."""
    cfg, conn = migrated
    command.downgrade(cfg, "0071")
    old, new = secrets.token_hex(8), secrets.token_hex(8)
    insert = (
        "INSERT INTO tenant (id, name, country_code, display_currency) "
        "VALUES (gen_random_uuid(), %s, 'NG', 'NGN') RETURNING narrative_enabled"
    )
    row = conn.execute(insert, (old,)).fetchone()
    assert row is not None and row[0] is True
    command.upgrade(cfg, "head")
    row = conn.execute(insert, (new,)).fetchone()
    assert row is not None and row[0] is False
    rows = conn.execute(
        "SELECT name, narrative_enabled, narrative_real_names FROM tenant WHERE name IN (%s, %s) "
        "ORDER BY name = %s",
        (old, new, new),
    ).fetchall()
    assert rows == [(old, False, False), (new, False, False)]
    conn.execute("DELETE FROM tenant WHERE name IN (%s, %s)", (old, new))
