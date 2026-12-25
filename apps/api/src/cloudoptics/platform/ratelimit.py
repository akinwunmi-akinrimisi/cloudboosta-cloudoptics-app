"""Rate limits (WBS API-8, docs/09 §3.1 "Rate limiting", docs/10 T5/T9).

Fixed one-minute windows counted in PostgreSQL (``rate_limit_counter``, migration 0031), so
every API instance shares the same counts and no extra service is needed. Each hit is one
upsert on its own short autocommit connection, never inside the request's transaction, so a
counter row is locked only for that statement. A fixed window lets a client send up to twice
the limit across a window boundary; that is acceptable for abuse protection and keeps a hit
to a single indexed write (a sliding window needs the previous window's count too).

If the counter cannot be written (the database is unreachable), the request is let through:
it will fail on its own database work anyway, and the limiter must not be the outage.

Pseudonyms (ADR-027, UK GDPR Art 25 and 32(1)(a)): a client address or sign-in ID is never
stored. The counter's key is HMAC-SHA256 (RFC 2104) of it under a day key, derived from the
root secret and the UTC date with the NIST SP 800-108r1 counter-mode KDF
(``cloudoptics.platform.keys``: ``CLOUDOPTICS_RATE_LIMIT_KEY``, else the local data key that
staging and production already require; ADR-027 §1 and §8). A counter from one day cannot be
matched to the next day's, and without the secret not even within the day. Counters are
deleted once their one-minute window has ended: by the ``platform:ratelimit.purge`` job every
``PURGE_EVERY_MINUTES`` minutes, whatever the traffic, and also by a small share of hits.
"""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import logging
import math
import random
from collections.abc import Awaitable, Callable
from datetime import UTC, date, datetime

from fastapi import Request, status
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncConnection

from cloudoptics.platform import keys
from cloudoptics.platform.api import ApiProblem, client_ip
from cloudoptics.platform.db import get_engine, get_side_engine
from cloudoptics.platform.settings import get_settings

log = logging.getLogger(__name__)

WINDOW_SECONDS = 60
# The purge job's period: a counter is gone within this many minutes after its window ends.
PURGE_EVERY_MINUTES = 5
# A small share of hits also purges (any instance), as an extra.
_CLEANUP_SHARE = 0.01

# SP 800-108r1 Label; the Context is the UTC date (cloudoptics.platform.keys).
KDF_LABEL = keys.RATE_LIMIT_LABEL

HIT = text(
    "INSERT INTO rate_limit_counter AS c (bucket, window_start, hits) "
    "VALUES (:bucket, to_timestamp(floor(extract(epoch FROM now()) / :w) * :w), 1) "
    "ON CONFLICT (bucket, window_start) DO UPDATE SET hits = c.hits + 1 "
    "RETURNING hits, extract(epoch FROM c.window_start + make_interval(secs => :w) - now()) "
    "AS remaining"
)
# A counter is in use only during its window [window_start, window_start + w).
PURGE = text(
    "DELETE FROM rate_limit_counter WHERE window_start <= now() - make_interval(secs => :w)"
)


def day_key(day: date, master: bytes) -> bytes:
    """The day's HMAC key: KDF in counter mode (NIST SP 800-108r1 §4.1), one 256-bit block."""
    return keys.kdf(master, KDF_LABEL, day.isoformat().encode())


def pseudonym(kind: str, value: str, now: datetime | None = None) -> str:
    """HMAC-SHA256 of ``kind`` and ``value`` under today's key (UTC), as 128 bits of hex."""
    day = (now or datetime.now(UTC)).astimezone(UTC).date()
    mac = hmac.new(day_key(day, keys.root_key()), f"{kind}\x00{value}".encode(), hashlib.sha256)
    return mac.hexdigest()[:32]


async def purge_counters(conn: AsyncConnection) -> int:
    """Delete every counter whose window has ended; returns how many."""
    result = await conn.execute(PURGE, {"w": WINDOW_SECONDS})
    return int(getattr(result, "rowcount", 0) or 0)


async def purge_expired() -> int:
    """The scheduled purge (``platform:ratelimit.purge``), in its own transaction. The worker
    runs it, so it uses the main pool: the side pool is the API's (ADR-029 §2)."""
    async with get_engine().begin() as conn:
        return await purge_counters(conn)


def rate_limited_problem(scope: str, limit: int, retry_after: int) -> ApiProblem:
    """429 in the problem format, with ``Retry-After`` and the IETF RateLimit headers."""
    return ApiProblem(
        status.HTTP_429_TOO_MANY_REQUESTS,
        "rate_limited",
        f"Too many requests. Try again in {retry_after} seconds.",
        headers={
            "Retry-After": str(retry_after),
            "RateLimit-Policy": f'"{scope}";q={limit};w={WINDOW_SECONDS}',
            "RateLimit": f'"{scope}";r=0;t={retry_after}',
        },
    )


async def hit(bucket: str, limit: int, scope: str) -> None:
    """Count one request against ``bucket``; raise 429 once it is over ``limit``."""
    if not get_settings().rate_limit_enabled or limit <= 0:
        return
    try:
        async with get_side_engine().connect() as conn:
            row = (await conn.execute(HIT, {"bucket": bucket, "w": WINDOW_SECONDS})).one()
            if random.random() < _CLEANUP_SHARE:  # noqa: S311 - load spreading, not security
                await purge_counters(conn)
            await conn.commit()
    except (SQLAlchemyError, OSError) as exc:
        log.warning("rate limit not checked for %s: %s", scope, exc)
        return
    if row.hits > limit:
        retry_after = max(1, math.ceil(float(row.remaining)))
        raise rate_limited_problem(scope, limit, retry_after)


def _ip_key(ip: str | None, now: datetime | None = None) -> str:
    """Count IPv6 clients per /64 (one subscriber's block), IPv4 per address. Stored as a
    pseudonym: counters need no readable address."""
    try:
        addr = ipaddress.ip_address(ip or "")
    except ValueError:
        raw = "unknown"
    else:
        if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped:
            addr = addr.ipv4_mapped
        if isinstance(addr, ipaddress.IPv6Address):
            raw = str(ipaddress.ip_network(f"{addr}/64", strict=False))
        else:
            raw = str(addr)
    return pseudonym("ip", raw, now)


def per_ip(route: str, limit: Callable[[], int]) -> Callable[[Request], Awaitable[None]]:
    """Dependency for public routes: at most ``limit()`` requests a minute per client."""

    async def dependency(request: Request) -> None:
        await hit(f"ip:{route}:{_ip_key(client_ip(request))}", limit(), f"ip-{route}")

    return dependency


async def per_user(subject: str) -> None:
    """Per signed-in user, keyed by the identity provider's subject (as a pseudonym)."""
    key = pseudonym("user", subject)
    await hit(f"user:{key}", get_settings().rate_limit_user_per_minute, "user")


async def per_tenant(tenant_id: object) -> None:
    await hit(f"tenant:{tenant_id}", get_settings().rate_limit_tenant_per_minute, "tenant")
