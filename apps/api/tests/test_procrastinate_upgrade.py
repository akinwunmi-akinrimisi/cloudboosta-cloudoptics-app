"""Procrastinate schema upgrades (0060): the path staging takes, and a guard for the next bump.

Staging's database was created on procrastinate 3.10 and kept that schema when the lock file moved
to 3.12, so the 3.12 worker exited on deploy. The test database is created at the installed
version, which hid it; these tests take the upgrade path instead.
"""

from __future__ import annotations

import re
import secrets
from collections.abc import Iterator
from importlib.metadata import version
from importlib.resources import files
from typing import LiteralString

import psycopg
import pytest
from alembic import command
from alembic.config import Config
from conftest import ADMIN_URL, API_DIR, _with_db
from psycopg import sql

# Migrations up to this version are in the schema 0002 applied when staging was created.
BASELINE = (3, 10, 0)
# Migrations shipped after BASELINE that are applied by a revision (by file name), or waiting.
WAITING_POST: set[str] = set()


def _version_of(name: str) -> tuple[int, int, int]:
    major, minor, patch = name.split("_", 1)[0].split(".")
    return int(major), int(minor), int(patch)


def test_every_procrastinate_migration_after_the_baseline_is_applied_by_a_revision() -> None:
    shipped = sorted(
        p.name
        for p in files("procrastinate.sql.migrations").iterdir()
        if p.name.endswith(".sql") and _version_of(p.name) > BASELINE
    )
    revisions = "\n".join(
        p.read_text(encoding="utf-8") for p in (API_DIR / "migrations" / "versions").glob("*.py")
    )
    missing = [n for n in shipped if n not in revisions and n not in WAITING_POST]
    assert missing == [], (
        f"procrastinate {version('procrastinate')} ships schema migrations no revision applies: "
        f"{missing}. Add a revision that applies them (pre first, post in a later deploy)."
    )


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


def _shape(conn: psycopg.Connection) -> dict[str, object]:
    def one(q: LiteralString) -> object:
        row = conn.execute(q).fetchone()
        return row[0] if row else None

    return {
        "lock_mode": one(
            "SELECT count(*) FROM information_schema.columns "
            "WHERE table_name = 'procrastinate_jobs' AND column_name = 'lock_mode'"
        ),
        "functions": sorted(
            r[0]
            for r in conn.execute(
                "SELECT proname FROM pg_proc WHERE proname LIKE 'procrastinate\\_defer\\_%'"
            )
        ),
        "indexes": sorted(
            r[0]
            for r in conn.execute(
                "SELECT indexname FROM pg_indexes WHERE tablename = 'procrastinate_jobs' "
                "AND indexname IN ('procrastinate_jobs_todo_doing_lock_idx_v1', "
                "'procrastinate_jobs_id_lock_idx_v1')"
            )
        ),
        "invalid_indexes": one(
            "SELECT count(*) FROM pg_index i JOIN pg_class c ON c.oid = i.indrelid "
            "WHERE c.relname = 'procrastinate_jobs' AND NOT i.indisvalid"
        ),
        "fetch_skips_null_lock": bool(
            re.search(
                r"jobs\.lock IS NULL\s+OR NOT EXISTS",
                str(one("SELECT prosrc FROM pg_proc WHERE proname = 'procrastinate_fetch_job_v2'")),
            )
        ),
    }


def test_down_to_0059_gives_the_310_schema_and_up_again_takes_the_staging_path(
    migrated: tuple[Config, psycopg.Connection],
) -> None:
    cfg, conn = migrated
    command.downgrade(cfg, "0059")
    at_310 = _shape(conn)
    assert at_310 == {
        "lock_mode": 0,
        "functions": [
            "procrastinate_defer_jobs_v1",
            "procrastinate_defer_periodic_job_v2",
        ],
        "indexes": ["procrastinate_jobs_id_lock_idx_v1"],
        "invalid_indexes": 0,
        "fetch_skips_null_lock": False,
    }

    # The staging path: a 3.10 schema, then 0060 (deployed), then 0061.
    command.upgrade(cfg, "0060")
    assert _shape(conn) == {
        "lock_mode": 1,
        # The 3.10 functions stay until the post migrations, so old workers keep running.
        "functions": [
            "procrastinate_defer_jobs_v1",
            "procrastinate_defer_jobs_v2",
            "procrastinate_defer_periodic_job_v2",
            "procrastinate_defer_periodic_job_v3",
        ],
        # Both indexes until the post migration drops the old one.
        "indexes": [
            "procrastinate_jobs_id_lock_idx_v1",
            "procrastinate_jobs_todo_doing_lock_idx_v1",
        ],
        "invalid_indexes": 0,
        "fetch_skips_null_lock": True,
    }

    command.upgrade(cfg, "head")
    at_312 = {
        "lock_mode": 1,
        "functions": ["procrastinate_defer_jobs_v2", "procrastinate_defer_periodic_job_v3"],
        "indexes": ["procrastinate_jobs_todo_doing_lock_idx_v1"],
        "invalid_indexes": 0,
        "fetch_skips_null_lock": True,
    }
    assert _shape(conn) == at_312

    # 0061 down puts back what 3.10 code needs; up again gives the same 3.12 schema.
    command.downgrade(cfg, "0060")
    assert _shape(conn)["functions"] == [
        "procrastinate_defer_jobs_v1",
        "procrastinate_defer_jobs_v2",
        "procrastinate_defer_periodic_job_v2",
        "procrastinate_defer_periodic_job_v3",
    ]
    command.upgrade(cfg, "head")
    assert _shape(conn) == at_312


def test_the_app_role_can_run_the_new_functions(
    migrated: tuple[Config, psycopg.Connection],
) -> None:
    _, conn = migrated
    denied = conn.execute(
        "SELECT p.oid::regprocedure::text FROM pg_proc p "
        "WHERE p.proname LIKE 'procrastinate\\_%' "
        "AND NOT has_function_privilege('cloudoptics_app', p.oid, 'EXECUTE')"
    ).fetchall()
    assert denied == []
