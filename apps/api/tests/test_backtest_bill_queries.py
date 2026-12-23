"""The back-test's bill probes read an index (judges follow-up B; ADR-024 §8; migration 0070).

``BILLED_UNMAPPED`` matched ``resource_id = id OR starts_with(resource_id, id || ':')`` and
``LAMBDA_UNMAPPED`` had no account in its join, so neither could use an index on the resource
id: each scanned the account's (or the connection's) bill rows. Now an instance is probed by
equality and a function by equality plus the byte-wise range ``<arn>:`` .. ``<arn>;``
(``~>=~``/``~<~`` on the ``text_pattern_ops`` index 0070 builds), each in its own account.

The results are the old queries' (kept here as the reference) on ids built to trip a
collation-ordered range: ``-`` and ``_`` (ignored at the first level of en_US), case, ``;``
and a longer function name with the same prefix.
"""

from __future__ import annotations

import secrets
import uuid
from collections.abc import Iterator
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

from cloudoptics.costmap import deploy_jobs
from cloudoptics.platform.db import get_engine, get_sessionmaker, scope

INDEX = "cost_resource_daily_resource_pattern_idx"
OTHER = "999988887777"

# The queries before follow-up B, the reference for "the results are the same".
OLD_BILLED_UNMAPPED = text(
    "SELECT DISTINCT f.node_id FROM unnest(CAST(:nodes AS text[]), CAST(:ids AS text[]), "
    "CAST(:accounts AS text[])) AS f(node_id, rid, account) JOIN cost_resource_daily d "
    "ON d.tenant_id = :tenant AND d.connection_id = :connection "
    "AND d.usage_date BETWEEN :start AND :through AND d.provider_account_id = f.account "
    "AND (d.resource_id = f.rid OR starts_with(d.resource_id, f.rid || ':')) "
    "ORDER BY f.node_id"
)
OLD_LAMBDA_UNMAPPED = text(
    "SELECT DISTINCT f.node_id FROM unnest(CAST(:nodes AS text[]), CAST(:arns AS text[])) "
    "AS f(node_id, arn) JOIN cost_resource_daily d ON d.tenant_id = :tenant "
    "AND d.connection_id = :connection AND d.usage_date BETWEEN :start AND :through "
    "AND (d.resource_id = f.arn OR starts_with(d.resource_id, f.arn || ':')) "
    "WHERE NOT EXISTS (SELECT 1 FROM map_cost c WHERE c.snapshot_id = :snapshot "
    "AND c.bucket = 'node' AND c.source = 'bill' AND c.resource_id = d.resource_id "
    "AND c.account_id = d.provider_account_id) ORDER BY f.node_id"
)
INSERT_LINE = (
    "INSERT INTO cost_resource_daily (tenant_id, connection_id, provider, usage_date, "
    "billing_period, provider_account_id, service_code, region_id, usage_type, resource_id, "
    "effective_cost_usd, usage_quantity) VALUES (%s, %s, 'aws', %s, %s, %s, %s, 'us-east-1', "
    "%s, %s, 1, 1)"
)


def fn(account: str, name: str) -> str:
    return f"arn:aws:lambda:us-east-1:{account}:function:{name}"


# Function names whose ARNs are probed; every one of them prefixes another.
NAMES = ["resize", "resize-x", "resize_x", "Resize", "resize2", "re"]
# The ids billed: each function's ARN, qualified ARNs, and ids that only a collation-ordered
# or unanchored range would take for a qualified one.
SUFFIXES = ["", ":7", ":prod", ":$LATEST", ":", ";", "-1", "_1", "2", ":a/b", ":ü", "x"]


def seed(owner_sql: Any, tenant: str, connection: str, account: str) -> None:
    for name in NAMES:
        for suffix in SUFFIXES:
            rid = fn(account, name) + suffix
            owner_sql(INSERT_LINE, tenant, connection, "2026-11-10", "2026-11-01", account,
                      "AWSLambda", "USE1-Lambda-GB-Second", rid)  # fmt: skip
    # Instances: the id, a look-alike with a longer id, and one in another month.
    for rid, day in [("i-0aaa", "2026-11-03"), ("i-0aaab", "2026-11-04"), ("i-0ccc", "2026-10-30")]:
        owner_sql(INSERT_LINE, tenant, connection, day, day[:8] + "01", account, "AmazonEC2",
                  "USE1-BoxUsage:t3.micro", rid)  # fmt: skip
    # The same function ARN text billed in another account (as a resource id; never in real
    # life, the ARN names its account): only the function's own account counts.
    owner_sql(INSERT_LINE, tenant, connection, "2026-11-10", "2026-11-01", OTHER, "AWSLambda",
              "USE1-Lambda-GB-Second", fn(account, "only-elsewhere") + ":3")  # fmt: skip


@pytest.fixture
async def billed(client: AsyncClient, login, owner_sql) -> dict[str, Any]:  # type: ignore[no-untyped-def]
    tenant, connection, _ = await connected(client, login, owner_sql)
    [(account,)] = owner_sql(
        "SELECT provider_account_id FROM cloud_connection WHERE id = %s", connection
    )
    account = str(account).strip()
    seed(owner_sql, tenant, connection, account)
    return {"tenant": tenant, "connection": connection, "account": account}


async def rows(stmt: Any, params: dict[str, Any], tenant: str) -> list[str]:
    async with get_sessionmaker()() as db, db.begin():
        await scope(db, tenant_id=uuid.UUID(tenant))
        return [r.node_id for r in await db.execute(stmt, params)]


def span(b: dict[str, Any]) -> dict[str, Any]:
    from datetime import date

    return {
        "tenant": uuid.UUID(b["tenant"]),
        "connection": uuid.UUID(b["connection"]),
        "start": date(2026, 11, 1),
        "through": date(2026, 11, 30),
    }


async def test_lambda_probes_give_the_old_results(billed: dict[str, Any]) -> None:
    account = billed["account"]
    names = [*NAMES, "resize-", "only-elsewhere", "nothing"]
    params = {
        **span(billed),
        "nodes": [f"n-{n}" for n in names],
        "ids": [fn(account, n) for n in names],
        "arns": [fn(account, n) for n in names],
        "accounts": [account] * len(names),
        "snapshot": uuid.uuid4(),  # no map_cost rows: every line is unmapped
    }
    old = await rows(OLD_BILLED_UNMAPPED, params, billed["tenant"])
    new = await rows(deploy_jobs.BILLED_UNMAPPED_LAMBDA, params, billed["tenant"])
    assert new == old
    assert "n-resize" in new and "n-nothing" not in new
    # "resize-" is billed only through other functions' ids ("resize-x", "resize-1"), never
    # under its own ARN or "<arn>:...": not found.
    assert "n-resize-" not in new
    old_fn = await rows(OLD_LAMBDA_UNMAPPED, params, billed["tenant"])
    new_fn = await rows(deploy_jobs.LAMBDA_UNMAPPED, params, billed["tenant"])
    # The one difference: a line in another account is not the function's (the old query had
    # no account in its join).
    # (Compared as sets: ORDER BY is in the database's collation, sorted() is not.)
    assert set(old_fn) == {*new_fn, "n-only-elsewhere"} and len(old_fn) == len(new_fn) + 1
    assert set(new_fn) == set(new)


async def test_lambda_probe_reads_the_qualified_ids_only(
    billed: dict[str, Any], owner_sql: Any
) -> None:
    """Only ``<arn>`` and ``<arn>:...`` count; ``<arn>;``, ``<arn>-1``, ``<arn>2`` don't."""
    account = billed["account"]
    tenant, connection = billed["tenant"], billed["connection"]
    params = {**span(billed), "nodes": ["n"], "ids": [fn(account, "fresh")],
              "accounts": [account]}  # fmt: skip

    def bill(rid: str) -> None:
        owner_sql(INSERT_LINE, tenant, connection, "2026-11-10", "2026-11-01", account,
                  "AWSLambda", "USE1-Request", rid)  # fmt: skip

    for suffix in [";", "-1", "_1", "2", "x", "X:1"]:
        bill(fn(account, "fresh") + suffix)
    bill(fn(account, "Fresh") + ":1")
    assert await rows(deploy_jobs.BILLED_UNMAPPED_LAMBDA, params, tenant) == []
    bill(fn(account, "fresh") + ":live")
    assert await rows(deploy_jobs.BILLED_UNMAPPED_LAMBDA, params, tenant) == ["n"]


async def test_instance_probe_is_equality(billed: dict[str, Any]) -> None:
    account = billed["account"]
    params = {
        **span(billed),
        "nodes": ["a", "b", "c", "d"],
        "ids": ["i-0aaa", "i-0aaab", "i-0ccc", "i-0aa"],
        "accounts": [account, OTHER, account, account],
    }
    new = await rows(deploy_jobs.BILLED_UNMAPPED_EC2, params, billed["tenant"])
    assert new == await rows(OLD_BILLED_UNMAPPED, params, billed["tenant"])
    # The id itself in its own account and month only: "b" is in another account, "c" was
    # billed in October, "i-0aa" is a prefix of a billed id, not the id.
    assert new == ["a"]


# --- The plans read the indexes ------------------------------------------------------------


def bulk(owner_sql: Any, b: dict[str, Any]) -> None:
    """A month of a busy connection: 3,000 functions and 3,000 instances x 30 days (180,000
    rows), then ANALYZE, so the planner weighs the indexes as it would on a real bill."""
    owner_sql(
        "INSERT INTO cost_resource_daily (tenant_id, connection_id, provider, usage_date, "
        "billing_period, provider_account_id, service_code, region_id, usage_type, resource_id, "
        "effective_cost_usd, usage_quantity) SELECT %s, %s, 'aws', "
        "DATE '2026-11-01' + d, DATE '2026-11-01', %s, s, 'us-east-1', 'USE1-x', "
        "CASE s WHEN 'AWSLambda' THEN 'arn:aws:lambda:us-east-1:' || %s || ':function:f' || n "
        "ELSE 'i-' || n END, 1, 1 FROM generate_series(1, 3000) n, generate_series(0, 29) d, "
        "unnest(ARRAY['AWSLambda', 'AmazonEC2']) s",
        b["tenant"],
        b["connection"],
        b["account"],
        b["account"],
    )
    owner_sql("ANALYZE cost_resource_daily")


async def plan_of(stmt: Any, params: dict[str, Any], tenant: str) -> str:
    """EXPLAIN of ``stmt`` with its parameters. The prefix is added at the cursor, so the
    statement planned is the module's own text."""
    engine = get_engine().sync_engine

    def explain(
        conn: Any, cursor: Any, statement: str, parameters: Any, *rest: Any
    ) -> tuple[str, Any]:
        if "unnest(" in statement:
            statement = "EXPLAIN (COSTS OFF) " + statement
        return statement, parameters

    event.listen(engine, "before_cursor_execute", explain, retval=True)
    try:
        async with get_sessionmaker()() as db, db.begin():
            await scope(db, tenant_id=uuid.UUID(tenant))
            return "\n".join(r[0] for r in await db.execute(stmt, params))
    finally:
        event.remove(engine, "before_cursor_execute", explain)


async def test_lambda_probes_use_the_pattern_index(billed: dict[str, Any], owner_sql: Any) -> None:
    bulk(owner_sql, billed)
    account = billed["account"]
    params = {**span(billed), "nodes": ["n"], "ids": [fn(account, "resize")],
              "arns": [fn(account, "resize")], "accounts": [account],
              "snapshot": uuid.uuid4()}  # fmt: skip
    for stmt in (deploy_jobs.BILLED_UNMAPPED_LAMBDA, deploy_jobs.LAMBDA_UNMAPPED):
        plan = await plan_of(stmt, params, billed["tenant"])
        # The range is in an index condition, not only a filter.
        conds = [line for line in plan.splitlines() if "Index Cond:" in line]
        assert any("resource_id ~>=~" in c and "resource_id ~<~" in c for c in conds), plan
        assert f"Index Scan using {INDEX}" in plan, plan
        assert "Seq Scan on cost_resource_daily" not in plan, plan


async def test_instance_probe_uses_the_resource_index(
    billed: dict[str, Any], owner_sql: Any
) -> None:
    bulk(owner_sql, billed)
    params = {**span(billed), "nodes": ["a"], "ids": ["i-0aaa"],
              "accounts": [billed["account"]]}  # fmt: skip
    plan = await plan_of(deploy_jobs.BILLED_UNMAPPED_EC2, params, billed["tenant"])
    conds = [line for line in plan.splitlines() if "Index Cond:" in line]
    assert any("(resource_id = f.rid)" in c for c in conds), plan
    assert "Seq Scan on cost_resource_daily" not in plan, plan


# --- Migration 0070 round trip ---------------------------------------------------------------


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


def marker_column(conn: psycopg.Connection) -> object:
    row = conn.execute(
        "SELECT data_type || ' ' || is_nullable || ' ' || column_default "
        "FROM information_schema.columns "
        "WHERE table_name = 'map_cw_budget' AND column_name = 'counts_skipped'"
    ).fetchone()
    return None if row is None else row[0]


def test_0070_round_trip(migrated: tuple[Config, psycopg.Connection]) -> None:
    cfg, conn = migrated
    assert marker_column(conn) == "boolean NO false"
    state = index_state(conn)
    assert state is not None and state[0]
    assert state[1].endswith(
        "ON public.cost_resource_daily USING btree "
        "(tenant_id, provider_account_id, resource_id text_pattern_ops, usage_date)"
    )
    command.downgrade(cfg, "0069")
    assert index_state(conn) is None
    assert marker_column(conn) is None
    # The index of 0024 is untouched either way.
    assert conn.execute("SELECT to_regclass('public.cost_resource_daily_resource_idx')").fetchone()
    command.upgrade(cfg, "head")
    assert index_state(conn) == state
    assert marker_column(conn) == "boolean NO false"


def test_a_rerun_of_0070_rebuilds_an_invalid_index(
    migrated: tuple[Config, psycopg.Connection],
) -> None:
    """A cancelled CONCURRENTLY build leaves the index INVALID and the revision unstamped."""
    cfg, conn = migrated
    conn.execute("UPDATE pg_index SET indisvalid = false WHERE indexrelid = %s::regclass", (INDEX,))
    command.stamp(cfg, "0069")
    # Only 0070 again: later revisions (0071) are already applied and are not re-runnable.
    command.upgrade(cfg, "0070")
    command.stamp(cfg, "head")
    state = index_state(conn)
    assert state is not None and state[0]


def test_0070_builds_with_a_longer_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    """A CONCURRENTLY build that passes the helper's 5 minutes would fail on every
    retry (each starts again), so 0070 passes its own, still inside the deploy's 20-minute wait."""
    import importlib.util

    path = API_DIR / "migrations" / "versions" / "0070_backtest_bill_index_and_counts_marker.py"
    spec = importlib.util.spec_from_file_location("migration_0070", path)
    assert spec is not None and spec.loader is not None
    mig = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mig)
    calls: list[tuple[str, str]] = []
    monkeypatch.setattr(mig, "run_sql", lambda sql: None)
    monkeypatch.setattr(
        mig, "ensure_valid_index", lambda name, sql, timeout="5min": calls.append((name, timeout))
    )
    mig.upgrade()
    assert calls == [(INDEX, "15min")]
