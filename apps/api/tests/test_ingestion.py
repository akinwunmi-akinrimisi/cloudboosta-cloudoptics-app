"""Ingestion end to end against PostgreSQL: export folder -> cost_daily -> costs summary."""

import asyncio
import json
import logging
import random
import secrets
import string
import threading
import time
import uuid
from dataclasses import replace
from datetime import date
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import psycopg
import pyarrow as pa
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
    manifest["additionalInfo"]["rowCount"] += 1  # a delivery that is missing rows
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
    """Through the worker's own deadline (platform.jobs.deadline_middleware): the cancellation
    is recorded, and the job fails with the deadline's TimeoutError. Nothing of the month is
    stored (review #273 N3, the reviewer's probe P3). The deadline fires while the month is
    stored (``Deadline``), not after 3 s that a slow machine may spend before it (review #277
    N5: this test failed 1 of 12 runs under load)."""
    tenant, connection, _ = await connected(client, login, owner_sql)
    write_export(generate(SEPT), bucket / "cloudoptics")
    storing = asyncio.Event()
    deadline = Deadline()

    async def slow_store(*args, **kwargs):  # type: ignore[no-untyped-def]
        storing.set()
        deadline.fire()
        await asyncio.sleep(600)

    monkeypatch.setattr(service, "_store", slow_store)
    monkeypatch.setitem(platform_jobs.TASK_TIMEOUTS, "ingestion:cur.ingest", 3600)
    with pytest.raises(TimeoutError, match="ran for more than 3600 s"):
        await platform_jobs.deadline_middleware(
            deadline.around(ingest_job(tenant, connection)), CUR_INGEST, None
        )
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


def raised_by_the_server(sqlstate: str) -> str:
    """SQL that makes PostgreSQL raise ``sqlstate``, with EMAIL in its message."""
    return f"DO $$ BEGIN RAISE EXCEPTION 'a row of {EMAIL}' USING ERRCODE = '{sqlstate}'; END $$"


#: A database error that stops the run: a serialization failure (class 40), as another
#: transaction can cause at any time. Its message carries EMAIL.
A_STOP = raised_by_the_server("40001")
#: A database error that a version's values cause (class 22): ``(sql, params)``.
VALUE_ERROR = ("SELECT CAST(:v AS integer)", {"v": EMAIL})


def database_error_on(  # type: ignore[no-untyped-def]
    period: BillingPeriod,
    real,
    sql: str = A_STOP,
    params: dict | None = None,  # type: ignore[type-arg]
):
    """``_store`` that meets a real database error on ``period``: ``sql`` run in the
    version's own transaction (by default ``A_STOP``)."""

    async def store(session, tenant_id, conn, loaded, **kwargs):  # type: ignore[no-untyped-def]
        if loaded.manifest.billing_period == period.start.date():
            await session.execute(text(sql), params or {})
        return await real(session, tenant_id, conn, loaded, **kwargs)

    return store


def month(period: BillingPeriod) -> date:
    return period.start.date()


class Deadline:
    """The worker's deadline, fired where the test says rather than after a number of seconds
    that a slow machine may spend on the months before (review #277 N5). The worker's
    ``deadline_middleware`` runs the job in ``asyncio.wait_for``, which since Python 3.12 is
    ``asyncio.timeout()`` in the job's own task (Python 3.13 docs, ``wait_for``: "Implemented
    using asyncio.timeout()"). This is that timeout, around the job inside the real middleware,
    rescheduled to now by ``fire``: the job's task is cancelled where it waits, and the
    cancellation leaves the timeout as ``TimeoutError``, which the middleware reports."""

    def __init__(self) -> None:
        self._timeout = asyncio.timeout(None)

    def fire(self) -> None:
        # A time already past: the timeout fires at the loop's next iteration. No clock is
        # read, so nothing here is a wall-clock bound.
        self._timeout.reschedule(0.0)

    def around(self, body):  # type: ignore[no-untyped-def]
        async def job():  # type: ignore[no-untyped-def]
            async with self._timeout:
                return await body()

        return job


async def run_with(deadline: Deadline, body, context=CUR_INGEST):  # type: ignore[no-untyped-def]
    """The job through the worker's real middleware, under ``deadline``."""
    with pytest.raises(platform_jobs.JobDeadlineError):
        await platform_jobs.deadline_middleware(deadline.around(body), context, None)


async def test_cur_continue_p5_months_stored_before_a_database_error_get_their_follow_ups(
    client: AsyncClient, login, owner_sql, bucket, monkeypatch, follow_ups
) -> None:
    """P5 of review #273: August stores, then September meets a database error that is not
    its values' (a serialization failure). The job still fails (its retry must run), but it
    queues August's follow-ups first: the retry skips August, which is loaded, so they would
    never be queued. The run's detail names the database error by its class and SQLSTATE,
    never its message (N2)."""
    tenant, connection, _ = await connected(client, login, owner_sql)
    for period in (AUG, SEPT):
        write_export(generate(period), bucket / "cloudoptics")
    real_store = service._store
    monkeypatch.setattr(service, "_store", database_error_on(SEPT, real_store))

    with pytest.raises(DBAPIError) as raised:
        await jobs.ingest(tenant, connection)
    assert raised.value.orig.sqlstate == "40001"  # type: ignore[union-attr]
    assert follow_ups == [[month(AUG)]]
    [run] = runs_of(owner_sql, connection)
    assert run == (
        "partial",
        "internal",
        "2026-09@2026-09-v1: OperationalError (SerializationFailure, SQLSTATE 40001)",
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
    """The same through the worker's deadline: it lands while September is stored (``Deadline``,
    so always there), the job queues August's follow-ups and still fails with the deadline."""
    tenant, connection, _ = await connected(client, login, owner_sql)
    for period in (AUG, SEPT):
        write_export(generate(period), bucket / "cloudoptics")
    real_store = service._store
    deadline = Deadline()

    async def september_forever(session, tenant_id, conn, loaded, **kwargs):  # type: ignore[no-untyped-def]
        if loaded.manifest.billing_period == month(SEPT):
            deadline.fire()
            await asyncio.sleep(600)
        return await real_store(session, tenant_id, conn, loaded, **kwargs)

    monkeypatch.setattr(service, "_store", september_forever)
    await run_with(deadline, lambda: jobs.ingest(tenant, connection))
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


@pytest.mark.parametrize("how", ["a list", "our parser"])
async def test_cur_continue_p6_a_manifest_our_code_cannot_read_is_skipped(
    client: AsyncClient, login, owner_sql, bucket, monkeypatch, follow_ups, caplog, how
) -> None:
    """A manifest our parser trips over (JSON that is a list, not an object; or our parser
    raising with EMAIL in its message) is that month's failure alone: the other months load.
    The run and the warning, logged outside any ``except`` block where the log-record factory
    scrubs nothing, name the error's type only (review #277 N4, mutant L)."""
    tenant, connection, _ = await connected(client, login, owner_sql)
    august = write_export(generate(AUG), bucket / "cloudoptics")
    write_export(generate(SEPT), bucket / "cloudoptics")
    if how == "a list":
        august.write_text(json.dumps([EMAIL]))
        error = "AttributeError"
    else:
        parse = service.parse_manifest

        def parser_raises(key, body, **kwargs):  # type: ignore[no-untyped-def]
            if "BILLING_PERIOD=2026-08" in key:
                raise KeyError(EMAIL)
            return parse(key, body, **kwargs)

        monkeypatch.setattr(service, "parse_manifest", parser_raises)
        error = "KeyError"

    with caplog.at_level(logging.WARNING):
        assert await jobs.ingest(tenant, connection) == "partial"
    assert follow_ups == [[month(SEPT)]]
    [(status, code, detail, _, scope)] = runs_of(owner_sql, connection)
    assert (status, code, scope["loaded"]) == ("partial", "internal", ["2026-09@2026-09-v1"])
    assert detail.endswith(f"BILLING_PERIOD=2026-08/cloudoptics-cur2-Manifest.json: {error}")
    assert EMAIL not in detail
    lines = [r.getMessage() for r in caplog.records if r.name == service.__name__]
    assert lines == [f"cur.ingest: 2026-08 of {connection} was skipped ({error})"]
    assert not any(EMAIL in r.getMessage() for r in caplog.records)


def s3_timeout(kind: str) -> Exception:
    """What botocore raises once its own retries are spent (the Boto3 "Retries" guide): a read
    or connect time limit (``HTTPClientError`` / ``ConnectionError``, both ``OSError``), or
    S3's SlowDown answer. Each names EMAIL, which no detail may carry (review #277 N1)."""
    from botocore.exceptions import ClientError, ConnectTimeoutError, ReadTimeoutError

    endpoint = f"https://b.s3.amazonaws.com/{EMAIL}"
    if kind == "ReadTimeoutError":
        return ReadTimeoutError(endpoint_url=endpoint)
    if kind == "ConnectTimeoutError":
        return ConnectTimeoutError(endpoint_url=endpoint)
    if kind == "TimeoutError":
        return TimeoutError(EMAIL)
    return ClientError({"Error": {"Code": "SlowDown", "Message": EMAIL}}, "GetObject")


@pytest.mark.parametrize(
    ("where", "kind"),
    [
        ("manifest", "ReadTimeoutError"),
        ("manifest", "ConnectTimeoutError"),
        ("manifest", "SlowDown"),
        ("data file", "ReadTimeoutError"),
        ("data file", "ConnectTimeoutError"),
        ("data file", "TimeoutError"),
    ],
)
async def test_cur_continue_s3_time_limits_are_the_bucket_s_for_manifests_and_data_files(
    client: AsyncClient, login, owner_sql, bucket, monkeypatch, follow_ups, where, kind
) -> None:
    """Review #277 N3 and N4: a time limit reading S3 (after botocore's own retries) is the
    bucket's, for a manifest and a data file alike: recorded ``load_failed`` with S3's code or
    the error's type, never its message, and skipped; the newer month loads, and the next poll
    tries it again. Before, a time limit on a data file stopped the run and one on a manifest
    did not."""
    tenant, connection, _ = await connected(client, login, owner_sql)
    for period in (AUG, SEPT):
        write_export(generate(period), bucket / "cloudoptics")
    august = "BILLING_PERIOD=2026-08/"
    if where == "manifest":
        read_text = LocalExportSource.read_text

        def read(self, key):  # type: ignore[no-untyped-def]
            if august in key:
                raise s3_timeout(kind)
            return read_text(self, key)

        monkeypatch.setattr(LocalExportSource, "read_text", read)
        failed = "cloudoptics/cloudoptics-cur2/metadata/BILLING_PERIOD=2026-08/"
        failed += "cloudoptics-cur2-Manifest.json"
    else:
        download = LocalExportSource.download

        def fetch(self, key, *args, **kwargs):  # type: ignore[no-untyped-def]
            if august in key:
                raise s3_timeout(kind)
            return download(self, key, *args, **kwargs)

        monkeypatch.setattr(LocalExportSource, "download", fetch)
        failed = "2026-08@2026-08-v1"

    assert await jobs.ingest(tenant, connection) == "partial"
    assert follow_ups == [[month(SEPT)]]
    [(status, code, detail, _, scope)] = runs_of(owner_sql, connection)
    assert (status, code, detail) == ("partial", "load_failed", f"{failed}: {kind}")
    assert scope["loaded"] == ["2026-09@2026-09-v1"]


@pytest.mark.parametrize(
    ("sql", "params", "summary"),
    [
        (
            "SELECT CAST(:v AS integer)",
            {"v": EMAIL},
            "DataError (InvalidTextRepresentation, SQLSTATE 22P02)",
        ),
        (
            "SELECT CAST(:v AS numeric(18, 6))",
            {"v": "Infinity"},
            "DataError (NumericValueOutOfRange, SQLSTATE 22003)",
        ),
        (raised_by_the_server("23514"), None, "IntegrityError (CheckViolation, SQLSTATE 23514)"),
        ("SELECT CAST(:v AS text)", {"v": f"i-0abc\x00{EMAIL}"}, "DataError (DataError)"),
        ("SELECT :v", {"v": object()}, "ProgrammingError (ProgrammingError)"),
    ],
    ids=[
        "a value the column type refuses",
        "an infinite cost in numeric(18, 6)",
        "a CHECK",
        "a NUL in a text, refused by the driver",
        "a value the driver cannot adapt",
    ],
)
async def test_cur_continue_s1_a_database_error_from_a_version_s_values_is_that_version_s(
    client: AsyncClient, login, owner_sql, bucket, monkeypatch, follow_ups, sql, params, summary
) -> None:
    """Review #277 S1: a database error that August's own values cause (SQLSTATE class 22, 23
    or 54, or the driver refusing a value before it is sent) fails the same way at every poll,
    so it is August's error: recorded ``internal`` by its class and SQLSTATE, August's
    transaction rolled back, and September loads on a clean session. The job does not fail."""
    tenant, connection, _ = await connected(client, login, owner_sql)
    for period in (AUG, SEPT):
        write_export(generate(period), bucket / "cloudoptics")
    monkeypatch.setattr(service, "_store", database_error_on(AUG, service._store, sql, params))

    assert await jobs.ingest(tenant, connection) == "partial"
    assert follow_ups == [[month(SEPT)]]
    stored = "SELECT billing_period::text FROM ingest_batch WHERE connection_id = %s"
    assert owner_sql(stored, connection) == [("2026-09-01",)]
    [(status, code, detail, _, scope)] = runs_of(owner_sql, connection)
    assert (status, code, detail) == ("partial", "internal", f"2026-08@2026-08-v1: {summary}")
    assert scope["loaded"] == ["2026-09@2026-09-v1"]
    # The next poll tries August again, and it is skipped again: nothing else changes.
    assert await jobs.ingest(tenant, connection) == "failed"
    assert owner_sql(stored, connection) == [("2026-09-01",)]


#: How PostgreSQL refuses a resource id too long for an index entry (SQLSTATE class 54).
OVER_A_LIMIT = (
    "OperationalError (ProgramLimitExceeded, SQLSTATE 54000, "
    "constraint cost_resource_daily_resource_idx)"
)


def with_a_resource_id_too_long_to_index(table: pa.Table) -> pa.Table:
    """``table`` with one row's ``line_item_resource_id`` 6,000 characters long and
    incompressible (seeded random letters and digits), so that no btree index entry can hold
    it (the reviewer's probe rv6 of review #277)."""
    i = table.schema.get_field_index("line_item_resource_id")
    values = table.column(i).to_pylist()
    row = next(n for n, v in enumerate(values) if v)
    rng = random.Random(54)  # noqa: S311 - the same test data every run, not security
    letters = rng.choices(string.ascii_letters + string.digits, k=6000)
    values[row] = "i-" + "".join(letters)
    return table.set_column(i, table.schema.field(i), pa.array(values, type=table.column(i).type))


async def test_cur_continue_r1n1_a_value_over_a_database_limit_is_that_version_s(
    client: AsyncClient, login, owner_sql, bucket, follow_ups
) -> None:
    """Review #277 R1-N1 (the reviewer's probe rv6): August's bill has a resource id too long
    for any index entry, which PostgreSQL refuses with SQLSTATE class 54 "Program Limit
    Exceeded". The same value fails at every poll, so it is August's error: recorded
    ``internal`` with its SQLSTATE, and September loads. Before, every poll stopped there."""
    tenant, connection, _ = await connected(client, login, owner_sql)
    august = generate(AUG)
    write_export(
        replace(august, table=with_a_resource_id_too_long_to_index(august.table)),
        bucket / "cloudoptics",
    )
    write_export(generate(SEPT), bucket / "cloudoptics")

    assert await jobs.ingest(tenant, connection) == "partial"
    assert follow_ups == [[month(SEPT)]]
    stored = "SELECT billing_period::text FROM ingest_batch WHERE connection_id = %s"
    assert owner_sql(stored, connection) == [("2026-09-01",)]
    [(status, code, detail, _, scope)] = runs_of(owner_sql, connection)
    assert (status, code, detail) == ("partial", "internal", f"2026-08@2026-08-v1: {OVER_A_LIMIT}")
    assert scope["loaded"] == ["2026-09@2026-09-v1"]
    assert await jobs.ingest(tenant, connection) == "failed"
    assert owner_sql(stored, connection) == [("2026-09-01",)]


def runbook_w1() -> list[str]:
    """docs/11g RB-12's W1 block, as written: its statements in order."""
    doc = (
        Path(__file__).parents[3] / "docs" / "11g_runbooks_and_operational_readiness.md"
    ).read_text(encoding="utf-8")
    start = doc.index("-- W1 (app role)")
    block = doc[start : doc.index("```", start)]
    lines = [line.strip() for line in block.splitlines() if not line.strip().startswith("--")]
    return [q.strip() for q in " ".join(lines).split(";") if q.strip()]


async def test_cur_continue_s3_rb12_s_weekly_query_finds_a_skipped_version(
    client: AsyncClient, login, owner_sql, bucket, monkeypatch, follow_ups, database
) -> None:
    """Review #277 S3: RB-12's W1, run as written as the app role (as in the worker console),
    lists the connection's skipped loads, by the version and the error's type."""
    import psycopg

    tenant, connection, _ = await connected(client, login, owner_sql)
    for period in (AUG, SEPT):
        write_export(generate(period), bucket / "cloudoptics")
    monkeypatch.setattr(service, "_store", database_error_on(AUG, service._store, *VALUE_ERROR))
    for _poll in range(2):
        await jobs.ingest(tenant, connection)

    app_url = database["app"].replace("postgresql+psycopg://", "postgresql://")
    with psycopg.connect(app_url, autocommit=True) as conn:
        rows = [
            conn.execute(q.replace("<connection-id>", connection)).fetchall() for q in runbook_w1()
        ][-1]
    assert [(status, detail) for _, status, detail in rows] == [
        ("failed", "2026-08@2026-08-v1: DataError (InvalidTextRepresentation, SQLSTATE 22P02)"),
        ("partial", "2026-08@2026-08-v1: DataError (InvalidTextRepresentation, SQLSTATE 22P02)"),
    ]


@pytest.mark.parametrize(
    "sqlstate",
    ["40001", "40P01", "55P03", "57014", "57P01", "53200", "08006", "42P01", "25006"],
    ids=[
        "serialization failure",
        "deadlock",
        "lock not available",
        "statement cancelled or timed out",
        "the server shutting down",
        "out of memory",
        "the connection failing",
        "a table missing (our schema)",
        "a read-only database after a failover",
    ],
)
async def test_cur_continue_s1_every_other_database_error_still_stops_the_run(
    client: AsyncClient, login, owner_sql, bucket, monkeypatch, follow_ups, sqlstate
) -> None:
    """A database error outside classes 22, 23 and 54 is the database's, not September's values':
    it stops the run, after August's follow-ups are queued, and the job fails so its retry
    runs."""
    tenant, connection, _ = await connected(client, login, owner_sql)
    for period in (AUG, SEPT):
        write_export(generate(period), bucket / "cloudoptics")
    stop = raised_by_the_server(sqlstate)
    monkeypatch.setattr(service, "_store", database_error_on(SEPT, service._store, stop))

    with pytest.raises(DBAPIError) as raised:
        await jobs.ingest(tenant, connection)
    assert raised.value.orig.sqlstate == sqlstate  # type: ignore[union-attr]
    assert follow_ups == [[month(AUG)]]
    [(status, code, detail, _, _)] = runs_of(owner_sql, connection)
    assert (status, code) == ("partial", "internal")
    assert detail.startswith("2026-09@2026-09-v1: ") and f"SQLSTATE {sqlstate}" in detail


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
    deadline = Deadline()
    loop = asyncio.get_running_loop()

    def august_slow(source, manifest, *args):  # type: ignore[no-untyped-def]
        if manifest.billing_period == month(AUG):
            loop.call_soon_threadsafe(deadline.fire)  # while August is read, in its thread
            release.wait(60)
        return load_export(source, manifest, *args)

    monkeypatch.setattr(service, "load_export", august_slow)
    try:
        await run_with(deadline, lambda: jobs.ingest(tenant, connection))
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
    assert raised.value.orig.sqlstate == "40001"  # type: ignore[union-attr]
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


async def test_cur_continue_the_deadline_while_recording_the_run_still_queues_the_follow_ups(
    client: AsyncClient, login, owner_sql, bucket, monkeypatch, follow_ups
) -> None:
    """Review #277 S2 (mutant A): both months are stored, then the deadline lands while the
    run is recorded. The job queues both months' follow-ups, then fails with the deadline; its
    retry finds them loaded and would queue nothing."""
    tenant, connection, _ = await connected(client, login, owner_sql)
    for period in (AUG, SEPT):
        write_export(generate(period), bucket / "cloudoptics")
    deadline = Deadline()
    codes: list[str | None] = []

    async def recording_never_ends(*args, code=None, **kwargs):  # type: ignore[no-untyped-def]
        codes.append(code)
        deadline.fire()
        await asyncio.sleep(600)

    monkeypatch.setattr(service, "_record_run", recording_never_ends)
    await run_with(deadline, lambda: jobs.ingest(tenant, connection))
    assert codes == [None]  # the finished run's record, not a stopped run's
    assert follow_ups == [[month(AUG), month(SEPT)]]
    assert owner_sql(
        "SELECT billing_period::text FROM ingest_batch WHERE connection_id = %s "
        "ORDER BY billing_period",
        connection,
    ) == [("2026-08-01",), ("2026-09-01",)]


@pytest.mark.parametrize(
    ("step", "error"),
    [("_store", ConnectionResetError), ("_store", psycopg.OperationalError)],
    ids=[
        "the connection to the database while storing",
        "the driver losing the connection (no SQLSTATE)",
    ],
)
async def test_cur_continue_what_else_stops_the_run(
    client: AsyncClient, login, owner_sql, bucket, monkeypatch, follow_ups, step, error
) -> None:
    """Besides the database's own errors, a lost connection stops the run too (the job's
    retry runs), after August's follow-ups are queued. (A time limit reading S3 is the
    bucket's since review #277 N3: see the test of S3's time limits.)"""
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
    deadline = Deadline()
    fired_at: list[float] = []

    async def september_forever(session, tenant_id, conn, loaded, **kwargs):  # type: ignore[no-untyped-def]
        if loaded.manifest.billing_period == month(SEPT):
            fired_at.append(time.monotonic())
            deadline.fire()
            await asyncio.sleep(600)
        return await real_store(session, tenant_id, conn, loaded, **kwargs)

    async def queue_not_answering(*args, **kwargs):  # type: ignore[no-untyped-def]
        await asyncio.sleep(30)

    monkeypatch.setattr(service, "_store", september_forever)
    monkeypatch.setattr(jobs, "_after_new_bills", queue_not_answering)
    monkeypatch.setattr(jobs, "FOLLOW_UPS_S", 0.5)
    with caplog.at_level(logging.WARNING):
        await run_with(deadline, lambda: jobs.ingest(tenant, connection))
    assert time.monotonic() - fired_at[0] < 10  # the 0.5-s limit, not 30 s
    assert [r.getMessage() for r in caplog.records if r.name == jobs.__name__] == [
        f"cur.ingest: the follow-ups of {connection} were not queued (TimeoutError)"
    ]
