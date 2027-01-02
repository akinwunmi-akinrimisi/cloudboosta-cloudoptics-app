"""PRICE-QUOTA (review #262 RN3, 1 Jan 2027): one GetProducts bucket for the whole account.

AWS throttles ``GetProducts`` "by using a token bucket scheme": a bucket of 10, refilled at 5 a
second, and "These quotas are per AWS account on a per Region basis" (AWS Billing and Cost
Management quotas, read 1 Jan 2027). Every call goes to us-east-1, so every process that calls
it (the API, each worker, a deploy's old and new worker side by side) shares one bucket, kept
in PostgreSQL (``aws_price_quota``, migration 0095; ``price_source.SharedBucket``). The app
paces itself a tenth under AWS's bucket (9, refilled at 4.5 a second; review #280 N1), so calls
that leave on time but reach AWS bunched still fit.

The fake stands in for botocore's pricing client: ``get_products`` answers the documented
response shape (``FormatVersion``, ``PriceList``, no ``NextToken``: one page; GetProducts API
reference, read 1 Jan 2027) and records when each call reached it. Calls conform to AWS's
bucket when, for any two calls i <= j, the calls from i to j number at most
10 + 5 x (t_j - t_i): what a bucket of 10 that refills at 5 a second lets through from full.
"""

from __future__ import annotations

import asyncio
import itertools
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
PACED_RATE = price_source.PACED_RATE
PACED_BURST = price_source.PACED_BURST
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
    # A tenth under AWS's bucket (review #280 N1), and the shared bucket paces at that.
    assert (PACED_BURST, PACED_RATE) == (9, 4.5)
    bucket = price_source.SharedBucket()
    assert (bucket.burst, bucket.rate) == (PACED_BURST, PACED_RATE)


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
    # Not vacuous: the 21 calls past the burst were paced, about 4.7 s in all.
    assert max(calls) - min(calls) >= (30 - PACED_BURST) / PACED_RATE - JITTER_S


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
    # Not vacuous: the two processes' calls overlapped, and the 15 past the burst were paced.
    assert min(outs[0]) < max(outs[1]) and min(outs[1]) < max(outs[0])
    assert max(calls) - min(calls) >= (24 - PACED_BURST) / PACED_RATE - JITTER_S


def _reset_quota(owner_sql: Any) -> None:
    owner_sql("DELETE FROM aws_price_quota")


@pytest.mark.timing
async def test_the_bucket_lets_nine_through_then_one_each_interval(  # type: ignore[no-untyped-def]
    app, owner_sql
) -> None:
    """A full bucket lets 9 calls go at once; each call after them waits for its own interval
    (1 / 4.5 s) after the one before it. The wait the database hands back is measured on its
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
    # The numbers themselves, not the module's constants, so a bucket that drifts from a tenth
    # under AWS's fails here (review #280 N1).
    nine, per_s = 9, 4.5
    assert got[:nine] == [0.0] * nine
    first = spans[0]
    for k in range(nine, 15):
        due = (k - nine + 1) / per_s  # the k-th call's slot, after the first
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
    assert 0 < float(ahead) <= 1 / PACED_RATE  # type: ignore[arg-type]
    # Within ``QUOTA_AHEAD_S`` the reservation stands: the next call waits for it, 5 s on plus
    # its own interval, less the window a full bucket allows (9 / 4.5 = 2 s).
    owner_sql("UPDATE aws_price_quota SET next_at = clock_timestamp() + interval '5 seconds'")
    await bucket.take()
    want = 5 + 1 / PACED_RATE - PACED_BURST / PACED_RATE
    assert len(waits) == 1 and want - 0.3 < waits[0] <= want + 0.001, waits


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
    """From 0097 as a plain owner (no superuser, no BYPASSRLS): the table and its grants, a
    quota name outside the pattern refused; and back."""
    import psycopg
    from alembic import command
    from conftest import ADMIN_URL, _with_db
    from test_drift_migration import plain_owner

    with (
        plain_owner("0097") as (cfg, name),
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
        command.downgrade(cfg, "0097")
        assert _quota_table(conn) == ((), ())
        command.upgrade(cfg, "0095")
        assert _quota_table(conn)[0][0] == ("quota", "text", True)


@pytest.mark.timing
async def test_without_the_database_a_job_paces_itself_and_says_so(app) -> None:  # type: ignore[no-untyped-def]
    """The database unreachable (or the table missing): the job paces itself (one call, then
    4.5 a second, no burst: review #280 NR2) and logs once, with the error's summary only
    (``error_summary``, #270), that its calls are not shared with other jobs. It does not try
    the database again for every call (each try could take the connect timeout)."""
    from sqlalchemy.ext.asyncio import create_async_engine

    dead = create_async_engine(
        "postgresql+psycopg://nobody:nothing@127.0.0.1:1/none",
        connect_args={"connect_timeout": 2},
    )
    waits: list[float] = []
    now = [0.0]

    async def sleep(seconds: float) -> None:  # the clock moves as a real sleep would move it
        waits.append(seconds)
        now[0] += seconds

    bucket = price_source.SharedBucket(engine=dead, sleep=sleep, clock=lambda: now[0])
    try:
        with capture_logs() as logs:
            for _ in range(3):
                await bucket.take()
    finally:
        await dead.dispose()
    unshared = [e for e in logs if e["event"] == "costmap.prices.quota_unshared"]
    assert len(unshared) == 1, logs
    assert unshared[0]["error"].startswith("OperationalError"), unshared
    assert "nobody" not in json.dumps(logs, default=str)
    assert waits == [pytest.approx(1 / PACED_RATE, abs=0.05)] * 2, waits


class _Engine:
    """An engine whose bookings fail with ``error`` or, with none, hand back ``wait``; it
    counts the bookings tried."""

    def __init__(self, error: BaseException | None) -> None:
        self.error, self.wait, self.tries = error, 0.0, 0

    def begin(self) -> _Begin:
        return _Begin(self)


class _Begin:
    def __init__(self, engine: _Engine) -> None:
        self.engine = engine

    async def __aenter__(self) -> _Begin:
        self.engine.tries += 1
        if self.engine.error is not None:
            raise self.engine.error
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None

    async def execute(self, statement: Any, params: Any = None) -> _Begin:
        return self

    def scalar_one(self) -> float:
        return self.engine.wait


async def test_after_a_failed_booking_the_job_tries_the_shared_row_again_after_a_pause() -> None:
    """Review #280 N3 and N4: one failed booking (a pool timeout, a reconnect, a held row, a
    connection reset) makes the job pace alone for ``QUOTA_RETRY_S`` only, then it tries the
    shared row again, and stays shared once that works. It says so once each time it starts
    pacing alone, not at every try. An ``OSError`` (here a reset connection) counts like a
    database error."""
    engine = _Engine(ConnectionResetError())
    now = [0.0]
    waits: list[float] = []

    async def sleep(seconds: float) -> None:
        waits.append(seconds)
        now[0] += seconds

    bucket = price_source.SharedBucket(engine, sleep=sleep, clock=lambda: now[0])  # type: ignore[arg-type]
    pause = price_source.QUOTA_RETRY_S
    with capture_logs() as logs:
        await bucket.take()
        assert engine.tries == 1
        now[0] += pause - 1
        await bucket.take()  # within the pause: paced alone, the row not asked
        assert engine.tries == 1
        now[0] += 1
        await bucket.take()  # the pause is over: asked again, fails again (the same spell)
        assert engine.tries == 2
        engine.error, engine.wait = None, 0.5
        now[0] += pause
        await bucket.take()  # shared again: it waits for the turn the row gave it
        assert engine.tries == 3 and waits == [0.5]
        await bucket.take()
        assert engine.tries == 4
        engine.error = ConnectionResetError()
        await bucket.take()  # a new spell alone: said again
        assert engine.tries == 5
    unshared = [e for e in logs if e["event"] == "costmap.prices.quota_unshared"]
    assert [e["error"] for e in unshared] == ["ConnectionResetError"] * 2, logs


async def test_a_job_pacing_alone_never_sends_two_calls_at_once() -> None:
    """Review #280 NR2: the job's own bucket holds one call, so each spell alone starts with one
    token, and an idle gap inside a spell (which lasts at least ``QUOTA_RETRY_S``) does not fill
    it either. Before, it held the whole burst and started each spell full, so every job that
    fell back sent 9 calls at once."""
    engine = _Engine(ConnectionResetError())
    now = [0.0]
    spells: list[list[float]] = []

    async def sleep(seconds: float) -> None:
        now[0] += seconds

    bucket = price_source.SharedBucket(engine, sleep=sleep, clock=lambda: now[0])  # type: ignore[arg-type]

    async def calls(n: int) -> None:
        sent: list[float] = []
        for _ in range(n):
            await bucket.take()
            sent.append(now[0])
        spells.append(sent)

    await calls(5)  # a spell alone starts
    now[0] += 30
    await calls(5)  # idle for half the spell, then calls again
    engine.error = None
    now[0] += price_source.QUOTA_RETRY_S
    await bucket.take()  # shared again
    engine.error = ConnectionResetError()
    now[0] += 30
    await calls(5)  # a new spell alone
    assert engine.tries == 3  # the first spell's start, shared again, the second's start
    interval = 1 / PACED_RATE
    for sent in spells:
        gaps = [b - a for a, b in itertools.pairwise(sent)]
        assert all(g >= interval - 1e-9 for g in gaps), (gaps, spells)


async def test_two_jobs_falling_back_together_start_inside_the_accounts_bucket() -> None:
    """Review #280 NR2 (probe PQ7): a row held past the lock timeout times out every job's
    booking at about the same moment, so jobs fall back together. Two of them, each starting its
    spell with one token, send 10 calls in the first second (one each at once, then one each
    1 / 4.5 s), inside AWS's 10 + 5; with a full bucket each they sent 26. Sustained, two jobs
    alone still send 9 a second against AWS's 5: the accepted fail-open (RB-28), bounded by the
    minute's spell, botocore's retries and the group failing for the run."""
    now = [0.0]
    sent: list[float] = []

    async def sleep(seconds: float) -> None:
        now[0] += seconds

    jobs = [
        price_source.SharedBucket(
            _Engine(ConnectionResetError()), sleep=sleep, clock=lambda: now[0]
        )  # type: ignore[arg-type]
        for _ in range(2)
    ]
    while now[0] <= 1.0:
        for job in jobs:
            await job.take()
            sent.append(now[0])
    first_second = sum(1 for t in sent if t <= 1.0)
    assert first_second <= BURST + RATE, (first_second, sent)
    assert first_second == 2 + 2 * int(PACED_RATE), sent


@pytest.mark.timing
async def test_a_held_quota_row_costs_one_booking_its_lock_timeout_not_the_job(  # type: ignore[no-untyped-def]
    app, database, owner_sql
) -> None:
    """Review #280 S2 (probe PQ2): another session holds the quota row's lock (an operator's
    open transaction, a stalled booking). A booking waits at most ``QUOTA_LOCK_TIMEOUT_S`` for
    it ("Abort any statement that waits longer than the specified amount of time while
    attempting to acquire a lock", PostgreSQL 16, lock_timeout), gives its connection back,
    paces alone and says so once; the next call within the pause does not ask the row."""
    import psycopg
    from conftest import ADMIN_URL, _with_db

    from cloudoptics.platform.db import get_engine

    _reset_quota(owner_sql)
    owner_sql(
        "INSERT INTO aws_price_quota VALUES (%s, clock_timestamp())",
        price_source.GET_PRODUCTS_QUOTA,
    )
    holder = psycopg.connect(_with_db(ADMIN_URL, database["name"]))
    holder.execute("SELECT 1 FROM aws_price_quota FOR UPDATE")

    async def sleep(seconds: float) -> None:
        return None

    bucket = price_source.SharedBucket(sleep=sleep)
    try:
        with capture_logs() as logs:
            start = time.monotonic()
            await asyncio.wait_for(bucket.take(), 10)
            took = time.monotonic() - start
            checked_out = get_engine().pool.checkedout()  # type: ignore[attr-defined]
            await bucket.take()
            second = time.monotonic() - start - took
    finally:
        holder.rollback()
        holder.close()
    limit = price_source.QUOTA_LOCK_TIMEOUT_S
    assert limit - 0.1 <= took < limit + 1.5, took
    assert second < 0.5, second
    assert checked_out == 0
    unshared = [e for e in logs if e["event"] == "costmap.prices.quota_unshared"]
    assert len(unshared) == 1, logs
    assert "LockNotAvailable" in unshared[0]["error"], unshared


async def test_the_wait_holds_no_connection_and_no_row_lock(  # type: ignore[no-untyped-def]
    app, database, owner_sql
) -> None:
    """Review #280 S3 (probe PQ5): while ``take`` waits for its turn, another session can lock
    the quota row at once, and the main pool has no connection checked out: the booking's
    transaction ended before the wait. A wait inside it would hold a connection and the row
    for the whole wait, and every process would queue on that lock (mutant QM11)."""
    import psycopg
    from conftest import ADMIN_URL, _with_db

    from cloudoptics.platform.db import get_engine

    _reset_quota(owner_sql)
    seen: list[tuple[float, int]] = []

    async def sleep(seconds: float) -> None:
        other = psycopg.connect(_with_db(ADMIN_URL, database["name"]))
        try:
            other.execute("SET lock_timeout = '100ms'")
            other.execute("SELECT 1 FROM aws_price_quota FOR UPDATE")  # LockNotAvailable if held
            seen.append((seconds, get_engine().pool.checkedout()))  # type: ignore[attr-defined]
        finally:
            other.rollback()
            other.close()

    bucket = price_source.SharedBucket(sleep=sleep)
    # Counted as the reviewer's PQ5r counts: until two waits are seen. Each check opens a
    # connection, which takes real time, so fewer than 12 - PACED_BURST bookings wait.
    takes = 0
    while len(seen) < 2 and takes < 40:
        await bucket.take()
        takes += 1
    assert len(seen) == 2, (takes, seen)
    assert all(n == 0 for _, n in seen), seen


async def test_the_lock_timeout_ends_with_the_booking(app, database) -> None:  # type: ignore[no-untyped-def]
    """The lock timeout is the booking's own: "The effects of SET LOCAL last only till the end
    of the current transaction" (PostgreSQL 16, SET). The connection goes back to the pool with
    none, so no other query of the app gives up on a lock."""
    from sqlalchemy.ext.asyncio import create_async_engine

    one = create_async_engine(database["app"], pool_size=1, max_overflow=0)

    async def sleep(seconds: float) -> None:
        return None

    try:
        await price_source.SharedBucket(one, sleep=sleep).take()
        async with one.connect() as conn:
            assert (await conn.exec_driver_sql("SHOW lock_timeout")).scalar_one() == "0"
    finally:
        await one.dispose()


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
