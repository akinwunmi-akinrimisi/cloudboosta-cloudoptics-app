"""Migration 0075 (PRD v2 CUR): each person's currency, and the workspace's currency becomes the
one its bills are paid in.

- CUR AC2: every user, existing ones included, starts on USD (the column default fills them).
- CUR AC3: the app role may change only its own currency (a column grant, as 0041 did for the
  old view setting).
- CUR AC9: ``tenant.display_currency`` is copied to ``tenant.paid_in_currency`` for every
  workspace. ``tenant`` is FORCE ROW LEVEL SECURITY and the schema owner on the managed cluster
  is no superuser and has no BYPASSRLS, so the backfill must lift FORCE for itself (0024, 0072);
  the test runs the upgrade as such an owner. A workspace inserted by the previous release (which
  writes only ``display_currency``) still gets its paid-in currency (expand-only, docs/11f §2.4).
"""

from __future__ import annotations

import secrets
from collections.abc import Iterator

import psycopg
import pytest
from alembic import command
from alembic.config import Config
from conftest import ADMIN_URL, API_DIR, _with_db
from psycopg import sql

#: The revision before 0075 on main (0081, #203). A migration merged on main before this one
#: moves 0075's down_revision and this constant together.
PREVIOUS = "0081"

OWN_ALL = """
DO $$ DECLARE r record; BEGIN
  EXECUTE format('ALTER SCHEMA public OWNER TO %I', current_setting('mig_test.owner'));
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
OLD_TENANT = (
    "INSERT INTO tenant (id, name, country_code, display_currency) "
    "VALUES (gen_random_uuid(), %s, %s, %s)"
)
OLD_USER = (
    "INSERT INTO app_user (id, email, auth_subject, preferred_currency_view) "
    "VALUES (gen_random_uuid(), %s, %s, %s)"
)


@pytest.fixture
def plain_owner() -> Iterator[tuple[Config, str, str]]:
    """A database at the revision before 0075 whose tables and functions belong to a
    NOSUPERUSER NOBYPASSRLS role, and an alembic config that connects as that role."""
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
        command.upgrade(cfg, PREVIOUS)
        host = url.split("@", 1)[1]
        yield cfg, name, f"postgresql+psycopg://{owner}:{password}@{host}"
    finally:
        admin.execute(
            sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name))
        )
        admin.execute(sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(owner)))
        admin.close()


def _hand_to_owner(cfg: Config, name: str, owner_url: str) -> None:
    """Schema public and every table and function in it to the plain owner, and alembic
    connecting as it: as on the managed cluster, where the schema owner is no superuser and has
    no BYPASSRLS (the same OWN_ALL as test_deploy_review_migration)."""
    owner = owner_url.split("://", 1)[1].split(":", 1)[0]
    with psycopg.connect(_with_db(ADMIN_URL, name), autocommit=True) as conn:
        conn.execute("SELECT set_config('mig_test.owner', %s, false)", (owner,))
        conn.execute(OWN_ALL)
    cfg.set_main_option("sqlalchemy.url", owner_url)


def test_cur_ac2_ac9_migration_as_a_plain_owner(plain_owner: tuple[Config, str, str]) -> None:
    cfg, name, owner_url = plain_owner
    with psycopg.connect(_with_db(ADMIN_URL, name), autocommit=True) as conn:
        conn.execute(OLD_TENANT, ("Lagos", "NG", "NGN"))
        conn.execute(OLD_TENANT, ("Nairobi", "KE", "KES"))
        conn.execute(OLD_USER, ("a@example.com", "sub-a", "local"))
        conn.execute(OLD_USER, ("b@example.com", "sub-b", "both"))
    _hand_to_owner(cfg, name, owner_url)
    command.upgrade(cfg, "0075")
    with psycopg.connect(_with_db(ADMIN_URL, name), autocommit=True) as conn:
        # CUR AC2: existing users are on USD, whatever they chose before.
        users = conn.execute("SELECT email, currency FROM app_user ORDER BY email").fetchall()
        assert users == [("a@example.com", "USD"), ("b@example.com", "USD")]
        # CUR AC9: each workspace's currency is now the one its bills are paid in.
        tenants = conn.execute("SELECT name, paid_in_currency FROM tenant ORDER BY name").fetchall()
        assert tenants == [("Lagos", "NGN"), ("Nairobi", "KES")]
        # FORCE is back on after the backfill.
        forced = conn.execute(
            "SELECT relforcerowsecurity FROM pg_class WHERE relname = 'tenant'"
        ).fetchone()
        assert forced == (True,)
        # The previous release inserts workspaces with display_currency only.
        conn.execute(OLD_TENANT, ("Accra", "GH", "GHS"))
        row = conn.execute("SELECT paid_in_currency FROM tenant WHERE name = 'Accra'").fetchone()
        assert row == ("GHS",)
        # A new user starts on USD; only USD, NGN and GBP are allowed.
        conn.execute(OLD_USER, ("c@example.com", "sub-c", "usd"))
        assert conn.execute(
            "SELECT currency FROM app_user WHERE email = 'c@example.com'"
        ).fetchone() == ("USD",)
        with pytest.raises(psycopg.errors.CheckViolation):
            conn.execute("UPDATE app_user SET currency = 'EUR' WHERE email = 'c@example.com'")
        # The app role may update its own currency column (RLS limits it to its own row).
        grants = conn.execute(
            "SELECT privilege_type FROM information_schema.column_privileges "
            "WHERE table_name = 'app_user' AND column_name = 'currency' "
            "AND grantee = 'cloudoptics_app' ORDER BY 1"
        ).fetchall()
        assert grants == [("SELECT",), ("UPDATE",)]


def _columns(conn: psycopg.Connection) -> list[tuple[str, str]]:
    return [
        (str(t), str(c))
        for t, c in conn.execute(
            "SELECT table_name, column_name FROM information_schema.columns "
            "WHERE (table_name, column_name) IN (('app_user', 'currency'), "
            "('tenant', 'paid_in_currency')) ORDER BY 1"
        ).fetchall()
    ]


def test_cur_0075_round_trip(plain_owner: tuple[Config, str, str]) -> None:
    """Up, down and up again as the plain owner (review N1), with a workspace in the table,
    so every step that touches a FORCE RLS table's rows is run as on the managed cluster."""
    cfg, name, owner_url = plain_owner
    with psycopg.connect(_with_db(ADMIN_URL, name), autocommit=True) as conn:
        conn.execute(OLD_TENANT, ("Lagos", "NG", "NGN"))
    _hand_to_owner(cfg, name, owner_url)
    command.upgrade(cfg, "0075")
    with psycopg.connect(_with_db(ADMIN_URL, name), autocommit=True) as conn:
        assert _columns(conn) == [("app_user", "currency"), ("tenant", "paid_in_currency")]
        command.downgrade(cfg, PREVIOUS)
        assert _columns(conn) == []
        assert conn.execute("SELECT to_regprocedure('tenant_paid_in_default()')").fetchone() == (
            None,
        )
        command.upgrade(cfg, "0075")
        assert _columns(conn) == [("app_user", "currency"), ("tenant", "paid_in_currency")]
        # The backfill ran as the plain owner again: the workspace keeps its paid-in currency.
        assert conn.execute("SELECT paid_in_currency FROM tenant").fetchall() == [("NGN",)]
        forced = conn.execute("SELECT relforcerowsecurity FROM pg_class WHERE relname = 'tenant'")
        assert forced.fetchone() == (True,)
