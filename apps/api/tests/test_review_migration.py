"""Migration 0094 (PRD v2 REV, ADR-038) as a plain schema owner (NOSUPERUSER NOBYPASSRLS, as on
the managed cluster): the two tables with FORCE row-level security and their checks, the email
log's ``sending`` status, and a round trip whose downgrade marks lines still at ``sending`` as
``skipped`` in the FORCE RLS ``notification`` (it lifts FORCE for that, inside its transaction)."""

from __future__ import annotations

import secrets
import uuid
from collections.abc import Iterator
from datetime import date

import psycopg
import pytest
from alembic import command
from alembic.config import Config
from conftest import ADMIN_URL, API_DIR, _with_db
from psycopg import sql
from test_cur_migration import _hand_to_owner

REVISION = "0094"
#: Main's head when this migration was last rebased (#235).
PREVIOUS = "0090"
MONDAY = date(2026, 10, 19)


@pytest.fixture
def plain_owner() -> Iterator[tuple[Config, str, str]]:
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


def _line(conn: psycopg.Connection, tenant: uuid.UUID, key: str, status: str) -> None:
    conn.execute(
        "INSERT INTO notification (id, tenant_id, kind, dedupe_key, recipients, subject, status) "
        "VALUES (%s, %s, 'weekly_review', %s, '{}', 'Weekly review', %s)",
        (uuid.uuid4(), tenant, key, status),
    )


def _tables(conn: psycopg.Connection) -> list[tuple[str, bool, bool]]:
    return [
        (str(n), bool(e), bool(f))
        for n, e, f in conn.execute(
            "SELECT relname, relrowsecurity, relforcerowsecurity FROM pg_class "
            "WHERE relname IN ('weekly_review', 'review_link') ORDER BY relname"
        ).fetchall()
    ]


def _link(conn: psycopg.Connection, tenant: uuid.UUID, user: uuid.UUID, rec: uuid.UUID,
          *, secret_hash: bytes = b"\x01" * 32, action: str = "done") -> None:  # fmt: skip
    conn.execute(
        "INSERT INTO review_link (id, tenant_id, user_id, recommendation_id, action, week_start, "
        "secret_hash, expires_at) VALUES (%s, %s, %s, %s, %s, %s, %s, "
        "now() + interval '7 days')",
        (uuid.uuid4(), tenant, user, rec, action, MONDAY, secret_hash),
    )


def test_0094_tables_checks_and_round_trip_as_a_plain_owner(
    plain_owner: tuple[Config, str, str],
) -> None:
    cfg, name, owner_url = plain_owner
    tenant, user, rec = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    with psycopg.connect(_with_db(ADMIN_URL, name), autocommit=True) as conn:
        conn.execute(
            "INSERT INTO tenant (id, name, country_code, display_currency) "
            "VALUES (%s, 'Review Ltd', 'NG', 'NGN')",
            (tenant,),
        )
        conn.execute(
            "INSERT INTO app_user (id, email, auth_subject) VALUES (%s, %s, %s)",
            (user, f"r-{secrets.token_hex(3)}@example.com", f"sub-{secrets.token_hex(3)}"),
        )
        conn.execute(
            "INSERT INTO recommendation (id, tenant_id, fingerprint, type, rule_id, "
            "rule_version, rule_config, generation_id, provider_account_id, region_id, "
            "resource_id, title, cost_now_usd_month, cost_after_usd_month, savings_basis, "
            "effort, reversibility, risk_score, risk_level, confidence, priority_score, "
            "engine_version) VALUES (%s, %s, 'fp', 'R1', 'R1', 1, '{}', 1, '111122223333', "
            "'eu-west-2', 'vol-1', 'Delete volume', 10, 0, 'list_price', 'S', 'with_snapshot', "
            "10, 'low', 'high', 1, 'test')",
            (rec, tenant),
        )
        _line(conn, tenant, "digest:2026-10-12:a@example.com", "sent")
        with pytest.raises(psycopg.errors.CheckViolation):
            _line(conn, tenant, "digest:2026-10-19:a@example.com", "sending")
    _hand_to_owner(cfg, name, owner_url)
    command.upgrade(cfg, REVISION)
    with psycopg.connect(_with_db(ADMIN_URL, name), autocommit=True) as conn:
        assert _tables(conn) == [("review_link", True, True), ("weekly_review", True, True)]
        _line(conn, tenant, "digest:2026-10-19:a@example.com", "sending")
        # A week starts on a Monday and holds at most five actions.
        week = "INSERT INTO weekly_review (tenant_id, week_start, recommendation_ids) VALUES "
        with pytest.raises(psycopg.errors.CheckViolation):
            conn.execute(week + "(%s, '2026-10-20', '{}')", (tenant,))
        with pytest.raises(psycopg.errors.CheckViolation):
            conn.execute(week + "(%s, %s, %s)", (tenant, MONDAY, [uuid.uuid4() for _ in range(6)]))
        conn.execute(week + "(%s, %s, %s)", (tenant, MONDAY, [rec]))
        # A link keeps a SHA-256 (32 bytes) of its secret, for one of the two actions.
        with pytest.raises(psycopg.errors.CheckViolation):
            _link(conn, tenant, user, rec, secret_hash=b"\x01" * 31)
        with pytest.raises(psycopg.errors.CheckViolation):
            _link(conn, tenant, user, rec, action="dismissed")
        _link(conn, tenant, user, rec)
        # It goes with its recommendation.
        conn.execute("DELETE FROM recommendation WHERE id = %s", (rec,))
        assert conn.execute("SELECT count(*) FROM review_link").fetchone() == (0,)

        command.downgrade(cfg, PREVIOUS)
        assert _tables(conn) == []
        lines = conn.execute(
            "SELECT dedupe_key, status FROM notification ORDER BY dedupe_key"
        ).fetchall()
        assert lines == [
            ("digest:2026-10-12:a@example.com", "sent"),
            ("digest:2026-10-19:a@example.com", "skipped"),
        ]
        forced = conn.execute(
            "SELECT relforcerowsecurity FROM pg_class WHERE relname = 'notification'"
        ).fetchone()
        assert forced == (True,)
        with pytest.raises(psycopg.errors.CheckViolation):
            _line(conn, tenant, "digest:2026-10-26:a@example.com", "sending")

        command.upgrade(cfg, REVISION)
        assert [t for t, _, _ in _tables(conn)] == ["review_link", "weekly_review"]
