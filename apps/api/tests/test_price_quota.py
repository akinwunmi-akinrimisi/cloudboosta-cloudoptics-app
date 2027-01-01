"""PRICE-QUOTA (review #262 RN3, 1 Jan 2027): one GetProducts bucket for the whole account.

AWS throttles ``GetProducts`` "by using a token bucket scheme": a bucket of 10, refilled at 5 a
second, and "These quotas are per AWS account on a per Region basis" (AWS Billing and Cost
Management quotas, read 1 Jan 2027). Every call goes to us-east-1, so every process that calls
it (the API, each worker, a deploy's old and new worker side by side) shares one bucket, kept
in PostgreSQL (``aws_price_quota``, migration 0095; ``price_source.SharedBucket``).

The fake stands in for botocore's pricing client: ``get_products`` answers the documented
response shape (``FormatVersion``, ``PriceList``, no ``NextToken``: one page; GetProducts API
reference, read 1 Jan 2027) and records when each call reached it. Calls conform to AWS's
bucket when, for any two calls i <= j, the calls from i to j number at most
10 + 5 x (t_j - t_i): what a bucket of 10 that refills at 5 a second lets through from full.
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from botocore.exceptions import ClientError
from structlog.testing import capture_logs

from cloudoptics.costmap import price_source
from cloudoptics.costmap.options.schema import PriceRef

RATE = price_source.GET_PRODUCTS_RATE
BURST = price_source.GET_PRODUCTS_BURST
#: The calls a test measures reach the fake on a thread (``asyncio.to_thread``), a little after
#: the bucket let them go: two calls' worth of slack (0.4 s at 5 a second), far below the ten
#: extra a second bucket would let through at once.
JITTER_S = 0.4
REF = PriceRef(service="AmazonEC2", filters={"instanceType": "m7g.large", "tenancy": "Shared"})
API_DIR = Path(__file__).resolve().parents[1]


def test_the_shared_bucket_is_aws_s_quota() -> None:
    """GetProducts: token bucket size 10, refill rate 5 a second (quotas page, read 1 Jan
    2027); the Price List Query API endpoint is in us-east-1."""
    assert (BURST, RATE) == (10, 5.0)
    assert price_source.PRICING_REGION == "us-east-1"
    assert price_source.GET_PRODUCTS_QUOTA == "pricing:GetProducts:us-east-1"


def over_quota(times: list[float]) -> list[tuple[int, float]]:
    """Each run of calls i..j that is more than a bucket of ``BURST`` refilled at ``RATE`` lets
    through in t_j - t_i (with ``JITTER_S``): (calls, seconds)."""
    ts = sorted(times)
    bad = []
    for i in range(len(ts)):
        for j in range(i, len(ts)):
            span = ts[j] - ts[i]
            if j - i + 1 > BURST + RATE * (span + JITTER_S):
                bad.append((j - i + 1, round(span, 3)))
    return bad


def most_in_a_second(times: list[float]) -> int:
    ts = sorted(times)
    return max(sum(1 for t in ts if s <= t < s + 1) for s in ts)


class _Client:
    """botocore's pricing client as far as ``get_products`` uses it."""

    def __init__(self, calls: list[float], lock: threading.Lock) -> None:
        self.calls, self.lock = calls, lock

    def get_products(self, **params: Any) -> dict[str, Any]:
        with self.lock:
            self.calls.append(time.time())
        return {"FormatVersion": "aws_v1", "PriceList": []}


class _Session:
    def __init__(self, client: _Client) -> None:
        self.client_ = client

    def client(self, service: str, region_name: str | None = None) -> _Client:
        assert (service, region_name) == ("pricing", "us-east-1")
        return self.client_


@pytest.mark.timing
async def test_two_jobs_fetching_at_once_stay_inside_the_accounts_bucket(  # type: ignore[no-untyped-def]
    app, monkeypatch
) -> None:
    """Two price jobs fetch at the same time, each with its own ``default_fetch`` (as each job
    builds one). Their calls together never exceed the account's bucket: 10 at once, then 5 a
    second. With a bucket per job, the two let 20 through at once."""
    calls: list[float] = []
    client = _Client(calls, threading.Lock())
    monkeypatch.setattr(price_source, "ours_session", lambda: _Session(client))
    jobs = [price_source.default_fetch(), price_source.default_fetch()]

    async def job(fetch: price_source.Fetch, n: int) -> None:
        for _ in range(n):
            assert await fetch(REF, "eu-west-2") == []

    await asyncio.gather(*(job(fetch, 15) for fetch in jobs))
    assert len(calls) == 30
    assert over_quota(calls) == [], (over_quota(calls)[:5], most_in_a_second(calls))
    assert most_in_a_second(calls) <= BURST + RATE + JITTER_S * RATE
    # Not vacuous: the 20 calls past the burst were paced, about 4 s in all.
    assert max(calls) - min(calls) >= (30 - BURST) / RATE - JITTER_S


#: One process that fetches ``n`` times through ``default_fetch`` with the fake client: it
#: says "ready" once it has connected, waits for a line on its input, fetches, and prints when
#: each call reached the fake (wall clock: both processes run on this machine).
PROCESS = r"""
import asyncio, json, sys, time
from cloudoptics.costmap import price_source
from cloudoptics.costmap.options.schema import PriceRef
from cloudoptics.platform.db import get_engine

CALLS = []

class Client:
    def get_products(self, **params):
        CALLS.append(time.time())
        return {"FormatVersion": "aws_v1", "PriceList": []}

class Session:
    def client(self, service, region_name=None):
        assert (service, region_name) == ("pricing", "us-east-1")
        return Client()

price_source.ours_session = lambda: Session()
REF = PriceRef(service="AmazonEC2", filters={"instanceType": "m7g.large"})

async def main(n):
    fetch = price_source.default_fetch()
    async with get_engine().connect() as conn:
        await conn.exec_driver_sql("SELECT 1")
    print("ready", flush=True)
    await asyncio.to_thread(sys.stdin.readline)
    for _ in range(n):
        await fetch(REF, "us-east-1")
    await get_engine().dispose()

factory = asyncio.SelectorEventLoop if sys.platform == "win32" else None
asyncio.run(main(int(sys.argv[1])), loop_factory=factory)
print(json.dumps(CALLS), flush=True)
"""


@pytest.mark.timing
def test_the_limit_holds_across_two_processes(app) -> None:  # type: ignore[no-untyped-def]
    """Two worker processes (two replicas, or a deploy's old and new worker) fetch at the same
    time, each with its own connection pool and its own ``default_fetch``. Their calls
    together stay inside the account's bucket: the limit lives in the database, not in a
    process."""
    env = {**os.environ, "PYTHONUTF8": "1"}
    procs = [
        subprocess.Popen(  # noqa: S603 - this interpreter, a script of this file
            [sys.executable, "-c", PROCESS, "12"],
            cwd=API_DIR,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
        )
        for _ in range(2)
    ]
    try:
        for p in procs:
            assert p.stdout is not None and p.stdout.readline().strip() == "ready"
        outs = []
        for p in procs:
            assert p.stdin is not None
            p.stdin.write("go\n")
            p.stdin.flush()
        for p in procs:
            out, _ = p.communicate(timeout=120)
            assert p.returncode == 0
            outs.append(json.loads(out.strip().splitlines()[-1]))
    finally:
        for p in procs:
            if p.poll() is None:
                p.kill()
    assert [len(o) for o in outs] == [12, 12]
    calls = [t for o in outs for t in o]
    assert over_quota(calls) == [], (over_quota(calls)[:5], most_in_a_second(calls))
    # Not vacuous: the two processes' calls overlapped, and the 14 past the burst were paced.
    assert min(outs[0]) < max(outs[1]) and min(outs[1]) < max(outs[0])
    assert max(calls) - min(calls) >= (24 - BURST) / RATE - JITTER_S


def _reset_quota(owner_sql: Any) -> None:
    owner_sql("DELETE FROM aws_price_quota")


@pytest.mark.timing
async def test_the_bucket_lets_ten_through_then_one_each_fifth_of_a_second(  # type: ignore[no-untyped-def]
    app, owner_sql
) -> None:
    """A full bucket lets 10 calls go at once; each call after them waits for its own fifth of
    a second after the one before it. The wait the database hands back is measured on its
    clock alone (one clock for every process), so each bound below is what 15 reservations
    allow given how long the round trips took."""
    _reset_quota(owner_sql)
    waits: list[float] = []

    async def sleep(seconds: float) -> None:
        waits.append(seconds)

    bucket = price_source.SharedBucket(sleep=sleep)
    spans: list[tuple[float, float]] = []
    got: list[float] = []
    for _ in range(15):
        before, n = time.monotonic(), len(waits)
        await bucket.take()
        spans.append((before, time.monotonic()))
        got.append(waits[n] if len(waits) > n else 0.0)
    assert got[:BURST] == [0.0] * BURST
    first = spans[0]
    for k in range(BURST, 15):
        due = (k - BURST + 1) / RATE  # the k-th call's slot, after the first
        low = max(0.0, due - (spans[k][1] - first[0])) - 0.005
        high = max(0.0, due - (spans[k][0] - first[1])) + 0.005
        assert low <= got[k] <= high, (k, got[k], low, high)
    assert got[-1] > 0  # 15 calls in well under a second: the last one waited


@pytest.mark.timing
async def test_a_reservation_far_ahead_is_a_clock_that_moved_back(app, owner_sql) -> None:  # type: ignore[no-untyped-def]
    """A reservation more than ``QUOTA_AHEAD_S`` ahead cannot come from a queue of our own jobs
    (each holds one at a time): the database clock moved back. The bucket starts again from
    now instead of making every price job wait for the clock to catch up."""
    _reset_quota(owner_sql)
    waits: list[float] = []

    async def sleep(seconds: float) -> None:
        waits.append(seconds)

    bucket = price_source.SharedBucket(sleep=sleep)
    await bucket.take()
    owner_sql("UPDATE aws_price_quota SET next_at = clock_timestamp() + interval '1 hour'")
    await bucket.take()
    assert waits == []
    [(ahead,)] = owner_sql(
        "SELECT extract(epoch FROM next_at - clock_timestamp())::float8 FROM aws_price_quota"
    )
    assert 0 < float(ahead) <= 1 / RATE  # type: ignore[arg-type]
    # Within ``QUOTA_AHEAD_S`` the reservation stands: the next call waits for it.
    owner_sql("UPDATE aws_price_quota SET next_at = clock_timestamp() + interval '5 seconds'")
    await bucket.take()
    assert len(waits) == 1 and 2.9 < waits[0] <= 3.2, waits


def test_the_app_role_may_take_from_the_bucket_but_not_empty_it(app, database) -> None:  # type: ignore[no-untyped-def]
    """The app role reads, inserts and moves ``next_at``, nothing else (0095)."""
    import psycopg

    url = database["app"].replace("postgresql+psycopg://", "postgresql://")
    with psycopg.connect(url, autocommit=True) as conn:
        rows = conn.execute(
            "SELECT privilege_type FROM information_schema.role_table_grants"
            " WHERE table_name = 'aws_price_quota' AND grantee = 'cloudoptics_app'"
            " ORDER BY privilege_type"
        ).fetchall()
        assert [r[0] for r in rows] == ["INSERT", "SELECT"]
        columns = conn.execute(
            "SELECT column_name FROM information_schema.column_privileges"
            " WHERE table_name = 'aws_price_quota' AND grantee = 'cloudoptics_app'"
            " AND privilege_type = 'UPDATE'"
        ).fetchall()
        assert [c[0] for c in columns] == ["next_at"]
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute("DELETE FROM aws_price_quota")


def _quota_table(conn: Any) -> tuple[object, ...]:
    columns = conn.execute(
        "SELECT attname, format_type(atttypid, atttypmod), attnotnull FROM pg_attribute"
        " WHERE attrelid = to_regclass('aws_price_quota') AND attnum > 0 AND NOT attisdropped"
        " ORDER BY attnum"
    ).fetchall()
    grants = conn.execute(
        "SELECT privilege_type, string_agg(column_name, ',' ORDER BY column_name)"
        " FROM information_schema.column_privileges WHERE grantee = 'cloudoptics_app'"
        " AND table_name = 'aws_price_quota' GROUP BY privilege_type ORDER BY 1"
    ).fetchall()
    return (tuple(columns), tuple(grants))


def test_0095_round_trip_as_a_plain_owner() -> None:
    """From 0098 as a plain owner (no superuser, no BYPASSRLS): the table and its grants, a
    quota name outside the pattern refused; and back."""
    import psycopg
    from alembic import command
    from conftest import ADMIN_URL, _with_db
    from test_drift_migration import plain_owner

    with (
        plain_owner("0098") as (cfg, name),
        psycopg.connect(_with_db(ADMIN_URL, name), autocommit=True) as conn,
    ):
        assert _quota_table(conn) == ((), ())
        command.upgrade(cfg, "0095")
        assert _quota_table(conn) == (
            (("quota", "text", True), ("next_at", "timestamp with time zone", True)),
            (("INSERT", "next_at,quota"), ("SELECT", "next_at,quota"), ("UPDATE", "next_at")),
        )
        with pytest.raises(psycopg.errors.CheckViolation):
            conn.execute("INSERT INTO aws_price_quota VALUES ('a b', now())")
        assert conn.execute("SELECT version_num FROM alembic_version").fetchall() == [("0095",)]
        command.downgrade(cfg, "0098")
        assert _quota_table(conn) == ((), ())
        command.upgrade(cfg, "0095")
        assert _quota_table(conn)[0][0] == ("quota", "text", True)


@pytest.mark.timing
async def test_without_the_database_a_job_paces_itself_and_says_so(app) -> None:  # type: ignore[no-untyped-def]
    """The database unreachable (or the table missing): the job paces itself as before this
    change (10 at once, then 5 a second) and logs once, with the error's summary only
    (``error_summary``, #270), that its calls are not shared with other jobs. It does not try
    the database again for every call (each try could take the connect timeout)."""
    from sqlalchemy.ext.asyncio import create_async_engine

    dead = create_async_engine(
        "postgresql+psycopg://nobody:nothing@127.0.0.1:1/none",
        connect_args={"connect_timeout": 2},
    )
    waits: list[float] = []

    async def sleep(seconds: float) -> None:
        waits.append(seconds)

    bucket = price_source.SharedBucket(engine=dead, sleep=sleep)
    try:
        with capture_logs() as logs:
            for _ in range(BURST + 1):
                await bucket.take()
    finally:
        await dead.dispose()
    unshared = [e for e in logs if e["event"] == "costmap.prices.quota_unshared"]
    assert len(unshared) == 1, logs
    assert unshared[0]["error"].startswith("OperationalError"), unshared
    assert "nobody" not in json.dumps(logs, default=str)
    assert len(waits) == 1 and waits[0] == pytest.approx(1 / RATE, abs=0.05)


# --- A throttle that outlasts botocore's retries ----------------------------------------------

THROTTLED = ClientError(
    {"Error": {"Code": "ThrottlingException", "Message": "Rate exceeded for nobody@example.com"}},
    "GetProducts",
)


def _products(version: str) -> list[str]:
    fixtures = Path(__file__).parent / "fixtures" / "pricing"
    docs = json.loads((fixtures / "ec2_products.json").read_text(encoding="utf-8"))
    return [json.dumps(d).replace("20261211000000", version) for d in docs]


EC2_LINUX = PriceRef(
    service="AmazonEC2",
    filters={"instanceType": "m7g.large", "operatingSystem": "Linux", "tenancy": "Shared"},
)
EC2_M7G_XL = PriceRef(
    service="AmazonEC2",
    filters={"instanceType": "m7g.xlarge", "operatingSystem": "Linux", "tenancy": "Shared"},
)


async def _refresh(refs: list[PriceRef], fetch: Any, now: Any) -> price_source.RefreshResult:
    from cloudoptics.platform.db import get_sessionmaker

    async with get_sessionmaker()() as db:
        return await price_source.refresh_prices(
            db, [(r, "us-east-1") for r in refs], fetch=fetch, now=now
        )


PRICE_TABLES = "TRUNCATE aws_price_rate, aws_price_listed, aws_price_attempt, aws_price_miss"


@pytest.fixture
def no_prices(app, owner_sql):  # type: ignore[no-untyped-def]
    """Empty price tables, and empty again after: a test that finds this one's EC2 rows
    cached would fetch nothing (the missing-refs job's own test)."""
    owner_sql(PRICE_TABLES)
    yield
    owner_sql(PRICE_TABLES)


async def test_a_throttle_that_outlasts_the_retries_is_logged_by_its_summary(  # type: ignore[no-untyped-def]
    no_prices, owner_sql
) -> None:
    """botocore retries a throttle (standard mode, its default: 3 attempts, the first retry of
    a throttle after a second; boto3 retries guide, read 1 Jan 2027). One that outlasts them
    fails that service and Region for the run, as before: nothing is written and the last
    good version stays current. It is logged with its ``error_summary`` (the AWS code and the
    operation, never AWS's message)."""
    from datetime import UTC, datetime, timedelta

    now = datetime(2026, 12, 21, 5, 10, tzinfo=UTC)

    async def good(ref: PriceRef, region: str) -> list[str]:
        return _products("20261211000000")

    await _refresh([EC2_LINUX, EC2_M7G_XL], good, now)

    async def throttled(ref: PriceRef, region: str) -> list[str]:
        raise THROTTLED

    with capture_logs() as logs:
        result = await _refresh([EC2_LINUX], throttled, now + timedelta(days=1))
    assert result.failed == [("AmazonEC2", "us-east-1", "ThrottlingException")]
    failed = [e for e in logs if e["event"] == "costmap.prices.fetch_failed"]
    assert failed == [
        {
            "event": "costmap.prices.fetch_failed",
            "log_level": "warning",
            "service": "AmazonEC2",
            "region": "us-east-1",
            "error": "ClientError (ThrottlingException, GetProducts)",
        }
    ]

    # A new version whose switch must first fetch the other cached ref, and that ref's fetch
    # is throttled past the retries: the switch is refused and the old version stays.
    async def newer_then_throttled(ref: PriceRef, region: str) -> list[str]:
        if ref == EC2_LINUX:
            return _products("20261218000000")
        raise THROTTLED

    with capture_logs() as logs:
        result = await _refresh([EC2_LINUX], newer_then_throttled, now + timedelta(days=2))
    assert result.failed == [("AmazonEC2", "us-east-1", "ThrottlingException")]
    refused = [e for e in logs if e["event"] == "costmap.prices.widen_failed"]
    assert refused == [
        {
            "event": "costmap.prices.widen_failed",
            "log_level": "warning",
            "service": "AmazonEC2",
            "region": "us-east-1",
            "error": "ClientError (ThrottlingException, GetProducts)",
        }
    ]
    assert "nobody@example.com" not in json.dumps(logs, default=str)
    versions = owner_sql("SELECT DISTINCT version FROM aws_price_rate")
    assert versions == [("20261211000000",)]
