"""Migration 0083 (PRD v2 CRD, ADR-030): several credits per balance, and the credits alerts'
state, run as a plain schema owner (NOSUPERUSER NOBYPASSRLS, as on the managed cluster).

- ``credit_balance`` is FORCE ROW LEVEL SECURITY: the seed of ``unseen`` alert rows (CRD AC5,
  "never send for a crossing that happened before the feature existed") lifts FORCE for itself
  and puts it back.
- ``credit_alert`` is a tenant table with FORCE ROW LEVEL SECURITY and the app role may not
  delete from it.
- The previous release still inserts balances without ``parts`` (expand only, docs/11f §2.4).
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
from test_cur_migration import OLD_TENANT, _hand_to_owner

#: The revision before 0083 on main (0089, SEC-A #232). A migration merged on main before this one
#: moves 0083's down_revision and this constant together.
PREVIOUS = "0089"

OLD_BALANCE = (
    "INSERT INTO credit_balance (id, tenant_id, amount_usd, as_of, expires_on) "
    "SELECT gen_random_uuid(), id, %s, '2026-09-20', '2027-06-30' FROM tenant WHERE name = %s"
)

CREDITS_PREFERENCE = (
    "INSERT INTO notification_preference (tenant_id, kind, email) "
    "SELECT id, 'credits_alert', false FROM tenant WHERE name = %s"
)

NEW_ALERT = (
    "INSERT INTO credit_alert (id, tenant_id, threshold, episode, status) "
    "SELECT gen_random_uuid(), id, %s, %s, %s FROM tenant WHERE name = 'Lagos'"
)


@pytest.fixture
def plain_owner() -> Iterator[tuple[Config, str, str]]:
    """A database at the revision before 0083, and the URL of a plain owner role."""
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


def _alerts(conn: psycopg.Connection) -> list[tuple[object, ...]]:
    return conn.execute(
        "SELECT t.name, a.threshold, a.episode, a.status FROM credit_alert a "
        "JOIN tenant t ON t.id = a.tenant_id ORDER BY t.name, a.threshold DESC"
    ).fetchall()


def _forced(conn: psycopg.Connection) -> list[tuple[object, ...]]:
    return conn.execute(
        "SELECT relname, relrowsecurity, relforcerowsecurity FROM pg_class "
        "WHERE relname IN ('credit_balance', 'credit_alert') ORDER BY relname"
    ).fetchall()


def test_crd_0083_as_a_plain_owner(plain_owner: tuple[Config, str, str]) -> None:
    cfg, name, owner_url = plain_owner
    with psycopg.connect(_with_db(ADMIN_URL, name), autocommit=True) as conn:
        conn.execute(OLD_TENANT, ("Lagos", "NG", "NGN"))
        conn.execute(OLD_TENANT, ("Nairobi", "KE", "KES"))
        conn.execute(OLD_BALANCE, (1500, "Lagos"))
        conn.execute(OLD_BALANCE, (900, "Lagos"))  # a second entry: still one set of rows
    _hand_to_owner(cfg, name, owner_url)
    command.upgrade(cfg, "0083")
    with psycopg.connect(_with_db(ADMIN_URL, name), autocommit=True) as conn:
        # Only the workspace that had a balance is seeded; Nairobi's first look will count.
        assert _alerts(conn) == [
            ("Lagos", 90, 1, "unseen"),
            ("Lagos", 30, 1, "unseen"),
            ("Lagos", 7, 1, "unseen"),
        ]
        assert _forced(conn) == [("credit_alert", True, True), ("credit_balance", True, True)]
        policies = conn.execute(
            "SELECT policyname FROM pg_policies WHERE tablename = 'credit_alert'"
        ).fetchall()
        assert policies == [("tenant_isolation",)]
        grants = conn.execute(
            "SELECT privilege_type FROM information_schema.role_table_grants "
            "WHERE table_name = 'credit_alert' AND grantee = 'cloudoptics_app' ORDER BY 1"
        ).fetchall()
        assert grants == [("INSERT",), ("SELECT",), ("UPDATE",)]
        # The previous release inserts a balance without parts; this one with them.
        conn.execute(OLD_BALANCE, (100, "Nairobi"))
        assert conn.execute(
            "SELECT count(*) FROM credit_balance WHERE parts IS NULL"
        ).fetchone() == (3,)
        conn.execute(
            "UPDATE credit_balance SET parts = %s::jsonb WHERE amount_usd = 100",
            ('[{"amountUsd": "100.00", "expiresOn": "2027-06-30"}]',),
        )
        # Review 10: each credit needs its amount and its expiry (every AWS credit has one).
        no_expiry = '[{"amountUsd": "5.00"}]'
        null_expiry = '[{"amountUsd": "5.00", "expiresOn": null}]'
        no_amount = '[{"expiresOn": "2027-01-31"}]'
        part = '{"amountUsd": "1", "expiresOn": "2027-01-31"}'
        too_many = "[" + ",".join([part] * 21) + "]"
        for bad in ("[]", "{}", "[{}]", "[1]", no_expiry, null_expiry, no_amount, too_many):
            with pytest.raises(psycopg.errors.CheckViolation):
                conn.execute(
                    "UPDATE credit_balance SET parts = %s::jsonb WHERE amount_usd = 100", (bad,)
                )
        # Review 9: the time a re-arm's far date was first seen (held 24 hours before it counts).
        assert conn.execute(
            "SELECT data_type FROM information_schema.columns "
            "WHERE table_name = 'credit_alert' AND column_name = 'far_since'"
        ).fetchone() == ("timestamp with time zone",)
        # Review 5: the credits alert is an optional email, with its own preference.
        conn.execute(CREDITS_PREFERENCE, ("Lagos",))
        # A crossing needs its date, run-out and days; an unseen or armed row has none.
        for threshold, episode, status, error in (
            (90, 2, "due", psycopg.errors.CheckViolation),
            (60, 1, "armed", psycopg.errors.CheckViolation),
            (90, 1, "armed", psycopg.errors.UniqueViolation),
        ):
            with pytest.raises(error):
                conn.execute(NEW_ALERT, (threshold, episode, status))


def test_crd_0083_round_trip(plain_owner: tuple[Config, str, str]) -> None:
    """Up, down and up again as the plain owner, with a balance in the table."""
    cfg, name, owner_url = plain_owner
    with psycopg.connect(_with_db(ADMIN_URL, name), autocommit=True) as conn:
        conn.execute(OLD_TENANT, ("Lagos", "NG", "NGN"))
        conn.execute(OLD_BALANCE, (1500, "Lagos"))
    _hand_to_owner(cfg, name, owner_url)
    command.upgrade(cfg, "0083")
    with psycopg.connect(_with_db(ADMIN_URL, name), autocommit=True) as conn:
        assert len(_alerts(conn)) == 3
        conn.execute(CREDITS_PREFERENCE, ("Lagos",))
        command.downgrade(cfg, PREVIOUS)
        # The kind goes with its preferences (FORCE lifted for that, as for the seed).
        assert conn.execute(
            "SELECT count(*) FROM notification_preference WHERE kind = 'credits_alert'"
        ).fetchone() == (0,)
        with pytest.raises(psycopg.errors.CheckViolation):
            conn.execute(CREDITS_PREFERENCE, ("Lagos",))
        assert conn.execute("SELECT to_regclass('credit_alert')").fetchone() == (None,)
        # FORCE was lifted only to delete the kind's rows: it is back on.
        assert conn.execute(
            "SELECT relforcerowsecurity FROM pg_class WHERE relname = 'notification_preference'"
        ).fetchone() == (True,)
        parts = conn.execute(
            "SELECT count(*) FROM information_schema.columns "
            "WHERE table_name = 'credit_balance' AND column_name = 'parts'"
        ).fetchone()
        assert parts == (0,)
        assert _forced(conn) == [("credit_balance", True, True)]
        command.upgrade(cfg, "0083")
        assert len(_alerts(conn)) == 3
        assert _forced(conn) == [("credit_alert", True, True), ("credit_balance", True, True)]
