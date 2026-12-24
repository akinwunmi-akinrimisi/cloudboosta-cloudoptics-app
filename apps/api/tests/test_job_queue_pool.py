"""The job queue's connections (ADR-029 §7): the API opens it once, at start-up, with a small
pool and closes it at shutdown; every job it queues reuses that pool. A process that never
opened it (a script, a test) gets one small pool for the jobs it queues at the same moment, and
it is closed after the last of them. The worker's pool is sized to its concurrency."""

from __future__ import annotations

import asyncio
import contextlib
import secrets
import uuid
from collections.abc import AsyncIterator, Iterator
from typing import Any

import procrastinate
import pytest
from fastapi.testclient import TestClient
from procrastinate.exceptions import AppNotOpen

from cloudoptics import worker
from cloudoptics.platform import db, jobs
from cloudoptics.platform.settings import Settings, get_settings

CLIENT = ("127.0.0.1", 50000)


def pool_of(app: procrastinate.App) -> Any:
    connector = app.connector
    assert isinstance(connector, procrastinate.PsycopgConnector)
    return connector.pool  # AppNotOpen while closed


def is_open(app: procrastinate.App) -> bool:
    try:
        pool_of(app)
    except AppNotOpen:
        return False
    return True


@pytest.fixture
def opens(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[tuple[int, int]]]:
    """The (min_size, max_size) of every pool the job app opens (procrastinate's open_async)."""
    seen: list[tuple[int, int]] = []
    real = procrastinate.PsycopgConnector.open_async

    async def spy(self: procrastinate.PsycopgConnector, pool: Any = None) -> None:
        await real(self, pool)
        seen.append((self.pool.min_size, self.pool.max_size))

    monkeypatch.setattr(procrastinate.PsycopgConnector, "open_async", spy)
    yield seen


def sign_in(c: TestClient) -> tuple[str, dict[str, str]]:
    token = c.post(
        "/v1/dev/token",
        json={"email": f"user-{secrets.token_hex(3)}@example.com", "name": "T", "mfa": False},
    ).json()["accessToken"]
    headers = {"Authorization": f"Bearer {token}"}
    tenant = c.post("/v1/tenants", json={"name": "W", "countryCode": "KE"}, headers=headers)
    return tenant.json()["id"], headers


# --- (c) the API's lifespan ---------------------------------------------------------------


def test_3a_3_the_api_opens_the_job_queue_once_and_closes_it_at_shutdown(
    app, owner_sql, opens, monkeypatch
) -> None:  # type: ignore[no-untyped-def]
    from cloudoptics.main import create_app

    settings = get_settings()
    job_app = jobs.get_job_app()
    assert not is_open(job_app)
    monkeypatch.setattr(settings, "jobs_mode", "queue")
    # FastAPI docs: entering runs startup, leaving runs cleanup. The client address is an IP
    # (sign-in records it).
    with TestClient(create_app(), client=CLIENT) as c:
        assert opens == [(0, settings.jobs_pool_max_size)]
        pool = pool_of(job_app)
        tenant, headers = sign_in(c)
        cid = c.post(
            f"/v1/tenants/{tenant}/connections",
            json={"awsAccountId": f"{secrets.randbelow(10**12):012d}"},
            headers=headers,
        ).json()["connection"]["id"]
        for _ in range(3):
            r = c.post(f"/v1/tenants/{tenant}/connections/{cid}/validate", headers=headers)
            assert r.status_code == 202
        assert len(opens) == 1  # queued through the same pool, never a pool of its own
        assert pool_of(job_app) is pool
    assert not is_open(job_app)
    queued = owner_sql(
        "SELECT count(*) FROM procrastinate_jobs WHERE args->>'connection_id' = %s", cid
    )
    owner_sql("DELETE FROM procrastinate_jobs WHERE args->>'connection_id' = %s", cid)
    assert queued == [(1,)]


def test_3a_3_inline_jobs_open_no_job_queue(app, opens) -> None:  # type: ignore[no-untyped-def]
    from cloudoptics.main import create_app

    assert get_settings().jobs_mode == "inline"
    with TestClient(create_app(), client=CLIENT) as c:
        assert c.get("/healthz").status_code == 200
        assert not is_open(jobs.get_job_app())
    assert opens == []


async def test_3a_3_a_job_queued_while_the_queue_is_open_reuses_its_pool(
    app, owner_sql, opens
) -> None:  # type: ignore[no-untyped-def]
    job_app = jobs.get_job_app()
    lock = f"reuse:{uuid.uuid4()}"
    async with job_app.open_async():
        pool = pool_of(job_app)
        await jobs.defer_once(job_app, "platform:jobs.recover_stalled", lock, timestamp="0")
        assert pool_of(job_app) is pool
    assert len(opens) == 1
    assert owner_sql("SELECT count(*) FROM procrastinate_jobs WHERE queueing_lock = %s", lock) == [
        (1,)
    ]
    owner_sql("DELETE FROM procrastinate_jobs WHERE queueing_lock = %s", lock)


async def test_3a_3_a_script_queues_through_one_small_pool_closed_after_the_last_job(
    app, owner_sql, opens
) -> None:  # type: ignore[no-untyped-def]
    job_app = jobs.get_job_app()
    assert not is_open(job_app)
    small = (0, get_settings().jobs_pool_max_size)
    locks = [f"script:{uuid.uuid4()}" for _ in range(12)]
    await asyncio.gather(
        *(
            jobs.defer_once(job_app, "platform:jobs.recover_stalled", lock, timestamp="0")
            for lock in locks
        )
    )
    assert opens == [small]  # one small pool for the twelve, not one each
    assert not is_open(job_app)  # closed after the last one
    rows = owner_sql("SELECT count(*) FROM procrastinate_jobs WHERE queueing_lock = ANY(%s)", locks)
    owner_sql("DELETE FROM procrastinate_jobs WHERE queueing_lock = ANY(%s)", locks)
    assert rows == [(len(locks),)]
    # The next one, alone, opens a pool for itself again.
    lone = f"script:{uuid.uuid4()}"
    await jobs.defer_once(job_app, "platform:jobs.recover_stalled", lone, timestamp="0")
    assert opens == [small, small]
    assert not is_open(job_app)
    owner_sql("DELETE FROM procrastinate_jobs WHERE queueing_lock = %s", lone)


async def test_3a_3_a_full_job_pool_is_a_busy_error_not_a_database_error(
    app,
) -> None:  # type: ignore[no-untyped-def]
    """Every connection of the job pool stays taken past its timeout: the caller gets
    ``JobQueueBusyError`` (the API answers 503), not procrastinate's wrapped psycopg error."""
    settings = get_settings()
    connector = procrastinate.PsycopgConnector(
        conninfo=jobs._conninfo(settings.app_database_url), min_size=0, max_size=1, timeout=0.2
    )
    bare = procrastinate.App(connector=connector)

    @bare.task(name="budget.example", queue="connections")
    async def example() -> None:
        return None

    # The pool's only connection, held while the job is queued.
    async with bare.open_async(), connector.pool.connection(timeout=30):
        with pytest.raises(jobs.JobQueueBusyError):
            await jobs.defer_task(bare, example)


async def test_3a_3_a_pool_closed_under_the_app_is_not_open_and_is_replaced(app, owner_sql) -> None:  # type: ignore[no-untyped-def]
    """A pool someone closed without Procrastinate knowing still sits on the connector:
    it is not open, and the next job gets a new pool rather than ``PoolClosed``."""
    settings = get_settings()
    connector = procrastinate.PsycopgConnector(
        conninfo=jobs._conninfo(settings.app_database_url), min_size=0, max_size=1
    )
    bare = procrastinate.App(connector=connector)
    lock = f"closed-pool-{secrets.token_hex(4)}"
    task = bare.configure_task("platform:jobs.recover_stalled", queueing_lock=lock)

    await bare.open_async()
    closed = connector.pool
    await closed.close()
    assert jobs._is_open(bare) is False
    try:
        await jobs.defer_task(bare, task, timestamp="0")
        # Queued through a new pool, which the lease closed again after the job.
        assert not is_open(bare)
        queued = owner_sql("SELECT count(*) FROM procrastinate_jobs WHERE queueing_lock = %s", lock)
        assert queued == [(1,)]
    finally:
        owner_sql("DELETE FROM procrastinate_jobs WHERE queueing_lock = %s", lock)
        await bare.close_async()


# --- the worker ----------------------------------------------------------------------------


async def test_3a_3_the_worker_opens_a_pool_sized_to_its_concurrency(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    seen: dict[str, Any] = {}

    class FakeApp:
        @contextlib.contextmanager
        def replace_connector(self, connector: Any) -> Iterator[None]:
            seen["connector"] = connector
            yield

        @contextlib.asynccontextmanager
        async def open_async(self) -> AsyncIterator[None]:
            seen["opened_with"] = seen.get("connector")
            yield

        async def run_worker_async(self, **kwargs: Any) -> None:
            seen.update(kwargs)

    settings = Settings(worker_concurrency=4)
    monkeypatch.setattr(worker, "get_settings", lambda: settings)
    monkeypatch.setattr(jobs, "get_settings", lambda: settings)
    monkeypatch.setattr(worker, "get_job_app", lambda: FakeApp())
    await worker.main()
    connector = seen["opened_with"]
    assert isinstance(connector, procrastinate.PsycopgConnector)
    assert seen["concurrency"] == 4
    assert jobs.worker_pool_kwargs(settings)["max_size"] == 4


async def test_3a_3_the_worker_pool_really_holds_its_concurrency(app) -> None:  # type: ignore[no-untyped-def]
    settings = get_settings()
    connector = jobs.worker_connector()
    bare = procrastinate.App(connector=connector)
    async with bare.open_async():
        pool = connector.pool
        assert (pool.min_size, pool.max_size) == (1, settings.worker_concurrency)
        assert pool.timeout == jobs.WORKER_POOL_TIMEOUT_S
        assert pool.kwargs["connect_timeout"] == db.CONNECT_TIMEOUT_S


async def test_3a_3_every_pool_connects_with_jit_off_and_the_connect_timeout(app) -> None:  # type: ignore[no-untyped-def]
    """Both sets of options reach real connections, the engines' and the job queue's: PR
    #201's JIT off (ADR-028 §6.3) and the connect timeout (ADR-029 §4)."""
    from sqlalchemy import text

    want = {"connect_timeout": str(db.CONNECT_TIMEOUT_S), "options": "-c jit=off"}
    for engine in (db.get_engine(), db.get_side_engine(), db.get_probe_engine()):
        async with engine.connect() as conn:
            raw = await conn.get_raw_connection()
            assert raw.driver_connection is not None
            params = raw.driver_connection.info.get_parameters()
            assert {key: params.get(key) for key in want} == want
            assert (await conn.execute(text("SHOW jit"))).scalar() == "off"
    connector = jobs.worker_connector()
    async with (
        procrastinate.App(connector=connector).open_async(),
        connector.pool.connection() as pooled,
    ):
        params = pooled.info.get_parameters()
        assert {key: params.get(key) for key in want} == want
        assert await (await pooled.execute("SHOW jit")).fetchone() == ("off",)
