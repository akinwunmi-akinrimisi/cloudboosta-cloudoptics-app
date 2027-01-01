"""The load-test seeder (ADR-028 §3): realistic, deterministic, inside its workspaces, written
through the ingestion tables, and refusing databases that are not on this machine."""

from __future__ import annotations

import contextlib
import json
import re
import threading
import time
import uuid
from collections import Counter
from collections.abc import Callable, Iterator
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

import psycopg
import pytest

from cloudoptics.analysis import registry
from cloudoptics.ingestion.aggregate import ACCOUNT_ID, tag_hash
from cloudoptics.perf import seed as s
from cloudoptics.perf import workload

TODAY = date(2026, 12, 24)


def ws(tier: str, index: int = 0, seed: int = 7, credits: bool = False) -> s.Workspace:
    t = next(x for x in (*workload.tiers(), workload.xl_tier()) if x.name == tier)
    return s.Workspace(seed, index, t, credits)


# --- the plan and the lines (no database) ---------------------------------------------------------


def test_3a_2_plan_follows_the_workload_model() -> None:
    full = s.plan(7)
    counts = Counter(w.tier.name for w in full)
    assert counts == {"t1": 48, "t2": 48, "t3": 48, "t4": 48, "t5": 48, "xl": 1}
    scaled = Counter(w.tier.name for w in s.plan(7, scale=0.05, xl=2))
    assert scaled == {"t1": 2, "t2": 2, "t3": 2, "t4": 2, "t5": 2, "xl": 2}
    # A tiny scale keeps one of each tier; zero keeps none.
    assert Counter(w.tier.name for w in s.plan(7, scale=0.001, xl=0))["t3"] == 1
    assert s.plan(7, scale=0, xl=1)[0].tier.name == "xl"
    with pytest.raises(ValueError):
        s.plan(7, scale=-1)


def test_plan_is_fixed_by_the_seed() -> None:
    a, b, c = s.plan(7, scale=0.05), s.plan(7, scale=0.05), s.plan(8, scale=0.05)
    assert [(w.tenant_id, w.accounts, w.credits) for w in a] == [
        (w.tenant_id, w.accounts, w.credits) for w in b
    ]
    assert {w.tenant_id for w in a}.isdisjoint({w.tenant_id for w in c})
    assert s.lines(a[4]) == s.lines(b[4])
    assert s.lines(a[4]) != s.lines(c[4])


def test_3a_2_each_workspace_has_exactly_its_tiers_daily_lines() -> None:
    for tier in ("t1", "t3", "t5"):
        w = ws(tier, credits=True)
        rows = s.lines(w)
        daily = [ln for ln in rows if ln.cadence == "daily"]
        assert len(daily) == w.tier.lines_per_day
        # Every line is a distinct cost_daily key (day x account x service x region x usage
        # type x charge category x tag set), as the bill load aggregates them.
        assert len({ln.key for ln in rows}) == len(rows)
        assert {ln.cadence for ln in rows} == {"daily", "monthly"}


def test_amounts_add_up_to_the_tiers_monthly_spend() -> None:
    for tier in ("t1", "t2", "t3", "t4", "t5", "xl"):
        w = ws(tier)
        rows = s.lines(w)
        before_credits = sum(
            ln.base_usd * (30.4 if ln.cadence == "daily" else 1)
            for ln in rows
            if ln.charge_category != "Credit"
        )
        assert before_credits == pytest.approx(w.tier.spend_usd_month, rel=0.01), tier


def test_lines_look_like_a_focus_bill() -> None:
    w = ws("t5", credits=True)
    rows = s.lines(w)
    cats = Counter(ln.charge_category for ln in rows)
    assert cats["Usage"] > 0.9 * len(rows)
    assert cats["Tax"] == 1 and cats["Purchase"] == 1 and cats["Credit"] >= 1
    assert set(cats) <= s.CHARGE_CATEGORIES
    for ln in rows:
        assert ACCOUNT_ID.fullmatch(ln.account)
        assert ln.account in w.accounts
        assert ln.tag_hash == tag_hash(list(ln.tags))[0]
        if ln.charge_category == "Credit":
            assert ln.base_usd < 0
        else:
            assert ln.base_usd >= 0
    # The bill load's service categories (focus.py), "Other" for the rest.
    assert {ln.service_category for ln in rows if ln.service_code == "AmazonEC2"} == {"Compute"}
    # A few lines carry most of the cost, as on a real bill.
    usage = sorted((ln.base_usd for ln in rows if ln.charge_category == "Usage"), reverse=True)
    assert sum(usage[: len(usage) // 10]) > 0.4 * sum(usage)
    # Monthly charges (billed on the 1st): support, hosted zones, tax.
    assert {ln.service_code for ln in rows if ln.cadence == "monthly"} == {
        "AWSSupportBusiness", "AmazonRoute53", "AWSTax",
    }  # fmt: skip


def test_months_cover_13_months_through_today() -> None:
    starts = s.month_starts(TODAY)
    assert len(starts) == workload.MONTHS
    assert starts[0] == date(2025, 12, 1) and starts[-1] == date(2026, 12, 1)
    assert s.month_starts(date(2027, 1, 1))[-1] == date(2027, 1, 1)
    assert s.month_end(date(2027, 2, 1)) == date(2027, 2, 28)
    assert s.trend(12, 13) == 1.0 and s.trend(0, 13) < s.trend(1, 13) < 1.0


def test_size_estimate_counts_every_day_of_13_months() -> None:
    w = ws("t3")
    days = (TODAY - date(2025, 12, 1)).days + 1
    assert s.estimated_rows([w], TODAY) == w.tier.lines_per_day * days + 3 * 13


@pytest.mark.parametrize(
    "url",
    [
        "postgresql://u:p@localhost:5432/db",
        "postgresql+psycopg://u:p@127.0.0.1/db",
        "postgresql://u:p@[::1]:5432/db",
    ],
)
def test_local_databases_are_allowed(url: str) -> None:
    s.check_target(url, None)


def test_3a_2_refuses_a_database_that_is_not_local_unless_named() -> None:
    url = "postgresql://doadmin:x@db-postgresql-lon1-1.b.db.ondigitalocean.com:25060/cloudoptics"
    with pytest.raises(s.RefusedError):
        s.check_target(url, None)
    with pytest.raises(s.RefusedError):
        s.check_target(url, "db-postgresql-lon1-2.b.db.ondigitalocean.com")
    with pytest.raises(s.RefusedError):  # a prefix is not the host
        s.check_target(url, "db-postgresql-lon1-1")
    assert s.check_target(url, "db-postgresql-lon1-1.b.db.ondigitalocean.com")


def test_main_refuses_before_connecting() -> None:
    with pytest.raises(s.RefusedError):
        s.main(["--database-url", "postgresql://u:p@staging.example.com/db", "--dry-run"])


# --- the host guard reads every host libpq would use (review S3) ------------------------------


@pytest.fixture
def no_pg_env(monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
    for name in ("PGHOST", "PGHOSTADDR", "PGSERVICE", "PGSERVICEFILE"):
        monkeypatch.delenv(name, raising=False)
    return monkeypatch


@pytest.mark.parametrize(
    "url",
    [
        # libpq connects to hostaddr when it is given; host is then only a name.
        "postgresql://u:p@localhost/db?hostaddr=10.1.2.3",
        "postgresql://u:p@localhost/db?hostaddr=127.0.0.1,10.1.2.3",
        # An empty host in the URL with host= in the query string.
        "postgresql:///db?host=db-prod.example.com",
        "postgresql://u:p@localhost/db?host=db-prod.example.com",
        # Every host of a list is tried in turn.
        "postgresql://u:p@localhost,db-prod.example.com/db",
        "host=localhost,db-prod.example.com dbname=db",
        "host=localhost hostaddr=10.1.2.3 dbname=db",
        # A service file can name any host or address.
        "postgresql://u:p@localhost/db?service=prod",
    ],
)
def test_3a_2_every_host_and_hostaddr_is_checked(url: str, no_pg_env: Any) -> None:
    with pytest.raises(s.RefusedError):
        s.check_target(url, None)


@pytest.mark.parametrize(
    "url",
    [
        "postgresql://u:p@localhost/db?hostaddr=127.0.0.1",
        "host=localhost hostaddr=::1 dbname=db",
        "postgresql:///db",
        "postgresql://u:p@/db?host=/var/run/postgresql",
        "dbname=db",
    ],
)
def test_local_forms_are_allowed(url: str, no_pg_env: Any) -> None:
    s.check_target(url, None)


def test_3a_2_an_empty_host_is_local_only_without_pghost_and_pghostaddr(
    no_pg_env: pytest.MonkeyPatch,
) -> None:
    """With no host in the URL libpq uses PGHOST (and PGHOSTADDR whenever no hostaddr is
    given), so the guard reads them too (PostgreSQL docs 34.15)."""
    s.check_target("postgresql:///db", None)
    no_pg_env.setenv("PGHOST", "db-prod.example.com")
    with pytest.raises(s.RefusedError):
        s.check_target("postgresql:///db", None)
    no_pg_env.delenv("PGHOST")
    no_pg_env.setenv("PGHOSTADDR", "10.1.2.3")
    for url in ("postgresql:///db", "postgresql://u:p@localhost/db"):
        with pytest.raises(s.RefusedError):
            s.check_target(url, None)
    no_pg_env.delenv("PGHOSTADDR")
    no_pg_env.setenv("PGSERVICE", "prod")
    with pytest.raises(s.RefusedError):
        s.check_target("postgresql://u:p@localhost/db", None)


def test_allow_host_names_exactly_one_host_and_no_other_address(no_pg_env: Any) -> None:
    host = "db-postgresql-lon1-1.b.db.ondigitalocean.com"
    assert s.check_target(f"postgresql://u:p@{host}:25060/db?sslmode=require", host) == host
    for url in (
        f"postgresql://u:p@{host}/db?hostaddr=10.1.2.3",
        f"postgresql://u:p@{host},db-prod.example.com/db",
        f"postgresql://u:p@{host}/db?host=db-prod.example.com",
    ):
        with pytest.raises(s.RefusedError):
            s.check_target(url, host)


class _Info:
    def __init__(self, host: str, hostaddr: str) -> None:
        self.host, self.hostaddr = host, hostaddr


@pytest.mark.parametrize(
    ("host", "hostaddr", "allow", "ok"),
    [
        ("localhost", "127.0.0.1", None, True),
        ("localhost", "::1", None, True),
        ("/var/run/postgresql", "", None, True),
        ("localhost", "10.1.2.3", None, False),  # the name was local, the address was not
        ("db-prod.example.com", "10.1.2.3", None, False),
        ("staging-db.example.com", "10.1.2.3", "staging-db.example.com", True),
        ("db-prod.example.com", "10.1.2.3", "staging-db.example.com", False),
    ],
)
def test_3a_2_the_connection_itself_is_checked(
    host: str, hostaddr: str, allow: str | None, ok: bool
) -> None:
    """After connecting, the server libpq actually reached (``conn.info``) is checked again:
    whatever the URL said, a local seed must have reached a loopback address or a socket."""
    if ok:
        s.check_connected(_Info(host, hostaddr), allow)
    else:
        with pytest.raises(s.RefusedError):
            s.check_connected(_Info(host, hostaddr), allow)


def test_3a_2_never_in_production(monkeypatch: pytest.MonkeyPatch) -> None:
    """Not even with --allow-host: the seeder refuses where CLOUDOPTICS_ENVIRONMENT is
    production (the API and worker settings), before it reads anything else."""
    monkeypatch.setattr(s, "_environment", lambda: "production")
    host = "db.example.com"
    with pytest.raises(s.RefusedError, match="production"):
        s.main(["--database-url", f"postgresql://u:p@{host}/db", "--allow-host", host,
                "--scale", "0.33", "--dry-run"])  # fmt: skip
    with pytest.raises(s.RefusedError, match="production"):
        s.main(["--database-url", "postgresql://u:p@localhost/db", "--dry-run"])
    monkeypatch.setattr(s, "_environment", lambda: "staging")
    assert s.main(["--database-url", f"postgresql://u:p@{host}/db", "--allow-host", host,
                   "--scale", "0.33", "--dry-run"]) == 0  # fmt: skip


def test_dry_run_writes_only_the_manifest(tmp_path: Any, capsys: Any) -> None:
    out = tmp_path / "m.json"
    url = "postgresql://nobody:x@localhost:1/none"  # nothing listens: a write would fail
    args = ["--database-url", url, "--scale", "0.05", "--manifest", str(out), "--dry-run"]
    assert s.main(args) == 0
    assert "11 workspaces" in capsys.readouterr().out
    entries = json.loads(out.read_text())
    assert entries[0]["emails"][0].endswith("@example.com")
    assert {e["tier"] for e in entries} == {"t1", "t2", "t3", "t4", "t5", "xl"}


def test_max_rows_refuses_a_seed_too_big() -> None:
    url = "postgresql://nobody:x@localhost:1/none"
    with pytest.raises(s.RefusedError):
        s.main(["--database-url", url, "--max-rows", "10"])


# --- the size of a remote seed (review S4) -----------------------------------------------------


def test_3a_2_a_remote_seed_needs_an_explicit_scale() -> None:
    """The defaults (scale 1.0, factor 3) are 241 workspaces and 37.8 million rows, about
    12.9 GB: more than staging's 10 GiB disk. A remote seed must say its scale."""
    host = "db.example.com"
    url = f"postgresql://u:p@{host}/db"
    with pytest.raises(s.RefusedError, match="--scale"):
        s.main(["--database-url", url, "--allow-host", host, "--dry-run"])
    assert s.main(["--database-url", url, "--allow-host", host, "--scale", "0.33",
                   "--dry-run"]) == 0  # fmt: skip


def test_3a_2_more_than_16_million_rows_needs_an_explicit_max_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    url = "postgresql://nobody:x@localhost:1/none"
    with pytest.raises(s.RefusedError, match="--max-rows"):
        s.main(["--database-url", url, "--today", "2026-12-24"])  # 37.8 M rows
    assert s.MAX_ROWS_DEFAULT == 16_000_000
    # 0.33 of every tier (81 workspaces, about 13.9 M rows) is under it.
    w = s.plan(7, scale=0.33)
    assert s.estimated_rows(w, TODAY) < s.MAX_ROWS_DEFAULT < s.estimated_rows(s.plan(7), TODAY)

    def no_connection(*args: Any, **kwargs: Any) -> Any:
        raise ConnectionRefusedError

    monkeypatch.setattr(psycopg, "connect", no_connection)
    # Said explicitly, the limit is the one given: the seed goes on to connect.
    with pytest.raises(ConnectionRefusedError):
        s.main(["--database-url", url, "--today", "2026-12-24", "--max-rows", "60000000"])


def test_3a_2_jobs_default_to_one_away_from_this_machine() -> None:
    """os.cpu_count() is the system's CPUs, not the process's (Python docs): in a container
    it is the host's. Away from this machine the seed writes one month at a time."""
    assert s.plan_jobs(None, local=False) == 1
    assert s.plan_jobs(None, local=True) == min(4, __import__("os").cpu_count() or 1)
    assert s.plan_jobs(3, local=False) == 3


class _FakeConn:
    def __init__(self, host: str, hostaddr: str) -> None:
        self.info = _Info(host, hostaddr)
        self.closed = False

    def __enter__(self) -> _FakeConn:
        return self

    def __exit__(self, *exc: object) -> None:
        self.closed = True

    def close(self) -> None:
        self.closed = True


def test_main_seeds_a_named_host_with_one_job_and_checks_where_it_connected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    host = "db.example.com"
    seen: dict[str, Any] = {}

    def fake_seed(conn: Any, workspaces: Any, today: date, **kw: Any) -> s.Result:
        seen.update(kw, conn=conn)
        return s.Result()

    monkeypatch.setattr(s, "seed", fake_seed)
    monkeypatch.setattr(psycopg, "connect", lambda *a, **k: _FakeConn(host, "10.0.0.5"))
    args = ["--database-url", f"postgresql://u:p@{host}/db", "--allow-host", host]
    assert s.main([*args, "--scale", "0.02", "--no-users"]) == 0
    assert seen["jobs"] == 1
    assert "connection_status" not in seen
    # Connected somewhere else than the URL said: refused before anything is written.
    seen.clear()
    elsewhere = _FakeConn("db-prod.example.com", "10.9.9.9")
    monkeypatch.setattr(psycopg, "connect", lambda *a, **k: elsewhere)
    with pytest.raises(s.RefusedError):
        s.main([*args, "--scale", "0.02", "--no-users"])
    assert seen == {}


def test_3a_2_seeded_connections_are_always_disconnected() -> None:
    """A "healthy" or "failed" seeded connection would be re-checked by the worker's health
    job (connectors/jobs.py: every status but disconnected and validating), which assumes the
    role in a random 12-digit account: possibly someone else's (review N3)."""
    with pytest.raises(SystemExit):
        s.main(["--database-url", "postgresql://u:p@localhost/db", "--dry-run",
                "--connection-status", "healthy"])  # fmt: skip
    assert "'disconnected'" in s.INSERT_CONNECTION


# --- what reaches a public log (review N7) ----------------------------------------------------


def test_3a_2_an_unexpected_error_prints_its_type_only(
    monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    def boom(argv: Any = None) -> int:
        raise RuntimeError("INSERT INTO cost_daily ... params {'t': 'secret-tenant'}")

    monkeypatch.setattr(s, "main", boom)
    assert s.cli([]) == 1
    out = capsys.readouterr()
    assert "RuntimeError" in out.err
    assert "secret-tenant" not in out.err + out.out and "INSERT" not in out.err + out.out
    # Its own refusals are plain sentences and are shown.
    monkeypatch.setattr(s, "main", lambda argv=None: (_ for _ in ()).throw(s.RefusedError("no")))
    with pytest.raises(s.RefusedError):
        s.cli([])


# --- same columns as the bill load ----------------------------------------------------------------


class _Recorder:
    def __init__(self) -> None:
        self.sql: list[str] = []

    async def execute(self, statement: Any, params: Any = None) -> None:
        self.sql.append(str(statement))


def _insert_columns(sql: str, table: str) -> list[str] | None:
    m = re.search(rf"INSERT INTO {table} \(([^)]*)\)", sql)
    return [c.strip() for c in m.group(1).split(",")] if m else None


async def test_seed_writes_the_same_columns_as_the_bill_load(monkeypatch: Any) -> None:
    """The seeder's INSERTs name every column ``ingestion/service.py _store`` writes, so a new
    column there fails this test until the seeder writes it too."""
    from cloudoptics.ingestion import service

    async def no_event(*args: Any, **kwargs: Any) -> None:
        return None

    monkeypatch.setattr(service.funnel, "emit", no_event)
    from cloudoptics.ingestion.aggregate import DailyCost
    from cloudoptics.ingestion.pipeline import LoadedExport, LoadedFile
    from cloudoptics.ingestion.source import Manifest

    row = DailyCost(
        TODAY, "123456789012", "AmazonEC2", "Amazon EC2", "Compute", "eu-west-2", "BoxUsage",
        "Usage", None, Decimal(1), Decimal(1), Decimal(1), None, None,
    )  # fmt: skip
    loaded = LoadedExport(
        Manifest("k", TODAY.replace(day=1), "v1", ("d",), 1),
        [LoadedFile("d", "0" * 64, 1, 1)],
        [],
        rows=[row],
        tag_sets={b"h": {"a": "b"}},
        accounts={"123456789012": "prod"},
    )
    conn = type("C", (), {"id": uuid.uuid4(), "provider": "aws", "aws_account_id": "1",
                          "account_type": "management"})()  # fmt: skip
    rec = _Recorder()
    await service._store(rec, uuid.uuid4(), conn, loaded)  # type: ignore[arg-type]
    store = "\n".join(rec.sql)
    pairs = {
        "cost_daily": s.INSERT_COST_DAILY,
        "ingest_batch": s.INSERT_BATCH,
        "billing_file": s.INSERT_FILE,
        "tag_set": s.INSERT_TAG_SET,
        "cloud_account": s.INSERT_ACCOUNT,
    }
    for table, ours in pairs.items():
        theirs = _insert_columns(store, table)
        assert theirs is not None, table
        assert _insert_columns(" ".join(ours.split()), table) == theirs, table


# --- one writer, in a fixed order (3a-2c) ---------------------------------------------------------


def _one_line(sql: Any) -> str:
    return " ".join(str(sql).split())


class _Shared:
    """What the fake connections share: the log, and how many made months wait unwritten."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.log: list[tuple[str, str, Any]] = []
        self.waiting = 0
        self.most_waiting = 0


class _FakeCopy:
    def __init__(self, conn: _SeedConn, sql: str) -> None:
        self.conn, self.sql, self.written = conn, sql, b""

    def __enter__(self) -> _FakeCopy:
        return self

    def __exit__(self, *exc: object) -> None:
        if self.sql == _one_line(s.COPY_MONTH_IN):
            time.sleep(0.004)  # the writer is the slow side, so made months could pile up
            with self.conn.shared.lock:
                self.conn.shared.log.append((self.conn.name, "copied in", self.written))
                self.conn.shared.waiting -= 1

    def write_row(self, row: Any) -> None:
        return None

    def write(self, data: Any) -> None:
        self.written += bytes(data)

    def __iter__(self) -> Iterator[bytes]:
        t, p = self.conn.made
        yield f"{t}|{p}\n".encode()
        with self.conn.shared.lock:
            self.conn.shared.waiting += 1
            self.conn.shared.most_waiting = max(
                self.conn.shared.most_waiting, self.conn.shared.waiting
            )


class _FakeCursor:
    def __init__(self, conn: _SeedConn) -> None:
        self.conn = conn
        self.rowcount = 0

    def __enter__(self) -> _FakeCursor:
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def execute(self, sql: Any, params: Any = None) -> _FakeCursor:
        text = _one_line(sql)
        with self.conn.shared.lock:
            self.conn.shared.log.append((self.conn.name, text, params))
        if text == _one_line(s.MAKE_MONTH):
            self.conn.made = (params["t"], params["p"])
            # Earlier months take longer, so the jobs finish them out of order.
            time.sleep(0.0004 * (13 - s.month_starts(TODAY).index(params["p"])))
        self.rowcount = 3
        return self

    def fetchone(self) -> tuple[Any, ...]:
        return (False,)  # no workspace or month is there yet

    def copy(self, sql: Any, params: Any = None) -> _FakeCopy:
        text = _one_line(sql)
        with self.conn.shared.lock:
            self.conn.shared.log.append((self.conn.name, text, params))
        return _FakeCopy(self.conn, text)


class _SeedConn:
    def __init__(self, name: str, shared: _Shared) -> None:
        self.name, self.shared, self.closed = name, shared, False
        self.made: tuple[str, date] = ("", TODAY)

    def transaction(self) -> Any:
        return contextlib.nullcontext()

    def cursor(self) -> _FakeCursor:
        return _FakeCursor(self)

    def close(self) -> None:
        self.closed = True


class _NoKey:
    def encrypt(self, value: str, tenant: uuid.UUID) -> bytes:
        return b"sealed"


def _xl_first(monkeypatch: pytest.MonkeyPatch) -> tuple[list[s.Workspace], list[tuple[str, date]]]:
    monkeypatch.setattr(s, "get_encryptor", lambda: _NoKey())
    planned = [ws("t1", index=0), ws("t2", index=1), ws("xl", index=2)]  # plan() puts XL last
    written = [planned[2], planned[0], planned[1]]
    return planned, [(str(w.tenant_id), m) for w in written for m in s.month_starts(TODAY)]


# Writer and job threads paced by sleeps: a made month must wait for the slower writer
# (1 <= most_waiting), which depends on how the threads are scheduled (CI-SPEED).
@pytest.mark.timing
def test_3a_2c_one_connection_writes_every_cost_row_in_a_fixed_order_xl_first(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Four jobs writing cost_daily at once laid the rows out differently on every seed, so the
    XL workspace's Overview read 52,642 to 57,367 blocks over 13 CI runs. The jobs now only make
    the months; one connection writes them all, month by month in a fixed order (the XL
    workspace first, ADR-028 §7.3), so every seed lays cost_daily out the same way."""
    planned, expected = _xl_first(monkeypatch)
    shared = _Shared()
    writer = _SeedConn("writer", shared)
    extras: list[_SeedConn] = []

    def connect() -> _SeedConn:
        extras.append(_SeedConn(f"job{len(extras)}", shared))
        return extras[-1]

    result = s.seed(writer, planned, TODAY, users=False, connect=connect, jobs=3)
    assert result.seeded == [planned[2], planned[0], planned[1]]
    assert len(extras) == 3 and all(c.closed for c in extras)
    writes = [(name, sql) for name, sql, _ in shared.log if "INSERT INTO cost_daily" in sql]
    assert writes == [("writer", _one_line(s.INSERT_COST_DAILY))] * len(expected)
    # Each month the writer copies in is the one a job made for that place in the order.
    copied = [data for name, sql, data in shared.log if sql == "copied in"]
    assert copied == [f"{t}|{p}\n".encode() for t, p in expected]
    made = [(name, p["t"], p["p"]) for name, sql, p in shared.log if sql == _one_line(s.MAKE_MONTH)]
    assert sorted((t, p) for _, t, p in made) == sorted(expected)
    assert all(name.startswith("job") for name, _, _ in made)
    # Made months wait for the writer in a bounded queue (an XL month is about 30 MB).
    assert 1 <= shared.most_waiting <= 2 * 3


def test_3a_2c_one_job_makes_and_writes_the_months_in_the_same_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Staging seeds with one job: the same order, and the same statement writes cost_daily."""
    planned, expected = _xl_first(monkeypatch)
    shared = _Shared()
    s.seed(_SeedConn("writer", shared), planned, TODAY, users=False)
    made = [(p["t"], p["p"]) for _, sql, p in shared.log if sql == _one_line(s.MAKE_MONTH)]
    assert made == expected
    writes = [sql for _, sql, _ in shared.log if "INSERT INTO cost_daily" in sql]
    assert writes == [_one_line(s.INSERT_COST_DAILY)] * len(expected)
    assert {name for name, _, _ in shared.log} == {"writer"}


# --- writing (database) ---------------------------------------------------------------------------


@pytest.fixture
def app_conn(database: dict[str, str]) -> Iterator[psycopg.Connection[Any]]:
    url = database["app"].replace("postgresql+psycopg://", "postgresql://")
    with psycopg.connect(url, autocommit=True) as conn:
        yield conn


def _scoped(conn: psycopg.Connection[Any], tenant: uuid.UUID, sql: str) -> list[Any]:
    with conn.transaction(), conn.cursor() as cur:
        cur.execute(s.SCOPE, {"t": str(tenant)})
        return cur.execute(sql).fetchall()  # type: ignore[arg-type]


def test_3a_2_seed_writes_13_months_into_the_ingestion_tables(
    app_conn: psycopg.Connection[Any], owner_sql: Callable[..., list[tuple[Any, ...]]]
) -> None:
    w = ws("t2", index=901, seed=101, credits=True)
    result = s.seed(app_conn, [w], TODAY)
    assert [x.tenant_id for x in result.seeded] == [w.tenant_id]
    days = (TODAY - date(2025, 12, 1)).days + 1
    monthly = sum(1 for ln in s.lines(w) if ln.cadence == "monthly")
    assert monthly == 2  # hosted zones and tax; support starts at t3
    assert result.rows == w.tier.lines_per_day * days + monthly * 13

    t = w.tenant_id
    per_month = _scoped(
        app_conn,
        t,
        "SELECT billing_period, count(DISTINCT usage_date), sum(effective_cost_usd) "
        "FROM cost_daily GROUP BY 1 ORDER BY 1",
    )
    assert [r[0] for r in per_month] == s.month_starts(TODAY)
    assert per_month[-1][1] == 24  # 1 to 24 December
    assert all(r[1] >= 28 for r in per_month[:-1])
    full = per_month[-2]  # November 2026, a whole month at the latest prices
    spend = float(w.tier.spend_usd_month) * (1 - s.CREDIT_SHARE * 0.9)
    assert float(full[2]) == pytest.approx(spend, rel=0.25)
    batches = _scoped(app_conn, t, "SELECT status, count(*) FROM ingest_batch GROUP BY 1")
    assert batches == [("succeeded", 13)]
    files = _scoped(app_conn, t, "SELECT count(*) FROM billing_file WHERE status = 'aggregated'")
    assert files == [(13,)]
    accounts = _scoped(app_conn, t, "SELECT count(*) FROM cloud_account")
    assert accounts == [(w.tier.accounts,)]
    checks = _scoped(app_conn, t, "SELECT count(*) FROM cost_reconciliation WHERE status = 'ok'")
    assert checks == [(13,)]
    recs = _scoped(app_conn, t, "SELECT count(*) FROM recommendation")
    assert recs == [(w.tier.open_recommendations,)]
    # Registered rules at their versions, by the engine as it is: verification reads them as
    # found by the rule running now (review of #269, round 1: N6).
    stamped = _scoped(
        app_conn, t, "SELECT DISTINCT rule_id, rule_version, engine_version FROM recommendation"
    )
    versions = registry.rule_versions()
    assert stamped and all(
        (v, e) == (versions.get(r), registry.ENGINE_VERSION) for r, v, e in stamped
    ), stamped
    assert _scoped(app_conn, t, "SELECT count(*) FROM credit_balance") == [(1,)]
    # No job ever calls AWS for the seeded connection, and no email goes out.
    conn = _scoped(app_conn, t, "SELECT status, cur_bucket FROM cloud_connection")
    assert conn == [("disconnected", None)]
    # Its External ID is encrypted like the app's own (the re-encryption job can rewrite it,
    # and the setup page can read it), for this workspace only.
    from cryptography.exceptions import InvalidTag

    from cloudoptics.connectors import crypto

    [(stored,)] = _scoped(app_conn, t, "SELECT external_id_enc FROM cloud_connection")
    assert crypto.get_encryptor().decrypt(bytes(stored), t) == s.external_id(w)
    with pytest.raises(InvalidTag):  # the local key binds it to the workspace (AES-GCM AAD)
        crypto.get_encryptor().decrypt(bytes(stored), uuid.uuid4())
    prefs = _scoped(app_conn, t, "SELECT kind, email FROM notification_preference ORDER BY 1")
    assert prefs == [("anomaly_alert", False), ("weekly_digest", False)]
    # Members sign in through the dev subject that /v1/dev/token gives the email.
    members = owner_sql(
        "SELECT u.auth_subject, m.role FROM membership m JOIN app_user u ON u.id = m.user_id "
        "WHERE m.tenant_id = %s ORDER BY u.email",
        t,
    )
    assert members[0] == (f"dev|{w.users[0]}", "admin")
    assert len(members) == w.tier.users


CHECKSUM = (
    "SELECT md5(string_agg(usage_date || provider_account_id || coalesce(usage_type, '') || "
    "charge_category || billed_cost_usd || effective_cost_usd, ',' ORDER BY usage_date, "
    "provider_account_id, service_code, usage_type, charge_category, tag_set_hash)), count(*) "
    "FROM cost_daily"
)


def test_seed_is_deterministic_and_reruns_skip_existing_workspaces(
    app_conn: psycopg.Connection[Any], database: dict[str, str]
) -> None:
    w = ws("t1", index=902, seed=102)
    first = s.seed(app_conn, [w], TODAY)
    before = _scoped(app_conn, w.tenant_id, CHECKSUM)
    again = s.seed(app_conn, [w], TODAY)
    assert again.skipped == [w] and again.rows == 0
    assert _scoped(app_conn, w.tenant_id, CHECKSUM) == before
    # Deleted and written again from the same seed: the same rows, to the cent.
    url = database["owner"].replace("postgresql+psycopg://", "postgresql://")
    with psycopg.connect(url, autocommit=True) as owner:
        assert s.purge(owner, [w]) == 1
    assert _scoped(app_conn, w.tenant_id, CHECKSUM)[0][1] == 0
    second = s.seed(app_conn, [w], TODAY)
    assert second.rows == first.rows
    assert _scoped(app_conn, w.tenant_id, CHECKSUM) == before


WHOLE_ROWS = (
    "SELECT md5(string_agg(r, ',' ORDER BY r)), count(*) "
    "FROM (SELECT CAST(c AS text) AS r FROM cost_daily c) x"
)


def test_3a_2c_months_made_by_jobs_reach_cost_daily_exactly(
    app_conn: psycopg.Connection[Any], database: dict[str, str]
) -> None:
    """A month a job makes reaches the writer through binary COPY: every column of every row
    (the native-currency ones the table fills in too) comes out as one job writing it alone."""
    w = ws("t2", index=911, seed=109, credits=True)
    one = s.seed(app_conn, [w], TODAY)
    before = _scoped(app_conn, w.tenant_id, WHOLE_ROWS)
    owner_url = database["owner"].replace("postgresql+psycopg://", "postgresql://")
    with psycopg.connect(owner_url, autocommit=True) as owner:
        assert s.purge(owner, [w]) == 1
    app_url = database["app"].replace("postgresql+psycopg://", "postgresql://")
    three = s.seed(
        app_conn, [w], TODAY, connect=lambda: psycopg.connect(app_url, autocommit=True), jobs=3
    )
    assert three.rows == one.rows == before[0][1] > 0
    assert _scoped(app_conn, w.tenant_id, WHOLE_ROWS) == before


def test_3a_2_seeded_rows_stay_inside_their_workspace(app_conn: psycopg.Connection[Any]) -> None:
    a, b = ws("t1", index=903, seed=103), ws("t1", index=904, seed=103)
    s.seed(app_conn, [a, b], TODAY)
    for mine, other in ((a, b), (b, a)):
        with app_conn.transaction(), app_conn.cursor() as cur:
            cur.execute(s.SCOPE, {"t": str(mine.tenant_id)})
            theirs = cur.execute(
                "SELECT count(*) FROM cost_daily WHERE tenant_id = %(o)s", {"o": other.tenant_id}
            ).fetchone()
            seen = cur.execute("SELECT count(DISTINCT tenant_id) FROM cost_daily").fetchone()
        assert theirs == (0,)
        assert seen == (1,)


def test_purge_deletes_only_the_seeded_workspaces(
    database: dict[str, str], owner_sql: Callable[..., list[tuple[Any, ...]]]
) -> None:
    url = database["owner"].replace("postgresql+psycopg://", "postgresql://")
    keep, drop = ws("t1", index=905, seed=104), ws("t1", index=906, seed=104)
    with psycopg.connect(url, autocommit=True) as owner:
        s.seed(owner, [keep, drop], TODAY)
        assert s.purge(owner, [drop]) == 1
    left = owner_sql("SELECT id FROM tenant WHERE id IN (%s, %s)", keep.tenant_id, drop.tenant_id)
    assert left == [(keep.tenant_id,)]
    assert owner_sql("SELECT count(*) FROM cost_daily WHERE tenant_id = %s", drop.tenant_id) == [
        (0,)
    ]
    # A workspace whose name is not the seeder's (renamed, or never seeded) is never deleted.
    owner_sql("UPDATE tenant SET name = 'Renamed by a person' WHERE id = %s", keep.tenant_id)
    with psycopg.connect(url, autocommit=True) as owner:
        assert s.purge(owner, [keep]) == 0
    assert owner_sql("SELECT count(*) FROM tenant WHERE id = %s", keep.tenant_id) == [(1,)]


LEFT_AFTER_PURGE = {
    "tenant": "SELECT count(*) FROM tenant WHERE id = %s",
    "cost_daily": "SELECT count(*) FROM cost_daily WHERE tenant_id = %s",
    "cloud_connection": "SELECT count(*) FROM cloud_connection WHERE tenant_id = %s",
    "ingest_batch": "SELECT count(*) FROM ingest_batch WHERE tenant_id = %s",
    "recommendation": "SELECT count(*) FROM recommendation WHERE tenant_id = %s",
}


def test_3a_2_purge_as_the_app_role_the_rb_24_path(
    app_conn: psycopg.Connection[Any], owner_sql: Callable[..., list[tuple[Any, ...]]]
) -> None:
    """RB-24 purges from the worker console with the app role's URL: row-level security
    applies, and the workspace and everything in it still goes (review N6). Staging's seed
    makes no users (--no-users)."""
    w = ws("t1", index=909, seed=107)
    s.seed(app_conn, [w], TODAY, users=False)
    assert owner_sql("SELECT count(*) FROM cost_daily WHERE tenant_id = %s", w.tenant_id)[0][0] > 0
    assert s.purge(app_conn, [w]) == 1
    for table, sql in LEFT_AFTER_PURGE.items():
        assert owner_sql(sql, w.tenant_id) == [(0,)], table


def test_3a_2_purge_keeps_user_accounts_and_says_so(
    app_conn: psycopg.Connection[Any],
    database: dict[str, str],
    owner_sql: Callable[..., list[tuple[Any, ...]]],
) -> None:
    """The seeder ships in the API image, and the DPA says accounts are not deleted
    automatically yet (R5; apps/site/tests/legal-pages.test.mjs fails if the API's code
    deletes from app_user). A purge, even by the owner, leaves the seed's sign-in users
    and says how many and how to remove them (review N6)."""
    w = ws("t1", index=910, seed=108)
    s.seed(app_conn, [w], TODAY)
    emails = list(w.users)
    url = database["owner"].replace("postgresql+psycopg://", "postgresql://")
    with psycopg.connect(url, autocommit=True) as owner:
        assert s.purge(owner, [w]) == 1
    assert owner_sql("SELECT count(*) FROM app_user WHERE email = ANY(%s)", emails) == [
        (len(emails),)
    ]
    note = s.kept_users_note([w])
    assert f"kept the seed's {len(emails)} sign-in users" in note
    assert "drop the local or CI database" in note
    source = Path(s.__file__).read_text(encoding="utf-8")
    assert not re.search(r"DELETE\s+FROM\s+app_user\b", source, re.IGNORECASE)


def test_member_email_must_have_signed_in(app_conn: psycopg.Connection[Any]) -> None:
    w = ws("t1", index=907, seed=105)
    with pytest.raises(s.RefusedError):
        s.seed(app_conn, [w], TODAY, users=False, members=["nobody-yet@example.com"])


async def test_3a_2_the_overview_reads_13_months_of_seeded_bills(
    client: Any, app_conn: psycopg.Connection[Any]
) -> None:
    from datetime import UTC, datetime

    today = datetime.now(UTC).date()
    w = ws("t1", index=908, seed=106)
    s.seed(app_conn, [w], today)
    r = await client.post("/v1/dev/token", json={"email": w.users[0], "name": "Load Test"})
    headers = {"Authorization": f"Bearer {r.json()['accessToken']}"}
    base = f"/v1/tenants/{w.tenant_id}"
    summary = (await client.get(f"{base}/costs/summary", headers=headers)).json()
    assert summary["status"] == "ready"
    assert summary["dataThrough"] == today.isoformat()
    assert summary["monthToDate"]["effective"] > 0
    months = (await client.get(f"{base}/costs/months", headers=headers)).json()["months"]
    assert len(months) == workload.MONTHS
    for _, path, _ in workload.OVERVIEW:
        url = path if path.startswith("/v1/") else base + path
        assert (await client.get(url, headers=headers)).status_code == 200, path
