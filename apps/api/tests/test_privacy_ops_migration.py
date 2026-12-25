"""Migration 0079 (privacy operations, ADR-027): round trip, and run by a plain owner.

On the managed cluster the schema owner is no superuser and has no BYPASSRLS, so FORCE ROW
LEVEL SECURITY binds it. The retention and erasure functions run as that owner (SECURITY
DEFINER); this test proves they still see and remove the rows (0024, 0072 precedent), and that
the owner's own policies open only inside those functions (``SET app.retention = 'on'``), so an
ad-hoc DELETE as the owner removes nothing (ADR-027 §6)."""

from __future__ import annotations

import importlib.util
import json
import secrets
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta

import psycopg
import pytest
from alembic import command
from alembic.config import Config
from conftest import ADMIN_URL, API_DIR, APP_PASSWORD, _with_db
from psycopg import sql
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from test_deploy_review_migration import OWN_ALL

from cloudoptics.audit import log as audit
from cloudoptics.platform.db import scope

_spec = importlib.util.spec_from_file_location(
    "migration_0079", API_DIR / "migrations" / "versions" / "0079_privacy_operations.py"
)
assert _spec is not None and _spec.loader is not None
MIGRATION = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(MIGRATION)
BEFORE = MIGRATION.down_revision

FUNCTIONS = [*MIGRATION.FUNCTIONS, *MIGRATION.INTERNAL_FUNCTIONS]
NEW_POLICIES = (
    "membership_owner_read",
    "audit_owner_read",
    "audit_owner_purge",
    "audit_owner_anchor",
    "audit_no_forged_anchor",
)
OLD = datetime(2001, 1, 1, tzinfo=UTC)


def state(conn: psycopg.Connection) -> dict[str, object]:
    def one(query: str, params: tuple[object, ...] | None = None) -> object:
        row = conn.execute(query, params).fetchone()
        return None if row is None else row[0]

    return {
        "columns": one(
            "SELECT string_agg(column_name, ',' ORDER BY column_name) FROM "
            "information_schema.columns WHERE table_name = 'app_user' AND column_name IN "
            "('deleted_at', 'deleted_subject_hash', 'sign_in_deleted_at', 'last_seen_at', "
            "'terms_version', 'terms_accepted_at')"
        ),
        "tables": one(
            "SELECT string_agg(relname, ',' ORDER BY relname) FROM pg_class WHERE relname IN "
            "('retention_policy', 'account_provider_outbox')"
        ),
        "functions": sum(
            1 for fn in FUNCTIONS if one(f"SELECT to_regprocedure('{fn}')::text") is not None
        ),
        "policies": one(
            "SELECT count(*) FROM pg_policies WHERE policyname LIKE '%%\\_owner\\_retention' "
            "OR policyname = ANY(%s)",
            (list(NEW_POLICIES),),
        ),
        "old_sign_in": one(
            "SELECT to_regprocedure('app_user_sign_in(uuid, text, text, text, boolean)')::text"
        ),
        "sign_in_records_last_seen": one(
            "SELECT prosrc LIKE '%last_seen_at%' FROM pg_proc WHERE proname = 'app_user_sign_in'"
        ),
        # 0081's path that reads an unchanged user without writing (no row lock), kept by 0079
        # and put back by its downgrade.
        "sign_in_reads_unchanged_users": one(
            "SELECT prosrc LIKE '%u.email::text = p_email%' FROM pg_proc "
            "WHERE proname = 'app_user_sign_in'"
        ),
    }


@pytest.fixture
def fresh() -> Iterator[tuple[Config, str, psycopg.Connection]]:
    try:
        admin = psycopg.connect(ADMIN_URL, autocommit=True, connect_timeout=3)
    except psycopg.OperationalError as exc:
        pytest.skip(f"PostgreSQL not available: {exc}")
    name = f"cloudoptics_mig_{secrets.token_hex(4)}"
    admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    cfg = Config(str(API_DIR / "alembic.ini"))
    cfg.set_main_option(
        "sqlalchemy.url",
        _with_db(ADMIN_URL, name).replace("postgresql://", "postgresql+psycopg://"),
    )
    try:
        yield cfg, name, admin
    finally:
        admin.execute(
            sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name))
        )
        admin.close()


SIGN_IN_SOURCE = (
    "SELECT prosrc FROM pg_proc WHERE oid = "
    "to_regprocedure('app_user_sign_in(uuid, text, text, text, boolean)')"
)


def test_3a_4_0079_round_trip(fresh: tuple[Config, str, psycopg.Connection]) -> None:
    cfg, name, _ = fresh
    command.upgrade(cfg, BEFORE)
    with psycopg.connect(_with_db(ADMIN_URL, name), autocommit=True) as conn:
        [before] = conn.execute(SIGN_IN_SOURCE).fetchall()
        assert "u.email::text = p_email" in before[0]  # 0081's read-only path
        command.upgrade(cfg, "head")
        up = state(conn)
        assert up == {
            "columns": (
                "deleted_at,deleted_subject_hash,last_seen_at,sign_in_deleted_at,"
                "terms_accepted_at,terms_version"
            ),
            "tables": "account_provider_outbox,retention_policy",
            "functions": len(FUNCTIONS),
            "policies": len(MIGRATION.RETENTION_TABLES) + len(NEW_POLICIES),
            "old_sign_in": None,
            "sign_in_records_last_seen": True,
            "sign_in_reads_unchanged_users": True,
        }
        command.downgrade(cfg, BEFORE)
        assert state(conn) == {
            "columns": None,
            "tables": None,
            "functions": 0,
            "policies": 0,
            "old_sign_in": "app_user_sign_in(uuid,text,text,text,boolean)",
            "sign_in_records_last_seen": False,
            "sign_in_reads_unchanged_users": True,
        }
        # The downgrade puts back 0081's function, word for word (not 0041's).
        assert conn.execute(SIGN_IN_SOURCE).fetchall() == [before]
        command.upgrade(cfg, "head")
        assert state(conn) == up


def test_3a_4_0079_downgrade_refuses_while_a_sign_in_deletion_is_pending(
    fresh: tuple[Config, str, psycopg.Connection],
) -> None:
    """Review item 7: the outbox row is the only record of which provider user to delete, so
    the downgrade (which drops the table) refuses while one is pending."""
    cfg, name, _ = fresh
    command.upgrade(cfg, "head")
    user = uuid.uuid4()
    with psycopg.connect(_with_db(ADMIN_URL, name), autocommit=True) as conn:
        conn.execute(
            "INSERT INTO app_user (id, email, auth_subject) VALUES (%s, 'p@example.com', 'dev|p')",
            (user,),
        )
        conn.execute(
            "INSERT INTO account_provider_outbox (user_id, subject) VALUES (%s, 'workos|user_01')",
            (user,),
        )
        with pytest.raises(Exception, match="sign-in deletion"):
            command.downgrade(cfg, BEFORE)
        assert state(conn)["tables"] == "account_provider_outbox,retention_policy"
        conn.execute("DELETE FROM account_provider_outbox")
        command.downgrade(cfg, BEFORE)
        assert state(conn)["tables"] is None


SEED = """
INSERT INTO tenant (id, name, country_code, display_currency)
  VALUES (%(t)s, 'Plain Owner Ltd', 'NG', 'NGN');
INSERT INTO app_user (id, email, auth_subject) VALUES (%(u)s, 'leaver@example.com', 'dev|l');
INSERT INTO app_user (id, email, auth_subject) VALUES (%(m)s, 'member@example.com', 'dev|m');
INSERT INTO membership (tenant_id, user_id, role) VALUES (%(t)s, %(m)s, 'admin');
INSERT INTO notification (id, tenant_id, kind, dedupe_key, recipients, subject, status,
  created_at) VALUES (gen_random_uuid(), %(t)s, 'digest', 'k', '{}', 'Digest', 'sent', %(old)s);
INSERT INTO site_event (occurred_at, kind, path) VALUES (%(old)s, 'page_view', '/');
INSERT INTO connect_invite (id, tenant_id, provider, email, token_hash, expires_at)
  VALUES (gen_random_uuid(), %(t)s, 'aws', 'leaver@example.com', sha256('leaver'), now());
INSERT INTO connect_invite (id, tenant_id, provider, email, token_hash, expires_at)
  VALUES (gen_random_uuid(), %(t)s, 'aws', 'member@example.com', sha256('member'), now());
"""


async def test_3a_4_0079_works_for_a_plain_owner_under_force_rls(
    fresh: tuple[Config, str, psycopg.Connection], database: dict[str, str]
) -> None:
    """``database`` gives the app role its test password."""
    cfg, name, admin = fresh
    owner = f"mig_owner_{secrets.token_hex(4)}"
    password = secrets.token_hex(12)
    admin.execute(
        sql.SQL("CREATE ROLE {} LOGIN NOSUPERUSER NOBYPASSRLS PASSWORD {}").format(
            sql.Identifier(owner), sql.Literal(password)
        )
    )
    t, leaver, member = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    try:
        command.upgrade(cfg, BEFORE)
        with psycopg.connect(_with_db(ADMIN_URL, name), autocommit=True) as conn:
            for statement in filter(str.strip, SEED.split(";")):
                conn.execute(statement, {"t": t, "u": leaver, "m": member, "old": OLD})
            conn.execute("SELECT set_config('mig_test.owner', %s, false)", (owner,))
            conn.execute(OWN_ALL)
        # The database too, as on the managed cluster and in test_deploy_review_migration.py:
        # ``public`` belongs to pg_database_owner, so the owner may create 0079's tables and
        # functions in it.
        admin.execute(
            sql.SQL("ALTER DATABASE {} OWNER TO {}").format(
                sql.Identifier(name), sql.Identifier(owner)
            )
        )
        host = _with_db(ADMIN_URL, name).split("@", 1)[1]
        cfg.set_main_option("sqlalchemy.url", f"postgresql+psycopg://{owner}:{password}@{host}")
        command.upgrade(cfg, "head")

        with psycopg.connect(_with_db(ADMIN_URL, name), autocommit=True) as conn:
            # Backfilled: existing accounts count as seen now (nobody is erased at once).
            seen = conn.execute(
                "SELECT count(*) FROM app_user WHERE last_seen_at > now() - interval '1 hour'"
            ).fetchone()
            assert seen == (2,)
            forced = conn.execute(
                "SELECT count(*) FROM pg_class WHERE relforcerowsecurity AND relname = ANY(%s)",
                ([*MIGRATION.RETENTION_TABLES, "membership", "audit_log"],),
            ).fetchone()
            assert forced == (len(MIGRATION.RETENTION_TABLES) + 2,)
            conn.execute(
                "UPDATE app_user SET last_seen_at = %s WHERE id IN (%s, %s)", (OLD, leaver, member)
            )
            _seed_chain(conn, t)

        owner_url = f"postgresql://{owner}:{password}@{host}"
        with psycopg.connect(owner_url, autocommit=True) as conn:
            # ADR-027 §6: outside the functions the owner's policies stay shut.
            for table in ("notification", "site_event", "audit_log"):
                gone = conn.execute(sql.SQL("DELETE FROM {}").format(sql.Identifier(table)))
                assert gone.rowcount == 0, table
            # Only the owner writes the policy table: a reviewed migration in production.
            conn.execute(
                "UPDATE retention_policy SET enabled = true, dry_run = false "
                "WHERE data_class IN ('email_log', 'site_visits', 'accounts', 'audit')"
            )
        with psycopg.connect(owner_url) as conn:
            # One transaction: a function opens the owner's policies only while it runs.
            counted = conn.execute(
                "SELECT outcome, affected FROM retention_purge('email_log', false)"
            )
            assert counted.fetchone() == ("counted", 1)
            assert conn.execute("SELECT current_setting('app.retention', true)").fetchone() == ("",)
            assert conn.execute("DELETE FROM notification").rowcount == 0
            conn.rollback()

        app_url = f"postgresql://cloudoptics_app:{APP_PASSWORD}@{host}"
        with psycopg.connect(app_url, autocommit=True) as app:
            for cls in ("email_log", "site_visits"):
                n = app.execute(
                    "SELECT outcome, affected FROM retention_purge(%s, true)", (cls,)
                ).fetchone()
                assert n == ("removed", 1), cls
            rows = app.execute("SELECT id FROM retention_account_candidates('{}', 10)").fetchall()
            assert rows == [(leaver,)]  # the member belongs to a workspace
            queued = app.execute(
                "SELECT retention_erase_account(%s, '{}', %s)", (leaver, b"h" * 32)
            ).fetchone()
            assert queued is not None and queued[0] is not None
            due = app.execute("SELECT account_provider_due(10)").fetchall()
            assert due == [(queued[0],)]
            claim = app.execute("SELECT * FROM account_provider_claim(%s)", (queued[0],))
            assert claim.fetchone() == (leaver, "dev|l")
            app.execute("SELECT account_provider_settle(%s, true, NULL)", (queued[0],))
            assert app.execute("SELECT account_provider_due(10)").fetchall() == []
            chains = app.execute("SELECT tenant_id FROM audit_retention_chains()").fetchall()
            assert chains == [(t,)]
            # Owner-only power stays with the owner: the app role can change no period and write
            # no anchor itself, so it cannot erase audit history (ADR-027 §2 and §3).
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                app.execute("UPDATE retention_policy SET period_days = 365")
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                app.execute(
                    "INSERT INTO audit_log (tenant_id, actor_type, action, row_hash) "
                    "VALUES (NULL, 'system', 'audit.purged', sha256('x'))"
                )
            # The switch in the owner's policies gives the app role nothing (they are TO the owner).
            app.execute("SELECT set_config('app.retention', 'on', false)")
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                app.execute("DELETE FROM audit_log")
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                app.execute("UPDATE retention_policy SET period_days = 365")
            app.execute("SELECT set_config('app.retention', '', false)")

        engine = create_async_engine(app_url.replace("postgresql://", "postgresql+psycopg://"))
        try:
            async with AsyncSession(engine) as s, s.begin():
                await scope(s, tenant_id=t)
                result = await audit.purge(s, t, apply=True)
                assert (result.status, result.count) == ("removed", 2)
                assert await audit.verify_chain(s, t)
        finally:
            await engine.dispose()

        with psycopg.connect(_with_db(ADMIN_URL, name), autocommit=True) as conn:
            email = conn.execute("SELECT email::text FROM app_user WHERE id = %s", (leaver,))
            assert email.fetchone() == (f"deleted+{leaver}@deleted.invalid",)
            invited = conn.execute("SELECT email::text FROM connect_invite ORDER BY email")
            assert invited.fetchall() == [("member@example.com",)]
            # settle(done) recorded the provider's confirmation; once it is older than the
            # period, the sign_in_hashes purge (as the app role) removes the hash.
            confirmed = conn.execute(
                "SELECT sign_in_deleted_at IS NOT NULL, deleted_subject_hash IS NOT NULL "
                "FROM app_user WHERE id = %s",
                (leaver,),
            )
            assert confirmed.fetchone() == (True, True)
            conn.execute("UPDATE app_user SET sign_in_deleted_at = %s WHERE id = %s", (OLD, leaver))
            conn.execute(
                "UPDATE retention_policy SET enabled = true, dry_run = false "
                "WHERE data_class = 'sign_in_hashes'"
            )
        with psycopg.connect(app_url, autocommit=True) as app:
            n = app.execute("SELECT outcome, affected FROM retention_purge('sign_in_hashes', true)")
            assert n.fetchone() == ("removed", 1)
        with psycopg.connect(_with_db(ADMIN_URL, name), autocommit=True) as conn:
            hashed = conn.execute(
                "SELECT deleted_subject_hash FROM app_user WHERE id = %s", (leaver,)
            )
            assert hashed.fetchone() == (None,)
            left = conn.execute(
                "SELECT count(*) FROM audit_log WHERE tenant_id = %s", (t,)
            ).fetchone()
            assert left == (2,)  # one kept entry and the anchor
    finally:
        admin.execute(
            sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name))
        )
        admin.execute(sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(owner)))


def _seed_chain(conn: psycopg.Connection, tenant: uuid.UUID) -> None:
    prev = None
    for n, at in enumerate([OLD, OLD + timedelta(hours=1), datetime.now(UTC)]):
        rec = {
            "tenant_id": str(tenant),
            "actor_type": "system",
            "actor_id": None,
            "action": "test.entry",
            "target_type": None,
            "target_id": None,
            "before": None,
            "after": {"n": n},
            "occurred_at": at.astimezone(UTC).isoformat(),
        }
        digest = audit._row_hash(prev, rec)
        conn.execute(
            "INSERT INTO audit_log (tenant_id, actor_type, action, after, occurred_at, prev_hash, "
            "row_hash) VALUES (%s, 'system', 'test.entry', %s, %s, %s, %s)",
            (tenant, json.dumps({"n": n}), at, prev, digest),
        )
        prev = digest
