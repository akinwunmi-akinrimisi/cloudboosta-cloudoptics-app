"""Database access with tenant isolation by PostgreSQL row-level security.

Every request runs in one transaction. ``scope`` sets ``app.user_id`` and ``app.tenant_id``
with ``set_config(..., is_local => true)``, so they vanish at commit and cannot leak to the
next request that reuses the pooled connection. Policies read them through
``app_current_user()`` / ``app_current_tenant()`` (migration 0001).
"""

from __future__ import annotations

import logging
import time
import uuid
from collections.abc import AsyncIterator
from functools import lru_cache
from typing import Any, Literal

from fastapi import Request
from sqlalchemy import text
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

log = logging.getLogger(__name__)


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
    connection arguments)."""
    return create_async_engine(
        get_settings().app_database_url,
        pool_pre_ping=True,
        connect_args=_connect_args(),
        **pool_settings(pool),
    )


async def dispose_engines() -> None:
    """Close every engine this process built (the API's shutdown, ADR-029 §7)."""
    for factory in (get_engine, get_side_engine, get_probe_engine):
        if factory.cache_info().currsize:
            await factory().dispose()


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


async def session_dependency(request: Request) -> AsyncIterator[AsyncSession]:
    """FastAPI dependency: one transaction per request, rolled back on error.

    The connection is taken here, and the wait for it is the request's ``db-wait`` (ADR-029
    §9): main.py sends it as ``Server-Timing``, and a wait over ``DB_WAIT_WARN_MS`` is logged
    with the route, so a pool that is too small shows long before requests answer 503."""
    async with get_sessionmaker()() as session, session.begin():
        started = time.perf_counter()
        await session.connection()
        waited_ms = (time.perf_counter() - started) * 1000
        request.state.db_wait_ms = waited_ms
        if waited_ms > DB_WAIT_WARN_MS:
            route = getattr(request.scope.get("route"), "path", "unknown")
            log.warning("db wait %.0f ms on %s %s", waited_ms, request.method, route)
        yield session


async def scope(
    session: AsyncSession,
    *,
    user_id: uuid.UUID | None = None,
    tenant_id: uuid.UUID | None = None,
) -> None:
    await session.execute(
        text("SELECT set_config('app.user_id', :u, true), set_config('app.tenant_id', :t, true)"),
        {"u": str(user_id) if user_id else "", "t": str(tenant_id) if tenant_id else ""},
    )


async def scheduler_scope(session: AsyncSession) -> None:
    """Let a scheduled job list connections across tenants (read-only, migration 0003).

    Only for jobs that fan out per-tenant work; the per-tenant jobs then use ``scope``.
    """
    await session.execute(text("SELECT set_config('app.scheduler', 'on', true)"))
