"""Each account's newest bill day is read from an index (4c-RULES, ADR-031; review of #224,
round 4: S-r4-2; migration 0093).

``NEWEST_BILL_DAYS`` grouped every row of the workspace's ``cost_resource_daily`` (a parallel
scan, 6.8 s on 4.8 million rows in the review). It now walks the distinct account and
connection pairs on ``cost_resource_daily_newest_day_idx`` and reads each pair's newest day
from the end of its range. The results are the grouped query's (kept here as the reference),
over the connections that are not disconnected, for the tenant of the session only.
"""

from __future__ import annotations

import importlib.util
import secrets
import uuid
from collections.abc import Iterator
from datetime import date
from typing import Any

import psycopg
import pytest
from alembic import command
from alembic.config import Config
from conftest import ADMIN_URL, API_DIR, _with_db
from httpx import AsyncClient
from psycopg import sql
from sqlalchemy import event, text
from test_ingestion import connected

from cloudoptics.analysis import billing
from cloudoptics.platform.db import get_engine, get_sessionmaker, scope

INDEX = "cost_resource_daily_newest_day_idx"
# The query before round 4, with the disconnected connections left out: the reference.
GROUPED = text(
    "SELECT c.provider_account_id, max(c.usage_date) FROM cost_resource_daily c "
    "JOIN cloud_connection k ON k.id = c.connection_id AND k.status <> 'disconnected' "
    "WHERE c.provider = :p GROUP BY c.provider_account_id"
)
ACCOUNTS = ("111111111111", "222222222222", "333333333333")


async def another_connection(
    client: AsyncClient, owner_sql: Any, tenant: str, headers: dict[str, str], status: str
) -> str:
    account = "".join(secrets.choice("0123456789") for _ in range(12))
    r = await client.post(f"/v1/tenants/{tenant}/connections", json={"awsAccountId": account},
                          headers=headers)  # fmt: skip
    assert r.status_code == 201, r.text
    connection = str(r.json()["connection"]["id"])
    owner_sql("UPDATE cloud_connection SET status = %s WHERE id = %s", status, connection)
    return connection


def lines(owner_sql: Any, tenant: str, connection: str, account: str, first: date, days: int,
          resources: int = 1) -> None:  # fmt: skip
    owner_sql(
        "INSERT INTO cost_resource_daily (tenant_id, connection_id, provider, usage_date, "
        "billing_period, provider_account_id, service_code, region_id, usage_type, resource_id, "
        "effective_cost_usd, usage_quantity) SELECT %s, %s, 'aws', %s::date + d, "
        "date_trunc('month', %s::date + d)::date, %s, 'AmazonEC2', 'us-east-1', "
        "'USE1-BoxUsage:t3.micro', 'i-' || n, 1, 1 "
        "FROM generate_series(0, %s - 1) d, generate_series(1, %s) n",
        tenant, connection, first, first, account, days, resources,
    )  # fmt: skip


async def read(stmt: Any, tenant: str) -> dict[str, date]:
    async with get_sessionmaker()() as db, db.begin():
        await scope(db, tenant_id=uuid.UUID(tenant))
        return {str(a).strip(): d for a, d in await db.execute(stmt, {"p": "aws"})}


@pytest.fixture
async def workspaces(client: AsyncClient, login: Any, owner_sql: Any) -> dict[str, Any]:
    """Two workspaces. The first bills three accounts through a healthy connection (to
    30 Nov), a second healthy one (one account to 2 Dec) and a disconnected one (to 9 Dec,
    and a fourth account only there). The second workspace bills the same account ids to
    20 Dec: row-level security keeps it out of the first's days."""
    tenant, healthy, headers = await connected(client, login, owner_sql)
    later = await another_connection(client, owner_sql, tenant, headers, "healthy")
    gone = await another_connection(client, owner_sql, tenant, headers, "disconnected")
    for account in ACCOUNTS:
        lines(owner_sql, tenant, healthy, account, date(2026, 11, 1), 30, resources=200)
    lines(owner_sql, tenant, later, ACCOUNTS[1], date(2026, 11, 20), 13)
    lines(owner_sql, tenant, gone, ACCOUNTS[0], date(2026, 11, 1), 39)
    lines(owner_sql, tenant, gone, "444444444444", date(2026, 11, 1), 39)
    other, other_connection, _ = await connected(client, login, owner_sql)
    for account in ACCOUNTS:
        lines(owner_sql, other, other_connection, account, date(2026, 11, 1), 50)
    owner_sql("ANALYZE cost_resource_daily")
    owner_sql("ANALYZE cloud_connection")
    return {"tenant": tenant, "other": other}


async def test_newest_bill_days_are_the_grouped_ones(workspaces: dict[str, Any]) -> None:
    expected = {ACCOUNTS[0]: date(2026, 11, 30), ACCOUNTS[1]: date(2026, 12, 2),
                ACCOUNTS[2]: date(2026, 11, 30)}  # fmt: skip
    assert await read(GROUPED, workspaces["tenant"]) == expected
    assert await read(billing.NEWEST_BILL_DAYS, workspaces["tenant"]) == expected
    async with get_sessionmaker()() as db, db.begin():
        await scope(db, tenant_id=uuid.UUID(workspaces["tenant"]))
        assert await billing.newest_bill_days(db) == expected
    other = dict.fromkeys(ACCOUNTS, date(2026, 12, 20))
    assert await read(billing.NEWEST_BILL_DAYS, workspaces["other"]) == other
    assert await read(GROUPED, workspaces["other"]) == other


async def test_a_workspace_without_a_bill_has_no_newest_day(
    client: AsyncClient, login: Any, owner_sql: Any
) -> None:
    tenant, _, _ = await connected(client, login, owner_sql)
    assert await read(billing.NEWEST_BILL_DAYS, tenant) == {}


async def plan_of(stmt: Any, tenant: str) -> str:
    """EXPLAIN of ``stmt``. The prefix is added at the cursor, so the statement planned is the
    module's own text."""
    engine = get_engine().sync_engine

    def explain(
        conn: Any, cursor: Any, statement: str, parameters: Any, *rest: Any
    ) -> tuple[str, Any]:
        if "cost_resource_daily" in statement:
            statement = "EXPLAIN (COSTS OFF) " + statement
        return statement, parameters

    event.listen(engine, "before_cursor_execute", explain, retval=True)
    try:
        async with get_sessionmaker()() as db, db.begin():
            await scope(db, tenant_id=uuid.UUID(tenant))
            return "\n".join(r[0] for r in await db.execute(stmt, {"p": "aws"}))
    finally:
        event.remove(engine, "before_cursor_execute", explain)


async def test_newest_bill_days_read_the_index(workspaces: dict[str, Any]) -> None:
    """Every read of ``cost_resource_daily`` is on the index, with the workspace (from
    row-level security), the provider and the pair in its Index Cond; no scan of the table."""
    plan = await plan_of(billing.NEWEST_BILL_DAYS, workspaces["tenant"])
    assert "Seq Scan on cost_resource_daily" not in plan, plan
    assert "Bitmap Heap Scan on cost_resource_daily" not in plan, plan
    scans = [x for x in plan.splitlines() if "on cost_resource_daily" in x]
    assert len(scans) == 3 and all(f"using {INDEX} on cost_resource_daily" in x
                                   for x in scans), plan  # fmt: skip
    conds = [x for x in plan.splitlines() if "Index Cond:" in x]
    assert len(conds) == 3, plan
    # app_current_tenant() is inlined: the policy's NULLIF(current_setting('app.tenant_id')).
    tenant = "(tenant_id = (NULLIF(current_setting('app.tenant_id'"
    assert all(tenant in c and "(provider = 'aws'" in c for c in conds), plan
    assert sum("ROW(provider_account_id, connection_id) >" in c for c in conds) == 1, plan
    # Each pair's newest day: from the end of its range.
    assert sum("(connection_id = pair.connection_id)" in c for c in conds) == 1, plan
    assert f"Scan Backward using {INDEX}" in plan, plan


# --- Migration 0093 round trip ---------------------------------------------------------------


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


def index_state(conn: psycopg.Connection) -> tuple[bool, str] | None:
    row = conn.execute(
        "SELECT i.indisvalid, pg_get_indexdef(i.indexrelid) FROM pg_index i "
        "WHERE i.indexrelid = to_regclass(%s)",
        (f"public.{INDEX}",),
    ).fetchone()
    return None if row is None else (bool(row[0]), str(row[1]))


def test_0093_round_trip(migrated: tuple[Config, psycopg.Connection]) -> None:
    cfg, conn = migrated
    state = index_state(conn)
    assert state is not None and state[0]
    assert state[1].endswith(
        "ON public.cost_resource_daily USING btree "
        "(tenant_id, provider, provider_account_id, connection_id, usage_date)"
    )
    command.downgrade(cfg, "0086")
    assert index_state(conn) is None
    # The indexes of 0023, 0024 and 0070 are untouched either way.
    for other in ("cost_resource_daily_resource_idx", "cost_resource_daily_resource_pattern_idx"):
        assert conn.execute("SELECT to_regclass(%s)", (f"public.{other}",)).fetchone() != (None,)
    command.upgrade(cfg, "head")
    assert index_state(conn) == state


def test_a_rerun_of_0093_rebuilds_an_invalid_index(
    migrated: tuple[Config, psycopg.Connection],
) -> None:
    """A cancelled CONCURRENTLY build leaves the index INVALID and the revision unstamped."""
    cfg, conn = migrated
    conn.execute("UPDATE pg_index SET indisvalid = false WHERE indexrelid = %s::regclass", (INDEX,))
    command.stamp(cfg, "0086")
    command.upgrade(cfg, "0093")
    command.stamp(cfg, "head")
    state = index_state(conn)
    assert state is not None and state[0]


def test_0093_builds_concurrently_with_a_longer_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    """As 0070: a build that passes the helper's 5 minutes would fail on every retry."""
    path = API_DIR / "migrations" / "versions" / "0093_newest_bill_day_index.py"
    spec = importlib.util.spec_from_file_location("migration_0093", path)
    assert spec is not None and spec.loader is not None
    mig = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mig)
    assert (mig.revision, mig.down_revision) == ("0093", "0086")
    assert mig.CREATE.startswith("CREATE INDEX CONCURRENTLY IF NOT EXISTS " + INDEX + " ")
    calls: list[tuple[str, str]] = []
    monkeypatch.setattr(
        mig, "ensure_valid_index", lambda name, sql, timeout="5min": calls.append((name, timeout))
    )
    mig.upgrade()
    assert calls == [(INDEX, "15min")]
