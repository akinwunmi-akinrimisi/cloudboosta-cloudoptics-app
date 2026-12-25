import asyncio
import logging
import re
import secrets
import time
from collections.abc import AsyncIterator
from typing import Any

import psycopg
import pytest
from httpx import ASGITransport, AsyncClient
from psycopg import sql
from sqlalchemy.ext.asyncio import AsyncConnection, async_sessionmaker, create_async_engine

from cloudoptics import main
from cloudoptics.main import PROBLEM_JSON, create_app
from cloudoptics.platform import db


def client() -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=create_app()), base_url="http://test")


@pytest.fixture
def every_readyz_checks(monkeypatch: pytest.MonkeyPatch) -> None:
    """No reused answer: each /readyz call queries (for tests about what one check sees)."""
    monkeypatch.setattr(main, "READY_CACHE_S", 0.0)


async def test_healthz() -> None:
    async with client() as c:
        response = await c.get("/healthz")
    assert response.status_code == 200
    assert response.json()["status"] == "ok"


@pytest.mark.parametrize(
    ("stamp", "shown"),
    [
        ("A" * 40, "a" * 40),  # the commit container.yml built from (ADR-036)
        ("", None),  # a local build
        ("main", None),
        ("a" * 39, None),
        ("a" * 40 + "\nx", None),
    ],
)
async def test_healthz_reports_the_commit_the_image_was_built_from(
    monkeypatch: pytest.MonkeyPatch, stamp: str, shown: str | None
) -> None:
    from cloudoptics.platform.settings import get_settings

    monkeypatch.setenv("CLOUDOPTICS_BUILD_SHA", stamp)
    get_settings.cache_clear()
    try:
        async with client() as c:
            response = await c.get("/healthz")
    finally:
        get_settings.cache_clear()
    assert response.json()["build"] == shown


async def test_readyz_checks_the_database(app) -> None:  # type: ignore[no-untyped-def]
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        response = await c.get("/readyz")
    assert response.status_code == 200
    assert response.json()["status"] == "ready"


async def test_readyz_reports_an_unreachable_database(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    dead = create_async_engine(
        "postgresql+psycopg://nobody@127.0.0.1:1/none", **db.pool_settings("probe")
    )
    monkeypatch.setattr(main, "get_probe_engine", lambda: dead)
    async with client() as c:
        response = await c.get("/readyz")
    assert response.status_code == 503
    assert response.json()["title"] == "Database unavailable"


async def test_unknown_route_returns_problem_json() -> None:
    async with client() as c:
        response = await c.get("/does-not-exist")
    assert response.status_code == 404
    assert response.headers["content-type"].startswith(PROBLEM_JSON)
    body = response.json()
    assert body["status"] == 404
    assert body["instance"] == "/does-not-exist"


# --- /readyz and a busy pool (ADR-029 §5) --------------------------------------------------


async def _hold(engine_count: int) -> list[AsyncConnection]:
    """Check out ``engine_count`` connections of the main pool (as busy requests would)."""
    held = []
    for _ in range(engine_count):
        conn = await db.get_engine().connect()
        held.append(conn)
    return held


@pytest.mark.timing
async def test_3a_3_readyz_stays_ready_while_every_request_connection_is_busy(
    app, every_readyz_checks
) -> None:  # type: ignore[no-untyped-def]
    """A full request pool is load, not an outage: /readyz answers from its own connection,
    so App Platform keeps sending traffic (a failing readiness check stops it)."""
    from cloudoptics.platform.settings import get_settings

    settings = get_settings()
    held = await _hold(settings.db_pool_size + settings.db_max_overflow)
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
            started = time.monotonic()
            response = await c.get("/readyz")
            elapsed = time.monotonic() - started
    finally:
        for conn in held:
            await conn.close()
    assert response.status_code == 200, response.text
    assert elapsed < settings.readyz_timeout_s


@pytest.fixture
async def black_hole() -> AsyncIterator[str]:
    """A server that accepts connections and never answers (a database that hangs)."""
    clients: list[asyncio.StreamWriter] = []

    async def accept(_: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        clients.append(writer)

    server = await asyncio.start_server(accept, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    yield f"postgresql+psycopg://nobody:x@127.0.0.1:{port}/none?sslmode=disable"
    for writer in clients:
        writer.close()
    server.close()
    await server.wait_closed()


@pytest.mark.timing
async def test_3a_3_readyz_answers_503_within_its_timeout_when_the_database_hangs(
    monkeypatch, black_hole, every_readyz_checks
) -> None:  # type: ignore[no-untyped-def]
    from cloudoptics.platform.settings import get_settings

    settings = get_settings()
    monkeypatch.setattr(settings, "readyz_timeout_s", 0.3)
    hung = create_async_engine(black_hole, pool_pre_ping=True, **db.pool_settings("probe"))
    monkeypatch.setattr(main, "get_probe_engine", lambda: hung)
    async with client() as c:
        started = time.monotonic()
        response = await asyncio.wait_for(c.get("/readyz"), timeout=10)
        elapsed = time.monotonic() - started
        assert response.status_code == 503
        assert response.headers["content-type"].startswith(PROBLEM_JSON)
        assert response.json()["title"] == "Database unavailable"
        assert elapsed < 2
        # The probe's only slot was given back: the next check is not stuck behind the first.
        assert hung.pool.checkedout() == 0
        again = await asyncio.wait_for(c.get("/readyz"), timeout=10)
        assert again.status_code == 503
    await hung.dispose()


async def test_3a_3_a_full_request_pool_answers_503_busy_with_retry_after(
    app, login, monkeypatch
) -> None:  # type: ignore[no-untyped-def]
    """When every request connection stays taken past ``db_pool_timeout`` the person gets a
    503 problem saying to try again shortly (the web app retries a read once), never a 500
    or a stack trace."""
    from cloudoptics.platform.settings import get_settings

    settings = get_settings()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        headers = await login()
        monkeypatch.setattr(settings, "db_pool_timeout", 0.2)
        for cached in (db.get_engine, db.get_sessionmaker):
            cached.cache_clear()
        try:
            held = await _hold(settings.db_pool_size + settings.db_max_overflow)
            try:
                response = await c.get("/v1/me", headers=headers)
            finally:
                for conn in held:
                    await conn.close()
            after = await c.get("/v1/me", headers=headers)
        finally:
            await db.get_engine().dispose()
            for cached in (db.get_engine, db.get_sessionmaker):
                cached.cache_clear()
    assert response.status_code == 503
    assert response.headers["content-type"].startswith(PROBLEM_JSON)
    assert response.headers["retry-after"] == "5"
    body = response.json()
    assert body["code"] == "busy"
    assert body["title"] == "The service is busy. Try again in a few seconds."
    assert "Traceback" not in response.text and "QueuePool" not in response.text
    assert after.status_code == 200  # a moment later it serves again


async def test_3a_3_a_full_job_queue_answers_503_busy(app, login, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    from test_connections import workspace

    from cloudoptics.connectors import routes
    from cloudoptics.platform.jobs import JobQueueBusyError

    async def busy(*args: object, **kwargs: object) -> bool:
        raise JobQueueBusyError

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        tenant, headers = await workspace(c, login)
        cid = (
            await c.post(
                f"/v1/tenants/{tenant}/connections",
                json={"awsAccountId": "313131313131"},
                headers=headers,
            )
        ).json()["connection"]["id"]
        monkeypatch.setattr(routes, "start_validation", busy)
        response = await c.post(f"/v1/tenants/{tenant}/connections/{cid}/validate", headers=headers)
    assert response.status_code == 503
    assert response.json()["code"] == "busy"
    assert response.headers["retry-after"] == "5"


# --- /readyz under a flood (ADR-029 §5) ----------------------------------------------------


# A wall-clock bound held by the app: the 50 calls must all land inside READY_CACHE_S (0.5 s)
# and readyz's own 1.5 s check (it answered 503 on a slow machine in a shard, CI-SPEED).
@pytest.mark.timing
async def test_3a_3_a_flood_of_readyz_calls_runs_one_query_a_second(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """/api/readyz is public: 50 calls at once run one check, and its answer serves them all
    for ``READY_CACHE_S``, so a flood cannot crowd out App Platform's own check."""
    real = db.get_probe_engine()
    checks = 0

    class Counting:
        def connect(self) -> Any:
            nonlocal checks
            checks += 1
            return real.connect()

    monkeypatch.setattr(main, "get_probe_engine", Counting)
    monkeypatch.setattr(main, "READY_CACHE_S", 0.5)
    async with client() as c:
        first = await asyncio.gather(*(c.get("/readyz") for _ in range(50)))
        assert {r.status_code for r in first} == {200}
        assert checks == 1
        await asyncio.sleep(0.6)  # the answer is old now: the next call checks again
        assert (await c.get("/readyz")).status_code == 200
        assert checks == 2


# --- the wait for a connection is visible (ADR-029 §9) -------------------------------------

DB_WAIT = re.compile(r"^db-wait;dur=(\d+\.\d)$")


async def test_3a_3_every_request_says_how_long_it_waited_for_its_connection(
    app, login, caplog
) -> None:  # type: ignore[no-untyped-def]
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        headers = await login()
        with caplog.at_level(logging.WARNING, logger="cloudoptics.platform.db"):
            response = await c.get("/v1/me", headers=headers)
        healthz = await c.get("/healthz")
    assert response.status_code == 200
    match = DB_WAIT.match(response.headers["server-timing"])
    assert match is not None, response.headers["server-timing"]
    assert float(match.group(1)) < 250
    assert not [r for r in caplog.records if r.getMessage().startswith("db wait")]
    assert "server-timing" not in healthz.headers  # no connection, no timing


async def test_3a_3_a_long_wait_for_a_connection_is_timed_and_logged_with_the_route(
    app, login, caplog
) -> None:  # type: ignore[no-untyped-def]
    """Every request connection taken for 0.4 s: the next request waits for one, says so in
    Server-Timing and leaves a warning naming its route (not a 503: the pool's timeout is
    5 s)."""
    from cloudoptics.platform.settings import get_settings

    settings = get_settings()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        headers = await login()
        held = await _hold(settings.db_pool_size + settings.db_max_overflow)

        async def release() -> None:
            await asyncio.sleep(0.4)
            for conn in held:
                await conn.close()

        with caplog.at_level(logging.WARNING, logger="cloudoptics.platform.db"):
            response, _ = await asyncio.gather(c.get("/v1/me", headers=headers), release())
    assert response.status_code == 200
    match = DB_WAIT.match(response.headers["server-timing"])
    assert match is not None and float(match.group(1)) >= 300, response.headers["server-timing"]
    waits = [r.getMessage() for r in caplog.records if r.getMessage().startswith("db wait")]
    assert len(waits) == 1 and waits[0].endswith("ms on GET /v1/me"), waits


# --- PostgreSQL out of connections is "busy" too (ADR-029 §4) -------------------------------


@pytest.fixture
def refused_role(database: dict[str, str]) -> Any:
    """A role PostgreSQL refuses for "too many connections" (SQLSTATE 53300): its limit is 0."""
    from conftest import ADMIN_URL, _with_db

    role, password = f"conn_limit_{secrets.token_hex(4)}", secrets.token_hex(12)
    with psycopg.connect(_with_db(ADMIN_URL, database["name"]), autocommit=True) as admin:
        admin.execute(
            sql.SQL("CREATE ROLE {} LOGIN PASSWORD {} CONNECTION LIMIT 0").format(
                sql.Identifier(role), sql.Literal(password)
            )
        )
    host = database["app"].split("@", 1)[1]
    yield f"postgresql+psycopg://{role}:{password}@{host}"
    with psycopg.connect(_with_db(ADMIN_URL, database["name"]), autocommit=True) as admin:
        admin.execute(sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(role)))


async def test_3a_3_postgresql_out_of_connections_answers_503_busy_not_500(
    app, login, monkeypatch, refused_role
) -> None:  # type: ignore[no-untyped-def]
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        headers = await login()
        refused = create_async_engine(refused_role, **db.pool_settings("main"))
        monkeypatch.setattr(
            db, "get_sessionmaker", lambda: async_sessionmaker(refused, expire_on_commit=False)
        )
        try:
            response = await c.get("/v1/me", headers=headers)
        finally:
            await refused.dispose()
    assert response.status_code == 503, response.text
    assert response.json()["code"] == "busy"
    assert response.headers["retry-after"] == "5"
    assert "too many" not in response.text  # the cause stays in the server's log


async def test_3a_3_other_database_errors_stay_500(app, login, monkeypatch, database) -> None:  # type: ignore[no-untyped-def]
    # A database that does not exist (3D000): refused under any auth method, CI's trust too.
    wrong = database["app"].rsplit("/", 1)[0] + f"/no_such_db_{secrets.token_hex(4)}"
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        headers = await login()
        refused = create_async_engine(wrong, **db.pool_settings("main"))
        monkeypatch.setattr(
            db, "get_sessionmaker", lambda: async_sessionmaker(refused, expire_on_commit=False)
        )
        try:
            response = await c.get("/v1/me", headers=headers)
        finally:
            await refused.dispose()
    assert response.status_code == 500


def test_3a_3_too_many_connections_is_read_from_the_sqlstate_or_the_message() -> None:
    class RefusedError(Exception):
        sqlstate = "53300"

    class WrappedError(Exception):
        orig = Exception("connection failed: FATAL:  sorry, too many clients already")

    assert db.too_many_connections(RefusedError())
    assert db.too_many_connections(WrappedError())
    assert db.too_many_connections(Exception("remaining connection slots are reserved for x"))
    assert not db.too_many_connections(Exception("password authentication failed"))


# --- shutdown closes every connection (ADR-029 §7) -----------------------------------------


async def test_3a_3_shutdown_closes_the_engines(app) -> None:  # type: ignore[no-untyped-def]
    held = await db.get_engine().connect()
    await held.close()  # one connection now kept in the pool
    assert db.get_engine().pool.checkedin() >= 1
    async with app.router.lifespan_context(app):
        pass
    assert db.get_engine().pool.checkedin() == 0
