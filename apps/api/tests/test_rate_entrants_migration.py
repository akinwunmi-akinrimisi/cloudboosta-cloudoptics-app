"""Migration 0089: rate entrants are no longer visible to every session.

0041 let any session read the ``app_user`` row of each staff member who entered an exchange
rate, for the rate history. 0089 recreates ``app_user_visible`` without that clause; the rate
history now says "Cloudoptics staff" (``fx.routes.RateEntry``). Every other clause stays. The
round trip runs as the schema owner the managed cluster has: no superuser, no BYPASSRLS.
"""

from __future__ import annotations

import uuid

import psycopg
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from conftest import ADMIN_URL, API_DIR, _with_db
from test_drift_migration import plain_owner

REVISION = "0089"

POLICY = (
    "SELECT cmd, qual FROM pg_policies WHERE tablename = 'app_user' "
    "AND policyname = 'app_user_visible'"
)
USER = "INSERT INTO app_user (id, email, auth_subject) VALUES (%s, %s, %s)"
RATE = (
    "INSERT INTO fx_rate (id, currency, rate_date, basis, rate, source, entered_by) "
    "VALUES (gen_random_uuid(), 'QAR', '2026-03-02', 'official', 3.64, 'manual', %s)"
)
SEEN = "SELECT count(*) FROM app_user WHERE id = %s"
#: The clauses 0041 wrote that 0089 keeps, as PostgreSQL prints them back.
KEPT = (
    "app_current_user()",
    "app_support_console()",
    "FROM membership m",
    "FROM audit_log a",
    "FROM support_access_grant g",
)


def _seen(conn: psycopg.Connection, user: uuid.UUID, target: uuid.UUID, console: bool) -> int:
    """How many rows of ``target`` the app role sees with ``user``'s scope (no workspace)."""
    with conn.transaction(force_rollback=True):
        conn.execute("SET LOCAL ROLE cloudoptics_app")
        conn.execute(
            "SELECT set_config('app.user_id', %s, true), set_config('app.tenant_id', '', true), "
            "set_config('app.support_console', %s, true)",
            (str(user), "on" if console else ""),
        )
        row = conn.execute(SEEN, (target,)).fetchone()
    assert row is not None
    return int(row[0])


def state(conn: psycopg.Connection, staff: uuid.UUID, newcomer: uuid.UUID) -> tuple[object, ...]:
    """(the policy's command, whether it names fx_rate, whether every kept clause is there,
    the newcomer sees the entrant, the newcomer sees themself, the console sees the entrant,
    the revision)."""
    policy = conn.execute(POLICY).fetchone()
    assert policy is not None
    cmd, qual = policy
    version = conn.execute("SELECT version_num FROM alembic_version").fetchone()
    assert version is not None
    return (
        cmd,
        "fx_rate" in qual,
        all(clause in qual for clause in KEPT),
        _seen(conn, newcomer, staff, console=False),
        _seen(conn, newcomer, newcomer, console=False),
        _seen(conn, newcomer, staff, console=True),
        version[0],
    )


def test_0089_round_trip_as_a_plain_owner() -> None:
    script = ScriptDirectory.from_config(Config(str(API_DIR / "alembic.ini")))
    assert len(script.get_heads()) == 1, script.get_heads()
    revision = script.get_revision(REVISION)
    assert revision is not None and isinstance(revision.down_revision, str)
    before = revision.down_revision
    staff, newcomer = uuid.uuid4(), uuid.uuid4()
    with (
        plain_owner(before) as (cfg, name),
        psycopg.connect(_with_db(ADMIN_URL, name), autocommit=True) as conn,
    ):
        conn.execute(USER, (staff, "rates@cloudoptics.example", "staff-sub"))
        conn.execute(USER, (newcomer, "new@example.com", "new-sub"))
        conn.execute(RATE, (staff,))
        # 0041: anyone sees the entrant of a rate.
        assert state(conn, staff, newcomer) == ("SELECT", True, True, 1, 1, 1, before)
        command.upgrade(cfg, REVISION)
        up = state(conn, staff, newcomer)
        assert up == ("SELECT", False, True, 0, 1, 1, REVISION)
        command.downgrade(cfg, before)
        assert state(conn, staff, newcomer) == ("SELECT", True, True, 1, 1, 1, before)
        command.upgrade(cfg, REVISION)
        assert state(conn, staff, newcomer) == up
