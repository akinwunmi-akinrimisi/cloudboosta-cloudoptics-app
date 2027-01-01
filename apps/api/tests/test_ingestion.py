"""Ingestion end to end against PostgreSQL: export folder -> cost_daily -> costs summary."""

import asyncio
import json
import logging
import secrets
import threading
import time
import uuid
from dataclasses import replace
from datetime import date
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from cloudoptics.ingestion import jobs, service
from cloudoptics.ingestion.aggregate import DailyAggregator
from cloudoptics.ingestion.source import LocalExportSource
from cloudoptics.platform import jobs as platform_jobs
from cur_fixture import BillingPeriod, generate, write_export

AUG = BillingPeriod(2026, 8)
SEPT = BillingPeriod(2026, 9)
FIXTURE_TOTAL = round(sum(generate(SEPT).table["line_item_unblended_cost"].to_pylist()), 2)


@pytest.fixture
def bucket(tmp_path: Path):  # type: ignore[no-untyped-def]
    root = tmp_path / "bucket"
    root.mkdir()
    service.set_source_factory(lambda conn, tenant_id: LocalExportSource(root))
    yield root
    service.set_source_factory(None)


async def connected(client: AsyncClient, login, owner_sql) -> tuple[str, str, dict[str, str]]:  # type: ignore[no-untyped-def]
    headers = await login()
    r = await client.post("/v1/tenants", json={"name": "W", "countryCode": "NG"}, headers=headers)
    tenant = r.json()["id"]
    account = "".join(secrets.choice("0123456789") for _ in range(12))
    r = await client.post(
        f"/v1/tenants/{tenant}/connections", json={"awsAccountId": account}, headers=headers
    )
    connection = r.json()["connection"]["id"]
    owner_sql(
        "UPDATE cloud_connection SET status = 'healthy', cur_bucket = 'b', cur_prefix = "
        "'cloudoptics' WHERE id = %s",
        connection,
    )
    return tenant, connection, headers


async def summary(client: AsyncClient, tenant: str, headers: dict[str, str], today: str) -> dict:  # type: ignore[type-arg]
    r = await client.get(
        f"/v1/tenants/{tenant}/costs/summary", params={"today": today}, headers=headers
    )
    assert r.status_code == 200, r.text
    return r.json()  # type: ignore[no-any-return]


async def ingest(
    client: AsyncClient, tenant: str, connection: str, headers: dict[str, str]
) -> dict:  # type: ignore[type-arg]
    r = await client.post(f"/v1/tenants/{tenant}/connections/{connection}/ingest", headers=headers)
    assert r.status_code == 200, r.text
    return r.json()  # type: ignore[no-any-return]


async def test_summary_waits_for_the_first_report(
    client: AsyncClient, login, owner_sql, bucket
) -> None:
    headers = await login()
    r = await client.post("/v1/tenants", json={"name": "W", "countryCode": "NG"}, headers=headers)
    empty = await summary(client, r.json()["id"], headers, "2026-09-30")
    assert empty["status"] == "no_connection"

    tenant, connection, headers = await connected(client, login, owner_sql)
    assert (await ingest(client, tenant, connection, headers))["status"] == "up_to_date"
    body = await summary(client, tenant, headers, "2026-09-30")
    assert body["status"] == "waiting"
    assert body["monthToDate"] is None
    assert body["forecast"] is None


async def test_ingest_fills_the_summary_and_is_idempotent(
    client: AsyncClient, login, owner_sql, bucket
) -> None:
    tenant, connection, headers = await connected(client, login, owner_sql)
    write_export(generate(SEPT), bucket / "cloudoptics")

    first = await ingest(client, tenant, connection, headers)
    assert first == {
        "connectionId": connection,
        "status": "succeeded",
        "loaded": ["2026-09@2026-09-v1"],
        "rejected": [],
    }
    again = await ingest(client, tenant, connection, headers)
    assert again["status"] == "up_to_date"

    body = await summary(client, tenant, headers, "2026-09-15")
    assert body["status"] == "ready"
    assert body["month"] == "2026-09"
    assert body["dataThrough"] == "2026-09-30"
    assert body["lastLoadStatus"] == "succeeded"
    mtd = body["monthToDate"]
    assert mtd["billed"] == pytest.approx(FIXTURE_TOTAL, abs=0.02)
    assert mtd["effective"] == pytest.approx(FIXTURE_TOTAL, abs=0.02)
    assert mtd["credits"] == pytest.approx(-60.0)
    assert body["forecast"]["daysCovered"] == 30
    assert body["forecast"]["amount"] == pytest.approx(mtd["effective"], abs=0.01)

    october = await summary(client, tenant, headers, "2026-10-02")
    assert october["monthToDate"]["effective"] == 0
    assert october["forecast"] is None
    assert october["previousMonth"] == pytest.approx(FIXTURE_TOTAL, abs=0.02)

    rows = owner_sql(
        "SELECT count(*), count(DISTINCT data_version) FROM cost_daily WHERE connection_id = %s",
        connection,
    )
    count, versions = rows[0]
    assert count > 0
    assert versions == 1
    names = owner_sql(
        "SELECT provider_account_id, name, account_type FROM cloud_account WHERE tenant_id = %s "
        "ORDER BY provider_account_id",
        tenant,
    )
    assert ("333333333333", "demo-dev", "member") in names
    files = owner_sql(
        "SELECT status, length(sha256), row_count FROM billing_file WHERE connection_id = %s",
        connection,
    )
    assert files == [("aggregated", 64, generate(SEPT).table.num_rows)]
    runs = owner_sql(
        "SELECT status, records FROM sync_run WHERE connection_id = %s AND job_type = "
        "'cur.ingest' ORDER BY started_at",
        connection,
    )
    assert runs == [("succeeded", files[0][2]), ("succeeded", 0)]


async def test_restatement_replaces_the_period_atomically(
    client: AsyncClient, login, owner_sql, bucket
) -> None:
    tenant, connection, headers = await connected(client, login, owner_sql)
    write_export(generate(SEPT), bucket / "cloudoptics")
    await ingest(client, tenant, connection, headers)
    before = (await summary(client, tenant, headers, "2026-09-30"))["monthToDate"]["effective"]

    write_export(generate(SEPT, restate=True), bucket / "cloudoptics")
    result = await ingest(client, tenant, connection, headers)
    assert result["loaded"] == ["2026-09@2026-09-v2"]
    after = (await summary(client, tenant, headers, "2026-09-30"))["monthToDate"]["effective"]
    assert after == pytest.approx(before - 25.0, abs=0.01)  # the refund

    batches = owner_sql(
        "SELECT export_version, status FROM ingest_batch WHERE connection_id = %s "
        "ORDER BY export_version",
        connection,
    )
    assert batches == [("2026-09-v1", "superseded"), ("2026-09-v2", "succeeded")]
    versions = owner_sql(
        "SELECT DISTINCT data_version FROM cost_daily WHERE connection_id = %s", connection
    )
    assert versions == [("2026-09-v2",)]


async def test_a_version_that_fails_checks_keeps_the_previous_data(
    client: AsyncClient, login, owner_sql, bucket
) -> None:
    tenant, connection, headers = await connected(client, login, owner_sql)
    manifest_path = write_export(generate(SEPT), bucket / "cloudoptics")
    await ingest(client, tenant, connection, headers)
    good = (await summary(client, tenant, headers, "2026-09-30"))["monthToDate"]

    manifest = json.loads(manifest_path.read_text())
    manifest["executionId"] = "2026-09-v9"
    manifest["numRows"] += 1  # a delivery that is missing rows
    manifest_path.write_text(json.dumps(manifest))
    result = await ingest(client, tenant, connection, headers)
    assert result["status"] == "failed"
    assert result["rejected"] == ["2026-09@2026-09-v9"]

    body = await summary(client, tenant, headers, "2026-09-30")
    assert body["monthToDate"] == good
    assert body["lastLoadStatus"] == "failed"
    checks = owner_sql(
        "SELECT checks FROM ingest_batch WHERE export_version = '2026-09-v9' AND "
        "connection_id = %s",
        connection,
    )[0][0]
    assert {"id": "completeness", "status": "error"}.items() <= next(
        c for c in checks if c["id"] == "completeness"
    ).items()
    # The rejected version is not retried on the next poll.
    assert (await ingest(client, tenant, connection, headers))["status"] == "up_to_date"


async def test_unreadable_bucket_is_recorded_as_a_failed_run(
    client: AsyncClient, login, owner_sql
) -> None:
    from fake_aws import client_error

    def denied(conn, tenant_id):  # type: ignore[no-untyped-def]
        raise client_error("AccessDenied", "ListObjectsV2")

    service.set_source_factory(denied)
    try:
        tenant, connection, headers = await connected(client, login, owner_sql)
        assert (await ingest(client, tenant, connection, headers))["status"] == "failed"
    finally:
        service.set_source_factory(None)
    runs = owner_sql(
        "SELECT status, error_code, error_detail FROM sync_run WHERE connection_id = %s "
        "AND job_type = 'cur.ingest'",
        connection,
    )
    assert runs == [("failed", "load_failed", "AccessDenied")]


async def test_an_export_past_a_limit_is_recorded_on_the_run(
    client: AsyncClient, login, owner_sql, bucket, monkeypatch
) -> None:
    from cloudoptics.platform.settings import get_settings

    tenant, connection, headers = await connected(client, login, owner_sql)
    write_export(generate(SEPT), bucket / "cloudoptics")
    monkeypatch.setattr(get_settings(), "cur_max_period_rows", 10)
    assert (await ingest(client, tenant, connection, headers))["status"] == "failed"
    [(status, code, detail)] = owner_sql(
        "SELECT status, error_code, error_detail FROM sync_run WHERE connection_id = %s "
        "AND job_type = 'cur.ingest'",
        connection,
    )
    assert (status, code) == ("failed", "load_failed")
    assert detail.startswith("2026-09@2026-09-v1: too_large: ")
    assert "rows; the limit is 10" in detail
    # Nothing was stored, so the version is tried again once the limit allows it.
    assert owner_sql("SELECT count(*) FROM ingest_batch WHERE connection_id = %s", connection) == [
        (0,)
    ]


async def test_disconnected_or_exportless_connections_are_skipped(
    client: AsyncClient, login, owner_sql, bucket
) -> None:
    tenant, connection, headers = await connected(client, login, owner_sql)
    owner_sql("UPDATE cloud_connection SET status = 'disconnected' WHERE id = %s", connection)
    assert (await ingest(client, tenant, connection, headers))["status"] == "skipped"


async def test_costs_are_isolated_per_workspace(
    client: AsyncClient, login, owner_sql, bucket
) -> None:
    tenant, connection, headers = await connected(client, login, owner_sql)
    write_export(generate(SEPT), bucket / "cloudoptics")
    await ingest(client, tenant, connection, headers)

    other, _, other_headers = await connected(client, login, owner_sql)
    assert (await summary(client, other, other_headers, "2026-09-30"))["status"] == "waiting"
    r = await client.get(
        f"/v1/tenants/{tenant}/costs/summary", params={"today": "2026-09-30"}, headers=other_headers
    )
    assert r.status_code == 404
    r = await client.post(
        f"/v1/tenants/{other}/connections/{connection}/ingest", headers=other_headers
    )
    assert r.status_code == 404


async def test_viewers_cannot_trigger_an_ingest(
    client: AsyncClient, login, owner_sql, bucket
) -> None:
    tenant, connection, _ = await connected(client, login, owner_sql)
    viewer = await login()
    me = (await client.get("/v1/me", headers=viewer)).json()
    owner_sql(
        "INSERT INTO membership (tenant_id, user_id, role) VALUES (%s, %s, 'viewer')",
        tenant,
        me["id"],
    )
    r = await client.post(f"/v1/tenants/{tenant}/connections/{connection}/ingest", headers=viewer)
    assert r.status_code == 403
    r = await client.get(f"/v1/tenants/{tenant}/costs/summary", headers=viewer)
    assert r.status_code == 200


async def test_poll_queues_every_connection_with_an_export(
    client: AsyncClient, login, owner_sql, monkeypatch
) -> None:
    _, healthy, _ = await connected(client, login, owner_sql)
    _, other_tenant_conn, _ = await connected(client, login, owner_sql)
    _, gone, _ = await connected(client, login, owner_sql)
    owner_sql("UPDATE cloud_connection SET status = 'disconnected' WHERE id = %s", gone)

    queued: list[tuple[str, str]] = []

    async def fake_defer(app, tenant_id, connection_id):  # type: ignore[no-untyped-def]
        queued.append((tenant_id, connection_id))

    import cloudoptics.platform.jobs as platform_jobs

    monkeypatch.setattr(jobs, "defer_ingest", fake_defer)
    monkeypatch.setattr(platform_jobs, "get_job_app", lambda: None)
    count = await jobs.poll(0)
    ids = {c for _, c in queued}
    assert {healthy, other_tenant_conn} <= ids
    assert gone not in ids
    assert count == len(queued)


async def test_queue_mode_defers_the_ingest(client: AsyncClient, login, owner_sql) -> None:
    from cloudoptics.platform.settings import get_settings

    settings = get_settings()
    tenant, connection, headers = await connected(client, login, owner_sql)
    settings.jobs_mode = "queue"
    try:
        for _ in range(2):  # the second request finds the job already queued
            r = await client.post(
                f"/v1/tenants/{tenant}/connections/{connection}/ingest", headers=headers
            )
            assert r.status_code == 202
            assert r.json()["status"] == "queued"
    finally:
        settings.jobs_mode = "inline"
    queued = owner_sql(
        "SELECT task_name FROM procrastinate_jobs WHERE status = 'todo'"
        " AND args->>'connection_id' = %s",
        connection,
    )
    assert queued == [("ingestion:cur.ingest",)]


# --- CUR-ROBUST ----------------------------------------------------------------------------


def runs_of(owner_sql, connection: str) -> list[tuple]:  # type: ignore[no-untyped-def,type-arg]
    return owner_sql(  # type: ignore[no-any-return]
        "SELECT status, error_code, error_detail, records, scope FROM sync_run "
        "WHERE connection_id = %s AND job_type = 'cur.ingest' ORDER BY started_at",
        connection,
    )


async def test_cur_robust_a_usage_line_with_no_usage_type_loads_in_its_own_rows(
    client: AsyncClient, login, owner_sql, bucket
) -> None:
    """DEP-TRIAGE-2 finding b: one Usage line with a resource ID and no usage type (AWS writes
    "" when a column does not apply) stopped the whole export with a TypeError, and no run was
    recorded. It loads now, and its cost counts in the day's totals, in rows of its own."""
    from test_ingestion_pipeline import NO_USAGE_TYPE, focus_of, with_line

    tenant, connection, headers = await connected(client, login, owner_sql)
    fixture = generate(SEPT)
    bill = with_line(fixture.table, **NO_USAGE_TYPE)
    line = bill.slice(bill.num_rows - 1).to_pylist()[0]
    resource, day = line["line_item_resource_id"], line["line_item_usage_start_date"].date()
    write_export(replace(fixture, table=bill), bucket / "cloudoptics")
    without = DailyAggregator()  # the bill without the line
    without.update(focus_of(fixture.table))

    result = await ingest(client, tenant, connection, headers)
    assert (result["status"], result["loaded"]) == ("succeeded", ["2026-09@2026-09-v1"])
    assert [r[:2] for r in runs_of(owner_sql, connection)] == [("succeeded", None)]
    assert owner_sql(
        "SELECT sum(billed_cost_usd) FROM cost_daily WHERE connection_id = %s", connection
    ) == [(sum(r.billed_cost for r in without.finish()) + Decimal("1.25"),)]
    assert owner_sql(
        "SELECT billed_cost_usd, effective_cost_usd FROM cost_daily WHERE connection_id = %s "
        "AND usage_type IS NULL AND charge_category = 'Usage'",
        connection,
    ) == [(Decimal("1.250000"), Decimal("1.250000"))]
    stored = owner_sql(
        "SELECT usage_type, effective_cost_usd, usage_quantity FROM cost_resource_daily "
        "WHERE connection_id = %s AND resource_id = %s AND usage_date = %s ORDER BY usage_type",
        connection,
        resource,
        day,
    )
    others = [
        (r.usage_type, r.effective_cost, r.usage_quantity)
        for r in without.resource_rows()
        if (r.resource_id, r.usage_date) == (resource, day)
    ]
    assert others  # the resource has another usage type that day: the case that failed
    assert stored == [("", Decimal("1.250000"), Decimal("2.000000")), *others]


async def test_cur_robust_an_unexpected_error_is_recorded_as_a_failed_run(
    client: AsyncClient, login, owner_sql, bucket, monkeypatch
) -> None:
    """An error outside LOAD_ERRORS still records the run: code internal, the error type only
    (never its message), and the months loaded before it. Since CUR-CONTINUE it is the
    version's alone, so the run ends without raising, and the next run loads the month
    again."""
    tenant, connection, _ = await connected(client, login, owner_sql)
    for period in (AUG, SEPT):
        write_export(generate(period), bucket / "cloudoptics")
    load_export = service.load_export

    def failing_in_september(source, manifest, *args):  # type: ignore[no-untyped-def]
        if manifest.billing_period == SEPT.start.date():
            raise RuntimeError("line 123456789012 of the bill")
        return load_export(source, manifest, *args)

    monkeypatch.setattr(service, "load_export", failing_in_september)
    result = await service.ingest_connection(uuid.UUID(tenant), uuid.UUID(connection))
    assert (result.status, result.internal, result.stopped) == ("partial", True, None)
    august_rows = generate(AUG).table.num_rows
    assert runs_of(owner_sql, connection) == [
        (
            "partial",
            "internal",
            "2026-09@2026-09-v1: RuntimeError",
            august_rows,
            {"loaded": ["2026-08@2026-08-v1"], "rejected": []},
        )
    ]
    assert owner_sql(
        "SELECT billing_period::text, status FROM ingest_batch WHERE connection_id = %s",
        connection,
    ) == [("2026-08-01", "succeeded")]

    monkeypatch.setattr(service, "load_export", load_export)
    again = await service.ingest_connection(uuid.UUID(tenant), uuid.UUID(connection))
    assert (again.status, again.loaded) == ("succeeded", ["2026-09@2026-09-v1"])


async def test_cur_robust_a_load_cancelled_by_hand_is_recorded_as_a_failed_run(
    client: AsyncClient, login, owner_sql, bucket, monkeypatch
) -> None:
    """A load cancelled from outside (an aborted job, a cancelled inline request): cancellation
    is no Exception, and it is recorded too. Nothing of the month is stored. The deadline's
    own path is the next test."""
    tenant, connection, _ = await connected(client, login, owner_sql)
    write_export(generate(SEPT), bucket / "cloudoptics")
    storing = asyncio.Event()

    async def slow_store(*args, **kwargs):  # type: ignore[no-untyped-def]
        storing.set()
        await asyncio.sleep(600)

    monkeypatch.setattr(service, "_store", slow_store)
    task = asyncio.create_task(service.ingest_connection(uuid.UUID(tenant), uuid.UUID(connection)))
    await asyncio.wait_for(storing.wait(), 120)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert runs_of(owner_sql, connection) == [
        (
            "failed",
            "internal",
            "2026-09@2026-09-v1: CancelledError",
            0,
            {"loaded": [], "rejected": []},
        )
    ]
    assert owner_sql("SELECT count(*) FROM ingest_batch WHERE connection_id = %s", connection) == [
        (0,)
    ]


CUR_INGEST = SimpleNamespace(job=SimpleNamespace(task_name="ingestion:cur.ingest", id=None))


def ingest_job(tenant: str, connection: str):  # type: ignore[no-untyped-def]
    """The job body as the worker's middleware calls it."""
    return lambda: service.ingest_connection(uuid.UUID(tenant), uuid.UUID(connection))


async def test_cur_robust_a_load_cut_off_by_the_deadline_is_recorded_as_a_failed_run(
    client: AsyncClient, login, owner_sql, bucket, monkeypatch
) -> None:
    """Through the worker's own deadline (platform.jobs.deadline_middleware, cut to 3 s): the
    cancellation is recorded, and the job fails with the deadline's TimeoutError. Nothing of
    the month is stored (review #273 N3, the reviewer's probe P3)."""
    tenant, connection, _ = await connected(client, login, owner_sql)
    write_export(generate(SEPT), bucket / "cloudoptics")
    storing = asyncio.Event()

    async def slow_store(*args, **kwargs):  # type: ignore[no-untyped-def]
        storing.set()
        await asyncio.sleep(600)

    monkeypatch.setattr(service, "_store", slow_store)
    monkeypatch.setitem(platform_jobs.TASK_TIMEOUTS, "ingestion:cur.ingest", 3)
    with pytest.raises(TimeoutError, match="ran for more than 3 s"):
        await platform_jobs.deadline_middleware(ingest_job(tenant, connection), CUR_INGEST, None)
    assert storing.is_set()  # cut off while storing the month
    assert runs_of(owner_sql, connection) == [
        (
            "failed",
            "internal",
            "2026-09@2026-09-v1: CancelledError",
            0,
            {"loaded": [], "rejected": []},
        )
    ]
    assert owner_sql("SELECT count(*) FROM ingest_batch WHERE connection_id = %s", connection) == [
        (0,)
    ]


@pytest.mark.timing  # a wall-clock bound: runs alone in CI's timing shard
async def test_cur_robust_recording_after_the_deadline_has_its_own_limit(
    client: AsyncClient, login, owner_sql, bucket, monkeypatch, caplog
) -> None:
    """After the deadline cancels the load, recording the run has a limit of its own
    (service.RECORD_S): a database that does not answer no longer keeps the job, its worker
    slot and its bills:<connection> lock past the deadline. The original error still fails the
    job (review #273 S1, the reviewer's probe P3b: 9.0 s on a 1-s deadline without it)."""
    tenant, connection, _ = await connected(client, login, owner_sql)
    write_export(generate(SEPT), bucket / "cloudoptics")

    async def store_forever(*args, **kwargs):  # type: ignore[no-untyped-def]
        await asyncio.sleep(600)

    async def database_not_answering(*args, **kwargs):  # type: ignore[no-untyped-def]
        await asyncio.sleep(30)

    monkeypatch.setattr(service, "_store", store_forever)
    monkeypatch.setattr(service, "_record_run", database_not_answering)
    monkeypatch.setattr(service, "RECORD_S", 0.5)
    monkeypatch.setitem(platform_jobs.TASK_TIMEOUTS, "ingestion:cur.ingest", 1)
    started = time.monotonic()
    with caplog.at_level(logging.WARNING), pytest.raises(TimeoutError, match="more than 1 s"):
        await platform_jobs.deadline_middleware(ingest_job(tenant, connection), CUR_INGEST, None)
    assert time.monotonic() - started < 10  # 1-s deadline + 0.5-s limit, not 30 s
    assert [r.getMessage() for r in caplog.records if r.name == service.__name__] == [
        f"cur.ingest: the failed run of {connection} was not recorded (TimeoutError)"
    ]


async def test_cur_robust_a_run_that_cannot_be_recorded_raises_the_original_error(
    client: AsyncClient, login, owner_sql, bucket, monkeypatch, caplog
) -> None:
    """If recording the failed run fails too, the original error is the one the job reports,
    and the warning names the connection and the error type only, never a message (review
    #273 S2, the reviewer's probe P4). The original error is one that stops the run (the
    database's); since CUR-CONTINUE our code's own errors on a version do not."""
    import psycopg

    tenant, connection, _ = await connected(client, login, owner_sql)
    write_export(generate(SEPT), bucket / "cloudoptics")

    async def boom(*args, **kwargs):  # type: ignore[no-untyped-def]
        raise psycopg.OperationalError("secret bill text 123456789012")

    async def record_down(*args, **kwargs):  # type: ignore[no-untyped-def]
        raise ConnectionRefusedError("db down at 10.0.0.1")

    monkeypatch.setattr(service, "_store", boom)
    monkeypatch.setattr(service, "_record_run", record_down)
    with (
        caplog.at_level(logging.WARNING),
        pytest.raises(psycopg.OperationalError, match="secret bill text"),
    ):
        await service.ingest_connection(uuid.UUID(tenant), uuid.UUID(connection))
    lines = [r.getMessage() for r in caplog.records if r.name == service.__name__]
    assert lines == [
        f"cur.ingest: the failed run of {connection} was not recorded (ConnectionRefusedError)"
    ]
    assert runs_of(owner_sql, connection) == []


# --- CUR-CONTINUE --------------------------------------------------------------------------

#: Planted in each error below: no recorded detail and no log line may carry it.
EMAIL = "ops.lead@example.com"


@pytest.fixture
def follow_ups(monkeypatch):  # type: ignore[no-untyped-def]
    """The months each ``cur.ingest`` job queued the follow-ups of (reconciliation, budgets,
    anomalies, the map's costs), recorded instead of queued."""
    calls: list[list[date]] = []

    async def record(tenant_id, connection_id, periods, *, analysis=False):  # type: ignore[no-untyped-def]
        calls.append(sorted(periods))

    monkeypatch.setattr(jobs, "_after_new_bills", record)
    return calls


def database_error_on(period: BillingPeriod, real):  # type: ignore[no-untyped-def]
    """``_store`` that meets a real database error on ``period`` (PostgreSQL's message quotes
    the value, an email: ``invalid input syntax for type integer: "..."``)."""

    async def store(session, tenant_id, conn, loaded, **kwargs):  # type: ignore[no-untyped-def]
        if loaded.manifest.billing_period == period.start.date():
            await session.execute(text("SELECT CAST(:v AS integer)"), {"v": EMAIL})
        return await real(session, tenant_id, conn, loaded, **kwargs)

    return store


def month(period: BillingPeriod) -> date:
    return period.start.date()


async def test_cur_continue_p5_months_stored_before_a_database_error_get_their_follow_ups(
    client: AsyncClient, login, owner_sql, bucket, monkeypatch, follow_ups
) -> None:
    """P5 of review #273: August stores, then September meets a database error. The job still
    fails (its retry must run), but it queues August's follow-ups first: the retry skips
    August, which is loaded, so they would never be queued. The run's detail names the
    database error by its class and SQLSTATE, never its message (N2)."""
    tenant, connection, _ = await connected(client, login, owner_sql)
    for period in (AUG, SEPT):
        write_export(generate(period), bucket / "cloudoptics")
    real_store = service._store
    monkeypatch.setattr(service, "_store", database_error_on(SEPT, real_store))

    with pytest.raises(DBAPIError) as raised:
        await jobs.ingest(tenant, connection)
    assert raised.value.orig.sqlstate == "22P02"  # type: ignore[union-attr]
    assert follow_ups == [[month(AUG)]]
    [run] = runs_of(owner_sql, connection)
    assert run == (
        "partial",
        "internal",
        "2026-09@2026-09-v1: DataError (InvalidTextRepresentation, SQLSTATE 22P02)",
        generate(AUG).table.num_rows,
        {"loaded": ["2026-08@2026-08-v1"], "rejected": []},
    )
    assert EMAIL not in run[2]

    # The job's retry loads September; August's follow-ups were queued once, by the first try.
    monkeypatch.setattr(service, "_store", real_store)
    assert await jobs.ingest(tenant, connection) == "succeeded"
    assert follow_ups == [[month(AUG)], [month(SEPT)]]


async def test_cur_continue_p5_months_stored_before_the_deadline_get_their_follow_ups(
    client: AsyncClient, login, owner_sql, bucket, monkeypatch, follow_ups
) -> None:
    """The same through the worker's own deadline (cut to 5 s): cut off while storing
    September, the job queues August's follow-ups and still fails with the deadline."""
    tenant, connection, _ = await connected(client, login, owner_sql)
    for period in (AUG, SEPT):
        write_export(generate(period), bucket / "cloudoptics")
    real_store = service._store
    storing = asyncio.Event()

    async def september_forever(session, tenant_id, conn, loaded, **kwargs):  # type: ignore[no-untyped-def]
        if loaded.manifest.billing_period == month(SEPT):
            storing.set()
            await asyncio.sleep(600)
        return await real_store(session, tenant_id, conn, loaded, **kwargs)

    monkeypatch.setattr(service, "_store", september_forever)
    monkeypatch.setitem(platform_jobs.TASK_TIMEOUTS, "ingestion:cur.ingest", 5)
    with pytest.raises(TimeoutError, match="ran for more than 5 s"):
        await platform_jobs.deadline_middleware(
            lambda: jobs.ingest(tenant, connection), CUR_INGEST, None
        )
    assert storing.is_set()
    assert follow_ups == [[month(AUG)]]
    assert runs_of(owner_sql, connection) == [
        (
            "partial",
            "internal",
            "2026-09@2026-09-v1: CancelledError",
            generate(AUG).table.num_rows,
            {"loaded": ["2026-08@2026-08-v1"], "rejected": []},
        )
    ]


async def test_cur_continue_p6_a_version_our_code_cannot_read_no_longer_stops_newer_months(
    client: AsyncClient, login, owner_sql, bucket, monkeypatch, follow_ups, caplog
) -> None:
    """P6 of review #273: an error in our own computation on an older month (here August,
    every time) no longer stops every newer month. August is recorded (internal, its type
    only) and skipped, September loads and gets its follow-ups, and the job does not fail:
    a retry would meet the same error. August is not stored, so each poll tries it again,
    and once our code is fixed it loads."""
    tenant, connection, _ = await connected(client, login, owner_sql)
    for period in (AUG, SEPT):
        write_export(generate(period), bucket / "cloudoptics")
    load_export = service.load_export

    def august_fails(source, manifest, *args):  # type: ignore[no-untyped-def]
        if manifest.billing_period == month(AUG):
            raise ValueError(f"a bill line of {EMAIL} we cannot read")
        return load_export(source, manifest, *args)

    monkeypatch.setattr(service, "load_export", august_fails)
    with caplog.at_level(logging.WARNING):
        assert await jobs.ingest(tenant, connection) == "partial"
    assert follow_ups == [[month(SEPT)]]
    stored = "SELECT billing_period::text, status FROM ingest_batch WHERE connection_id = %s"
    assert owner_sql(stored, connection) == [("2026-09-01", "succeeded")]
    assert runs_of(owner_sql, connection) == [
        (
            "partial",
            "internal",
            "2026-08@2026-08-v1: ValueError",
            generate(SEPT).table.num_rows,
            {"loaded": ["2026-09@2026-09-v1"], "rejected": []},
        )
    ]
    lines = [r.getMessage() for r in caplog.records if r.name == service.__name__]
    assert lines == [f"cur.ingest: 2026-08 of {connection} was skipped (ValueError)"]
    assert not any(EMAIL in r.getMessage() for r in caplog.records)

    # The next poll tries August again: nothing new is stored or queued, and the job ends.
    assert await jobs.ingest(tenant, connection) == "failed"
    assert follow_ups == [[month(SEPT)]]
    assert runs_of(owner_sql, connection)[-1] == (
        "failed",
        "internal",
        "2026-08@2026-08-v1: ValueError",
        0,
        {"loaded": [], "rejected": []},
    )

    # Our code fixed, the next poll loads August.
    monkeypatch.setattr(service, "load_export", load_export)
    assert await jobs.ingest(tenant, connection) == "succeeded"
    assert follow_ups == [[month(SEPT)], [month(AUG)]]
    assert sorted(owner_sql(stored, connection)) == [
        ("2026-08-01", "succeeded"),
        ("2026-09-01", "succeeded"),
    ]


async def test_cur_continue_p6_a_version_our_code_cannot_store_is_skipped_too(
    client: AsyncClient, login, owner_sql, bucket, monkeypatch, follow_ups
) -> None:
    """An error in our code while storing an older month (not the database's) is that
    version's: its transaction is rolled back, it is recorded and skipped, and September
    loads."""
    tenant, connection, _ = await connected(client, login, owner_sql)
    for period in (AUG, SEPT):
        write_export(generate(period), bucket / "cloudoptics")
    real_store = service._store

    async def august_breaks(session, tenant_id, conn, loaded, **kwargs):  # type: ignore[no-untyped-def]
        await real_store(session, tenant_id, conn, loaded, **kwargs)
        if loaded.manifest.billing_period == month(AUG):
            raise TypeError(f"'<' not supported for {EMAIL}")

    monkeypatch.setattr(service, "_store", august_breaks)
    assert await jobs.ingest(tenant, connection) == "partial"
    assert follow_ups == [[month(SEPT)]]
    assert owner_sql(
        "SELECT billing_period::text FROM ingest_batch WHERE connection_id = %s", connection
    ) == [("2026-09-01",)]  # August's rows were rolled back with its transaction
    assert owner_sql(
        "SELECT DISTINCT billing_period::text FROM cost_daily WHERE connection_id = %s",
        connection,
    ) == [("2026-09-01",)]
    assert [r[:3] for r in runs_of(owner_sql, connection)] == [
        ("partial", "internal", "2026-08@2026-08-v1: TypeError")
    ]


async def test_cur_continue_p6_a_manifest_our_code_cannot_read_is_skipped(
    client: AsyncClient, login, owner_sql, bucket, follow_ups
) -> None:
    """A manifest our parser trips over (here JSON that is a list, not an object) is that
    month's failure alone: the other months load."""
    tenant, connection, _ = await connected(client, login, owner_sql)
    august = write_export(generate(AUG), bucket / "cloudoptics")
    write_export(generate(SEPT), bucket / "cloudoptics")
    august.write_text(json.dumps([EMAIL]))

    assert await jobs.ingest(tenant, connection) == "partial"
    assert follow_ups == [[month(SEPT)]]
    [(status, code, detail, _, scope)] = runs_of(owner_sql, connection)
    assert (status, code, scope["loaded"]) == ("partial", "internal", ["2026-09@2026-09-v1"])
    assert detail.endswith("BILLING_PERIOD=2026-08/cloudoptics-cur2-Manifest.json: AttributeError")
    assert EMAIL not in detail


async def test_cur_continue_the_deadline_while_reading_a_month_still_stops_the_job(
    client: AsyncClient, login, owner_sql, bucket, monkeypatch, follow_ups
) -> None:
    """Cancellation is never a version's error: the deadline cutting off the read of August
    (in its worker thread) stops the run, records it, and fails the job."""
    tenant, connection, _ = await connected(client, login, owner_sql)
    for period in (AUG, SEPT):
        write_export(generate(period), bucket / "cloudoptics")
    release = threading.Event()
    load_export = service.load_export

    def august_slow(source, manifest, *args):  # type: ignore[no-untyped-def]
        if manifest.billing_period == month(AUG):
            release.wait(60)
        return load_export(source, manifest, *args)

    monkeypatch.setattr(service, "load_export", august_slow)
    monkeypatch.setitem(platform_jobs.TASK_TIMEOUTS, "ingestion:cur.ingest", 3)
    try:
        with pytest.raises(TimeoutError, match="ran for more than 3 s"):
            await platform_jobs.deadline_middleware(
                lambda: jobs.ingest(tenant, connection), CUR_INGEST, None
            )
    finally:
        release.set()
    assert follow_ups == []
    assert runs_of(owner_sql, connection) == [
        (
            "failed",
            "internal",
            "2026-08@2026-08-v1: CancelledError",
            0,
            {"loaded": [], "rejected": []},
        )
    ]
    assert owner_sql("SELECT count(*) FROM ingest_batch WHERE connection_id = %s", connection) == [
        (0,)
    ]


async def test_cur_continue_n2_a_run_not_recorded_is_logged_without_any_message(
    client: AsyncClient, login, owner_sql, bucket, monkeypatch, follow_ups, caplog
) -> None:
    """N2 of review #273: when recording the stopped run fails too, the warning names the
    recording's database error by its class and SQLSTATE (``error_summary``), never its
    message; the job reports the original error."""
    from cloudoptics.platform.db import get_sessionmaker

    tenant, connection, _ = await connected(client, login, owner_sql)
    write_export(generate(SEPT), bucket / "cloudoptics")
    monkeypatch.setattr(service, "_store", database_error_on(SEPT, service._store))

    async def record_fails(*args, **kwargs):  # type: ignore[no-untyped-def]
        async with get_sessionmaker()() as session, session.begin():
            await session.execute(text("SELECT CAST(:v AS date)"), {"v": EMAIL})

    monkeypatch.setattr(service, "_record_run", record_fails)
    with caplog.at_level(logging.WARNING), pytest.raises(DBAPIError) as raised:
        await jobs.ingest(tenant, connection)
    assert raised.value.orig.sqlstate == "22P02"  # type: ignore[union-attr]
    lines = [r.getMessage() for r in caplog.records if r.name == service.__name__]
    assert lines == [
        f"cur.ingest: the failed run of {connection} was not recorded "
        "(DataError (InvalidDatetimeFormat, SQLSTATE 22007))"
    ]
    assert not any(EMAIL in r.getMessage() for r in caplog.records)


async def test_cur_continue_months_stored_by_a_run_that_cannot_be_recorded_get_their_follow_ups(
    client: AsyncClient, login, owner_sql, bucket, monkeypatch, follow_ups
) -> None:
    """Both months store, then recording the run meets a database error: the job fails (its
    retry runs) after queuing both months' follow-ups. The retry finds them loaded and
    queues nothing, so this is the only time they are queued."""
    from cloudoptics.platform.db import get_sessionmaker

    tenant, connection, _ = await connected(client, login, owner_sql)
    for period in (AUG, SEPT):
        write_export(generate(period), bucket / "cloudoptics")
    real_record = service._record_run

    async def record_fails(*args, **kwargs):  # type: ignore[no-untyped-def]
        async with get_sessionmaker()() as session, session.begin():
            await session.execute(text("SELECT CAST(:v AS date)"), {"v": EMAIL})

    monkeypatch.setattr(service, "_record_run", record_fails)
    with pytest.raises(DBAPIError) as raised:
        await jobs.ingest(tenant, connection)
    assert raised.value.orig.sqlstate == "22007"  # type: ignore[union-attr]
    assert follow_ups == [[month(AUG), month(SEPT)]]

    monkeypatch.setattr(service, "_record_run", real_record)
    assert await jobs.ingest(tenant, connection) == "up_to_date"
    assert follow_ups == [[month(AUG), month(SEPT)]]


@pytest.mark.parametrize(
    ("step", "error"),
    [("load_export", TimeoutError), ("_store", ConnectionResetError)],
    ids=["a time limit while reading", "the connection to the database while storing"],
)
async def test_cur_continue_what_else_stops_the_run(
    client: AsyncClient, login, owner_sql, bucket, monkeypatch, follow_ups, step, error
) -> None:
    """Besides the database's own errors, a time limit and a lost connection stop the run
    too (the job's retry runs), after August's follow-ups are queued."""
    tenant, connection, _ = await connected(client, login, owner_sql)
    for period in (AUG, SEPT):
        write_export(generate(period), bucket / "cloudoptics")
    real = getattr(service, step)

    if step == "load_export":

        def failing(source, manifest, *args):  # type: ignore[no-untyped-def]
            if manifest.billing_period == month(SEPT):
                raise error(EMAIL)
            return real(source, manifest, *args)

    else:

        async def failing(session, tenant_id, conn, loaded, **kwargs):  # type: ignore[no-untyped-def]
            if loaded.manifest.billing_period == month(SEPT):
                raise error(EMAIL)
            return await real(session, tenant_id, conn, loaded, **kwargs)

    monkeypatch.setattr(service, step, failing)
    with pytest.raises(error):
        await jobs.ingest(tenant, connection)
    assert follow_ups == [[month(AUG)]]
    assert [r[:3] for r in runs_of(owner_sql, connection)] == [
        ("partial", "internal", f"2026-09@2026-09-v1: {error.__name__}")
    ]


@pytest.mark.timing  # a wall-clock bound: runs alone in CI's timing shard
async def test_cur_continue_queuing_follow_ups_after_the_deadline_has_its_own_limit(
    client: AsyncClient, login, owner_sql, bucket, monkeypatch, caplog
) -> None:
    """After the deadline, queuing the stored months' follow-ups has a limit of its own
    (jobs.FOLLOW_UPS_S), like recording the run: a queue that does not answer does not hold
    the job past its deadline. The warning names the error's type; the deadline still fails
    the job."""
    tenant, connection, _ = await connected(client, login, owner_sql)
    for period in (AUG, SEPT):
        write_export(generate(period), bucket / "cloudoptics")
    real_store = service._store

    async def september_forever(session, tenant_id, conn, loaded, **kwargs):  # type: ignore[no-untyped-def]
        if loaded.manifest.billing_period == month(SEPT):
            await asyncio.sleep(600)
        return await real_store(session, tenant_id, conn, loaded, **kwargs)

    async def queue_not_answering(*args, **kwargs):  # type: ignore[no-untyped-def]
        await asyncio.sleep(30)

    monkeypatch.setattr(service, "_store", september_forever)
    monkeypatch.setattr(jobs, "_after_new_bills", queue_not_answering)
    monkeypatch.setattr(jobs, "FOLLOW_UPS_S", 0.5)
    monkeypatch.setitem(platform_jobs.TASK_TIMEOUTS, "ingestion:cur.ingest", 5)
    started = time.monotonic()
    with caplog.at_level(logging.WARNING), pytest.raises(TimeoutError, match="more than 5 s"):
        await platform_jobs.deadline_middleware(
            lambda: jobs.ingest(tenant, connection), CUR_INGEST, None
        )
    assert time.monotonic() - started < 15  # 5-s deadline + 0.5-s limit, not 30 s
    assert [r.getMessage() for r in caplog.records if r.name == jobs.__name__] == [
        f"cur.ingest: the follow-ups of {connection} were not queued (TimeoutError)"
    ]
