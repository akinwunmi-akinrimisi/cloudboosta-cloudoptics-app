"""Every request's save is committed (or has failed) before the response starts (COMMIT-ORDER).

``session_dependency`` used to commit in its exit code, which FastAPI's default ``"request"``
scope runs after the response has been sent: a save whose commit then failed (a deferred
constraint, a serialization failure, a connection lost at commit) had already been answered
2xx. Routes now take the session through ``db.transaction_dependency`` with
``scope="function"``, whose exit runs "after the path operation function ends, but before the
response is sent back to the client" (FastAPI, dependencies with yield, scope); the work queued
for after the commit (``db.after_commit``) still runs after the response, and only after a
commit that succeeded (ADR-029 §8).

The tests drive the app through ASGI themselves, so they can look at the database from outside
at the moment the response starts (``http.response.start``), and see an error the app raises
after it. The failures are real PostgreSQL failures at COMMIT: a unique constraint declared
``DEFERRABLE INITIALLY DEFERRED`` on a temporary table (SQLSTATE 23505), and a serializable
transaction that loses to a concurrent one (40001).
"""

from __future__ import annotations

import asyncio
import gzip
import logging
import secrets
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from datetime import date
from typing import Annotated, Any

import psycopg
import pytest
from fastapi import APIRouter, Depends, FastAPI
from fastapi.dependencies.models import _get_cache_key
from fastapi.exceptions import DependencyScopeError
from fastapi.responses import StreamingResponse
from fastapi.routing import APIRoute
from httpx import AsyncClient
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import AsyncSession
from test_anomalies import cost
from test_budgets import workspace
from test_exports import as_dicts, export
from test_outside_calls import NOTHING_HELD, database_now

from cloudoptics.identity import deps
from cloudoptics.identity.deps import Session
from cloudoptics.platform import db
from cloudoptics.platform.api import ApiModel
from cloudoptics.platform.settings import get_settings

Sql = Callable[..., list[tuple[Any, ...]]]

PREFIX = "/_commit_order"
SAVE = text("INSERT INTO rate_limit_counter (bucket, window_start, hits) VALUES (:b, now(), 1)")
READ = text("SELECT count(*) FROM rate_limit_counter WHERE bucket = :b")
SAVED = "SELECT bucket FROM rate_limit_counter WHERE bucket LIKE %s ORDER BY bucket"
FORGET = "DELETE FROM rate_limit_counter WHERE bucket LIKE %s"
# A check PostgreSQL runs at COMMIT ("DEFERRED constraints are not checked until transaction
# commit", PostgreSQL 16, SET CONSTRAINTS).
DEFERRED_CHECK = text(
    "CREATE TEMP TABLE commit_order_check (id int UNIQUE DEFERRABLE INITIALLY DEFERRED) "
    "ON COMMIT DROP"
)
BREAK_IT = text("INSERT INTO commit_order_check VALUES (1), (1)")
CHECK_NOW = text("SET CONSTRAINTS ALL IMMEDIATE")
SERIALIZABLE = text("SET TRANSACTION ISOLATION LEVEL SERIALIZABLE")

#: What happened, in order, for each request (keyed by its token): the routes, the session's
#: commit event, the after-commit work and the response's start all write here.
EVENTS: dict[str, list[str]] = {}
#: The after-commit work's view when it ran: connections the request pool had lent.
AFTER: dict[str, int] = {}
STATE: dict[str, str] = {}


def bucket(token: str, name: str) -> str:
    return f"commit-order:{token}:{name}"


def note(token: str, what: str) -> None:
    EVENTS.setdefault(token, []).append(what)


def queue_after(session: AsyncSession, token: str) -> None:
    """After-commit work that notes when it ran and what the request pool had lent then."""

    async def work(_: AsyncSession) -> None:
        note(token, "after_commit")
        AFTER[token] = db.get_engine().pool.checkedout()

    db.after_commit(session, work, ids=f"test {token}")


def on_commit(session: AsyncSession, token: str) -> None:
    event.listen(session.sync_session, "after_commit", lambda _: note(token, "committed"))


router = APIRouter(prefix=PREFIX)


@router.post("/saved/{token}")
async def saved(token: str, session: Session) -> dict[str, bool]:
    on_commit(session, token)
    await session.execute(SAVE, {"b": bucket(token, "saved")})
    queue_after(session, token)
    note(token, "returned")
    return {"ok": True}


@router.post("/fails")
async def fails(token: str, session: Session, in_handler: bool = False) -> dict[str, bool]:
    """A unique constraint broken, checked at COMMIT; or, ``in_handler``, the same failure
    raised inside the handler (main.py's path for database errors). One path for both, so a
    problem answer's ``instance`` is the same."""
    await session.execute(SAVE, {"b": bucket(token, "saved")})
    await session.execute(DEFERRED_CHECK)
    await session.execute(BREAK_IT)
    queue_after(session, token)
    if in_handler:
        await session.execute(CHECK_NOW)
    return {"ok": True}


@router.post("/released/{token}")
async def released(token: str, session: Session, fail: bool = False) -> dict[str, bool]:
    """``release`` and ``resume`` around an outside call (ADR-029 §8): two transactions."""
    await session.execute(SAVE, {"b": bucket(token, "first")})
    await db.release(session)
    note(token, "outside")
    await db.resume(session)
    await session.execute(SAVE, {"b": bucket(token, "second")})
    if fail:
        await session.execute(DEFERRED_CHECK)
        await session.execute(BREAK_IT)
    queue_after(session, token)
    return {"ok": True}


def concurrent_writer(token: str) -> None:
    """Another serializable transaction that reads what the request writes and writes what it
    read, and commits first: the request's COMMIT then fails with 40001 (PostgreSQL,
    "Serializable Isolation Level")."""
    with psycopg.connect(STATE["owner"]) as conn:
        conn.execute("SET TRANSACTION ISOLATION LEVEL SERIALIZABLE")
        conn.execute(
            "SELECT count(*) FROM rate_limit_counter WHERE bucket = %s", (bucket(token, "b"),)
        )
        conn.execute(
            "INSERT INTO rate_limit_counter (bucket, window_start, hits) VALUES (%s, now(), 1)",
            (bucket(token, "a"),),
        )
        conn.commit()


@router.post("/serialization/{token}")
async def serialization(token: str, session: Session) -> dict[str, bool]:
    await session.execute(SERIALIZABLE)
    await session.execute(READ, {"b": bucket(token, "a")})
    await session.execute(SAVE, {"b": bucket(token, "b")})
    await asyncio.to_thread(concurrent_writer, token)
    queue_after(session, token)
    return {"ok": True}


class Shown(ApiModel):
    name: str


class Recorder:
    """What a route returns: reading its attribute (serializing it) is noted."""

    def __init__(self, token: str) -> None:
        self.token = token

    @property
    def name(self) -> str:
        note(self.token, "serialized")
        return "kept"


@router.get("/returned/{token}", response_model=Shown)
async def returned(token: str, session: Session) -> Any:
    on_commit(session, token)
    await session.execute(READ, {"b": bucket(token, "none")})
    return Recorder(token)


@router.get("/streams-from-the-database/{token}")
async def streams_from_the_database(token: str, session: Session) -> StreamingResponse:
    """A body streamed after the commit that reads the database while it streams."""
    await session.execute(SAVE, {"b": bucket(token, "saved")})

    async def rows() -> AsyncIterator[bytes]:
        yield b"first line\n"
        try:
            found = (await session.execute(READ, {"b": bucket(token, "saved")})).scalar_one()
        except db.ConnectionReleasedError:
            note(token, "refused")
            raise
        yield f"{found} rows\n".encode()

    return StreamingResponse(rows(), media_type="text/plain")


@router.post("/bypass/{token}")
async def bypass(
    token: str, session: Annotated[AsyncSession, Depends(db.session_dependency)]
) -> dict[str, bool]:
    """The request's session without ``transaction_dependency``: nothing commits it before
    the response, and it is never committed after it."""
    await session.execute(SAVE, {"b": bucket(token, "saved")})
    queue_after(session, token)
    return {"ok": True}


@dataclass
class Answer:
    status: int = 0
    headers: dict[str, str] = field(default_factory=dict)
    body: bytes = b""
    raised: BaseException | None = field(default=None, repr=False)  # its text: not in logs
    at_start: dict[str, Any] = field(default_factory=dict)

    def json_ok(self) -> bool:
        return self.body == b'{"ok":true}'


async def call(
    app: Any,
    method: str,
    path: str,
    *,
    headers: dict[str, str] | None = None,
    at_start: Callable[[], dict[str, Any]] | None = None,
    token: str | None = None,
) -> Answer:
    """One request through the app's ASGI interface. ``at_start`` runs when the response
    starts (``http.response.start``), before any of it reaches the client; an exception the app
    raises (after the response started, or past every handler) is kept, not raised."""
    answer = Answer()
    sent = False
    finished = asyncio.Event()
    raw_path, _, query = path.partition("?")

    async def receive() -> dict[str, Any]:
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": b"", "more_body": False}
        await finished.wait()
        return {"type": "http.disconnect"}

    async def send(message: dict[str, Any]) -> None:
        if message["type"] == "http.response.start":
            if token is not None:
                note(token, "response_start")
            if at_start is not None:
                answer.at_start = at_start()
            answer.status = message["status"]
            answer.headers = {k.decode().lower(): v.decode() for k, v in message["headers"]}
        elif message["type"] == "http.response.body":
            answer.body += message.get("body", b"")
            if not message.get("more_body", False):
                finished.set()

    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": raw_path,
        "raw_path": raw_path.encode(),
        "query_string": query.encode(),
        "root_path": "",
        "headers": [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()],
        "client": ("127.0.0.1", 50000),
        "server": ("test", 80),
    }
    try:
        await app(scope, receive, send)
    except Exception as exc:  # the app's own error, after its response or past every handler
        answer.raised = exc
    finally:
        finished.set()
    return answer


@pytest.fixture(scope="module")
def probe_app(app, database) -> FastAPI:  # type: ignore[no-untyped-def]
    """A second app built like the real one (create_app: its handlers and middleware), with
    the routes above. The shared ``app`` keeps its own route table (other tests walk it)."""
    from cloudoptics.main import create_app

    STATE["owner"] = database["owner"].replace("postgresql+psycopg://", "postgresql://")
    probe = create_app()
    probe.include_router(router)
    return probe


@pytest.fixture
def token(owner_sql: Sql) -> Any:
    value = secrets.token_hex(6)
    yield value
    owner_sql(FORGET, f"commit-order:{value}:%")
    EVENTS.pop(value, None)
    AFTER.pop(value, None)


@pytest.fixture
def sqlstates(app) -> Any:  # type: ignore[no-untyped-def]
    """The SQLSTATE of each database error the request pool's connections raise, with the
    statement it came from ("COMMIT" for the commit itself), by SQLAlchemy's ``handle_error``
    event (which also wraps a failed commit)."""
    seen: list[tuple[str, str]] = []

    def record(context: Any) -> None:
        state = getattr(context.original_exception, "sqlstate", None)
        seen.append((str(state), context.statement or "COMMIT"))

    engine = db.get_engine().sync_engine
    event.listen(engine, "handle_error", record)
    yield seen
    event.remove(engine, "handle_error", record)


def saved_names(owner_sql: Sql, token: str) -> list[str]:
    return [str(r[0]).rsplit(":", 1)[1] for r in owner_sql(SAVED, f"commit-order:{token}:%")]


def at_start_view(owner_sql: Sql, token: str) -> Callable[[], dict[str, Any]]:
    """At the response's start, from outside the app: what is committed, and what the app
    still holds (request connections lent, app-role transactions open, advisory locks)."""
    return lambda: {"saved": saved_names(owner_sql, token), **database_now(owner_sql)}


# --- the commit happens before the response -------------------------------------------------


async def test_commit_order_a_save_is_committed_before_the_response_starts(
    probe_app: FastAPI, owner_sql: Sql, token: str
) -> None:
    """When the response starts, the row is already committed (another connection reads it)
    and the request holds nothing: no connection lent, no transaction open. The work queued
    for after the commit runs after the response started, with no connection held."""
    r = await call(
        probe_app, "POST", f"{PREFIX}/saved/{token}", at_start=at_start_view(owner_sql, token),
        token=token,
    )  # fmt: skip
    assert r.raised is None and r.status == 200 and r.json_ok(), (r.status, r.body)
    assert r.at_start == {"saved": ["saved"], **NOTHING_HELD}
    assert EVENTS[token] == ["returned", "committed", "response_start", "after_commit"]
    assert AFTER[token] == 0


async def test_commit_order_a_failed_commit_answers_500_never_2xx(
    probe_app: FastAPI, owner_sql: Sql, token: str, sqlstates: list[tuple[str, str]]
) -> None:
    """A unique constraint checked at COMMIT (``DEFERRABLE INITIALLY DEFERRED``) fails: the
    answer is a 500, never the route's 200, nothing the request wrote is kept, and the work
    it queued for after its commit never runs."""
    r = await call(probe_app, "POST", f"{PREFIX}/fails?token={token}", token=token)
    assert r.status == 500, (r.status, r.body)
    assert not r.json_ok()
    assert sqlstates == [("23505", "COMMIT")]
    assert saved_names(owner_sql, token) == []
    assert EVENTS[token] == ["response_start"]  # no after_commit
    assert token not in AFTER


async def test_commit_order_a_failed_commit_takes_the_path_of_every_database_error(
    probe_app: FastAPI, owner_sql: Sql
) -> None:
    """The commit's error reaches main.py exactly as the same error raised inside the handler
    does: the same status, content type and body (the generic 500; main.py's database error
    handler and its headers, when it has one, apply to both alike)."""
    at_commit, in_handler = secrets.token_hex(6), secrets.token_hex(6)
    try:
        late = await call(probe_app, "POST", f"{PREFIX}/fails?token={at_commit}")
        early = await call(probe_app, "POST", f"{PREFIX}/fails?token={in_handler}&in_handler=1")
    finally:
        for t in (at_commit, in_handler):
            owner_sql(FORGET, f"commit-order:{t}:%")
            EVENTS.pop(t, None)
    assert early.status == 500
    assert (late.status, late.headers.get("content-type"), late.body) == (
        early.status,
        early.headers.get("content-type"),
        early.body,
    )
    assert type(late.raised) is type(early.raised)
    assert late.headers.keys() == early.headers.keys()


async def test_commit_order_a_serialization_failure_at_commit_is_a_500_without_retry_after(
    probe_app: FastAPI, owner_sql: Sql, token: str, sqlstates: list[tuple[str, str]]
) -> None:
    """SQLSTATE 40001 at COMMIT (a serializable transaction that lost to a concurrent one) is
    answered like any other database error: 500, no ``Retry-After``, nothing kept, no
    after-commit work. Not the 503 "busy": the pool is not full, and a request that released
    its connection may already have made its outside call, so a retry is not offered."""
    r = await call(probe_app, "POST", f"{PREFIX}/serialization/{token}", token=token)
    assert r.status == 500, (r.status, r.body)
    assert "retry-after" not in r.headers
    assert sqlstates == [("40001", "COMMIT")]
    assert saved_names(owner_sql, token) == ["a"]  # the concurrent writer's row only
    assert EVENTS[token] == ["response_start"]


# --- release and resume: both transactions commit before the response -------------------------


async def test_commit_order_release_and_resume_commit_both_transactions_before_the_response(
    probe_app: FastAPI, owner_sql: Sql, token: str
) -> None:
    r = await call(
        probe_app, "POST", f"{PREFIX}/released/{token}", at_start=at_start_view(owner_sql, token),
        token=token,
    )  # fmt: skip
    assert r.raised is None and r.status == 200 and r.json_ok(), (r.status, r.body)
    assert r.at_start == {"saved": ["first", "second"], **NOTHING_HELD}
    assert EVENTS[token] == ["outside", "response_start", "after_commit"]
    assert AFTER[token] == 0


async def test_commit_order_a_second_transaction_that_fails_at_commit_answers_500(
    probe_app: FastAPI, owner_sql: Sql, token: str
) -> None:
    """The first transaction was committed at ``release`` and stays; the second fails at its
    commit: 500, its row is not kept, no after-commit work."""
    r = await call(probe_app, "POST", f"{PREFIX}/released/{token}?fail=true", token=token)
    assert r.status == 500, (r.status, r.body)
    assert saved_names(owner_sql, token) == ["first"]
    assert EVENTS[token] == ["outside", "response_start"]


# --- what an endpoint returns is serialized before the commit ----------------------------------


async def test_commit_order_returned_objects_are_serialized_before_the_commit(
    probe_app: FastAPI, token: str
) -> None:
    """The answer is built (its attributes read) before the commit, and the session keeps
    loaded objects as they were at commit (``expire_on_commit=False``), so nothing the answer
    reads is expired or lazy-loaded after the commit (no ORM-mapped classes exist today)."""
    assert db.get_sessionmaker().kw["expire_on_commit"] is False
    r = await call(probe_app, "GET", f"{PREFIX}/returned/{token}", token=token)
    assert r.raised is None and r.status == 200 and r.body == b'{"name":"kept"}', r.body
    assert EVENTS[token] == ["serialized", "committed", "response_start"]


async def test_commit_order_a_stream_that_reads_after_the_commit_is_refused_not_empty(
    probe_app: FastAPI, owner_sql: Sql, token: str
) -> None:
    """A response body streamed after the commit that reads the database finds the session
    refusing (``release``): with its tenant context gone with the transaction, the read would
    otherwise see no rows under RLS and send an empty answer as if it were the whole one. The
    request's save is committed either way."""
    r = await call(probe_app, "GET", f"{PREFIX}/streams-from-the-database/{token}", token=token)
    assert r.status == 200
    assert r.raised is not None  # the response is cut off, not completed
    assert EVENTS[token] == ["response_start", "refused"]
    assert r.body == b"first line\n"
    assert saved_names(owner_sql, token) == ["saved"]


# --- the request scope never commits after the response ---------------------------------------


async def test_commit_order_a_session_nothing_committed_is_rolled_back_after_the_response(
    probe_app: FastAPI, owner_sql: Sql, token: str, caplog: pytest.LogCaptureFixture
) -> None:
    """A route that took ``session_dependency`` directly has no commit before its response;
    after the response its transaction is rolled back (never committed: the person has been
    answered), the after-commit work is dropped, and the error names the route's template."""
    caplog.set_level(logging.ERROR, logger="cloudoptics.platform.db")
    r = await call(probe_app, "POST", f"{PREFIX}/bypass/{token}", token=token)
    assert r.status == 200
    assert saved_names(owner_sql, token) == []
    assert EVENTS[token] == ["response_start"]
    [said] = [x.getMessage() for x in caplog.records if "not committed" in x.getMessage()]
    assert said.endswith(f"POST {PREFIX}/bypass/{{token}} rolled back"), said


async def after_the_response(session: Session) -> Any:
    """A ``"request"``-scoped dependency with ``yield`` (the default) over the session."""
    yield session


AFTER_THE_RESPONSE = Depends(after_the_response)


def walk(node: Any) -> Any:
    """Each dependency FastAPI solves for a route, with the one that declared it."""
    for sub in node.dependencies:
        yield sub, node
        yield from walk(sub)


def api_routes(app: FastAPI) -> list[APIRoute]:
    from test_connection_budget import _api_routes

    return list(_api_routes(app.routes))


def test_commit_order_every_route_commits_before_its_response(app: FastAPI) -> None:
    """Every route that takes the request's session takes it through
    ``transaction_dependency`` with ``scope="function"`` (commit before the response), never
    ``session_dependency`` alone; each is solved with one cache key, so the route, the access
    checks and the signed-in user share one session."""
    routes = api_routes(app)
    assert len(routes) > 100
    with_session = 0
    for route in routes:
        keys: dict[Any, set[Any]] = {db.session_dependency: set(), db.transaction_dependency: set()}
        for sub, parent in walk(route.dependant):
            if sub.call is db.transaction_dependency:
                assert sub.scope == "function", route.path
                keys[sub.call].add(_get_cache_key(dependant=sub))
            if sub.call is db.session_dependency:
                assert parent.call is db.transaction_dependency, route.path
                keys[sub.call].add(_get_cache_key(dependant=sub))
        assert all(len(k) <= 1 for k in keys.values()), route.path
        with_session += bool(keys[db.session_dependency])
    assert with_session > 100


def test_commit_order_fastapi_refuses_a_request_scoped_dependency_on_the_session() -> None:
    """The scope rule the design relies on (FastAPI 0.169.1, and 0.168.1): a ``"request"``-scoped
    dependency with ``yield`` cannot depend directly on a ``"function"``-scoped one. FastAPI
    checks direct parameters only; a holder reaching the session through a plain dependency
    finds it released after the response, and ``release()`` refuses its query."""

    probe = FastAPI()
    with pytest.raises(DependencyScopeError, match="cannot depend on dependencies with scope"):

        @probe.get("/x")
        async def x(_: Any = AFTER_THE_RESPONSE) -> None:
            return None


async def test_commit_order_one_session_per_request(
    client: AsyncClient, login, owner_sql: Sql, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The signed-in user, the workspace access check, the staff check and the route all get
    the same session: one is opened per request."""
    tenant, admin, _ = await workspace(client, login, owner_sql)
    settings = get_settings()
    staff_email = f"staff-{secrets.token_hex(3)}@cloudoptics.example"
    monkeypatch.setattr(settings, "platform_admin_emails", staff_email)
    staff = await login(staff_email, mfa=True)
    real = db.get_sessionmaker()
    opened: list[AsyncSession] = []

    def counting() -> Any:
        def make() -> AsyncSession:
            opened.append(real())
            return opened[-1]

        return make

    monkeypatch.setattr(db, "get_sessionmaker", counting)
    for path, headers in (
        ("/v1/me", admin),
        (f"/v1/tenants/{tenant['id']}/exports", admin),
        ("/v1/admin/support-access", staff),
    ):
        opened.clear()
        r = await client.get(path, headers=headers)
        assert r.status_code == 200, (path, r.text)
        assert len(opened) == 1, path
    assert deps.Session.__metadata__[0].dependency is db.transaction_dependency


# --- the streamed export still sends its rows ------------------------------------------------


async def test_commit_order_a_streamed_export_sends_its_rows_after_the_commit(
    app: FastAPI, client: AsyncClient, login, owner_sql: Sql
) -> None:
    """The one streaming route (an export's download without gzip, ``StreamingResponse``)
    streams bytes it read before the commit: every row arrives, the same as the stored gzip
    file's, and while the stream is sent the request holds no connection and no transaction
    (a stream that read the database after the commit would find its session refusing)."""
    tenant, admin, connection = await workspace(client, login, owner_sql)
    sep = date(2026, 9, 1)
    for day in range(3):
        cost(owner_sql, tenant, connection, sep.replace(day=day + 1), 10 + day)
    done = await export(
        client, tenant["id"], admin, kind="costs", start="2026-09-01", end="2026-09-30",
        granularity="day", groupBy=[],
    )  # fmt: skip
    url = done["downloadUrl"]
    streamed = await call(
        app, "GET", url, headers={**admin, "accept-encoding": "identity"},
        at_start=lambda: database_now(owner_sql),
    )  # fmt: skip
    assert streamed.raised is None and streamed.status == 200, streamed.body
    assert "content-encoding" not in streamed.headers
    assert streamed.at_start == NOTHING_HELD
    stored = await call(app, "GET", url, headers={**admin, "accept-encoding": "gzip"})
    assert stored.headers["content-encoding"] == "gzip"
    assert streamed.body == gzip.decompress(stored.body)
    rows = as_dicts(streamed.body.decode("utf-8"))
    assert [(r["period_start"], r["amortised_cost_usd"]) for r in rows] == [
        ("2026-09-01", "10.00"),
        ("2026-09-02", "11.00"),
        ("2026-09-03", "12.00"),
    ]
