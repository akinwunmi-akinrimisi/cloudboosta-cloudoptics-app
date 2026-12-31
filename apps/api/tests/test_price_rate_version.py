"""PRICES-2, #239 follow-up n1: each (service, Region) group's current Price List version is read
from ``aws_price_rate_version_idx`` (migration 0098), never by reading every row of every version.

The reference is the query before PRICES-2 (``DISTINCT ON (service, region)`` over the Regions'
rows): ``CURRENT_RATES`` must return exactly its rows, for versions ordered by publication date,
then version, then fetch time (review #239 S1), for repeated and unpriced Regions too.
"""

from __future__ import annotations

import importlib.util
from datetime import UTC, datetime, timedelta
from typing import Any

import psycopg
import pytest
from alembic import command
from conftest import ADMIN_URL, API_DIR, _with_db
from sqlalchemy import event, text
from test_drift_migration import plain_owner

from cloudoptics.costmap import price_source
from cloudoptics.platform.db import get_engine, get_sessionmaker

INDEX = "aws_price_rate_version_idx"
OLD_INDEX = "aws_price_rate_current_idx"
REVISION = "0098"
#: ``CURRENT_RATES`` before PRICES-2: the reference.
REFERENCE = text(
    "WITH cur AS ("
    " SELECT DISTINCT ON (service, region) service, region, version FROM aws_price_rate"
    " WHERE region = ANY(:regions)"
    " ORDER BY service, region, publication_date DESC, version DESC, fetched_at DESC)"
    " SELECT r.service, r.region, r.sku, r.term, r.unit, r.usd, r.attrs, r.version,"
    " r.publication_date, r.effective_date, r.fetched_at"
    " FROM aws_price_rate r JOIN cur USING (service, region, version)"
)
REGIONS = ("af-south-1", "eu-west-1", "eu-west-2", "us-east-1")
SERVICES = ("AWSLambda", "AmazonEC2", "AmazonRDS")
T0 = datetime(2026, 12, 1, tzinfo=UTC)
INSERT = (
    "INSERT INTO aws_price_rate (service, region, sku, term, unit, usd, attrs, version,"
    " publication_date, effective_date, fetched_at)"
    " SELECT %s, %s, 'SKU' || n, 'OnDemand/T/R', 'Hrs', 0.01, '{}'::jsonb, %s, %s, %s, %s"
    " FROM generate_series(1, %s) n"
)


def _version(
    owner_sql: Any,
    service: str,
    region: str,
    version: str,
    published: datetime,
    fetched: datetime,
    skus: int = 40,
) -> None:
    owner_sql(INSERT, service, region, version, published, published, fetched, skus)


@pytest.fixture
def versions(owner_sql: Any) -> None:
    """Three services in each of three Regions, five versions each, published a week apart;
    us-east-1 is not priced. The tricky groups, every service of their Region (the first
    service of a Region is found by the query's first step, the others by its recursive step):
    in eu-west-2 the newest run fetched an older version (the newest version is not the newest
    fetch), and in af-south-1 two versions share one publication date (the greater version
    wins)."""
    owner_sql("TRUNCATE aws_price_rate, aws_price_listed")
    for region in REGIONS[:3]:
        for service in SERVICES:
            for week in range(5):
                published = T0 + timedelta(weeks=week)
                version = published.strftime("%Y%m%d%H%M%S")
                _version(
                    owner_sql, service, region, version, published, published + timedelta(hours=1)
                )
    old = T0 + timedelta(weeks=2, days=1)
    tie = T0 + timedelta(weeks=4)
    for service in SERVICES:
        # An older version fetched last (a long run reaching the group late).
        _version(owner_sql, service, "eu-west-2", "20261216000000", old, T0 + timedelta(weeks=9), 7)
        # A tie on the publication date: the greater version is the newer.
        _version(owner_sql, service, "af-south-1", "20261229000001", tie, tie, 3)
    owner_sql("ANALYZE aws_price_rate")


async def _rows(stmt: Any, regions: list[str]) -> list[tuple[Any, ...]]:
    async with get_sessionmaker()() as db, db.begin():
        return sorted(tuple(r) for r in await db.execute(stmt, {"regions": regions}))


@pytest.mark.parametrize(
    "regions",
    [list(REGIONS), ["eu-west-2"], ["af-south-1", "af-south-1"], ["us-east-1"], []],
    ids=["four", "one", "repeated", "unpriced", "none"],
)
async def test_current_rates_are_the_reference_rows(app, versions, regions: list[str]) -> None:  # type: ignore[no-untyped-def]
    got = await _rows(price_source.CURRENT_RATES, regions)
    assert got == await _rows(REFERENCE, regions)
    current = {(r[0], r[1]): r[7] for r in got}
    for service in SERVICES:
        if "eu-west-2" in regions:
            assert current[(service, "eu-west-2")] == "20261229000000"
        if "af-south-1" in regions:
            assert current[(service, "af-south-1")] == "20261229000001"
            assert sum(1 for r in got if r[:2] == (service, "af-south-1")) == 3
    if regions in (["us-east-1"], []):
        assert got == []


async def _plan(stmt: Any, params: dict[str, Any]) -> str:
    """EXPLAIN of ``stmt`` as the module wrote it; the prefix is added at the cursor."""
    engine = get_engine().sync_engine

    def explain(
        conn: Any, cursor: Any, statement: str, parameters: Any, *rest: Any
    ) -> tuple[str, Any]:
        if "aws_price_rate" in statement:
            statement = "EXPLAIN (COSTS OFF) " + statement
        return statement, parameters

    event.listen(engine, "before_cursor_execute", explain, retval=True)
    try:
        async with get_sessionmaker()() as db, db.begin():
            return "\n".join(r[0] for r in await db.execute(stmt, params))
    finally:
        event.remove(engine, "before_cursor_execute", explain)


async def test_the_current_version_is_read_from_the_index(app, versions) -> None:  # type: ignore[no-untyped-def]
    """No read of ``aws_price_rate`` scans the table: the version of each group is one entry
    of the index (the first of the Region, then the first after the last service)."""
    plan = await _plan(price_source.CURRENT_RATES, {"regions": list(REGIONS)})
    assert "Seq Scan on aws_price_rate" not in plan, plan
    assert "Recursive Union" in plan, plan
    assert sum(f"using {INDEX} on aws_price_rate" in x for x in plan.splitlines()) >= 2, plan
    skus = await _plan(price_source.CURRENT_SKUS, {"service": "AmazonEC2", "region": "eu-west-2"})
    assert "Seq Scan on aws_price_rate" not in skus, skus
    assert f"using {INDEX} on aws_price_rate" in skus, skus


# --- Migration 0098 ------------------------------------------------------------------------------


def _shape(conn: psycopg.Connection) -> tuple[object, ...]:
    indexes = conn.execute(
        "SELECT indexrelid::regclass::text, indisvalid, pg_get_indexdef(indexrelid)"
        " FROM pg_index WHERE indrelid = 'aws_price_rate'::regclass AND NOT indisprimary"
        " ORDER BY 1"
    ).fetchall()
    column = conn.execute(
        "SELECT format_type(atttypid, atttypmod), attnotnull, pg_get_expr(d.adbin, d.adrelid)"
        " FROM pg_attribute a LEFT JOIN pg_attrdef d ON d.adrelid = a.attrelid"
        " AND d.adnum = a.attnum WHERE a.attrelid = 'aws_price_listed'::regclass"
        " AND a.attname = 'asked_at' AND NOT a.attisdropped"
    ).fetchone()
    grants = conn.execute(
        "SELECT string_agg(column_name, ',' ORDER BY column_name)"
        " FROM information_schema.column_privileges WHERE grantee = 'cloudoptics_app'"
        " AND table_name = 'aws_price_listed' AND privilege_type = 'UPDATE'"
    ).fetchone()
    return (tuple(indexes), column, grants)


LISTED = (
    "INSERT INTO aws_price_listed (service, region, filters_key, version, fetched_at)"
    " VALUES ('AmazonEC2', 'eu-west-2', '{}', '20261201000000', %s)"
)


def test_0098_round_trip_as_a_plain_owner() -> None:
    """From 0085 as a plain owner (no superuser, no BYPASSRLS): the index replaces 0064's, a
    record's ``asked_at`` starts from its ``fetched_at``, the app may update it; and back."""
    with (
        plain_owner("0085") as (cfg, name),
        psycopg.connect(_with_db(ADMIN_URL, name), autocommit=True) as conn,
    ):
        before = _shape(conn)
        fetched = datetime(2026, 11, 3, 4, 5, tzinfo=UTC)
        conn.execute(LISTED, (fetched,))
        assert before == (
            (
                (
                    OLD_INDEX,
                    True,
                    f"CREATE INDEX {OLD_INDEX} ON public.aws_price_rate USING btree "
                    "(region, service, fetched_at DESC)",
                ),
            ),
            None,
            ("fetched_at,version",),
        )
        command.upgrade(cfg, REVISION)
        assert _shape(conn) == (
            (
                (
                    INDEX,
                    True,
                    f"CREATE INDEX {INDEX} ON public.aws_price_rate USING btree "
                    "(region, service, publication_date DESC, version DESC, fetched_at DESC)",
                ),
            ),
            ("timestamp with time zone", True, "now()"),
            ("asked_at,fetched_at,version",),
        )
        assert conn.execute("SELECT asked_at FROM aws_price_listed").fetchall() == [(fetched,)]
        assert conn.execute("SELECT version_num FROM alembic_version").fetchall() == [(REVISION,)]
        command.downgrade(cfg, "0085")
        assert _shape(conn) == before
        command.upgrade(cfg, REVISION)
        assert _shape(conn)[0][0][0] == INDEX


def test_0098_builds_and_drops_concurrently(monkeypatch: pytest.MonkeyPatch) -> None:
    path = API_DIR / "migrations" / "versions" / "0098_price_rate_version_index.py"
    spec = importlib.util.spec_from_file_location("migration_0098", path)
    assert spec is not None and spec.loader is not None
    mig = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mig)
    assert (mig.revision, mig.down_revision) == (REVISION, "0085")
    assert mig.CREATE.startswith(f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {INDEX} ")
    assert mig.OLD_CREATE.startswith(f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {OLD_INDEX} ")
    calls: list[tuple[str, ...]] = []
    monkeypatch.setattr(mig, "run_sql", lambda sql: calls.append(("sql",)))
    monkeypatch.setattr(
        mig, "ensure_valid_index", lambda name, sql, **_: calls.append(("build", name))
    )
    monkeypatch.setattr(
        mig, "drop_index_concurrently", lambda name, **_: calls.append(("drop", name))
    )
    mig.upgrade()
    assert calls == [("sql",), ("build", INDEX), ("drop", OLD_INDEX)]
    calls.clear()
    mig.downgrade()
    assert calls == [("build", OLD_INDEX), ("drop", INDEX), ("sql",)]


@pytest.mark.parametrize(
    ("lock", "left"),
    [
        ("LOCK TABLE aws_price_rate IN SHARE UPDATE EXCLUSIVE MODE", None),
        ("LOCK TABLE aws_price_rate IN ROW EXCLUSIVE MODE", False),
    ],
    ids=["before_the_build", "invalid_index_left"],
)
def test_0098_runs_again_after_its_concurrent_build_fails(
    monkeypatch: pytest.MonkeyPatch, lock: str, left: bool | None
) -> None:
    """Review #262 S1. Alembic commits the work before an ``autocommit_block`` ("the database
    transaction preceding the block is unconditionally committed", Alembic runtime docs, read
    31 Dec 2026), so a build that fails leaves the new column in place and the version at 0085.
    A transaction holding the table makes the build time out: before it starts (a SHARE UPDATE
    EXCLUSIVE lock), or after its catalogue entry, which PostgreSQL then leaves INVALID ("the
    CREATE INDEX command will fail but leave behind an 'invalid' index", PostgreSQL 16 CREATE
    INDEX, read 31 Dec 2026; a writer's ROW EXCLUSIVE lock). The deploy's next run must finish."""
    import cloudoptics.platform.migration_sql as ms

    real = ms.ensure_valid_index

    def short(name: str, create_sql: str, timeout: str = "5min") -> None:
        real(name, create_sql, timeout="2s")

    valid = "SELECT indisvalid FROM pg_index WHERE indexrelid = to_regclass(%s)"
    with (
        plain_owner("0085") as (cfg, name),
        psycopg.connect(_with_db(ADMIN_URL, name), autocommit=True) as conn,
    ):
        blocker = psycopg.connect(_with_db(ADMIN_URL, name))
        try:
            blocker.execute(lock)
            monkeypatch.setattr(ms, "ensure_valid_index", short)
            with pytest.raises(Exception, match="statement timeout"):
                command.upgrade(cfg, REVISION)
        finally:
            blocker.rollback()
            blocker.close()
        monkeypatch.setattr(ms, "ensure_valid_index", real)
        assert conn.execute("SELECT version_num FROM alembic_version").fetchall() == [("0085",)]
        assert _shape(conn)[1] is not None  # the column is in
        got = conn.execute(valid, (f"public.{INDEX}",)).fetchone()
        assert (got[0] if got else None) is left
        command.upgrade(cfg, REVISION)
        assert conn.execute("SELECT version_num FROM alembic_version").fetchall() == [(REVISION,)]
        assert [i[:2] for i in _shape(conn)[0]] == [(INDEX, True)]
