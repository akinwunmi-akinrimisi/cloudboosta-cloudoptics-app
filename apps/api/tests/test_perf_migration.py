"""Migration 0080 (ADR-028): cost_daily's service, region and usage-type groups counted together,
so the planner hashes "what changed" instead of sorting it on disk."""

from __future__ import annotations

import json
import secrets
from datetime import date
from typing import Any

import psycopg
import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from conftest import ADMIN_URL, API_DIR, _with_db
from psycopg import sql
from test_deploy_review_migration import OWN_ALL

from cloudoptics.perf import seed as s
from cloudoptics.perf import workload

# The performance tests (3a-2).
# CI runs this module's tests alone in the timing shard (docs/11f §1.7).
pytestmark = pytest.mark.timing

GROUPS = "SELECT service_code, region_id, usage_type FROM cost_daily GROUP BY 1, 2, 3"
EXPLAIN_GROUPS = "EXPLAIN (FORMAT JSON) " + GROUPS
STATISTICS = (
    "SELECT s.stxname, d.stxdndistinct IS NOT NULL FROM pg_statistic_ext s "
    "LEFT JOIN pg_statistic_ext_data d ON d.stxoid = s.oid "
    "WHERE s.stxrelid = 'cost_daily'::regclass"
)


def estimated(conn: psycopg.Connection[Any]) -> int:
    row = conn.execute(EXPLAIN_GROUPS).fetchone()
    assert row is not None
    plan = row[0] if isinstance(row[0], list) else json.loads(row[0])
    return int(plan[0]["Plan"]["Plan Rows"])


def test_3a_2_0080_counts_the_groups_together_as_a_plain_owner() -> None:
    """Runs as the database owner (doadmin on the managed cluster), which is no superuser and
    has no BYPASSRLS: it owns the tables and the ``public`` schema (pg_database_owner), so it
    can create the statistics object and ANALYZE builds it (row-level security
    does not apply to ANALYZE). Before, the estimate is the product of each column's distinct
    values; after, it is the number of groups. The downgrade drops the object."""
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
        # The revision before 0080, whichever it is once the stage 3a migrations are merged.
        script = ScriptDirectory.from_config(cfg).get_revision("0080")
        assert script is not None and isinstance(script.down_revision, str)
        before = script.down_revision
        command.upgrade(cfg, before)
        tier = next(t for t in workload.tiers() if t.name == "t2")
        with psycopg.connect(_with_db(ADMIN_URL, name), autocommit=True) as conn:
            s.seed(conn, [s.Workspace(80, 0, tier, False)], date(2026, 12, 24), users=False)
            conn.execute("ANALYZE cost_daily")
            groups = len(conn.execute(GROUPS).fetchall())
            first = estimated(conn)
            conn.execute("SELECT set_config('mig_test.owner', %s, false)", (owner,))
            conn.execute(OWN_ALL)
        # The database too, as on the managed cluster (doadmin owns it): from PostgreSQL 15
        # ``public`` belongs to pg_database_owner, so the owner may create the statistics object
        # in it (as in test_0072_turns_wording_off_for_every_workspace_as_a_plain_owner).
        admin.execute(
            sql.SQL("ALTER DATABASE {} OWNER TO {}").format(
                sql.Identifier(name), sql.Identifier(owner)
            )
        )
        assert groups > 10
        assert first > 2 * groups  # the misestimate the migration is for
        host = url.split("@", 1)[1]
        cfg.set_main_option("sqlalchemy.url", f"postgresql+psycopg://{owner}:{password}@{host}")
        command.upgrade(cfg, "head")
        with psycopg.connect(_with_db(ADMIN_URL, name), autocommit=True) as conn:
            assert conn.execute(STATISTICS).fetchall() == [("cost_daily_group_ndistinct", True)]
            assert estimated(conn) == groups
        command.downgrade(cfg, before)
        with psycopg.connect(_with_db(ADMIN_URL, name), autocommit=True) as conn:
            assert conn.execute(STATISTICS).fetchall() == []
        command.upgrade(cfg, "head")
        with psycopg.connect(_with_db(ADMIN_URL, name), autocommit=True) as conn:
            assert conn.execute(STATISTICS).fetchall() == [("cost_daily_group_ndistinct", True)]
    finally:
        admin.execute(
            sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name))
        )
        admin.execute(sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(owner)))
        admin.close()
