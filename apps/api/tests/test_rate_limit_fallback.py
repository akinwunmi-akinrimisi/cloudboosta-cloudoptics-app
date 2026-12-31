"""When the shared rate-limit counter cannot be written, a per-process counter stands in
(ADR-029 §5, platform/ratelimit.py).

The shared counter is one upsert on the small side pool; when PostgreSQL is down or that pool
stays busy past ``db_side_pool_timeout``, the request is counted in this process instead, at
the same limits and in the same one-minute windows, and ``rate limit not checked`` is logged.
More than ``UNCHECKED_ALERT_PER_MINUTE`` of those in one window is logged once at ERROR: the
line the alert matches. The clock is the module's ``_clock``, set here.
"""

from __future__ import annotations

import logging
from typing import Any

import pytest
from fastapi import FastAPI
from sqlalchemy.exc import OperationalError

from cloudoptics.platform import ratelimit
from cloudoptics.platform.api import ApiProblem
from cloudoptics.platform.settings import get_settings

START = 1_800_000_000.0  # a window boundary (a multiple of 60)


class _Refusing:
    def connect(self) -> Any:
        raise OperationalError("INSERT", {}, OSError("connection refused"))


@pytest.fixture
def shared_counter_down(app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> dict[str, float]:
    """Limits on, the side engine refusing, a clock the test moves, fresh local counts."""
    monkeypatch.setattr(get_settings(), "rate_limit_enabled", True)
    monkeypatch.setattr(ratelimit, "get_side_engine", lambda: _Refusing())
    clock = {"now": START + 10}
    monkeypatch.setattr(ratelimit, "_clock", lambda: clock["now"])
    monkeypatch.setattr(ratelimit, "_local", ratelimit._LocalCounts())
    return clock


async def test_the_process_counts_at_the_same_limit(shared_counter_down: dict[str, float]) -> None:
    for _ in range(3):
        await ratelimit.hit("user:a", 3, "user")
    with pytest.raises(ApiProblem) as limited:
        await ratelimit.hit("user:a", 3, "user")
    assert limited.value.status_code == 429
    assert limited.value.headers is not None
    assert limited.value.headers["Retry-After"] == "50"  # the rest of the window
    assert limited.value.headers["RateLimit-Policy"] == '"user";q=3;w=60'
    await ratelimit.hit("user:b", 3, "user")  # another bucket has its own count


async def test_a_new_window_starts_a_new_count(shared_counter_down: dict[str, float]) -> None:
    for _ in range(2):
        await ratelimit.hit("tenant:t", 2, "tenant")
    with pytest.raises(ApiProblem):
        await ratelimit.hit("tenant:t", 2, "tenant")
    shared_counter_down["now"] = START + 60
    await ratelimit.hit("tenant:t", 2, "tenant")
    assert ratelimit._local.hits == {"tenant:t": 1}  # the old window's counts are gone


async def test_too_many_unchecked_in_a_minute_is_logged_once_at_error(
    shared_counter_down: dict[str, float], caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING, logger="cloudoptics.platform.ratelimit")
    limit = ratelimit.UNCHECKED_ALERT_PER_MINUTE
    for i in range(limit):
        await ratelimit.hit(f"ip:x:{i}", 100, "ip-x")
    assert [r.levelname for r in caplog.records] == ["WARNING"] * limit
    assert all("rate limit not checked" in r.getMessage() for r in caplog.records)
    for i in range(5):
        await ratelimit.hit(f"ip:y:{i}", 100, "ip-x")
    errors = [r for r in caplog.records if r.levelname == "ERROR"]
    assert len(errors) == 1
    assert errors[0].getMessage() == (
        f"rate limit not checked {limit + 1} times this minute in this process (alert over {limit})"
    )
    shared_counter_down["now"] = START + 70  # the next window counts afresh
    for i in range(limit + 1):
        await ratelimit.hit(f"ip:z:{i}", 100, "ip-x")
    assert len([r for r in caplog.records if r.levelname == "ERROR"]) == 2


async def test_the_local_counter_holds_a_bounded_number_of_buckets(
    shared_counter_down: dict[str, float], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Past ``LOCAL_BUCKETS_MAX`` every new bucket of a scope shares one overflow count, at
    the same limit; another scope's overflow is counted apart."""
    monkeypatch.setattr(ratelimit, "LOCAL_BUCKETS_MAX", 3)
    for key in ("a", "b", "c", "d"):
        await ratelimit.hit(f"ip:r:{key}", 2, "ip-r")
    assert sorted(ratelimit._local.hits) == ["ip:r:a", "ip:r:b", "ip:r:c", "overflow:ip-r"]
    await ratelimit.hit("ip:r:e", 2, "ip-r")  # d and e share the overflow count: 2 of 2
    with pytest.raises(ApiProblem) as limited:
        await ratelimit.hit("ip:r:f", 2, "ip-r")
    assert limited.value.status_code == 429
    await ratelimit.hit("user:u", 2, "user")  # its own scope's overflow
    assert ratelimit._local.hits["overflow:user"] == 1
    await ratelimit.hit("ip:r:a", 2, "ip-r")  # those it holds keep their own counts
    with pytest.raises(ApiProblem):
        await ratelimit.hit("ip:r:a", 2, "ip-r")


async def test_the_shared_counter_when_it_works_leaves_the_local_one_alone(
    app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(get_settings(), "rate_limit_enabled", True)
    monkeypatch.setattr(ratelimit, "_local", ratelimit._LocalCounts())
    await ratelimit.hit("user:shared", 5, "user")
    assert ratelimit._local.hits == {} and ratelimit._local.unchecked == 0
