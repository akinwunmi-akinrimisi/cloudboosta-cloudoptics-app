"""Database access with tenant isolation by PostgreSQL row-level security.

Every request runs in one transaction. ``scope`` sets ``app.user_id`` and ``app.tenant_id``
with ``set_config(..., is_local => true)``, so they vanish at commit and cannot leak to the
next request that reuses the pooled connection. Policies read them through
``app_current_user()`` / ``app_current_tenant()`` (migration 0001).

A request that must call another service (AWS, Postmark) commits first and gives its connection
back (``release``), makes the call, then records the outcome in a second transaction
(``resume``) with the same context (ADR-029 §8).
"""

from __future__ import annotations

import logging
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from functools import lru_cache
from typing import Annotated, Any, Literal, NoReturn, cast

from fastapi import Depends, Request
from sqlalchemy import event, text
from sqlalchemy.exc import DisconnectionError, OperationalError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from cloudoptics.platform.settings import Settings, get_settings

Pool = Literal["main", "side", "probe"]

#: libpq ``connect_timeout`` for every connection the app opens (ADR-029 §4): a dead network
#: fails a new connection after this many seconds instead of hanging past the pool's timeout
#: (libpq treats less than 2 as 2).
CONNECT_TIMEOUT_S = 3
#: A request that waited longer than this for its first connection is logged (ADR-029 §9).
DB_WAIT_WARN_MS = 250.0
#: PostgreSQL's "too many connections" (SQLSTATE 53300). A refused connection carries no
#: SQLSTATE in psycopg (no result to read it from), so the server's messages are matched too.
TOO_MANY_CONNECTIONS = "53300"
_TOO_MANY_MESSAGES = (
    "sorry, too many clients already",
    "remaining connection slots are reserved",
    "too many connections for role",
    "too many connections for database",
)

#: Every setting the row-level security policies read (migrations ``current_setting('app.…')``).
#: A pooled connection that still carries one of them is never used for a second transaction.
CONTEXT_SETTINGS = (
    "app.user_id",
    "app.tenant_id",
    "app.scheduler",
    "app.analytics_read",
    "app.deploy_review",
    "app.support_console",
)
#: ``session.info`` keys: the request a session serves, the context ``scope`` last set, and
#: the support read-only mark (``support.make_read_only``), so ``resume`` restores them.
REQUEST_KEY = "cloudoptics.request"
SCOPE_KEY = "cloudoptics.scope"
READ_ONLY_KEY = "cloudoptics.read_only"
#: ``session.info`` key: the engine a released session gives back to at ``resume``.
_BIND_KEY = "cloudoptics.bind"
#: ``session.info`` key: ``transaction_dependency`` committed the request before its response.
_COMMITTED_KEY = "cloudoptics.committed"
#: The context settings still set on a connection (their names), at most all of them. Run on
#: the pool's adapted DBAPI cursor (psycopg's ``%s`` placeholders), a constant statement.
_CONTEXT_LEFT = (
    "SELECT n FROM unnest(%s::text[]) AS n WHERE coalesce(current_setting(n, true), '') <> ''"
)

log = logging.getLogger(__name__)


class ConnectionReleasedError(RuntimeError):
    """The session was used after ``release`` and before ``resume``: it has no tenant context
    then, so the work would see nothing (or write nothing); refused instead."""


class _Released:
    """A released session's bind until ``resume``. SQLAlchemy takes every connection for a
    session from its bind (``Session.get_bind``, then ``connect()``), so each attempt is
    refused before a connection is taken; a refusal caught and ignored leaves nothing open,
    and the next attempt is refused again."""

    def connect(self) -> NoReturn:
        raise ConnectionReleasedError("the session was used between release() and resume()")


_RELEASED = _Released()


def pool_settings(pool: Pool, settings: Settings | None = None) -> dict[str, Any]:
    """The SQLAlchemy pool of each engine (ADR-029): it opens at most ``pool_size`` +
    ``max_overflow`` connections, and a caller waits ``pool_timeout`` seconds for one."""
    s = settings or get_settings()
    if pool == "main":
        return {
            "pool_size": s.db_pool_size,
            "max_overflow": s.db_max_overflow,
            "pool_timeout": s.db_pool_timeout,
        }
    if pool == "side":
        return {
            "pool_size": s.db_side_pool_size,
            "max_overflow": s.db_side_max_overflow,
            "pool_timeout": s.db_side_pool_timeout,
        }
    return {"pool_size": 1, "max_overflow": 0, "pool_timeout": s.readyz_timeout_s}


def _connect_args() -> dict[str, Any]:
    """What every connection of the app passes to psycopg, the engines' and the job queue's
    (platform/jobs.py): session settings sent when it opens (libpq ``options``: JIT off unless
    ``db_jit`` turns it on, settings, ADR-028 §6.3) and libpq's ``connect_timeout`` (ADR-029
    §4)."""
    args: dict[str, Any] = {"connect_timeout": CONNECT_TIMEOUT_S}
    if not get_settings().db_jit:
        args["options"] = "-c jit=off"
    return args


def _engine(pool: Pool) -> AsyncEngine:
    """Every engine of the app is built here, as the app's runtime role (one place for the
    connection arguments), each checking every checkout for a leftover context. Bound
    parameters never appear in its errors or logs (``hide_parameters``)."""
    engine = create_async_engine(
        get_settings().app_database_url,
        pool_pre_ping=True,
        hide_parameters=True,
        connect_args=_connect_args(),
        **pool_settings(pool),
    )
    event.listen(engine.sync_engine, "checkout", _refuse_leftover_context)
    return engine


def _refuse_leftover_context(dbapi_connection: Any, _record: Any, _proxy: Any) -> None:
    """Every checkout from every app pool, a request's first transaction and its second alike
    (ADR-029 §8): a connection still carrying one of the settings the RLS policies read (a
    session-level ``set_config``, which no code makes) carries someone else's context. It is
    never handed out: SQLAlchemy disposes of it and takes a fresh one ("If you raise a
    DisconnectionError, the current connection will be disposed and a fresh connection
    retrieved", PoolEvents.checkout). Logged at ERROR with the settings' names, never their
    values, so it can drive an alert. The pool's adapted DBAPI cursor runs the check in
    sync style (SQLAlchemy asyncio, "Using events with the asyncio extension"), with
    autocommit on and then put back, as SQLAlchemy's own pre-ping does (``do_ping``): the
    connection is lent with no transaction open, so its borrower can still set autocommit or
    an isolation level, which psycopg refuses inside a transaction. Switching autocommit
    sends nothing to the server (psycopg)."""
    before = dbapi_connection.autocommit
    if not before:
        dbapi_connection.autocommit = True
    cursor = dbapi_connection.cursor()
    try:
        cursor.execute(_CONTEXT_LEFT, (list(CONTEXT_SETTINGS),))
        left = [str(row[0]) for row in cursor.fetchall()]
    finally:
        cursor.close()
        if not before and not dbapi_connection.closed:
            dbapi_connection.autocommit = before
    if left:
        log.error("a pooled connection still carried context settings: %s", ", ".join(left))
        raise DisconnectionError("a pooled connection still carries a context setting")


async def dispose_engines() -> None:
    """Close every engine this process built (the API's shutdown, ADR-029 §7)."""
    for factory in (get_engine, get_side_engine, get_probe_engine):
        if factory.cache_info().currsize:
            await factory().dispose()


def is_busy(exc: BaseException) -> bool:
    """main.py's 503 "busy": a pool that stayed full for its whole timeout, or PostgreSQL out
    of connection slots (ADR-029 §4)."""
    return isinstance(exc, PoolTimeoutError) or (
        isinstance(exc, OperationalError) and too_many_connections(exc)
    )


def too_many_connections(exc: BaseException) -> bool:
    """Whether PostgreSQL refused a connection because it has no slot left (53300)."""
    orig = getattr(exc, "orig", None) or exc
    if getattr(orig, "sqlstate", None) == TOO_MANY_CONNECTIONS:
        return True
    message = str(orig)
    return any(m in message for m in _TOO_MANY_MESSAGES)


@lru_cache
def get_engine() -> AsyncEngine:
    """The requests' pool (and the worker's jobs'): one connection per transaction."""
    return _engine("main")


@lru_cache
def get_side_engine() -> AsyncEngine:
    """A small, separate pool for short writes made while a request already holds a
    connection from the main pool (rate-limit counters, break-glass request log).

    Taking a second connection from the main pool inside a request deadlocks under load:
    once every pooled connection belongs to a request waiting for another one, they all wait
    for the pool timeout (found by the k6 load test, PR #87). Kept tiny because the managed
    PostgreSQL allows few connections; callers fail fast when it is busy (``pool_timeout``)."""
    return _engine("side")


@lru_cache
def get_probe_engine() -> AsyncEngine:
    """/readyz's own connection (ADR-029 §5). A readiness check that waited behind busy
    requests would report load as an outage, and App Platform would stop sending traffic."""
    return _engine("probe")


@lru_cache
def get_sessionmaker() -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(get_engine(), expire_on_commit=False)


async def _take_connection(session: AsyncSession) -> None:
    """Begin the session's transaction and take its connection, timing the wait (ADR-029 §9):
    a request that takes two (``resume``) reports the sum of both waits as its ``db-wait``. A
    wait that fails (the pool's timeout, PostgreSQL's 53300) counts too: the person waited."""
    request: Request | None = session.info.get(REQUEST_KEY)
    started = time.perf_counter()
    try:
        await session.connection()
    finally:
        waited_ms = (time.perf_counter() - started) * 1000
        if request is not None:
            request.state.db_wait_ms = getattr(request.state, "db_wait_ms", 0.0) + waited_ms
            if waited_ms > DB_WAIT_WARN_MS:
                route = getattr(request.scope.get("route"), "path", "unknown")
                log.warning("db wait %.0f ms on %s %s", waited_ms, request.method, route)


AFTER_COMMIT_KEY = "cloudoptics.after_commit"
AfterCommit = Callable[[AsyncSession], Awaitable[None]]


def after_commit(session: AsyncSession, work: AfterCommit, *, ids: str) -> None:
    """Queue ``work`` (an outside call, such as an email, and its record) for once the
    session's transaction has committed and given its connection back (ADR-029 §8):
    ``session_dependency`` runs it for a request, a job calls ``run_after_commit`` after its
    own commit. A transaction that rolls back drops it: what it follows never happened.
    ``ids`` names what it is about in the log should it fail (ids only, never an address)."""
    session.info.setdefault(AFTER_COMMIT_KEY, []).append((work, ids))


async def run_after_commit(session: AsyncSession) -> None:
    """The work ``after_commit`` queued, in order, each given the session with no
    transaction open: it makes its outside call with no connection held, then ``resume``s
    for a second transaction with the same context and commits it. A failure (a busy
    database included) is logged with its type and never raised: the change the work
    follows is committed, and an error now would only have the person repeat it."""
    for work, ids in session.info.pop(AFTER_COMMIT_KEY, []):
        try:
            await work(session)
        except Exception as exc:
            name = getattr(work, "__qualname__", None) or getattr(
                getattr(work, "func", None), "__qualname__", "work"
            )
            log.warning("after-commit %s for %s not finished: %s", name, ids, type(exc).__name__)
            await session.rollback()


async def session_dependency(request: Request) -> AsyncIterator[AsyncSession]:
    """FastAPI dependency, the request's session: one transaction per request, rolled back on
    error. Routes take it through ``transaction_dependency`` (``identity.deps.Session``),
    which commits before the response; this one's exit runs after the response is sent
    (FastAPI's default ``"request"`` scope for a dependency with ``yield``).

    The connection is taken here, and the wait for it is the request's ``db-wait`` (ADR-029
    §9): main.py sends it as ``Server-Timing``, and a wait over ``DB_WAIT_WARN_MS`` is logged
    with the route, so a pool that is too small shows long before requests answer 503.

    After the response, the work the request queued for after its commit (``after_commit``)
    runs, only if ``transaction_dependency`` committed. A transaction nothing committed
    before the response is rolled back, never committed after it: the person has already
    been answered."""
    async with get_sessionmaker()() as session:
        session.info[REQUEST_KEY] = request
        await _take_connection(session)
        try:
            yield session
        except BaseException:
            await session.rollback()
            raise
        if not session.info.pop(_COMMITTED_KEY, False):
            route = getattr(request.scope.get("route"), "path", "unknown")
            log.error("not committed before the response: %s %s rolled back", request.method, route)
            await session.rollback()
            return
        await run_after_commit(session)


async def transaction_dependency(
    session: Annotated[AsyncSession, Depends(session_dependency)],
) -> AsyncIterator[AsyncSession]:
    """FastAPI dependency with ``scope="function"`` (``identity.deps.Session``): the request's
    session, its transaction committed when the endpoint has returned and its answer has been
    serialized, before the response starts ("before the response is sent back to the client",
    FastAPI dependencies with yield, scope). A handler that called ``release`` and ``resume``
    ends in its second transaction, committed here like the first.

    A commit that fails (a deferred constraint, a serialization failure, a connection lost at
    commit) raises here, so the request answers main.py's database error (500) instead of a
    2xx for a save that never happened, and ``session_dependency`` rolls back and drops the
    work queued for after the commit. The commit is ``release``: the connection goes back to
    the pool before the response is sent, and until ``resume`` the session refuses every query,
    so a response body streamed later cannot read without its tenant context (no rows).

    An error from the endpoint passes through untouched: nothing is committed, and
    ``session_dependency``, whose exit FastAPI runs next with the same error, rolls back."""
    yield session
    await release(session)
    session.info[_COMMITTED_KEY] = True


def _released(session: AsyncSession) -> bool:
    return cast(Any, session.sync_session.bind) is _RELEASED


async def release(session: AsyncSession) -> None:
    """Commit the request's transaction and give its connection back to the pool, before an
    outside call (ADR-029 §8).

    The commit ends every transaction-scoped thing the request held: its row locks, the audit
    chain's and any other ``pg_advisory_xact_lock``, and the context ``scope`` set
    (``set_config(..., true)``). SQLAlchemy closes the transaction's connection at commit,
    which returns it to the pool ("After the commit, the Connection object associated with
    that transaction is closed, causing its underlying DBAPI connection to be released back
    to the connection pool", Session Basics). Until ``resume`` the session refuses every
    query, every time (its bind is ``_RELEASED``): without its context a query would see no
    rows, and it would hold a connection during the outside call."""
    await session.commit()
    if not _released(session):
        session.info[_BIND_KEY] = session.sync_session.bind
        session.sync_session.bind = cast(Any, _RELEASED)


async def resume(session: AsyncSession) -> None:
    """The request's second transaction, after its outside call: a connection from the same
    request pool (the wait added to ``db-wait``; checked at checkout to carry no context
    setting, ``_refuse_leftover_context``), then the same context the first transaction had,
    set through ``scope``, and the support read-only mark if the request had it. Without a
    recorded scope the context stays empty, which RLS reads as no tenant: no rows (fail
    closed)."""
    if _released(session):
        session.sync_session.bind = session.info.pop(_BIND_KEY)
    await _take_connection(session)
    user_id, tenant_id = session.info.get(SCOPE_KEY, (None, None))
    await scope(session, user_id=user_id, tenant_id=tenant_id)
    if session.info.get(READ_ONLY_KEY):
        await session.execute(text("SET TRANSACTION READ ONLY"))


async def scope(
    session: AsyncSession,
    *,
    user_id: uuid.UUID | None = None,
    tenant_id: uuid.UUID | None = None,
) -> None:
    """The transaction's RLS context. Recorded on the session, so a request's second
    transaction (``resume``) sets the same one."""
    session.info[SCOPE_KEY] = (user_id, tenant_id)
    await session.execute(
        text("SELECT set_config('app.user_id', :u, true), set_config('app.tenant_id', :t, true)"),
        {"u": str(user_id) if user_id else "", "t": str(tenant_id) if tenant_id else ""},
    )


async def scheduler_scope(session: AsyncSession) -> None:
    """Let a scheduled job list connections across tenants (read-only, migration 0003).

    Only for jobs that fan out per-tenant work; the per-tenant jobs then use ``scope``.
    """
    await session.execute(text("SELECT set_config('app.scheduler', 'on', true)"))
