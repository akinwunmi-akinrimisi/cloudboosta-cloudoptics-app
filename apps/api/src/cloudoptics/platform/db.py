"""Database access with tenant isolation by PostgreSQL row-level security.

Every request runs in one transaction. ``scope`` sets ``app.user_id`` and ``app.tenant_id``
with ``set_config(..., is_local => true)``, so they vanish at commit and cannot leak to the
next request that reuses the pooled connection. Policies read them through
``app_current_user()`` / ``app_current_tenant()`` (migration 0001).
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from functools import lru_cache
from typing import Any, Literal

from sqlalchemy import text
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from cloudoptics.platform.settings import Settings, get_settings

Pool = Literal["main", "side", "probe"]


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


def _engine(pool: Pool) -> AsyncEngine:
    """Every engine of the app is built here, as the app's runtime role (one place for the
    connection arguments)."""
    return create_async_engine(
        get_settings().app_database_url,
        pool_pre_ping=True,
        connect_args=_connect_args(),
        **pool_settings(pool),
    )


def _connect_args() -> dict[str, str]:
    """Session settings sent when a connection opens (libpq ``options``): JIT off unless
    ``db_jit`` turns it on (settings, ADR-028 §6.3)."""
    return {} if get_settings().db_jit else {"options": "-c jit=off"}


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


async def session_dependency() -> AsyncIterator[AsyncSession]:
    """FastAPI dependency: one transaction per request, rolled back on error."""
    async with get_sessionmaker()() as session, session.begin():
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
