"""Migration 0086 (PRD v2 4b-JIRA, ADR-033) as a plain schema owner (NOSUPERUSER NOBYPASSRLS,
as on the managed cluster): the two tables with FORCE row-level security, their checks (no
token on a connection that must sign in again, one issue link per recommendation and site),
and a round trip whose downgrade deletes the Jira sign-in states from the FORCE RLS
``oauth_state`` (it lifts FORCE for that, inside its transaction) and keeps the others."""

from __future__ import annotations

import secrets
import uuid
from collections.abc import Iterator

import psycopg
import pytest
from alembic import command
from alembic.config import Config
from conftest import ADMIN_URL, API_DIR, _with_db
from psycopg import sql
from test_cur_migration import _hand_to_owner

REVISION = "0086"
#: Main's head when this migration was written (#214). A migration merged on main before this
#: one moves 0086's down_revision and this constant together.
PREVIOUS = "0088"


@pytest.fixture
def plain_owner() -> Iterator[tuple[Config, str, str]]:
    """A database at the revision before 0086, and the URL of a NOSUPERUSER NOBYPASSRLS role
    that will own it (``_hand_to_owner``), as in test_cur_migration."""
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


def _tenant(conn: psycopg.Connection) -> uuid.UUID:
    tenant = uuid.uuid4()
    conn.execute(
        "INSERT INTO tenant (id, name, country_code, display_currency) "
        "VALUES (%s, 'Jira Ltd', 'NG', 'NGN')",
        (tenant,),
    )
    return tenant


def _state(conn: psycopg.Connection, tenant: uuid.UUID, provider: str) -> None:
    conn.execute(
        "INSERT INTO oauth_state (id, tenant_id, user_id, provider, state_hash, expires_at) "
        "VALUES (%s, %s, %s, %s, %s, now() + interval '10 minutes')",
        (uuid.uuid4(), tenant, uuid.uuid4(), provider, uuid.uuid4().bytes * 2),
    )


def _tables(conn: psycopg.Connection) -> list[tuple[str, bool, bool]]:
    return [
        (str(n), bool(e), bool(f))
        for n, e, f in conn.execute(
            "SELECT relname, relrowsecurity, relforcerowsecurity FROM pg_class "
            "WHERE relname IN ('jira_connection', 'jira_issue_link') ORDER BY relname"
        ).fetchall()
    ]


def test_0086_tables_checks_and_round_trip_as_a_plain_owner(
    plain_owner: tuple[Config, str, str],
) -> None:
    cfg, name, owner_url = plain_owner
    with psycopg.connect(_with_db(ADMIN_URL, name), autocommit=True) as conn:
        tenant = _tenant(conn)
        _state(conn, tenant, "digitalocean")
    _hand_to_owner(cfg, name, owner_url)
    command.upgrade(cfg, REVISION)
    with psycopg.connect(_with_db(ADMIN_URL, name), autocommit=True) as conn:
        assert _tables(conn) == [
            ("jira_connection", True, True),
            ("jira_issue_link", True, True),
        ]
        _state(conn, tenant, "jira")
        # A connection that must sign in again holds no token; a connected one holds both.
        with pytest.raises(psycopg.errors.CheckViolation):
            conn.execute(
                "INSERT INTO jira_connection (id, tenant_id, status, access_enc, refresh_enc, "
                "access_expires_at) VALUES (%s, %s, 'reconnect', '\\x01', '\\x02', now())",
                (uuid.uuid4(), tenant),
            )
        with pytest.raises(psycopg.errors.CheckViolation):
            conn.execute(
                "INSERT INTO jira_connection (id, tenant_id, status) VALUES (%s, %s, 'connected')",
                (uuid.uuid4(), tenant),
            )
        # A site address is https with a host only.
        with pytest.raises(psycopg.errors.CheckViolation):
            conn.execute(
                "INSERT INTO jira_connection (id, tenant_id, status, cloud_id, site_name, "
                "site_url) VALUES (%s, %s, 'reconnect', 'c1', 'X', 'https://x.net/evil')",
                (uuid.uuid4(), tenant),
            )
        conn.execute(
            "INSERT INTO jira_connection (id, tenant_id, status) VALUES (%s, %s, 'reconnect')",
            (uuid.uuid4(), tenant),
        )
        forced = conn.execute(
            "SELECT relforcerowsecurity FROM pg_class WHERE relname = 'oauth_state'"
        ).fetchone()
        assert forced == (True,)

        command.downgrade(cfg, PREVIOUS)
        assert _tables(conn) == []
        # The Jira state is gone, the DigitalOcean one kept, FORCE back on, the check as before.
        providers = conn.execute("SELECT provider FROM oauth_state").fetchall()
        assert providers == [("digitalocean",)]
        forced = conn.execute(
            "SELECT relforcerowsecurity FROM pg_class WHERE relname = 'oauth_state'"
        ).fetchone()
        assert forced == (True,)
        with pytest.raises(psycopg.errors.CheckViolation):
            _state(conn, tenant, "jira")

        command.upgrade(cfg, REVISION)
        assert [t for t, _, _ in _tables(conn)] == ["jira_connection", "jira_issue_link"]
