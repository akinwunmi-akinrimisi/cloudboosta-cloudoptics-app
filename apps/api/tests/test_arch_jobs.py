"""The architecture moves' price job (``costmap.arch_prices``; 5b-MOVES PR A).

The fake ``fetch`` answers as ``GetProducts`` does: it applies the call's own filters
(``price_source.api_filters``: TERM_MATCH on an attribute, CONTAINS on the usage type, the
Region attribute) to real Price List rows for eu-west-2 (``fixtures/pricing/README.md``), so a
filter that would match nothing at AWS matches nothing here (data transfer rows carry
``fromRegionCode``, never ``regionCode``).
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from structlog.testing import capture_logs

from cloudoptics.costmap import arch_jobs, price_source
from cloudoptics.costmap.arch import prices
from cloudoptics.costmap.options.rates import Rate
from cloudoptics.costmap.options.schema import PriceRef
from cloudoptics.platform import jobs as platform_jobs
from cloudoptics.platform.db import get_sessionmaker
from cloudoptics.platform.settings import get_settings

FIXTURE = Path(__file__).parent / "fixtures" / "pricing" / "price_list_eu_west_2_arch.json"
REGION = "eu-west-2"
NOW = datetime(2026, 12, 25, 6, 0, tzinfo=UTC)
DOCS: list[dict[str, Any]] = json.loads(FIXTURE.read_text(encoding="utf-8"))
NONE_SUCH = prices.rds_instance("postgres", "db.r5.nosuch", multi_az=False)


def _matches(doc: dict[str, Any], ref: PriceRef, region: str) -> bool:
    attrs = {**doc["product"]["attributes"], "productFamily": doc["product"]["productFamily"]}
    if doc["serviceCode"] != ref.service:
        return False
    for f in price_source.api_filters(ref, region):
        value = str(attrs.get(f["Field"], ""))
        if f["Type"] == "TERM_MATCH" and value != f["Value"]:
            return False
        if f["Type"] == "CONTAINS" and f["Value"] not in value:
            return False
    return True


async def fetch(ref: PriceRef, region: str) -> list[str]:
    return [json.dumps(d) for d in DOCS if _matches(d, ref, region)]


def reset(owner_sql: Any) -> None:
    owner_sql("TRUNCATE aws_price_rate, aws_price_miss")


async def card() -> Any:
    async with get_sessionmaker()() as db, db.begin():
        return await price_source.load_rate_card(db, [REGION], NOW.date())


REFS = [
    (prices.inter_az(), REGION),
    (prices.rds_instance("postgres", "db.r5.large", multi_az=False), REGION),
    (prices.rds_instance("postgres", "db.r6g.large", multi_az=False), REGION),
    (prices.cache_node("valkey", "cache.r6g.large"), REGION),
    (NONE_SUCH, REGION),
]


def test_decode_keeps_only_what_the_job_may_fetch() -> None:
    good = arch_jobs.encode(REFS)
    assert arch_jobs.decode(good) == REFS
    odd = [
        {"ref": {"service": "AmazonSES", "filters": {}}, "region": REGION},  # not a moves service
        {"ref": REFS[0][0].model_dump(mode="json"), "region": "eu-west-2'; --"},
        {"ref": {"service": "AmazonRDS", "filters": {}, "unknown": 1}, "region": REGION},
        {"region": REGION},
        "nope",
    ]
    assert arch_jobs.decode(json.dumps(odd)) == []
    assert arch_jobs.decode("not json") == [] and arch_jobs.decode('{"a": 1}') == []
    many = arch_jobs.encode([REFS[0]] * 100)
    assert len(arch_jobs.decode(many)) == arch_jobs.MAX_REFS


async def test_the_job_does_nothing_while_the_moves_are_off(app, owner_sql, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    reset(owner_sql)
    monkeypatch.setattr(get_settings(), "costmap_moves", False)
    assert await arch_jobs.arch_prices_run(arch_jobs.encode(REFS), fetch=fetch, now=NOW) == 0
    assert owner_sql("SELECT count(*) FROM aws_price_rate") == [(0,)]


async def test_the_job_caches_what_aws_lists_and_remembers_what_it_does_not(  # type: ignore[no-untyped-def]
    app, owner_sql, monkeypatch
) -> None:
    reset(owner_sql)
    monkeypatch.setattr(get_settings(), "costmap_moves", True)
    try:
        asked = await arch_jobs.arch_prices_run(arch_jobs.encode(REFS), fetch=fetch, now=NOW)
        assert asked == len(REFS)
        got = await card()
        for ref, sku in (
            (prices.inter_az(), "AZWZGVDMDUNKBDTF"),
            (REFS[1][0], "NG5U8NFEWSCB3ZSC"),
            (REFS[2][0], "ZE24YKEEYDU6R6TG"),
            (REFS[3][0], "W9E4HZEGAVBC5R4A"),
        ):
            rate = got.resolve(ref, REGION, None)
            assert isinstance(rate, Rate) and rate.sku == sku
        misses = owner_sql("SELECT service, reason FROM aws_price_miss")
        assert misses == [("AmazonRDS", "no_product")]
        # Asked again: everything is cached or was looked for this week.
        assert await arch_jobs.arch_prices_run(arch_jobs.encode(REFS), fetch=fetch, now=NOW) == 0
    finally:
        reset(owner_sql)


async def test_a_failed_fetch_logs_its_type_only(app, owner_sql, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    reset(owner_sql)
    monkeypatch.setattr(get_settings(), "costmap_moves", True)
    message = "arn:aws:iam::111122223333:role/somebody said no"

    async def refused(ref: PriceRef, region: str) -> list[str]:
        raise RuntimeError(message)

    with capture_logs() as logs:
        done = await arch_jobs.arch_prices_run(arch_jobs.encode(REFS), fetch=refused, now=NOW)
    assert done == 0 and owner_sql("SELECT count(*) FROM aws_price_rate") == [(0,)]
    assert message not in json.dumps(logs, default=str)
    assert {"error": "RuntimeError"}.items() <= next(
        x for x in logs if x["event"] == "costmap.arch_prices.fetch_failed"
    ).items()


async def test_a_failed_fetch_is_asked_again_later_then_left(app, owner_sql, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """#233 review minor 7: a failure queues the same payload again after a wait (15 minutes,
    an hour, four hours), then stops. While a retry waits it holds the payload's queueing lock,
    so reading the page meanwhile queues nothing."""
    reset(owner_sql)
    monkeypatch.setattr(get_settings(), "costmap_moves", True)
    queued: list[tuple[str, int, datetime | None]] = []

    async def later(payload: str, *, attempt: int = 0, at: datetime | None = None) -> None:
        queued.append((payload, attempt, at))

    async def refused(ref: PriceRef, region: str) -> list[str]:
        raise RuntimeError("no")

    monkeypatch.setattr(arch_jobs, "defer_prices", later)
    payload = arch_jobs.encode(REFS)
    for attempt in range(len(arch_jobs.BACKOFF) + 1):
        await arch_jobs.arch_prices_run(payload, fetch=refused, now=NOW, attempt=attempt)
    waits = (timedelta(minutes=15), timedelta(hours=1), timedelta(hours=4))
    assert waits == arch_jobs.BACKOFF
    assert queued == [(payload, i + 1, NOW + w) for i, w in enumerate(arch_jobs.BACKOFF)]
    # A fetch that works queues nothing more.
    queued.clear()
    assert await arch_jobs.arch_prices_run(payload, fetch=fetch, now=NOW, attempt=1) == len(REFS)
    assert queued == []
    reset(owner_sql)


async def test_a_retry_holds_the_reads_queueing_lock(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    calls: list[tuple[str, str, str | None, dict[str, Any]]] = []

    async def record(
        app: Any, name: str, lock: str, run_lock: str | None = None, **kw: Any
    ) -> None:
        calls.append((name, lock, run_lock, kw))

    monkeypatch.setattr(platform_jobs, "defer_once", record)
    monkeypatch.setattr(platform_jobs, "get_job_app", lambda: None)
    payload = arch_jobs.encode(REFS)
    at = NOW + timedelta(minutes=15)
    await arch_jobs.defer_prices(payload)
    await arch_jobs.defer_prices(payload, attempt=1, at=at)
    (name1, lock1, run1, kw1), (name2, lock2, run2, kw2) = calls
    assert name1 == name2 == arch_jobs.TASK and lock1 == lock2 and run1 == run2 == arch_jobs.LOCK
    assert kw1 == {"refs": payload, "attempt": "0"}
    assert kw2 == {"refs": payload, "attempt": "1", "schedule_at": at, "lock_mode": "mutex"}


async def test_the_task_passes_its_attempt(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    seen: list[int] = []

    async def run(payload: str, *, attempt: int = 0) -> int:
        seen.append(attempt)
        return 0

    monkeypatch.setattr(arch_jobs, "arch_prices_run", run)
    await arch_jobs.arch_prices(refs="[]", attempt="2")
    await arch_jobs.arch_prices(refs="[]")
    await arch_jobs.arch_prices(refs="[]", attempt="x")
    assert seen == [2, 0, 0]


def test_the_task_is_registered_with_a_deadline() -> None:
    assert platform_jobs.TASK_TIMEOUTS[arch_jobs.TASK] == 5 * 60
    names = list(platform_jobs.get_job_app().tasks)
    assert any(n.endswith("costmap.arch_prices") for n in names)


@pytest.mark.parametrize("mode", ["inline", "queue"])
def test_nothing_is_queued_without_missing_refs_or_in_inline_mode(mode: str, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """``prices_after_commit`` returns before touching the session when there is nothing to
    queue or jobs run inline (a session it would listen on is never needed)."""
    import uuid

    monkeypatch.setattr(get_settings(), "jobs_mode", mode)
    monkeypatch.setattr(get_settings(), "costmap_moves", True)
    tenant = uuid.uuid4()
    monkeypatch.setattr(get_settings(), "costmap_moves_workspaces", str(tenant))
    arch_jobs.prices_after_commit(None, tenant, [])  # type: ignore[arg-type]
    if mode == "inline":
        arch_jobs.prices_after_commit(None, tenant, REFS)  # type: ignore[arg-type]
