"""A mapping change reloads the months already loaded (MAP-RELOAD), on real PostgreSQL.

#227 changed the CUR mapping to ``cur2-focus-2``: a ``SavingsPlanNegation`` line carries no
usage and no list cost. Months loaded under ``cur2-focus-1`` kept the old quantities, because
"Reload bills" compared only costs and row counts (review #227 round 3's probe: "unchanged" for
the fixture's negation shape and for AWS's). Now:

1. the latest batch's mapping version, and the usage sums, make a period "not the same";
2. the 6-hourly poll queues a reload of the months loaded under an older mapping (bounded:
   once an hour per connection, months still in the bucket, within ``LOOKBACK_DAYS``);
3. a reload, asked for or automatic, chains every follow-up an ingestion chains;
4. ``DailyAggregator.finish()`` can be called twice.

The bills come from an in-memory bucket with the keys S3 writes, through the real discovery and
``load_export`` (the export-folder fixture writes the platform's path separator into its
manifest, so the folder tests fail on Windows). The negation shape (AWS CUR 2.0 "Understanding
Savings Plans", https://docs.aws.amazon.com/cur/latest/userguide/cur-sp.html, read 26 Dec 2026):
"SavingsPlanNegation line items offset the unblended cost of SavingsPlanCoveredUsage, and
grouped at the hourly level by SavingsPlanARN, Operation, Usage Type, and Availability Zone", and
its example's negation has ``lineItem/UsageAmount`` -1.5 for 1 + 0.5 covered hours, and no
resource ID. Our CUR fixture generator writes that shape too since FIXTURE-SP (#241,
``tools/cur-fixture/tests/test_negation_shape.py``); ``aws_shape`` builds it from any table
(``-|usage|``), so the shape test's two cases now read the same bill.
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import uuid
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq
import pytest
from botocore.exceptions import ClientError
from httpx import AsyncClient
from sqlalchemy import text
from test_ingestion import (
    A_STOP,
    OVER_A_LIMIT,
    Deadline,
    connected,
    raised_by_the_server,
    run_with,
    with_a_resource_id_too_long_to_index,
)

from cloudoptics.ingestion import focus, jobs, pipeline, reload, service
from cloudoptics.ingestion.aggregate import DailyAggregator
from cloudoptics.platform.db import get_sessionmaker, scope
from cloudoptics.platform.settings import get_settings
from cur_fixture import BillingPeriod, generate

Sql = Any
OLD = "cur2-focus-1"
NEW = focus.MAPPING_VERSION
SEPT = BillingPeriod(2026, 9)
AUG = BillingPeriod(2026, 8)
MARCH = BillingPeriod(2026, 3)
WEB = "i-0prodweb000000001"  # the fixture's Savings-Plan-covered m5.xlarge in Cape Town
PREFIX = "cloudoptics"
EXPORT = "cloudoptics-cur2"


# --- the bills ------------------------------------------------------------------------------


def cur2_focus_1(batch: pa.RecordBatch) -> pa.Table:
    """``focus.normalise`` as mapping ``cur2-focus-1`` had it (main before b5f0bda5): a negation
    line's usage amount and list cost read as written. The only change of ``cur2-focus-2``
    (checked against #227's ``focus_old.py`` on the fixture, plain, restated and split)."""
    table = focus.normalise(batch)
    for name, column in (
        ("ConsumedQuantity", "line_item_usage_amount"),
        ("ListCost", "pricing_public_on_demand_cost"),
    ):
        i = table.schema.get_field_index(name)
        table = table.set_column(i, table.schema.field(i), focus._col(batch, column, pa.float64()))
    return table


def aws_shape(table: pa.Table) -> pa.Table:
    """AWS's documented negation (cur-sp.html): the covered usage amount negated, and no
    resource ID (negations are grouped by Savings Plan, operation, usage type and AZ)."""
    neg = pc.equal(table["line_item_line_item_type"], "SavingsPlanNegation")
    amount = table["line_item_usage_amount"]
    table = table.set_column(
        table.schema.get_field_index("line_item_usage_amount"),
        "line_item_usage_amount",
        pc.if_else(neg, pc.negate(pc.abs(amount)), amount),  # idempotent: -|usage|
    )
    rid = table["line_item_resource_id"]
    return table.set_column(
        table.schema.get_field_index("line_item_resource_id"),
        "line_item_resource_id",
        pc.if_else(neg, pa.scalar(None, rid.type), rid),
    )


class MemoryBucket:
    """An export bucket in memory, with the keys S3 holds (``/`` on every platform)."""

    bucket = None

    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}

    def put(self, period: BillingPeriod, table: pa.Table, version: str = "v1") -> None:
        part = f"BILLING_PERIOD={period.label}"
        rel = f"{EXPORT}/data/{part}/{EXPORT}-00001.snappy.parquet"
        buf = io.BytesIO()
        pq.write_table(table, buf, compression="snappy")
        self.objects[f"{PREFIX}/{rel}"] = buf.getvalue()
        manifest = {
            "executionId": f"{period.label}-{version}",
            "dataFiles": [rel],
            "additionalInfo": {"rowCount": table.num_rows},
        }
        key = f"{PREFIX}/{EXPORT}/metadata/{part}/{EXPORT}-Manifest.json"
        self.objects[key] = json.dumps(manifest).encode()

    def remove(self, period: BillingPeriod) -> None:
        part = f"BILLING_PERIOD={period.label}"
        for key in [k for k in self.objects if f"/{part}/" in k]:
            del self.objects[key]

    def list_keys(self, prefix: str) -> list[str]:
        return sorted(k for k in self.objects if k.startswith(prefix))

    def read_text(self, key: str) -> str:
        return self.objects[key].decode()

    def download(self, key: str, dest: Path, max_bytes: int | None = None) -> tuple[str, int]:
        if key not in self.objects:
            raise FileNotFoundError(key)
        data = self.objects[key]
        dest.write_bytes(data)
        return hashlib.sha256(data).hexdigest(), len(data)


@pytest.fixture(autouse=True)
def automatic_reload_on(monkeypatch):  # type: ignore[no-untyped-def]
    """The automatic reload is off by default (``CLOUDOPTICS_MAPPING_RELOAD_ENABLED``); this
    file switches it on, and the tests of the switch turn it off again."""
    from cloudoptics.platform.settings import get_settings

    monkeypatch.setattr(get_settings(), "mapping_reload_enabled", True)


@pytest.fixture
def s3():  # type: ignore[no-untyped-def]
    bucket = MemoryBucket()
    service.set_source_factory(lambda conn, tenant_id: bucket)
    yield bucket
    service.set_source_factory(None)


async def load_under_cur2_focus_1(tenant: str, conn: str, monkeypatch: Any) -> None:
    """The poll's ordinary ingest, as it ran before #227 (mapping ``cur2-focus-1``)."""
    real = service.load_export

    def old(*args: Any, **kwargs: Any) -> Any:
        loaded = real(*args, **kwargs)
        loaded.mapping_version = OLD
        return loaded

    with monkeypatch.context() as m:
        m.setattr(pipeline, "normalise", cur2_focus_1)
        m.setattr(service, "load_export", old)
        result = await service.ingest_connection(uuid.UUID(tenant), uuid.UUID(conn))
    assert result.status == "succeeded", result


def state(owner_sql: Sql, conn: str, period: BillingPeriod = SEPT) -> dict[str, Any]:
    p = period.start.date()
    [row] = owner_sql(
        "SELECT (SELECT sum(usage_quantity) FROM cost_resource_daily WHERE connection_id = %s "
        "AND billing_period = %s AND resource_id = %s), "
        "(SELECT sum(usage_quantity) FROM cost_daily WHERE connection_id = %s "
        "AND billing_period = %s AND usage_type LIKE '%%BoxUsage:m5.xlarge' "
        "AND charge_category = 'Usage'), "
        "(SELECT sum(list_cost_usd) FROM cost_daily WHERE connection_id = %s "
        "AND billing_period = %s AND usage_type LIKE '%%BoxUsage:m5.xlarge' "
        "AND charge_category = 'Usage'), "
        "(SELECT mapping_version FROM ingest_batch WHERE connection_id = %s "
        "AND billing_period = %s AND status = 'succeeded'), "
        "(SELECT count(*) FROM ingest_batch WHERE connection_id = %s AND billing_period = %s), "
        "(SELECT sum(billed_cost_usd) FROM cost_daily WHERE connection_id = %s "
        "AND billing_period = %s), "
        "(SELECT sum(effective_cost_usd) FROM cost_daily WHERE connection_id = %s "
        "AND billing_period = %s), "
        "(SELECT sum(effective_cost_usd) FROM cost_resource_daily WHERE connection_id = %s "
        "AND billing_period = %s), "
        "(SELECT sum(effective_cost_usd) FROM cost_daily WHERE connection_id = %s "
        "AND billing_period = %s AND service_code = 'ComputeSavingsPlans')",
        conn, p, WEB, conn, p, conn, p, conn, p, conn, p, conn, p, conn, p, conn, p, conn, p,
    )  # fmt: skip
    keys = ("web_hours", "m5xl_hours", "m5xl_list", "mapping", "batches", "billed", "effective",
            "resource_effective", "sp_fee")  # fmt: skip
    return dict(zip(keys, row, strict=True))


def costs(s: dict[str, Any]) -> tuple[Any, ...]:
    return s["billed"], s["effective"], s["resource_effective"], s["sp_fee"]


# --- 1. the mapping version and the usage sums make a period "not the same" ------------------


@pytest.mark.parametrize(
    ("shape", "hours_before"),
    [
        # The fixture (AWS's shape since FIXTURE-SP): -720 hours and no resource ID.
        ("fixture", {"web_hours": Decimal("720.000000"), "m5xl_hours": Decimal("0.000000")}),
        # AWS: -720 hours and no resource ID, so the daily sum read 0 hours run.
        ("aws", {"web_hours": Decimal("720.000000"), "m5xl_hours": Decimal("0.000000")}),
    ],
)
async def test_reload_bills_rewrites_a_month_loaded_under_the_old_mapping(
    client: AsyncClient, login, owner_sql, s3, monkeypatch, shape: str, hours_before: dict
) -> None:  # type: ignore[no-untyped-def]
    tenant, conn, _ = await connected(client, login, owner_sql)
    table = generate(SEPT).table
    s3.put(SEPT, aws_shape(table) if shape == "aws" else table)
    await load_under_cur2_focus_1(tenant, conn, monkeypatch)
    before = state(owner_sql, conn)
    assert {k: before[k] for k in hours_before} == hours_before
    assert before["mapping"] == OLD and before["batches"] == 1
    assert before["sp_fee"] > 0  # the unused commitment, amortised once

    # Same version, same costs: only the mapping and the quantities differ (#227 r3: "unchanged").
    result = await reload.reload_connection(uuid.UUID(tenant), uuid.UUID(conn), SEPT.start.date())
    assert [(p.outcome, p.version) for p in result.periods] == [("reloaded", "2026-09-v1")]
    after = state(owner_sql, conn)
    assert after["web_hours"] == after["m5xl_hours"] == Decimal("720.000000")
    assert after["m5xl_list"] == before["m5xl_list"]
    assert after["mapping"] == NEW and after["batches"] == 2
    # Every cost is the same under both mappings, and the reload wrote no zeroed fee.
    assert costs(after) == costs(before)
    assert owner_sql(
        "SELECT mapping_version, status, reload FROM ingest_batch WHERE connection_id = %s "
        "ORDER BY created_at",
        conn,
    ) == [(OLD, "superseded", False), (NEW, "succeeded", True)]

    # The same version with the same mapping still says "unchanged" and writes nothing.
    again = await reload.reload_connection(uuid.UUID(tenant), uuid.UUID(conn), SEPT.start.date())
    assert [p.outcome for p in again.periods] == ["unchanged"]
    assert state(owner_sql, conn) == after


MORE_USAGE = {
    "cost_daily": "UPDATE cost_daily SET usage_quantity = usage_quantity + 1 "
    "WHERE connection_id = %s AND usage_type LIKE '%%BoxUsage:m5.xlarge' "
    "AND usage_date = '2026-09-03'",
    "cost_resource_daily": "UPDATE cost_resource_daily SET usage_quantity = usage_quantity + 1 "
    "WHERE connection_id = %s AND usage_type LIKE '%%BoxUsage:m5.xlarge' "
    "AND usage_date = '2026-09-03'",
}


@pytest.mark.parametrize("table", sorted(MORE_USAGE), ids=["daily usage", "resource usage"])
async def test_the_usage_sums_alone_make_a_month_differ(
    client: AsyncClient, login, owner_sql, s3, table: str
) -> None:  # type: ignore[no-untyped-def]
    """Extra safety: the mapping version matches, every cost matches, one quantity does not."""
    tenant, conn, _ = await connected(client, login, owner_sql)
    s3.put(SEPT, generate(SEPT).table)
    assert (await service.ingest_connection(uuid.UUID(tenant), uuid.UUID(conn))).status == (
        "succeeded"
    )
    good = state(owner_sql, conn)
    owner_sql(MORE_USAGE[table], conn)
    assert state(owner_sql, conn) != good
    result = await reload.reload_connection(uuid.UUID(tenant), uuid.UUID(conn), SEPT.start.date())
    assert [p.outcome for p in result.periods] == ["reloaded"]
    assert {k: v for k, v in state(owner_sql, conn).items() if k != "batches"} == {
        k: v for k, v in good.items() if k != "batches"
    }


def figures(**changes: Any) -> reload._Figures:
    base: dict[str, Any] = {
        "version": "v1",
        "rows": 3,
        "effective": Decimal("10"),
        "billed": Decimal("12"),
        "resource_rows": 2,
        "resource_effective": Decimal("8"),
        "mapping": NEW,
        "usage": Decimal("48"),
        "resource_usage": Decimal("24"),
    }
    return reload._Figures(**(base | changes))


def test_figures_compare_the_mapping_and_the_usage() -> None:
    same = figures()
    assert same.same_as(figures())
    assert not same.same_as(figures(mapping=OLD))
    assert not same.same_as(figures(usage=Decimal("72")))
    assert not same.same_as(figures(usage=None))
    assert not same.same_as(figures(resource_usage=Decimal("48")))
    assert same.same_as(figures(usage=Decimal("48.004")))  # within SAME


# --- 4. finish() twice ---------------------------------------------------------------------


def test_finish_can_be_called_twice() -> None:
    """The unused Savings Plan fee is amortised into a copy: a second ``finish()`` (or a
    reload's figures) never takes the used commitment off again (#227 r3: it zeroed it)."""
    agg = DailyAggregator()
    for batch in generate(SEPT).table.to_batches(max_chunksize=1000):
        agg.update(focus.normalise(batch))
    first, second = agg.finish(), agg.finish()
    assert first == second
    fee = [r for r in first if r.service_code == "ComputeSavingsPlans"]
    assert fee and all(r.effective_cost > 0 for r in fee)
    assert all(r.effective_cost < r.billed_cost for r in fee)  # the used part was taken off


# --- 2. the automatic reload after a mapping change -----------------------------------------


@pytest.fixture
def deferred(monkeypatch):  # type: ignore[no-untyped-def]
    """Queue mode, with every job the reload paths queue recorded instead of queued."""
    import cloudoptics.platform.jobs as platform_jobs
    from cloudoptics.analysis import jobs as analysis_jobs
    from cloudoptics.anomalies import jobs as anomaly_jobs
    from cloudoptics.budgets import jobs as budget_jobs
    from cloudoptics.costmap import jobs as costmap_jobs
    from cloudoptics.platform.settings import get_settings

    seen: list[dict[str, Any]] = []

    async def fake_defer(app, name, lock, run_lock=None, **kwargs):  # type: ignore[no-untyped-def]
        seen.append({"name": name, "lock": lock, "run_lock": run_lock, **kwargs})
        return True

    for module in (jobs, budget_jobs, anomaly_jobs, analysis_jobs, costmap_jobs, platform_jobs):
        monkeypatch.setattr(module, "defer_once", fake_defer)
    monkeypatch.setattr(platform_jobs, "get_job_app", lambda: None)
    monkeypatch.setattr(get_settings(), "jobs_mode", "queue")
    return seen


def months(*periods: BillingPeriod) -> list[date]:
    return [p.start.date() for p in periods]


def tried(owner_sql: Sql, conn: str) -> list[tuple[Any, ...]]:
    return owner_sql(
        "SELECT status, scope->>'reason', scope->>'mapping', scope->'periods' FROM sync_run "
        "WHERE connection_id = %s AND job_type = 'cur.reload' ORDER BY started_at",
        conn,
    )


def earlier(owner_sql: Sql, conn: str, hours: int = 2) -> None:
    """Move the connection's reloads back past the hourly limit (and the retry wait)."""
    owner_sql(
        "UPDATE sync_run SET started_at = started_at - make_interval(hours => %s) "
        "WHERE connection_id = %s AND job_type = 'cur.reload'",
        hours,
        conn,
    )


async def stale(tenant: str, conn: str) -> list[date]:
    async with get_sessionmaker()() as session, session.begin():
        await scope(session, tenant_id=uuid.UUID(tenant))
        return await reload.stale_periods(session, uuid.UUID(conn), date(2026, 12, 26))


def test_lookback_is_the_longest_reader() -> None:
    """``LOOKBACK_DAYS`` is the longest window any job reads bills over, so every reader of the
    bills reads reloaded months. Lengthen a reader and this fails until the lookback follows."""
    from cloudoptics.analysis import billing as rule_billing
    from cloudoptics.anomalies import service as anomalies
    from cloudoptics.commitments import advisor
    from cloudoptics.costmap import costs as map_costs
    from cloudoptics.costmap import discovery
    from cloudoptics.credits import service as credits
    from cloudoptics.location import datamap, planner
    from cloudoptics.recommendations import verification

    readers = {
        # Verified recommendations are measured for 90 days after the change, from 30 days
        # before it (recommendations/verification.py MEASURE_FOR, WINDOW_DAYS).
        "verification": verification.MEASURE_FOR.days + verification.WINDOW_DAYS,
        "commitment advice": advisor.BASELINE_DAYS,
        "anomalies": anomalies.RECHECK_DAYS + 7 * anomalies.WEEKS,
        "map discovery": discovery.COST_DAYS,
        "map costs and the S5b price check": map_costs.PERIOD_DAYS + 1,
        "region planner": planner.WINDOW_DAYS,
        "data map": datamap.WINDOW_DAYS,
        "billing rules": rule_billing.WINDOW_DAYS,
        "credits burn": credits.BURN_DAYS,
    }
    assert reload.LOOKBACK_DAYS == max(readers.values()) == readers["verification"] == 120


def test_lookback_start() -> None:
    # From the connection's last bill day (readers count back from it), whole months.
    assert reload.lookback_start(date(2026, 9, 30), date(2026, 12, 26)) == date(2026, 6, 1)
    assert reload.lookback_start(date(2026, 12, 25), date(2026, 12, 26)) == date(2026, 8, 1)
    assert reload.lookback_start(None, date(2026, 12, 26)) == date(2026, 8, 1)
    assert reload.lookback_start(date(2027, 1, 5), date(2026, 12, 26)) == date(2026, 8, 1)


async def test_mapping_reload_end_to_end(
    client: AsyncClient, login, owner_sql, s3, monkeypatch, deferred
) -> None:  # type: ignore[no-untyped-def]
    tenant, conn, headers = await connected(client, login, owner_sql)
    owner_sql("UPDATE cloud_connection SET map_access = 'on' WHERE id = %s", conn)
    for period in (MARCH, AUG, SEPT):
        s3.put(period, generate(period).table)
    await load_under_cur2_focus_1(tenant, conn, monkeypatch)
    # July: loaded under the old mapping, and gone from the bucket since.
    owner_sql(
        "INSERT INTO ingest_batch (id, tenant_id, connection_id, billing_period, export_version, "
        "manifest_key, mapping_version, status) VALUES (%s, %s, %s, '2026-07-01', '2026-07-v1', "
        "'gone', %s, 'succeeded')",
        str(uuid.uuid4()), tenant, conn, OLD,
    )  # fmt: skip
    # March is before the lookback (Sept 30, the last bill day, less 120 days: June).
    assert await stale(tenant, conn) == months(BillingPeriod(2026, 7), AUG, SEPT)

    # The poll queues an ingest of each connection, then the automatic reload of this one.
    monkeypatch.setattr(jobs, "_connections", _only(tenant, conn))
    assert await jobs.poll(0) == 1
    assert [(d["name"], d["lock"], d["run_lock"], d.get("reason")) for d in deferred] == [
        (jobs.INGEST_TASK, f"ingest:{conn}", f"bills:{conn}", None),
        # Never at the same time as a load of the connection: the bills run lock.
        (jobs.RELOAD_TASK, f"reload:{conn}", f"bills:{conn}", reload.MAPPING_CHANGE),
    ]
    assert deferred[1]["period"] == ""
    assert tried(owner_sql, conn) == [("running", "mapping_change", NEW, None)]
    # The status shows it as an automatic reload, and the hourly limit counts it.
    base = f"/v1/tenants/{tenant}/connections/{conn}/reload"
    status = (await client.get(base, headers=headers)).json()
    assert (status["status"], status["reason"]) == ("running", "mapping_change")
    assert status["nextAllowedAt"] is not None
    # Queued once: the next poll within the hour queues the ingest only.
    deferred.clear()
    assert await jobs.poll(0) == 1
    assert [d["name"] for d in deferred] == [jobs.INGEST_TASK]

    # The worker runs it: the stale months still in the bucket, then every follow-up.
    deferred.clear()
    assert await jobs.reload(tenant, conn, "", reason=reload.MAPPING_CHANGE) == "succeeded"
    [(status_, reason, mapping, periods)] = tried(owner_sql, conn)
    assert (status_, reason, mapping) == ("succeeded", "mapping_change", NEW)
    assert [(p["period"], p["outcome"]) for p in periods] == [
        ("2026-07", "not_in_bucket"),
        ("2026-08", "reloaded"),
        ("2026-09", "reloaded"),
    ]
    for period in (AUG, SEPT):
        s = state(owner_sql, conn, period)
        assert (s["mapping"], s["web_hours"]) == (NEW, Decimal(period.days * 24))
    assert state(owner_sql, conn, MARCH)["mapping"] == OLD  # outside the lookback: kept
    assert follow_ups(deferred) == [
        (jobs.RECONCILE_TASK, "2026-08-01"),
        (jobs.RECONCILE_TASK, "2026-09-01"),
        ("budgets", None),
        ("anomalies", None),
        ("costmap.cost", None),
        ("analysis", None),
    ]

    # July is not in the bucket: not tried again for this mapping, so nothing is queued.
    earlier(owner_sql, conn, hours=48)
    assert await stale(tenant, conn) == []
    deferred.clear()
    assert await jobs.poll(0) == 1
    assert [d["name"] for d in deferred] == [jobs.INGEST_TASK]


def follow_ups(seen: list[dict[str, Any]]) -> list[tuple[str, str | None]]:
    """The jobs queued after a reload, by kind."""
    out: list[tuple[str, str | None]] = []
    for d in seen:
        name = d["name"]
        if name == jobs.RECONCILE_TASK:
            out.append((name, d["billing_period"]))
        elif "budget" in name:
            out.append(("budgets", None))
        elif "anomal" in name:
            out.append(("anomalies", None))
        elif name.endswith("costmap.cost"):
            out.append(("costmap.cost", None))
        elif name.endswith("costmap.report"):
            out.append(("costmap.report", d["group_id"]))
        elif "analysis" in name:
            out.append(("analysis", None))
        else:
            out.append((name, None))
    return out


def _only(*keep: str) -> Any:
    real = jobs._connections

    async def mine(with_export: bool) -> list[tuple[str, str]]:
        return [r for r in await real(with_export) if r[0] in keep or r[1] in keep]

    return mine


async def test_the_poll_leaves_up_to_date_recent_locked_and_other_cloud_connections(
    client: AsyncClient, login, owner_sql, s3, monkeypatch, deferred
) -> None:  # type: ignore[no-untyped-def]
    s3.put(SEPT, generate(SEPT).table)
    current, current_conn, _ = await connected(client, login, owner_sql)
    await service.ingest_connection(uuid.UUID(current), uuid.UUID(current_conn))
    # Another cloud's months carry its own mapping version, never the CUR one: not stale.
    other, other_conn, _ = await connected(client, login, owner_sql)
    await load_under_cur2_focus_1(other, other_conn, monkeypatch)
    owner_sql("UPDATE cloud_connection SET provider = 'azure' WHERE id = %s", other_conn)
    async with get_sessionmaker()() as session, session.begin():
        await scope(session, tenant_id=uuid.UUID(other))
        assert await reload.stale_periods(session, uuid.UUID(other_conn)) == []
    recent, recent_conn, _ = await connected(client, login, owner_sql)
    await load_under_cur2_focus_1(recent, recent_conn, monkeypatch)
    # An admin reloaded one month 20 minutes ago: the hourly limit holds the automatic one.
    owner_sql(
        "INSERT INTO sync_run (id, tenant_id, connection_id, job_type, scope, status, started_at, "
        "finished_at) VALUES (%s, %s, %s, 'cur.reload', %s, 'succeeded', "
        "now() - interval '20 minutes', now())",
        str(uuid.uuid4()), recent, recent_conn,
        json.dumps({"period": "2026-08",
                    "periods": [{"period": "2026-08", "outcome": "unchanged"}]}),
    )  # fmt: skip
    locked, locked_conn, _ = await connected(client, login, owner_sql)
    await load_under_cur2_focus_1(locked, locked_conn, monkeypatch)
    monkeypatch.setattr(jobs, "_connections", _only(current, recent, locked, other))

    async with get_sessionmaker()() as session, session.begin():
        # A manual reload request holds the connection's reload lock meanwhile.
        await session.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))"),
            {"k": f"reload:{locked_conn}"},
        )
        assert await jobs.poll(0) == 4
    assert sorted(d["name"] for d in deferred) == [jobs.INGEST_TASK] * 4
    assert tried(owner_sql, locked_conn) == []
    # The lock gone, the next poll queues it; the recent one waits for its hour.
    deferred.clear()
    assert await jobs.poll(0) == 4
    queued = [d["connection_id"] for d in deferred if d["name"] == jobs.RELOAD_TASK]
    assert queued == [locked_conn]


async def test_a_month_that_failed_is_tried_again_a_day_later_three_times(
    client: AsyncClient, login, owner_sql, s3, monkeypatch, deferred
) -> None:  # type: ignore[no-untyped-def]
    tenant, conn, _ = await connected(client, login, owner_sql)
    s3.put(SEPT, generate(SEPT).table)
    await load_under_cur2_focus_1(tenant, conn, monkeypatch)
    # The delivery now lacks a row: it fails the completeness check every time it is read.
    manifest = next(k for k in s3.objects if k.endswith("Manifest.json"))
    body = json.loads(s3.objects[manifest])
    body["additionalInfo"]["rowCount"] += 1
    s3.objects[manifest] = json.dumps(body).encode()
    for attempt in range(1, reload.MAX_TRIES + 1):
        assert await stale(tenant, conn) == months(SEPT), attempt
        assert await reload.queue_mapping_reload(uuid.UUID(tenant), uuid.UUID(conn))
        assert await jobs.reload(tenant, conn, "", reason=reload.MAPPING_CHANGE) == "failed"
        assert state(owner_sql, conn)["mapping"] == OLD  # the loaded month stays
        # Within the day: not again.
        earlier(owner_sql, conn, hours=2)
        assert await stale(tenant, conn) == []
        earlier(owner_sql, conn, hours=24)
    assert await stale(tenant, conn) == []  # three tries: left for an admin's reload
    assert len(tried(owner_sql, conn)) == reload.MAX_TRIES
    # A failed automatic reload read a bill: it counts towards the hourly limit (#lead 15).
    assert all(row[0] == "failed" for row in tried(owner_sql, conn))


async def test_nothing_left_when_the_worker_starts(
    client: AsyncClient, login, owner_sql, s3, monkeypatch, deferred
) -> None:  # type: ignore[no-untyped-def]
    """The ingest queued before it loaded a new version of the month under the new mapping:
    the reload reads nothing, and does not hold the hourly limit."""
    tenant, conn, headers = await connected(client, login, owner_sql)
    s3.put(SEPT, generate(SEPT).table)
    await load_under_cur2_focus_1(tenant, conn, monkeypatch)
    assert await reload.queue_mapping_reload(uuid.UUID(tenant), uuid.UUID(conn))
    s3.put(SEPT, generate(SEPT).table, version="v2")
    assert (await service.ingest_connection(uuid.UUID(tenant), uuid.UUID(conn))).loaded == [
        "2026-09@2026-09-v2"
    ]
    deferred.clear()
    assert await jobs.reload(tenant, conn, "", reason=reload.MAPPING_CHANGE) == "succeeded"
    assert deferred == []
    assert tried(owner_sql, conn) == [("succeeded", "mapping_change", NEW, [])]
    status = (
        await client.get(f"/v1/tenants/{tenant}/connections/{conn}/reload", headers=headers)
    ).json()
    assert (status["status"], status["periods"], status["nextAllowedAt"]) == (
        "succeeded", [], None
    )  # fmt: skip
    assert (status.get("held"), status["triesLeft"]) == ([], None)  # nothing left: nothing waits


async def test_a_mapping_reload_of_another_cloud_is_skipped(
    client: AsyncClient, login, owner_sql
) -> None:  # type: ignore[no-untyped-def]
    tenant, conn, _ = await connected(client, login, owner_sql)
    owner_sql("UPDATE cloud_connection SET provider = 'azure' WHERE id = %s", conn)
    result = await reload.reload_connection(
        uuid.UUID(tenant), uuid.UUID(conn), reason=reload.MAPPING_CHANGE
    )
    assert result.status == "skipped"


# --- 3. every follow-up, on both paths ----------------------------------------------------


async def test_a_requested_reload_chains_the_same_follow_ups(
    client: AsyncClient, login, owner_sql, s3, monkeypatch, deferred
) -> None:  # type: ignore[no-untyped-def]
    tenant, conn, _ = await connected(client, login, owner_sql)
    owner_sql("UPDATE cloud_connection SET map_access = 'on' WHERE id = %s", conn)
    s3.put(SEPT, generate(SEPT).table)
    await load_under_cur2_focus_1(tenant, conn, monkeypatch)
    assert await jobs.reload(tenant, conn, "2026-09") == "succeeded"
    assert follow_ups(deferred) == [
        (jobs.RECONCILE_TASK, "2026-09-01"),
        ("budgets", None),
        ("anomalies", None),
        ("costmap.cost", None),
        ("analysis", None),
    ]
    assert tried(owner_sql, conn)[0][1] == "requested"


async def test_the_cost_run_after_a_reload_queues_the_s5b_reports(monkeypatch, deferred) -> None:  # type: ignore[no-untyped-def]
    """Queued, the chain is reload -> ``_after_new_bills`` -> ``costmap.cost`` -> ``cost_run``
    -> the reports. ``test_mapping_reload_end_to_end`` (automatic) and
    ``test_a_requested_reload_chains_the_same_follow_ups`` (requested) assert that a reload
    queues ``costmap.cost``; this test asserts the last step: the cost run queues each
    confirmed application's report."""
    from cloudoptics.costmap import costs as map_costs
    from cloudoptics.costmap import deploy_jobs, split_data
    from cloudoptics.costmap import jobs as costmap_jobs

    reports: list[tuple[uuid.UUID, uuid.UUID]] = []

    async def costed(*_: Any, **__: Any) -> str:
        return "costed"

    async def nothing(*_: Any, **__: Any) -> None:
        return None

    async def defer_reports(tenant_id: uuid.UUID, connection_id: uuid.UUID) -> int:
        reports.append((tenant_id, connection_id))
        return 1

    monkeypatch.setattr(map_costs, "compute_costs", costed)
    monkeypatch.setattr(split_data, "daily_check", nothing)
    monkeypatch.setattr(deploy_jobs, "defer_reports", defer_reports)
    t, c = uuid.uuid4(), uuid.uuid4()
    assert await costmap_jobs.cost_run(str(t), str(c)) == "costed"
    assert reports == [(t, c)]


async def test_the_inline_reload_also_queues_the_s5b_reports(app, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """Inline (``after_reload_inline``, the manual route): reconciliation of each month,
    budgets, anomalies, the map's costs, the S5b reports, then the analysis, in that order."""
    import cloudoptics.analysis.engine as engine
    import cloudoptics.anomalies.service as anomalies
    import cloudoptics.budgets.service as budgets
    import cloudoptics.providers as providers
    from cloudoptics.costmap import costs as map_costs
    from cloudoptics.costmap import deploy_jobs
    from cloudoptics.costmap import jobs as costmap_jobs

    calls: list[str] = []

    class Check:
        async def reconcile(self, tenant_id: Any, connection_id: Any, period: date) -> str:
            calls.append(f"reconcile {period:%Y-%m}")
            return "ok"

    async def capability(*_: Any) -> Check:
        return Check()

    def record(name: str, result: Any = None) -> Any:
        async def run(*_: Any, **__: Any) -> Any:
            calls.append(name)
            return result

        return run

    async def on(*_: Any) -> bool:
        return True

    monkeypatch.setattr(providers, "capability_for", capability)
    monkeypatch.setattr(budgets, "alert_budgets", record("budgets"))
    monkeypatch.setattr(anomalies, "detect_and_alert", record("anomalies"))
    monkeypatch.setattr(costmap_jobs, "_map_on", on)
    monkeypatch.setattr(map_costs, "compute_costs", record("costs", "costed"))
    monkeypatch.setattr(deploy_jobs, "defer_reports", record("reports", 1))
    monkeypatch.setattr(engine, "run_analysis", record("analysis"))
    await reload.after_reload_inline(uuid.uuid4(), uuid.uuid4(), months(SEPT, AUG))
    assert calls == [
        "reconcile 2026-08", "reconcile 2026-09", "budgets", "anomalies", "costs", "reports",
        "analysis",
    ]  # fmt: skip

    # Not costed (no map yet, no bills): no report.
    calls.clear()
    monkeypatch.setattr(map_costs, "compute_costs", record("costs", "no_map"))
    await reload.after_reload_inline(uuid.uuid4(), uuid.uuid4(), months(SEPT))
    assert "reports" not in calls


async def test_a_failed_report_queue_does_not_stop_the_inline_reload(monkeypatch, caplog) -> None:  # type: ignore[no-untyped-def]
    from cloudoptics.costmap import costs as map_costs
    from cloudoptics.costmap import deploy_jobs
    from cloudoptics.costmap import jobs as costmap_jobs

    async def on(*_: Any) -> bool:
        return True

    async def costed(*_: Any, **__: Any) -> str:
        return "costed"

    async def boom(*_: Any) -> int:
        raise RuntimeError("secret-customer-detail")

    monkeypatch.setattr(costmap_jobs, "_map_on", on)
    monkeypatch.setattr(map_costs, "compute_costs", costed)
    monkeypatch.setattr(deploy_jobs, "defer_reports", boom)
    connection = uuid.uuid4()
    assert await costmap_jobs.cost_after_reload_inline(uuid.uuid4(), connection) == "costed"
    assert str(connection) in caplog.text and "RuntimeError" in caplog.text
    assert "secret-customer-detail" not in caplog.text


# --- review #240 round 1 --------------------------------------------------------------------
#
# Sources (read 30 Dec 2026): Procrastinate "Ensure tasks don't accumulate in the queue"
# (queueing locks): "``queueing_lock`` allows a single job in ``todo`` status. Meanwhile, it
# allows multiple jobs to be in ``doing`` status", and deferring while one waits "will result in
# an ``AlreadyEnqueued`` exception". Amazon S3 API Reference, ``Error`` (the error codes; the old
# ErrorResponses.html now redirects there): NoSuchKey "The specified key does not exist." 404;
# SlowDown "Reduce your request rate." 503; InternalError "We encountered an internal error.
# Please try again." 500; AccessDenied 403. RFC 9110 §15.5.10: 409 "a conflict with the current
# state of the target resource ... the user might be able to resolve the conflict and resubmit".


def _client_error(code: str, op: str) -> ClientError:
    """What botocore raises for an S3 error response."""
    return ClientError({"Error": {"Code": code, "Message": code}}, op)


def runs(owner_sql: Sql, conn: str) -> list[tuple[Any, ...]]:
    """The connection's reloads: status, error code, reason and month asked for."""
    return owner_sql(
        "SELECT status, error_code, scope->>'reason', scope->>'period' FROM sync_run "
        "WHERE connection_id = %s AND job_type = 'cur.reload' ORDER BY started_at",
        conn,
    )


def waiting(owner_sql: Sql, conn: str) -> list[dict[str, Any]]:
    """The connection's reload jobs waiting in the real Procrastinate queue."""
    return [
        args
        for (args,) in owner_sql(
            "SELECT args FROM procrastinate_jobs WHERE status = 'todo' "
            "AND task_name = 'ingestion:cur.reload' AND args->>'connection_id' = %s ORDER BY id",
            conn,
        )
    ]


async def reload_status(client: AsyncClient, tenant: str, conn: str, headers: Any) -> Any:
    return (
        await client.get(f"/v1/tenants/{tenant}/connections/{conn}/reload", headers=headers)
    ).json()


@pytest.mark.parametrize("asked", ["2026-03", None], ids=["one month", "all months"])
async def test_a_request_while_the_automatic_reload_waits_is_refused_not_folded(
    client: AsyncClient, login, owner_sql, s3, monkeypatch, asked: str | None
) -> None:  # type: ignore[no-untyped-def]
    """B1: the automatic reload waits in the queue past the hour (the worker busy, or behind the
    connection's ingest). An admin's request cannot be queued beside it: it is refused (409),
    nothing is recorded for it, the next poll adds no row either, and the waiting job runs as
    itself (on the real queue)."""
    tenant, conn, headers = await connected(client, login, owner_sql)
    for period in (MARCH, AUG, SEPT):
        s3.put(period, generate(period).table)
    await load_under_cur2_focus_1(tenant, conn, monkeypatch)
    monkeypatch.setattr(get_settings(), "jobs_mode", "queue")
    assert await reload.queue_mapping_reload(uuid.UUID(tenant), uuid.UUID(conn))
    earlier(owner_sql, conn, hours=2)

    body = {"period": asked} if asked else None
    r = await client.post(
        f"/v1/tenants/{tenant}/connections/{conn}/reload", json=body, headers=headers
    )
    assert r.status_code == 409, r.text
    assert r.json()["code"] == "reload_queued"
    assert "already queued" in r.json()["title"]
    assert runs(owner_sql, conn) == [("running", None, "mapping_change", None)]
    assert owner_sql(
        "SELECT count(*) FROM audit_log WHERE tenant_id = %s "
        "AND action = 'ingestion.reload_requested'",
        tenant,
    ) == [(0,)]
    # The next poll finds the job still waiting: nothing is queued and the row it added goes.
    assert not await reload.queue_mapping_reload(uuid.UUID(tenant), uuid.UUID(conn))
    assert runs(owner_sql, conn) == [("running", None, "mapping_change", None)]
    [args] = waiting(owner_sql, conn)
    assert args["reason"] == reload.MAPPING_CHANGE

    assert await jobs.reload(**args) == "succeeded"
    assert runs(owner_sql, conn) == [("succeeded", None, "mapping_change", None)]
    status = await reload_status(client, tenant, conn, headers)
    assert (status["reason"], status["period"]) == ("mapping_change", None)


async def test_a_job_takes_over_only_the_row_of_its_own_request(
    client: AsyncClient, login, owner_sql, s3, monkeypatch, deferred
) -> None:  # type: ignore[no-untyped-def]
    """B1: a job takes over a queued row only when the reason and the month match. The
    automatic job (all months), and an admin's reload of another month, leave an admin's
    queued requests alone, March and all months, which then run as asked."""
    tenant, conn, _ = await connected(client, login, owner_sql)
    for period in (MARCH, AUG, SEPT):
        s3.put(period, generate(period).table)
    await load_under_cur2_focus_1(tenant, conn, monkeypatch)
    t, c = uuid.UUID(tenant), uuid.UUID(conn)
    for month in (MARCH.start.date(), None):  # an admin asked for March, then all months
        async with get_sessionmaker()() as session, session.begin():
            await scope(session, tenant_id=t)
            await reload.queue_run(session, t, c, month)

    assert await jobs.reload(tenant, conn, "", reason=reload.MAPPING_CHANGE) == "succeeded"
    assert runs(owner_sql, conn) == [
        ("running", None, "requested", "2026-03"),
        ("running", None, "requested", None),
        ("succeeded", None, "mapping_change", None),
    ]
    assert await jobs.reload(tenant, conn, "2026-09") == "succeeded"  # unchanged by now
    assert runs(owner_sql, conn) == [
        ("running", None, "requested", "2026-03"),
        ("running", None, "requested", None),
        ("succeeded", None, "mapping_change", None),
        ("succeeded", None, "requested", "2026-09"),
    ]
    assert await jobs.reload(tenant, conn, "2026-03") == "succeeded"
    assert await jobs.reload(tenant, conn, "") == "succeeded"
    assert runs(owner_sql, conn) == [
        ("succeeded", None, "requested", "2026-03"),
        ("succeeded", None, "requested", None),
        ("succeeded", None, "mapping_change", None),
        ("succeeded", None, "requested", "2026-09"),
    ]
    assert state(owner_sql, conn, MARCH)["mapping"] == NEW


async def test_the_job_is_queued_after_its_running_row_commits(
    client: AsyncClient, login, owner_sql, s3, monkeypatch, deferred
) -> None:  # type: ignore[no-untyped-def]
    """N3: the worker may start a job as soon as it is queued, so its ``running`` row is
    committed first (the poll and the route); a queue that fails leaves no row running."""
    from cloudoptics.platform.jobs import JobQueueBusyError

    tenant, conn, headers = await connected(client, login, owner_sql)
    s3.put(SEPT, generate(SEPT).table)
    await load_under_cur2_focus_1(tenant, conn, monkeypatch)
    t, c = uuid.UUID(tenant), uuid.UUID(conn)
    fake = jobs.defer_once
    seen: list[list[tuple[Any, ...]]] = []

    async def watching(app, name, lock, run_lock=None, **kwargs):  # type: ignore[no-untyped-def]
        if name == jobs.RELOAD_TASK:
            seen.append(runs(owner_sql, conn))  # another connection: committed rows only
        return await fake(app, name, lock, run_lock, **kwargs)

    monkeypatch.setattr(jobs, "defer_once", watching)
    assert await reload.queue_mapping_reload(t, c)
    earlier(owner_sql, conn, hours=2)
    base = f"/v1/tenants/{tenant}/connections/{conn}/reload"
    assert (await client.post(base, json={"period": "2026-09"}, headers=headers)).status_code == 202
    assert seen == [
        [("running", None, "mapping_change", None)],
        [("running", None, "mapping_change", None), ("running", None, "requested", "2026-09")],
    ]

    async def busy(*_: Any, **__: Any) -> bool:
        raise JobQueueBusyError

    monkeypatch.setattr(jobs, "defer_once", busy)
    owner_sql("DELETE FROM sync_run WHERE connection_id = %s", conn)
    with pytest.raises(JobQueueBusyError):
        await reload.queue_mapping_reload(t, c)
    assert runs(owner_sql, conn) == [("failed", "not_queued", "mapping_change", None)]
    earlier(owner_sql, conn, hours=2)
    r = await client.post(base, json={"period": "2026-09"}, headers=headers)
    assert r.status_code == 503 and r.json()["code"] == "busy"
    assert runs(owner_sql, conn)[-1] == ("failed", "not_queued", "requested", "2026-09")


async def test_a_manifest_that_could_not_be_read_is_failed_and_tried_again(
    client: AsyncClient, login, owner_sql, s3, monkeypatch, deferred
) -> None:  # type: ignore[no-untyped-def]
    """S1: S3 answers SlowDown for September's manifest once. The month is ``failed`` with the
    code, not ``not_in_bucket`` (final for the mapping): a day later it is reloaded."""
    tenant, conn, _ = await connected(client, login, owner_sql)
    for period in (AUG, SEPT):
        s3.put(period, generate(period).table)
    await load_under_cur2_focus_1(tenant, conn, monkeypatch)
    t, c = uuid.UUID(tenant), uuid.UUID(conn)
    real = s3.read_text

    def slow_down(key: str) -> str:
        if "BILLING_PERIOD=2026-09" in key and key.endswith("Manifest.json"):
            raise _client_error("SlowDown", "GetObject")
        return real(key)

    monkeypatch.setattr(s3, "read_text", slow_down)
    assert await reload.queue_mapping_reload(t, c)
    assert await jobs.reload(tenant, conn, "", reason=reload.MAPPING_CHANGE) == "partial"
    [run] = tried(owner_sql, conn)
    assert [(p["period"], p["outcome"], p["detail"]) for p in run[3]] == [
        ("2026-08", "reloaded", None),
        ("2026-09", "failed", "Could not read the export's manifest (SlowDown)"),
    ]

    monkeypatch.setattr(s3, "read_text", real)  # S3 answers again
    earlier(owner_sql, conn, hours=2)
    assert await stale(tenant, conn) == []  # within the day: not yet
    earlier(owner_sql, conn, hours=24)
    assert await stale(tenant, conn) == months(SEPT)
    assert await reload.queue_mapping_reload(t, c)
    assert await jobs.reload(tenant, conn, "", reason=reload.MAPPING_CHANGE) == "succeeded"
    assert state(owner_sql, conn, SEPT)["mapping"] == NEW


async def test_a_data_file_that_could_not_be_read_is_tried_again(
    client: AsyncClient, login, owner_sql, s3, monkeypatch, deferred
) -> None:  # type: ignore[no-untyped-def]
    """The control for S1: a data file S3 could not give is ``failed`` and tried again."""
    tenant, conn, _ = await connected(client, login, owner_sql)
    s3.put(SEPT, generate(SEPT).table)
    await load_under_cur2_focus_1(tenant, conn, monkeypatch)
    real = s3.download

    def slow_down(key: str, dest: Any, max_bytes: int | None = None) -> Any:
        raise _client_error("SlowDown", "GetObject")

    monkeypatch.setattr(s3, "download", slow_down)
    assert await reload.queue_mapping_reload(uuid.UUID(tenant), uuid.UUID(conn))
    assert await jobs.reload(tenant, conn, "", reason=reload.MAPPING_CHANGE) == "failed"
    [run] = tried(owner_sql, conn)
    assert [(p["period"], p["outcome"]) for p in run[3]] == [("2026-09", "failed")]
    monkeypatch.setattr(s3, "download", real)
    earlier(owner_sql, conn, hours=26)
    assert await stale(tenant, conn) == months(SEPT)


@pytest.mark.parametrize(
    ("code", "outcome"),
    [
        ("SlowDown", "failed"),
        ("InternalError", "failed"),
        ("AccessDenied", "failed"),
        ("NoSuchKey", "not_in_bucket"),
    ],
)
@pytest.mark.parametrize("asked", [SEPT.start.date(), None], ids=["one month", "all months"])
async def test_only_a_manifest_that_is_gone_is_not_in_the_bucket(
    client: AsyncClient,
    login,
    owner_sql,
    s3,
    monkeypatch,
    code: str,
    outcome: str,
    asked: date | None,
) -> None:  # type: ignore[no-untyped-def]
    """S1 on the admin's path too: only NoSuchKey (404, the key does not exist) means the
    month's export is gone; any other answer is a failure of this read, with its code."""
    tenant, conn, _ = await connected(client, login, owner_sql)
    s3.put(SEPT, generate(SEPT).table)
    await load_under_cur2_focus_1(tenant, conn, monkeypatch)

    def refuse(key: str) -> str:
        raise _client_error(code, "GetObject")

    monkeypatch.setattr(s3, "read_text", refuse)
    result = await reload.reload_connection(uuid.UUID(tenant), uuid.UUID(conn), asked)
    assert [(p.period, p.outcome) for p in result.periods] == [(SEPT.start.date(), outcome)]
    if outcome == "failed":
        assert result.periods[0].detail == f"Could not read the export's manifest ({code})"


async def test_a_bucket_that_cannot_be_listed_is_tried_three_times(
    client: AsyncClient, login, owner_sql, s3, monkeypatch, deferred
) -> None:  # type: ignore[no-untyped-def]
    """S2: a listing refused (the bucket policy changed) fails before any month is read. The
    run counts as a try of each month it was queued for: a day apart, three times, then the
    automatic reload stops for this mapping and the page says so."""
    tenant, conn, headers = await connected(client, login, owner_sql)
    s3.put(SEPT, generate(SEPT).table)
    await load_under_cur2_focus_1(tenant, conn, monkeypatch)
    t, c = uuid.UUID(tenant), uuid.UUID(conn)

    def denied(prefix: str) -> list[str]:
        raise _client_error("AccessDenied", "ListObjectsV2")

    monkeypatch.setattr(s3, "list_keys", denied)
    left: list[int | None] = []
    for _ in range(16):  # four days of 6-hourly polls
        if await reload.queue_mapping_reload(t, c):
            assert await jobs.reload(tenant, conn, "", reason=reload.MAPPING_CHANGE) == "failed"
            status = await reload_status(client, tenant, conn, headers)
            assert (status["status"], status["periods"]) == ("failed", [])
            left.append(status["triesLeft"])
        earlier(owner_sql, conn, hours=6)
    assert left == [2, 1, 0]
    assert [r[0] for r in tried(owner_sql, conn)] == ["failed"] * reload.MAX_TRIES
    assert await stale(tenant, conn) == []


async def test_tries_left_counts_the_failed_months_only(
    client: AsyncClient, login, owner_sql, s3, monkeypatch, deferred
) -> None:  # type: ignore[no-untyped-def]
    tenant, conn, headers = await connected(client, login, owner_sql)
    s3.put(SEPT, generate(SEPT).table)
    await load_under_cur2_focus_1(tenant, conn, monkeypatch)
    assert await reload.queue_mapping_reload(uuid.UUID(tenant), uuid.UUID(conn))
    assert await jobs.reload(tenant, conn, "", reason=reload.MAPPING_CHANGE) == "succeeded"
    assert (await reload_status(client, tenant, conn, headers))["triesLeft"] is None
    # An admin's failed reload is not retried on its own.
    owner_sql("DELETE FROM sync_run WHERE connection_id = %s", conn)
    s3.remove(SEPT)
    s3.put(SEPT, generate(SEPT).table, version="v9")
    manifest = next(k for k in s3.objects if k.endswith("Manifest.json"))
    body = json.loads(s3.objects[manifest])
    body["additionalInfo"]["rowCount"] += 1
    s3.objects[manifest] = json.dumps(body).encode()
    assert await jobs.reload(tenant, conn, "2026-09") == "failed"
    assert (await reload_status(client, tenant, conn, headers))["triesLeft"] is None


async def test_the_switch_off_leaves_the_bills_alone(
    client: AsyncClient, login, owner_sql, s3, monkeypatch, deferred
) -> None:  # type: ignore[no-untyped-def]
    """S4: ``CLOUDOPTICS_MAPPING_RELOAD_ENABLED`` is off by default. Off, the poll queues no
    automatic reload, and one queued before it went off reloads nothing; an admin's Reload
    bills works either way."""
    from cloudoptics.platform.settings import Settings

    assert Settings.model_fields["mapping_reload_enabled"].default is False
    monkeypatch.setattr(get_settings(), "mapping_reload_enabled", False)
    tenant, conn, headers = await connected(client, login, owner_sql)
    s3.put(SEPT, generate(SEPT).table)
    await load_under_cur2_focus_1(tenant, conn, monkeypatch)
    t, c = uuid.UUID(tenant), uuid.UUID(conn)
    monkeypatch.setattr(jobs, "_connections", _only(tenant, conn))
    assert await jobs.poll(0) == 1
    assert [d["name"] for d in deferred] == [jobs.INGEST_TASK]
    assert not await reload.queue_mapping_reload(t, c)
    assert tried(owner_sql, conn) == []

    # Queued while it was on, run after it went off: nothing is reloaded, nor counted.
    monkeypatch.setattr(get_settings(), "mapping_reload_enabled", True)
    assert await reload.queue_mapping_reload(t, c)
    monkeypatch.setattr(get_settings(), "mapping_reload_enabled", False)
    assert await jobs.reload(tenant, conn, "", reason=reload.MAPPING_CHANGE) == "skipped"
    assert state(owner_sql, conn)["mapping"] == OLD
    assert runs(owner_sql, conn) == [("failed", "switched_off", "mapping_change", None)]
    status = await reload_status(client, tenant, conn, headers)
    assert status["error"] == "Automatic reloads are switched off: nothing was reloaded."
    assert status["nextAllowedAt"] is None  # it read no bill
    async with get_sessionmaker()() as session, session.begin():
        await scope(session, tenant_id=t)
        tries = await reload.stale_periods(session, c, date(2026, 12, 26))
    assert tries == months(SEPT)  # not counted as a try

    # The admin's Reload bills.
    base = f"/v1/tenants/{tenant}/connections/{conn}/reload"
    assert (await client.post(base, json={"period": "2026-09"}, headers=headers)).status_code == 202
    assert await jobs.reload(tenant, conn, "2026-09") == "succeeded"
    assert state(owner_sql, conn)["mapping"] == NEW


# --- review #240 round 2 --------------------------------------------------------------------


def test_the_try_predicate_is_the_same_in_both_queries() -> None:
    """``STALE_SQL`` and ``TRIES_SQL`` count tries by one predicate, written out in each
    (``text()`` takes no SQL built by concatenation): the two copies stay the same."""
    tries = reload.TRIES_SQL.split(" mo WHERE ", 1)[1]
    stale_sql = reload.STALE_SQL.split("FROM sync_run r WHERE ", 1)[1].split(" HAVING ", 1)[0]
    assert tries == stale_sql
    assert "r.scope->>'queued' IS DISTINCT FROM 'true'" in tries


MONTH_OF_B = "to_char(b.billing_period, 'YYYY-MM')"


def test_held_reads_the_months_stale_reads() -> None:
    """``HELD_SQL`` is ``STALE_SQL``'s months (the latest good batch per month under another
    mapping, from :since, an AWS connection's) less those found gone from the bucket. Each
    writes that base out (``text()`` takes no SQL built by concatenation): the two copies stay
    the same, so a month never waits in one list and is missing from the other. What each
    leaves out is read from the same runs (this connection, job, reason and mapping) and the
    same "not_in_bucket" outcome for that month, so HELD holds exactly what STALE stops on."""
    end = " AND NOT EXISTS (SELECT 1 FROM sync_run r WHERE "
    stale_only = f"CROSS JOIN LATERAL (SELECT {MONTH_OF_B} AS m) mo "  # mo.m: the month of b
    stale = reload.STALE_SQL.split(end, 1)
    held = reload.HELD_SQL.split(end, 1)
    assert len(stale) == len(held) == 2  # each has its base, then what it leaves out
    assert stale_only in stale[0]
    assert held[0] == stale[0].replace(stale_only, "", 1)
    for part in ("status = 'succeeded'", "b.mapping_version <> :mapping", ">= :since", "'aws'"):
        assert part in held[0]
    # What HELD leaves out is what STALE leaves out for good: the month found gone from the
    # bucket by an automatic run of this connection for this mapping (review #254 N6).
    runs = (
        "r.connection_id = :c AND r.job_type = :job",
        "r.scope->>'reason' = :reason AND r.scope->>'mapping' = :mapping AND ",
    )
    for tail in (held[1], stale[1]):
        assert tail.startswith(runs[0]) and runs[1] in tail, tail
    gone = (
        "r.scope->'periods' @> jsonb_build_array(jsonb_build_object('period', {m}, "
        "'outcome', 'not_in_bucket'))"
    )
    assert f"{runs[1]}{gone.format(m=MONTH_OF_B)}) ORDER BY" in held[1]
    assert f"HAVING bool_or(coalesce({gone.format(m='mo.m')}, false)) OR " in stale[1]


async def test_a_run_cut_off_tries_only_the_month_it_was_reading(
    client: AsyncClient, login, owner_sql, s3, monkeypatch, deferred
) -> None:  # type: ignore[no-untyped-def]
    """N5 (the review's probe R4): a run cut off while it reads a month (the job deadline, a
    worker crash; here an error that is not a load error) is a try of that month only, at once:
    the next poll, 90 minutes on, leaves August for a day and reloads September, which the run
    never reached. August then cuts off a run a day for its other two tries, and is left."""
    tenant, conn, headers = await connected(client, login, owner_sql)
    for period in (AUG, SEPT):
        s3.put(period, generate(period).table)
    await load_under_cur2_focus_1(tenant, conn, monkeypatch)
    t, c = uuid.UUID(tenant), uuid.UUID(conn)
    real = reload.load_export

    def cut_off_in_august(source: Any, manifest: Any, *args: Any, **kwargs: Any) -> Any:
        if manifest.billing_period == AUG.start.date():
            raise asyncio.CancelledError("cut off")  # the job deadline: the run stops here
        return real(source, manifest, *args, **kwargs)

    monkeypatch.setattr(reload, "load_export", cut_off_in_august)
    seen: list[str] = []

    async def poll() -> None:
        if await reload.queue_mapping_reload(t, c):
            try:
                seen.append(await jobs.reload(tenant, conn, "", reason=reload.MAPPING_CHANGE))
            except asyncio.CancelledError:
                seen.append("cut off")

    await poll()
    assert seen == ["cut off"]
    owner_sql(
        "UPDATE sync_run SET started_at = started_at - interval '90 minutes' "
        "WHERE connection_id = %s",
        conn,
    )  # past the hourly limit, within STALE_AFTER: the cut-off run still shows running
    await poll()
    assert seen == ["cut off", "succeeded"]
    assert state(owner_sql, conn, SEPT)["mapping"] == NEW
    for day in range(4):  # four days of polls
        earlier(owner_sql, conn, hours=25)
        await poll()
        if day == 2:
            # Nothing queued: the run cut off on August's third try, shown running a day on.
            status = await reload_status(client, tenant, conn, headers)
            assert (status["status"], status["triesLeft"]) == ("failed", 0)
    assert seen == ["cut off", "succeeded", "cut off", "cut off"]
    assert (
        owner_sql(
            "SELECT scope->'attempted' FROM sync_run WHERE connection_id = %s "
            "AND error_code = 'interrupted' ORDER BY started_at",
            conn,
        )
        == [(["2026-08"],)] * 2
    )
    assert state(owner_sql, conn, AUG)["mapping"] == OLD
    assert await stale(tenant, conn) == []


async def test_tries_left_of_a_run_cut_off_are_the_month_it_was_reading(
    client: AsyncClient, login, owner_sql, s3, monkeypatch, deferred
) -> None:  # type: ignore[no-untyped-def]
    """N5 on the page: a run cut off in August, set out to reload August and September, shows
    August's tries left (2), not September's (3, never tried)."""
    tenant, conn, headers = await connected(client, login, owner_sql)
    for period in (AUG, SEPT):
        s3.put(period, generate(period).table)
    await load_under_cur2_focus_1(tenant, conn, monkeypatch)
    real = reload.load_export

    def cut_off_in_august(source: Any, manifest: Any, *args: Any, **kwargs: Any) -> Any:
        if manifest.billing_period == AUG.start.date():
            raise asyncio.CancelledError("cut off")
        return real(source, manifest, *args, **kwargs)

    monkeypatch.setattr(reload, "load_export", cut_off_in_august)
    assert await reload.queue_mapping_reload(uuid.UUID(tenant), uuid.UUID(conn))
    with pytest.raises(asyncio.CancelledError):
        await jobs.reload(tenant, conn, "", reason=reload.MAPPING_CHANGE)
    earlier(owner_sql, conn, hours=3)  # still shown running past STALE_AFTER: cut off
    [(scope_row,)] = owner_sql(
        "SELECT scope FROM sync_run WHERE connection_id = %s AND job_type = 'cur.reload'", conn
    )
    assert (scope_row["stale"], scope_row["attempted"]) == (["2026-08", "2026-09"], ["2026-08"])
    status = await reload_status(client, tenant, conn, headers)
    assert (status["status"], status["triesLeft"]) == ("failed", 2)


async def test_a_run_that_never_started_is_no_try(
    client: AsyncClient, login, owner_sql, s3, monkeypatch, deferred
) -> None:  # type: ignore[no-untyped-def]
    """N6 (the review's probe R5): a run whose job could not be queued, or whose queued job
    never came (its row interrupted hours later), read nothing. It is no try, and the page says
    the poll asks again instead of counting down."""
    from cloudoptics.platform.jobs import JobQueueBusyError

    tenant, conn, headers = await connected(client, login, owner_sql)
    s3.put(SEPT, generate(SEPT).table)
    await load_under_cur2_focus_1(tenant, conn, monkeypatch)
    t, c = uuid.UUID(tenant), uuid.UUID(conn)
    fake = jobs.defer_once

    async def busy(*_: Any, **__: Any) -> bool:
        raise JobQueueBusyError

    monkeypatch.setattr(jobs, "defer_once", busy)
    with pytest.raises(JobQueueBusyError):
        await reload.queue_mapping_reload(t, c)
    monkeypatch.setattr(jobs, "defer_once", fake)
    status = await reload_status(client, tenant, conn, headers)
    assert status["triesLeft"] is None
    assert status["error"] == reload.AUTOMATIC_ERRORS["not_queued"]
    earlier(owner_sql, conn, hours=7)  # the next poll
    assert await stale(tenant, conn) == months(SEPT)

    # A queued row whose job never came: the next reload that starts after STALE_AFTER marks it
    # interrupted. Still no try.
    owner_sql("DELETE FROM sync_run WHERE connection_id = %s", conn)
    async with get_sessionmaker()() as session, session.begin():
        await scope(session, tenant_id=t)
        await reload.queue_run(session, t, c, None, reload.MAPPING_CHANGE, months(SEPT))
    earlier(owner_sql, conn, hours=3)
    await jobs.reload(tenant, conn, "2026-08")  # an admin's reload of another month
    assert runs(owner_sql, conn)[0] == ("failed", "interrupted", "mapping_change", None)
    assert await stale(tenant, conn) == months(SEPT)


async def test_the_hourly_limit_says_where_the_reload_is(
    client: AsyncClient, login, owner_sql, s3, monkeypatch, deferred
) -> None:  # type: ignore[no-untyped-def]
    """N7: the 429 names the reload that holds the limit as it is: waiting in the queue,
    running, or finished. Only a finished one has reloaded bills."""
    tenant, conn, headers = await connected(client, login, owner_sql)
    s3.put(SEPT, generate(SEPT).table)
    await load_under_cur2_focus_1(tenant, conn, monkeypatch)
    t, c = uuid.UUID(tenant), uuid.UUID(conn)
    base = f"/v1/tenants/{tenant}/connections/{conn}/reload"

    async def refused() -> str:
        r = await client.post(base, json={"period": "2026-09"}, headers=headers)
        assert r.status_code == 429, r.text
        assert 0 < int(r.headers["retry-after"]) <= 3600
        title = str(r.json()["title"])
        assert title.endswith(" UTC.") and "Try again after " in title
        return title

    assert await reload.queue_mapping_reload(t, c)
    assert (await refused()).startswith(
        "A reload of this connection was asked for less than an hour ago and waits to run."
    )
    # The worker took the job: its row is no longer queued.
    owner_sql("UPDATE sync_run SET scope = scope - 'queued' WHERE connection_id = %s", conn)
    assert (await refused()).startswith("A reload of this connection is running.")
    owner_sql("DELETE FROM sync_run WHERE connection_id = %s", conn)
    assert await reload.queue_mapping_reload(t, c)
    assert await jobs.reload(tenant, conn, "", reason=reload.MAPPING_CHANGE) == "succeeded"
    assert (await refused()).startswith(
        "Bills for this connection were reloaded less than an hour ago."
    )


async def test_every_month_reports_a_new_month_whose_manifest_could_not_be_read(
    client: AsyncClient, login, owner_sql, s3, monkeypatch
) -> None:  # type: ignore[no-untyped-def]
    """N8: an "all months" reload reports a month it never loaded, whose manifest S3 did not
    give (here SlowDown), as failed beside the months it loaded before."""
    tenant, conn, _ = await connected(client, login, owner_sql)
    s3.put(SEPT, generate(SEPT).table)
    await load_under_cur2_focus_1(tenant, conn, monkeypatch)
    s3.put(AUG, generate(AUG).table)  # in the bucket now, never loaded
    read = s3.read_text

    def slow_for_august(key: str) -> str:
        if f"BILLING_PERIOD={AUG.label}/" in key:
            raise _client_error("SlowDown", "GetObject")
        return read(key)

    monkeypatch.setattr(s3, "read_text", slow_for_august)
    result = await reload.reload_connection(uuid.UUID(tenant), uuid.UUID(conn))
    assert [(p.period, p.outcome) for p in result.periods] == [
        (AUG.start.date(), "failed"),
        (SEPT.start.date(), "reloaded"),
    ]
    assert result.periods[0].detail == "Could not read the export's manifest (SlowDown)"


# --- review #240 round 3 (nits) ----------------------------------------------------------------
#
# Round 2's review, N9 and J4 (30 Dec 2026). WCAG 2.2 SC 4.1.3 Status Messages and 3.3.1 Error
# Identification: the result says what happened and whether the admin must act, and never asks
# for an action the text beside it says is not needed.


def cut_off_in(period: BillingPeriod) -> Any:
    """``load_export`` stopped while it reads ``period`` (a worker crash, the job deadline):
    a cancellation, which stops the run (since CUR-CONTINUE an error of our code is the month's
    alone), so the run's row stays ``running``."""
    real = reload.load_export

    def load(source: Any, manifest: Any, *args: Any, **kwargs: Any) -> Any:
        if manifest.billing_period == period.start.date():
            raise asyncio.CancelledError("worker gone")
        return real(source, manifest, *args, **kwargs)

    return load


async def test_a_rerun_after_a_crash_says_the_month_waits_not_that_nothing_was_left(
    client: AsyncClient, login, owner_sql, s3, monkeypatch, deferred
) -> None:  # type: ignore[no-untyped-def]
    """N9 (a), the review's probe R6 B: a worker crashes while it reads August, the only month
    left. The platform runs the stalled job again (``jobs.recover_stalled``): the re-run finds
    August held a day (one try used) and reads nothing. The result names August as waiting for
    its next try, with its tries left, not "nothing was left"; it is no try and does not hold
    the hourly limit, so August is read again a day later."""
    tenant, conn, headers = await connected(client, login, owner_sql)
    s3.put(AUG, generate(AUG).table)
    await load_under_cur2_focus_1(tenant, conn, monkeypatch)
    real = reload.load_export
    monkeypatch.setattr(reload, "load_export", cut_off_in(AUG))
    assert await reload.queue_mapping_reload(uuid.UUID(tenant), uuid.UUID(conn))
    with pytest.raises(asyncio.CancelledError):
        await jobs.reload(tenant, conn, "", reason=reload.MAPPING_CHANGE)
    monkeypatch.setattr(reload, "load_export", real)
    # The same job again: its queued row was taken over by the crashed run already.
    assert await jobs.reload(tenant, conn, "", reason=reload.MAPPING_CHANGE) == "succeeded"
    status = await reload_status(client, tenant, conn, headers)
    assert (status["status"], status["reason"], status["periods"]) == (
        "succeeded", "mapping_change", []
    )  # fmt: skip
    assert (status.get("held"), status["triesLeft"], status["nextAllowedAt"]) == (
        ["2026-08"], 2, None
    )  # fmt: skip
    assert state(owner_sql, conn, AUG)["mapping"] == OLD  # not replaced: it waits
    assert [r[:2] for r in runs(owner_sql, conn)] == [
        ("failed", "interrupted"),
        ("succeeded", None),
    ]
    earlier(owner_sql, conn, hours=25)
    assert await stale(tenant, conn) == months(AUG)  # the re-run was no try
    assert await reload.queue_mapping_reload(uuid.UUID(tenant), uuid.UUID(conn))
    assert await jobs.reload(tenant, conn, "", reason=reload.MAPPING_CHANGE) == "succeeded"
    status = await reload_status(client, tenant, conn, headers)
    assert ([p["period"] for p in status["periods"]], status["held"]) == (["2026-08"], [])
    assert state(owner_sql, conn, AUG)["mapping"] == NEW


async def test_a_cut_off_automatic_run_never_asks_the_admin_to_try_again(
    client: AsyncClient, login, owner_sql, s3, monkeypatch, deferred
) -> None:  # type: ignore[no-untyped-def]
    """N9 (b): an automatic run still shown running after two hours did not finish. Cut off
    while it read a month, it says so beside its tries left ("there is nothing for you to do
    yet"), not "Try again". Still queued (its job never came), it is no try and says the poll
    asks again. An admin's reload keeps "Try again": an admin asked for it."""
    tenant, conn, headers = await connected(client, login, owner_sql)
    s3.put(AUG, generate(AUG).table)
    await load_under_cur2_focus_1(tenant, conn, monkeypatch)
    t, c = uuid.UUID(tenant), uuid.UUID(conn)
    monkeypatch.setattr(reload, "load_export", cut_off_in(AUG))
    assert await reload.queue_mapping_reload(t, c)
    with pytest.raises(asyncio.CancelledError):
        await jobs.reload(tenant, conn, "", reason=reload.MAPPING_CHANGE)
    earlier(owner_sql, conn, hours=3)  # past STALE_AFTER, still shown running
    status = await reload_status(client, tenant, conn, headers)
    assert (status["status"], status["triesLeft"]) == ("failed", 2)
    assert status["error"] == "The automatic reload stopped before it finished."

    owner_sql("DELETE FROM sync_run WHERE connection_id = %s", conn)
    async with get_sessionmaker()() as session, session.begin():
        await scope(session, tenant_id=t)
        await reload.queue_run(session, t, c, None, reload.MAPPING_CHANGE, months(AUG))
    earlier(owner_sql, conn, hours=3)
    status = await reload_status(client, tenant, conn, headers)
    assert (status["status"], status["triesLeft"]) == ("failed", None)
    assert status["error"] == (
        "The automatic reload did not start. Cloudoptics asks again at its next poll: "
        "there is nothing for you to do."
    )

    owner_sql("DELETE FROM sync_run WHERE connection_id = %s", conn)
    async with get_sessionmaker()() as session, session.begin():
        await scope(session, tenant_id=t)
        await reload.queue_run(session, t, c, AUG.start.date())
    earlier(owner_sql, conn, hours=3)
    status = await reload_status(client, tenant, conn, headers)
    assert (status["status"], status["error"]) == (
        "failed", "The reload did not finish. Try again."
    )  # fmt: skip


async def test_an_unreadable_manifest_in_a_run_cut_off_is_a_try(
    client: AsyncClient, login, owner_sql, s3, monkeypatch, deferred
) -> None:  # type: ignore[no-untyped-def]
    """J4: S3 does not give September's manifest (SlowDown), then the run is cut off while it
    reads August. Both months were begun (``scope.attempted``, September first): each waits a
    day for its next try, so the next poll does not read September again at once."""
    tenant, conn, _ = await connected(client, login, owner_sql)
    for period in (AUG, SEPT):
        s3.put(period, generate(period).table)
    await load_under_cur2_focus_1(tenant, conn, monkeypatch)
    read = s3.read_text

    def slow_for_september(key: str) -> str:
        if f"BILLING_PERIOD={SEPT.label}/" in key and key.endswith("Manifest.json"):
            raise _client_error("SlowDown", "GetObject")
        return read(key)

    monkeypatch.setattr(s3, "read_text", slow_for_september)
    monkeypatch.setattr(reload, "load_export", cut_off_in(AUG))
    assert await reload.queue_mapping_reload(uuid.UUID(tenant), uuid.UUID(conn))
    with pytest.raises(asyncio.CancelledError):
        await jobs.reload(tenant, conn, "", reason=reload.MAPPING_CHANGE)
    [(attempted,)] = owner_sql(
        "SELECT scope->'attempted' FROM sync_run WHERE connection_id = %s "
        "AND job_type = 'cur.reload'",
        conn,
    )
    assert attempted == ["2026-09", "2026-08"]
    earlier(owner_sql, conn, hours=2)  # the next polls, within the day
    assert await stale(tenant, conn) == []
    earlier(owner_sql, conn, hours=23)
    assert await stale(tenant, conn) == months(AUG, SEPT)


# --- CUR-CONTINUE: the two shapes of review #273's F1, on both reload paths -----------------

#: Planted in each error below: no recorded detail may carry it.
EMAIL = "ops.lead@example.com"
BOTH_PATHS = pytest.mark.parametrize(
    "reason", ["", reload.MAPPING_CHANGE], ids=["admin reload", "mapping change"]
)


def reloaded_follow_ups(*periods: BillingPeriod) -> list[tuple[str, str | None]]:
    """What a reload queues after the months it stored (the map is off: no cost run)."""
    return [
        *((jobs.RECONCILE_TASK, f"{p.start.date()}") for p in periods),
        ("budgets", None),
        ("anomalies", None),
        ("analysis", None),
    ]


def periods_of(owner_sql: Sql, conn: str) -> list[dict[str, Any]]:
    [(periods,)] = owner_sql(
        "SELECT scope->'periods' FROM sync_run WHERE connection_id = %s "
        "AND job_type = 'cur.reload'",
        conn,
    )
    return periods  # type: ignore[no-any-return]


@BOTH_PATHS
async def test_cur_continue_p6_a_month_our_code_cannot_read_no_longer_stops_the_reload(
    client: AsyncClient, login, owner_sql, s3, monkeypatch, deferred, reason
) -> None:  # type: ignore[no-untyped-def]
    """An error in our own computation on August (every time) is August's failure alone:
    September is reloaded and its follow-ups queued, and the job ends (a retry would meet the
    same error). Before, the run stopped at August, the month read first, every time."""
    tenant, conn, _ = await connected(client, login, owner_sql)
    for period in (AUG, SEPT):
        s3.put(period, generate(period).table)
    await load_under_cur2_focus_1(tenant, conn, monkeypatch)
    real = reload.load_export

    def august_fails(source: Any, manifest: Any, *args: Any, **kwargs: Any) -> Any:
        if manifest.billing_period == AUG.start.date():
            raise ValueError(f"a bill line of {EMAIL} we cannot read")
        return real(source, manifest, *args, **kwargs)

    monkeypatch.setattr(reload, "load_export", august_fails)
    deferred.clear()
    assert await jobs.reload(tenant, conn, "", reason=reason) == "partial"
    assert periods_of(owner_sql, conn) == [
        {"period": "2026-08", "outcome": "failed", "version": "2026-08-v1",
         "detail": "internal: ValueError"},
        {"period": "2026-09", "outcome": "reloaded", "version": "2026-09-v1", "detail": None},
    ]  # fmt: skip
    assert follow_ups(deferred) == reloaded_follow_ups(SEPT)
    assert (state(owner_sql, conn, AUG)["mapping"], state(owner_sql, conn)["mapping"]) == (
        OLD,
        NEW,
    )
    if reason:  # August was tried: it waits a day, like any month that failed
        earlier(owner_sql, conn, hours=2)
        assert await stale(tenant, conn) == []
        earlier(owner_sql, conn, hours=24)
        assert await stale(tenant, conn) == months(AUG)


def database_error_on(
    period: BillingPeriod, sql: str = A_STOP, params: dict[str, Any] | None = None
) -> Any:
    """``_store`` that meets a real database error on ``period`` (by default one that stops
    the run, ``test_ingestion.A_STOP``)."""
    real = service._store

    async def store(session: Any, tenant_id: Any, conn: Any, loaded: Any, **kwargs: Any) -> Any:
        if loaded.manifest.billing_period == period.start.date():
            await session.execute(text(sql), params or {})
        return await real(session, tenant_id, conn, loaded, **kwargs)

    return store


@BOTH_PATHS
@pytest.mark.parametrize(
    ("sql", "params", "summary"),
    [
        (
            "SELECT CAST(:v AS integer)",
            {"v": EMAIL},
            "DataError (InvalidTextRepresentation, SQLSTATE 22P02)",
        ),
        (raised_by_the_server("23514"), None, "IntegrityError (CheckViolation, SQLSTATE 23514)"),
    ],
    ids=["a value the column type refuses", "a CHECK"],
)
async def test_cur_continue_s1_a_database_error_from_a_month_s_values_is_that_month_s(
    client: AsyncClient, login, owner_sql, s3, monkeypatch, deferred, reason, sql, params, summary
) -> None:  # type: ignore[no-untyped-def]
    """Review #277 S1 on both reload paths: a database error that August's own values cause is
    August's failure alone (``internal``, its class and SQLSTATE); September is reloaded and
    its follow-ups queued, and the job ends."""
    tenant, conn, _ = await connected(client, login, owner_sql)
    for period in (AUG, SEPT):
        s3.put(period, generate(period).table)
    await load_under_cur2_focus_1(tenant, conn, monkeypatch)
    monkeypatch.setattr(service, "_store", database_error_on(AUG, sql, params))
    deferred.clear()
    assert await jobs.reload(tenant, conn, "", reason=reason) == "partial"
    assert periods_of(owner_sql, conn) == [
        {"period": "2026-08", "outcome": "failed", "version": "2026-08-v1",
         "detail": f"internal: {summary}"},
        {"period": "2026-09", "outcome": "reloaded", "version": "2026-09-v1", "detail": None},
    ]  # fmt: skip
    assert follow_ups(deferred) == reloaded_follow_ups(SEPT)
    assert (state(owner_sql, conn, AUG)["mapping"], state(owner_sql, conn)["mapping"]) == (
        OLD,
        NEW,
    )


@BOTH_PATHS
async def test_cur_continue_r1n1_a_value_over_a_database_limit_is_that_month_s(
    client: AsyncClient, login, owner_sql, s3, monkeypatch, deferred, reason
) -> None:  # type: ignore[no-untyped-def]
    """Review #277 R1-N1 on both reload paths: August's bill, read again with a resource id too
    long for any index entry (SQLSTATE class 54), is August's failure alone; September is
    reloaded and its follow-ups queued, and the job ends."""
    tenant, conn, _ = await connected(client, login, owner_sql)
    for period in (AUG, SEPT):
        s3.put(period, generate(period).table)
    await load_under_cur2_focus_1(tenant, conn, monkeypatch)
    s3.put(AUG, with_a_resource_id_too_long_to_index(generate(AUG).table))
    deferred.clear()
    assert await jobs.reload(tenant, conn, "", reason=reason) == "partial"
    assert periods_of(owner_sql, conn) == [
        {"period": "2026-08", "outcome": "failed", "version": "2026-08-v1",
         "detail": f"internal: {OVER_A_LIMIT}"},
        {"period": "2026-09", "outcome": "reloaded", "version": "2026-09-v1", "detail": None},
    ]  # fmt: skip
    assert follow_ups(deferred) == reloaded_follow_ups(SEPT)
    assert (state(owner_sql, conn, AUG)["mapping"], state(owner_sql, conn)["mapping"]) == (
        OLD,
        NEW,
    )


@BOTH_PATHS
async def test_cur_continue_a_manifest_our_code_cannot_read_is_recorded_as_ours(
    client: AsyncClient, login, owner_sql, s3, monkeypatch, deferred, reason
) -> None:  # type: ignore[no-untyped-def]
    """Review #277 N4 (mutant J): a month whose manifest our parser trips over is failed with
    ``internal: <type>`` (RB-01 step 4 tells staff to look for it), not the bare type a bucket
    error gets; the other months are reloaded."""
    tenant, conn, _ = await connected(client, login, owner_sql)
    for period in (AUG, SEPT):
        s3.put(period, generate(period).table)
    await load_under_cur2_focus_1(tenant, conn, monkeypatch)
    august = next(k for k in s3.objects if "BILLING_PERIOD=2026-08/" in k and "Manifest" in k)
    s3.objects[august] = json.dumps([EMAIL]).encode()
    deferred.clear()
    assert await jobs.reload(tenant, conn, "", reason=reason) == "partial"
    assert periods_of(owner_sql, conn) == [
        {"period": "2026-08", "outcome": "failed", "version": None,
         "detail": "Could not read the export's manifest (internal: AttributeError)"},
        {"period": "2026-09", "outcome": "reloaded", "version": "2026-09-v1", "detail": None},
    ]  # fmt: skip
    assert follow_ups(deferred) == reloaded_follow_ups(SEPT)


@BOTH_PATHS
@pytest.mark.parametrize("stop", ["the database", "the deadline"])
async def test_cur_continue_s2_months_reloaded_before_the_run_record_fails_get_their_follow_ups(
    client: AsyncClient, login, owner_sql, s3, monkeypatch, deferred, reason, stop
) -> None:  # type: ignore[no-untyped-def]
    """Review #277 S2 (the reviewer's probe rv5): both months are reloaded, then recording the
    run's outcome meets the database, or the worker's deadline lands there. The job queues
    both months' follow-ups, then fails: ``cur.reload`` has no retry, and a second reload
    would find them unchanged."""
    from types import SimpleNamespace

    from sqlalchemy.exc import OperationalError

    tenant, conn, _ = await connected(client, login, owner_sql)
    for period in (AUG, SEPT):
        s3.put(period, generate(period).table)
    await load_under_cur2_focus_1(tenant, conn, monkeypatch)
    real_finish = reload._finish_run
    deadline = Deadline()

    async def finish(maker: Any, tenant_id: Any, run_id: Any, result: Any) -> None:
        if result.periods and stop == "the database":
            raise OperationalError("UPDATE sync_run", {}, Exception("server closed"))
        if result.periods:
            deadline.fire()
            await asyncio.sleep(600)
        await real_finish(maker, tenant_id, run_id, result)

    monkeypatch.setattr(reload, "_finish_run", finish)
    deferred.clear()
    if stop == "the database":
        with pytest.raises(OperationalError):
            await jobs.reload(tenant, conn, "", reason=reason)
    else:
        job = SimpleNamespace(job=SimpleNamespace(task_name="ingestion:cur.reload", id=None))
        await run_with(deadline, lambda: jobs.reload(tenant, conn, "", reason=reason), job)
    assert (state(owner_sql, conn, AUG)["mapping"], state(owner_sql, conn)["mapping"]) == (
        NEW,
        NEW,
    )
    assert follow_ups(deferred) == reloaded_follow_ups(AUG, SEPT)


@BOTH_PATHS
async def test_cur_continue_p5_months_reloaded_before_a_database_error_get_their_follow_ups(
    client: AsyncClient, login, owner_sql, s3, monkeypatch, deferred, reason
) -> None:  # type: ignore[no-untyped-def]
    """August is reloaded, then September meets a database error. The job still fails (the
    database), but August's follow-ups are queued first: its figures changed, and nothing
    else would reconcile them. The run's row is left as a cut-off run leaves it."""
    from sqlalchemy.exc import DBAPIError

    tenant, conn, _ = await connected(client, login, owner_sql)
    for period in (AUG, SEPT):
        s3.put(period, generate(period).table)
    await load_under_cur2_focus_1(tenant, conn, monkeypatch)
    monkeypatch.setattr(service, "_store", database_error_on(SEPT))
    deferred.clear()
    with pytest.raises(DBAPIError):
        await jobs.reload(tenant, conn, "", reason=reason)
    assert follow_ups(deferred) == reloaded_follow_ups(AUG)
    assert (state(owner_sql, conn, AUG)["mapping"], state(owner_sql, conn)["mapping"]) == (
        NEW,
        OLD,
    )
    assert [row[0] for row in tried(owner_sql, conn)] == ["running"]


async def test_cur_continue_p5_months_reloaded_before_the_deadline_get_their_follow_ups(
    client: AsyncClient, login, owner_sql, s3, monkeypatch, deferred
) -> None:  # type: ignore[no-untyped-def]
    """The same through the worker's deadline, landing while September is stored (``Deadline``,
    so always there): the job queues August's follow-ups and fails with the deadline."""
    from types import SimpleNamespace

    tenant, conn, _ = await connected(client, login, owner_sql)
    for period in (AUG, SEPT):
        s3.put(period, generate(period).table)
    await load_under_cur2_focus_1(tenant, conn, monkeypatch)
    real = service._store
    deadline = Deadline()

    async def september_forever(
        session: Any, tenant_id: Any, c: Any, loaded: Any, **kw: Any
    ) -> Any:
        if loaded.manifest.billing_period == SEPT.start.date():
            deadline.fire()
            await asyncio.sleep(600)
        return await real(session, tenant_id, c, loaded, **kw)

    monkeypatch.setattr(service, "_store", september_forever)
    # The job's id as the worker gives it (the middleware reads it since #272: review M1).
    job = SimpleNamespace(job=SimpleNamespace(task_name="ingestion:cur.reload", id=None))
    deferred.clear()
    await run_with(deadline, lambda: jobs.reload(tenant, conn, ""), job)
    assert follow_ups(deferred) == reloaded_follow_ups(AUG)
    assert state(owner_sql, conn, AUG)["mapping"] == NEW
