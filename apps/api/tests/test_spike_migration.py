"""Migration 0099 (4b-ALR, ADR-039) as a plain schema owner (NOSUPERUSER NOBYPASSRLS, as on the
managed cluster): the three tables with FORCE row-level security and their checks, one open
episode per line, the episodes and checks going with their connection, and a round trip."""

from __future__ import annotations

import importlib.util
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

REVISION = "0099"
TABLES = ["spike_check", "spike_episode", "spike_setting"]


def _previous() -> str:
    """The revision 0099 revises (main's head when it was last rebased)."""
    path = API_DIR / "migrations" / "versions" / "0099_spike_warning.py"
    spec = importlib.util.spec_from_file_location("spike_0099", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return str(module.down_revision)


PREVIOUS = _previous()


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


def _tables(conn: psycopg.Connection) -> list[tuple[str, bool, bool]]:
    return [
        (str(n), bool(e), bool(f))
        for n, e, f in conn.execute(
            "SELECT relname, relrowsecurity, relforcerowsecurity FROM pg_class "
            "WHERE relname = ANY(%s) AND relkind = 'r' ORDER BY relname",
            (TABLES,),
        ).fetchall()
    ]


EPISODE = (
    "INSERT INTO spike_episode (id, tenant_id, connection_id, account_id, region, source, item, "
    "started_at, last_spike_at, ended_at, first_usd, first_baseline_usd, peak_usd, "
    "peak_baseline_usd, peak_at) VALUES (%s, %s, %s, %s, %s, %s, 'nat-1', "
    "'2027-01-12T09:00:00Z', '2027-01-12T09:00:00Z', %s, 9, 1, 9, 1, '2027-01-12T09:00:00Z')"
)


def _episode(conn: psycopg.Connection, tenant: uuid.UUID, connection: uuid.UUID, *,
             account: str = "123456789012", region: str = "us-east-1", source: str = "nat",
             ended: str | None = None) -> None:  # fmt: skip
    conn.execute(EPISODE, (uuid.uuid4(), tenant, connection, account, region, source, ended))


def test_0099_tables_checks_and_round_trip_as_a_plain_owner(
    plain_owner: tuple[Config, str, str],
) -> None:
    cfg, name, owner_url = plain_owner
    tenant, connection = uuid.uuid4(), uuid.uuid4()
    with psycopg.connect(_with_db(ADMIN_URL, name), autocommit=True) as conn:
        conn.execute(
            "INSERT INTO tenant (id, name, country_code, display_currency) "
            "VALUES (%s, 'Spike Ltd', 'NG', 'NGN')",
            (tenant,),
        )
        conn.execute(
            "INSERT INTO cloud_connection (id, tenant_id, provider_account_id, account_type, "
            "role_arn, external_id_enc, stack_name) VALUES (%s, %s, '123456789012', "
            "'standalone', 'arn', '\\x00', 's')",
            (connection, tenant),
        )
    _hand_to_owner(cfg, name, owner_url)
    command.upgrade(cfg, REVISION)
    with psycopg.connect(_with_db(ADMIN_URL, name), autocommit=True) as conn:
        assert _tables(conn) == [(t, True, True) for t in TABLES]
        # The settings' defaults, and their bounds.
        conn.execute("INSERT INTO spike_setting (tenant_id) VALUES (%s)", (tenant,))
        row = conn.execute(
            "SELECT enabled, ratio, floor_usd, quiet_start, quiet_end, daily_cap FROM spike_setting"
        ).fetchone()
        assert row is not None
        assert (row[0], str(row[1]), str(row[2]), row[3], row[4], row[5]) == (
            False, "2.00", "5.00", 22, 7, 3,
        )  # fmt: skip
        for bad in (
            "UPDATE spike_setting SET ratio = 1.1",
            "UPDATE spike_setting SET floor_usd = 0.5",
            "UPDATE spike_setting SET quiet_start = 24",
            "UPDATE spike_setting SET daily_cap = 0",
        ):
            with pytest.raises(psycopg.errors.CheckViolation):
                conn.execute(bad)
        # Episodes: AWS ids only, one open per line.
        for bad in ({"account": "12345"}, {"region": "US EAST"}, {"source": "lambda"}):
            with pytest.raises(psycopg.errors.CheckViolation):
                _episode(conn, tenant, connection, **bad)
        with pytest.raises(psycopg.errors.CheckViolation):  # ends after its last spike
            _episode(conn, tenant, connection, ended="2027-01-12T09:00:00Z")
        _episode(conn, tenant, connection)
        with pytest.raises(psycopg.errors.UniqueViolation):
            _episode(conn, tenant, connection)
        _episode(conn, tenant, connection, ended="2027-01-12T13:00:00Z")  # an ended one may repeat
        conn.execute(
            "INSERT INTO spike_check (tenant_id, connection_id, status, reason) "
            "VALUES (%s, %s, 'couldnt_check', 'no_read_limit')",
            (tenant, connection),
        )
        with pytest.raises(psycopg.errors.CheckViolation):
            conn.execute(
                "UPDATE spike_check SET gaps = %s",
                ('{"reason": "x"}',),
            )
        # Episodes and checks go with their connection; the setting stays with the workspace.
        conn.execute("DELETE FROM cloud_connection WHERE id = %s", (connection,))
        counts = [
            conn.execute(sql.SQL("SELECT count(*) FROM {}").format(sql.Identifier(t))).fetchone()
            for t in TABLES
        ]
        assert counts == [(0,), (0,), (1,)]

        command.downgrade(cfg, PREVIOUS)
        assert _tables(conn) == []
        command.upgrade(cfg, REVISION)
        assert _tables(conn) == [(t, True, True) for t in TABLES]
