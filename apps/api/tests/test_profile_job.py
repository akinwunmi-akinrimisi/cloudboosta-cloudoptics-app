"""The workload profile job (plan Task 8, ADR-024 §2, §7; S16, S41, S50).

CloudWatch answers through real boto3 clients with a Stubber behind the ``costmap_stub`` guard
(``role="resource"``), so every call is checked against botocore's model and the resource role's
operations. GetMetricData answers every query with one point per period over the asked window,
shaped like the API reference (MetricDataResults with Id, Label, Timestamps, Values,
StatusCode); ListMetrics answers with no metrics. Prices come from a fake ``aws_price_rate``
row deleted in ``finally``.
"""

from __future__ import annotations

import ast
import re
import threading
import uuid
from datetime import UTC, date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from costmap_accounts import ACCOUNT, REGION
from costmap_bills import bill, three_tier_resources
from costmap_stub import stubbed
from httpx import AsyncClient
from test_costmap_cost_routes import W, workspace

from cloudoptics.connectors import service as connectors
from cloudoptics.costmap import jobs as costmap_jobs
from cloudoptics.costmap import profile_jobs
from cloudoptics.costmap.options.rates import Rate, RateCard
from cloudoptics.costmap.profile import plan
from cloudoptics.costmap.profile.lambda_memory import lambda_memory_gb
from cloudoptics.platform import jobs as platform_jobs
from cloudoptics.platform.settings import get_settings

COSTMAP = Path(__file__).parents[1] / "src" / "cloudoptics" / "costmap"
# Monday 21 Dec 2026, inside the 04:00-08:00 window.
DAY1 = datetime(2026, 12, 21, 5, 0, tzinfo=UTC)
RATE = Decimal("0.0000100000")  # a made-up rate for the fake rate card
VERSION = "test-cw-20261221"


class CloudWatch:
    """Answers GetMetricData with a busy-hours pattern and ListMetrics with nothing."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.listed: list[dict[str, Any]] = []
        self.assumed: list[tuple[str, str]] = []
        self.error: str | None = None
        self.on_call: Any = None  # run once, before the next GetMetricData answer
        self.lock = threading.Lock()

    @staticmethod
    def value(metric: str, at: datetime) -> float:
        busy = at.weekday() < 5 and 9 <= at.hour < 17
        if metric == "CPUUtilization":
            return 60.0 if busy else 20.0
        if metric in ("TargetResponseTime",):
            return 0.2
        return 100.0 if busy else 10.0

    def client(self, region: str) -> Any:
        client, stub = stubbed("cloudwatch", region, role="resource")

        def answer(params: dict[str, Any], model: Any, **_: Any) -> None:
            if model.name == "ListMetrics":
                with self.lock:
                    self.listed.append(dict(params))
                stub.add_response("list_metrics", {"Metrics": []})
                return
            with self.lock:
                self.calls.append(dict(params))
                hook, self.on_call = self.on_call, None
            if hook is not None:
                hook()
            if self.error:
                stub.add_client_error("get_metric_data", self.error, self.error, 400)
                return
            start, end = params["StartTime"], params["EndTime"]
            results = []
            for q in params["MetricDataQueries"]:
                period = q["MetricStat"]["Period"]
                metric = q["MetricStat"]["Metric"]["MetricName"]
                stamps = []
                at = start
                while at < end:
                    stamps.append(at)
                    at += timedelta(seconds=period)
                results.append(
                    {
                        "Id": q["Id"],
                        "Label": metric,
                        "Timestamps": stamps,
                        "Values": [self.value(metric, t) for t in stamps],
                        "StatusCode": "Complete",
                    }
                )
            stub.add_response("get_metric_data", {"MetricDataResults": results, "Messages": []})

        client.meta.events.register_first("before-parameter-build.*.*", answer)
        stub.activate()
        return client


class Session:
    def __init__(self, cw: CloudWatch) -> None:
        self.cw = cw

    def client(self, service: str, region: str = REGION) -> Any:
        assert service == "cloudwatch"
        return self.cw.client(region)


class Factory:
    def __init__(self, cw: CloudWatch) -> None:
        self.cw = cw

    def assume(self, role_arn: str, external_id: str, name: str) -> Session:
        self.cw.assumed.append((role_arn, name))
        return Session(self.cw)


@pytest.fixture
def cw():  # type: ignore[no-untyped-def]
    w = CloudWatch()
    connectors.set_session_factory(Factory(w))
    yield w
    connectors.set_session_factory(None)


def deploy_on(monkeypatch: Any, tenant: str) -> None:
    monkeypatch.setattr(get_settings(), "costmap_deploy", True)
    monkeypatch.setattr(get_settings(), "costmap_deploy_workspaces", str(tenant))


async def profiled_workspace(client: AsyncClient, login, owner_sql, monkeypatch) -> W:  # type: ignore[no-untyped-def]
    """The three-tier account, costed, its applications confirmed, the resource role on and
    deployment advice on for the workspace (not yet accepted)."""
    w = await workspace(client, login, owner_sql, "three_tier", bill(three_tier_resources()))
    owner_sql(
        "UPDATE map_group SET status = 'confirmed', confirmed_at = now() "
        "WHERE connection_id = %s AND signal NOT IN ('manual', 'shared')",
        w.connection,
    )
    # The fixture's resources live in ACCOUNT, a member account with the resource role.
    owner_sql(
        "INSERT INTO cloud_account (id, tenant_id, connection_id, provider_account_id, "
        "account_type, resource_access) VALUES (gen_random_uuid(), %s, %s, %s, 'member', true)",
        w.tenant,
        w.connection,
        ACCOUNT,
    )
    deploy_on(monkeypatch, w.tenant)
    return w


def accept(owner_sql, w: W, cap: int = 100_000) -> None:  # type: ignore[no-untyped-def]
    """Accepted, with December 2026's limit (the tests run the job in that month)."""
    owner_sql("UPDATE cloud_connection SET cw_accepted_at = now() WHERE id = %s", w.connection)
    owner_sql(
        "INSERT INTO map_cw_budget (tenant_id, connection_id, month, cap_metrics) "
        "VALUES (%s, %s, %s, %s)",
        w.tenant,
        w.connection,
        date(2026, 12, 1),
        cap,
    )


def rate_row(owner_sql, region: str = REGION) -> None:  # type: ignore[no-untyped-def]
    owner_sql(
        "INSERT INTO aws_price_rate (service, region, sku, term, unit, usd, attrs, version, "
        "publication_date, effective_date, fetched_at) VALUES ('AmazonCloudWatch', %s, "
        "'TESTSKU', 'OnDemand', 'Metrics', %s, %s, %s, '2026-12-17T17:17:58Z', "
        "'2026-12-01T00:00:00Z', now())",
        region,
        RATE,
        '{"usagetype": "CW:GMD-Metrics", "operation": "GetMetricData"}',
        VERSION,
    )


def clear(owner_sql, w: W | None = None) -> None:  # type: ignore[no-untyped-def]
    owner_sql("DELETE FROM aws_price_rate WHERE version = %s", VERSION)
    if w is not None:
        owner_sql("DELETE FROM aws_api_usage WHERE tenant_id = %s", w.tenant)


def profiles(owner_sql, w: W) -> list[tuple[Any, ...]]:  # type: ignore[no-untyped-def]
    return owner_sql(
        "SELECT workload_id, computed_at, metrics_requested, cw_cost_usd, cw_price_version, "
        "pinned, coverage FROM map_profile WHERE connection_id = %s "
        "ORDER BY workload_id, computed_at",
        w.connection,
    )


def budget(owner_sql, w: W) -> tuple[Any, ...]:  # type: ignore[no-untyped-def]
    [row] = owner_sql(
        "SELECT cap_metrics, used_metrics, spent_usd, unpriced_metrics, paused_at "
        "FROM map_cw_budget WHERE connection_id = %s AND month = '2026-12-01'",
        w.connection,
    )
    return tuple(row)


async def run(w: W, at: datetime) -> str:
    return await profile_jobs.profile_connection(
        uuid.UUID(w.tenant), uuid.UUID(w.connection), now=at
    )


def periods(calls: list[dict[str, Any]]) -> set[int]:
    return {q["MetricStat"]["Period"] for c in calls for q in c["MetricDataQueries"]}


def windows(calls: list[dict[str, Any]]) -> set[timedelta]:
    return {c["EndTime"] - c["StartTime"] for c in calls}


def next_day(after: datetime, f_day: int, *, weekly: bool) -> datetime:
    """The first day after ``after`` that is (or is not) the connection's tier-F weekday."""
    return next(
        after + timedelta(days=i)
        for i in range(1, 15)
        if ((after + timedelta(days=i)).weekday() == f_day) == weekly
    )


def split_db(owner_sql, w: W) -> str:  # type: ignore[no-untyped-def]
    """Moves the database into a second application, suggested (not yet confirmed)."""
    group = str(uuid.uuid4())
    owner_sql(
        "INSERT INTO map_group (id, tenant_id, connection_id, seed_key, name, signal, rules, "
        "status) VALUES (%s, %s, %s, 'tag:app=shop-db', 'shop-db', 'tag', %s, 'suggested')",
        group,
        w.tenant,
        w.connection,
        '{"schema": 1, "match": {"tag": {"app_key": "app", "app": "shop-db"}}}',
    )
    owner_sql(
        "UPDATE map_membership SET group_id = %s WHERE snapshot_id = %s AND node_id LIKE %s",
        group,
        str(w.snapshot),
        "%:db:shop-db",
    )
    return group


def namespaces(call: dict[str, Any]) -> set[str]:
    return {q["MetricStat"]["Metric"]["Namespace"] for q in call["MetricDataQueries"]}


def test_lambda_memory_from_bill() -> None:
    assert lambda_memory_gb(Decimal(1000), 2_000_000) == 0.5  # 1,000 GB-s over 2,000 s
    assert lambda_memory_gb(Decimal(1000), 0) is None
    assert lambda_memory_gb(Decimal(-1), 10) is None


def test_slots_spread_over_window() -> None:
    import random

    rng = random.Random(7)  # noqa: S311 - seeded ids
    counts = [0] * plan.SLOT_MINUTES
    for _ in range(10_000):
        slot = plan.slot_minute(uuid.UUID(int=rng.getrandbits(128)))
        assert 0 <= slot < plan.SLOT_MINUTES
        counts[slot] += 1
    assert max(counts) <= 100  # none holds more than 1%
    cid = uuid.UUID("0190a000-0000-7000-8000-000000000001")
    slot = plan.slot_minute(cid)
    due = DAY1.replace(hour=4, minute=0) + timedelta(minutes=slot)
    assert costmap_jobs.due_now(cid, due)
    assert not costmap_jobs.due_now(cid, due + timedelta(minutes=10))
    assert not costmap_jobs.due_now(cid, due.replace(hour=9))


def test_profile_job_registered_with_deadline() -> None:
    assert platform_jobs.TASK_TIMEOUTS["costmap:costmap.profile"] == 20 * 60
    assert platform_jobs.TASK_TIMEOUTS["costmap:costmap.profile_tick"] == 5 * 60


async def test_nothing_read_before_accept(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, cw
) -> None:
    w = await profiled_workspace(client, login, owner_sql, monkeypatch)
    assert await run(w, DAY1) == "skipped"
    assert cw.assumed == [] and cw.calls == [] and cw.listed == []
    accept(owner_sql, w)
    monkeypatch.setattr(get_settings(), "costmap_deploy_workspaces", str(uuid.uuid4()))
    assert await run(w, DAY1) == "skipped"  # deployment advice off for this workspace
    owner_sql("UPDATE cloud_connection SET map_access = 'off' WHERE id = %s", w.connection)
    deploy_on(monkeypatch, w.tenant)
    assert await run(w, DAY1) == "skipped"  # the map is off
    assert cw.assumed == [] and cw.calls == []
    assert profiles(owner_sql, w) == []


async def test_first_build_then_daily_d_and_weekly_f(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, cw
) -> None:
    w = await profiled_workspace(client, login, owner_sql, monkeypatch)
    accept(owner_sql, w)
    rate_row(owner_sql)
    try:
        assert await run(w, DAY1) == "built"
        assert periods(cw.calls) == {3600, 300, 60}
        assert all(c["ScanBy"] == "TimestampAscending" for c in cw.calls)
        assert cw.assumed and all(name.endswith("-map-profile") for _, name in cw.assumed)
        assert all("ResourceRole" in arn or "resource" in arn.lower() for arn, _ in cw.assumed)
        first = profiles(owner_sql, w)
        assert first
        workloads = owner_sql(
            "SELECT workload_id, over_limit FROM map_workload WHERE snapshot_id = %s",
            str(w.snapshot),
        )
        assert {r[0] for r in workloads} == {p[0] for p in first}
        assert not any(r[1] for r in workloads)
        dates = first[0][6]["read_dates"]
        assert dates == {"H": "2026-12-21", "D": "2026-12-21", "F": "2026-12-21"}
        # Same day again: nothing.
        n = len(cw.calls)
        assert await run(w, DAY1 + timedelta(hours=1)) == "done_today"
        assert len(cw.calls) == n
        # Each day: tier D only (48 hours of hourly points), on a day that is not the F day.
        f_day = plan.slot_minute(uuid.UUID(w.connection)) % 7
        day = next_day(DAY1, f_day, weekly=False)
        cw.calls.clear()
        assert await run(w, day) == "refreshed"
        assert periods(cw.calls) == {3600}
        assert windows(cw.calls) == {timedelta(hours=48)}
        # The F weekday: D and F.
        fday = next_day(day, f_day, weekly=True)
        cw.calls.clear()
        assert await run(w, fday) == "refreshed"
        assert periods(cw.calls) == {3600, 300, 60}
        latest = {p[0]: p[6]["read_dates"] for p in profiles(owner_sql, w)}
        assert all(d["F"] == fday.date().isoformat() for d in latest.values())
    finally:
        clear(owner_sql, w)


def test_outdated_workloads_lack_the_hac_field() -> None:
    """#173 review I4: a stored calibration without ``se_b_hac`` (written before Task 16) is
    outdated; one with the field (even null) or no calibration at all is not."""
    rows = [
        ("wl:a", {"a": 1.0, "b": 0.2, "se_b": 0.01, "n": 672, "r2": 0.9}),
        ("wl:b", {"a": 1.0, "b": 0.2, "se_b": 0.01, "n": 672, "r2": 0.9, "se_b_hac": 0.02}),
        ("wl:c", {"a": 1.0, "b": 0.2, "se_b": 0.01, "n": 672, "r2": 0.9, "se_b_hac": None}),
        ("wl:d", None),
    ]
    assert profile_jobs.outdated_workloads(rows) == frozenset({"wl:a"})


OLD_CALIBRATION = '{"a": 300.0, "b": 0.2, "se_b": 0.01, "n": 672, "r2": 0.9}'


async def test_outdated_profile_recalibrated_same_day_and_when_paused(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, cw
) -> None:
    """#173 review I4: a profile stored without the HAC error is written again from the stored
    series, without a CloudWatch read, even when today's run is done or the month is paused."""
    w = await profiled_workspace(client, login, owner_sql, monkeypatch)
    accept(owner_sql, w)
    try:
        assert await run(w, DAY1) == "built"
        latest = "UPDATE map_profile SET calibration = CAST(%s AS jsonb) WHERE connection_id = %s"
        owner_sql(latest, OLD_CALIBRATION, w.connection)
        n = len(profiles(owner_sql, w))
        cw.calls.clear()
        assert await run(w, DAY1 + timedelta(hours=1)) == "recalibrated"
        assert cw.calls == []
        rows = owner_sql(
            "SELECT DISTINCT ON (workload_id) workload_id, calibration FROM map_profile "
            "WHERE connection_id = %s ORDER BY workload_id, computed_at DESC",
            w.connection,
        )
        assert len(profiles(owner_sql, w)) > n
        assert profile_jobs.outdated_workloads(rows) == frozenset()
        # Done: the next run the same day does nothing.
        assert await run(w, DAY1 + timedelta(hours=2)) == "done_today"

        # A paused month still rewrites outdated profiles from what is stored.
        owner_sql(latest, OLD_CALIBRATION, w.connection)
        owner_sql(
            "UPDATE map_cw_budget SET paused_at = now() WHERE connection_id = %s", w.connection
        )
        cw.calls.clear()
        assert await run(w, DAY1 + timedelta(days=1)) == "paused"
        assert cw.calls == []
        rows = owner_sql(
            "SELECT DISTINCT ON (workload_id) workload_id, calibration FROM map_profile "
            "WHERE connection_id = %s ORDER BY workload_id, computed_at DESC",
            w.connection,
        )
        assert profile_jobs.outdated_workloads(rows) == frozenset()
    finally:
        clear(owner_sql, w)


LATEST_ROWS = (
    "SELECT DISTINCT ON (workload_id) workload_id, computed_at, features, coverage, calibration "
    "FROM map_profile WHERE connection_id = %s ORDER BY workload_id, computed_at DESC, id DESC"
)


async def test_recalibrated_profile_is_worked_out_as_of_the_replaced_one(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, cw
) -> None:
    """#173 review round 3 I4: a profile written again from the stored series is worked out as
    of the profile it replaces (its computed_at, plus 1 microsecond so it sorts after it), not
    the wall clock. The store holds a day more than that profile saw, hourly and by the minute
    (a later run read it, then failed before writing profiles); the rewrite still gives the same
    features and coverage."""
    w = await profiled_workspace(client, login, owner_sql, monkeypatch)
    accept(owner_sql, w)
    # The later run reads tier F too (it does on the connection's weekday, slot_minute % 7, so
    # one connection id in seven did: the flake), so the store holds minutes past DAY1 as well.
    monkeypatch.setattr(profile_jobs, "_refresh_tiers", lambda day, c: frozenset({"D", "F"}))
    try:
        assert await run(w, DAY1) == "built"
        before = {r[0]: r for r in owner_sql(LATEST_ROWS, w.connection)}
        assert await run(w, DAY1 + timedelta(days=1)) == "refreshed"
        later = {r[0]: r for r in owner_sql(LATEST_ROWS, w.connection)}
        assert any(later[wid][2] != before[wid][2] for wid in before)  # the extra day shows
        owner_sql(
            "DELETE FROM map_profile WHERE connection_id = %s AND computed_at > %s",
            w.connection,
            DAY1,
        )
        owner_sql(
            "UPDATE map_profile SET calibration = CAST(%s AS jsonb) WHERE connection_id = %s",
            OLD_CALIBRATION,
            w.connection,
        )
        owner_sql(
            "UPDATE map_cw_budget SET paused_at = now() WHERE connection_id = %s", w.connection
        )
        cw.calls.clear()
        assert await run(w, DAY1 + timedelta(days=1, hours=1)) == "paused"
        assert cw.calls == []
        after = {r[0]: r for r in owner_sql(LATEST_ROWS, w.connection)}
        assert set(after) == set(before)
        for wid, row in after.items():
            assert row[1] == before[wid][1] + timedelta(microseconds=1), wid
            assert (row[2], row[3]) == (before[wid][2], before[wid][3]), wid
            assert "se_b_hac" in (row[4] or {"se_b_hac": None}), wid
    finally:
        clear(owner_sql, w)


async def test_outdated_profile_not_profiled_any_more_does_not_loop(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, cw
) -> None:
    """Round 3 I4: a workload now over the profiling limit (or gone from the map) is never
    written again, so its outdated profile must not keep today's run from being done; the
    report says so without promising a refresh (``profile_outdated_over_limit``)."""
    w = await profiled_workspace(client, login, owner_sql, monkeypatch)
    accept(owner_sql, w)
    try:
        assert await run(w, DAY1) == "built"
        owner_sql(
            "UPDATE map_profile SET calibration = CAST(%s AS jsonb) WHERE connection_id = %s",
            OLD_CALIBRATION,
            w.connection,
        )
        n = len(profiles(owner_sql, w))
        monkeypatch.setattr(profile_jobs, "apply_ceiling", lambda ws: ([], list(ws)))
        assert await run(w, DAY1 + timedelta(hours=1)) == "done_today"
        assert await run(w, DAY1 + timedelta(hours=2)) == "done_today"
        assert len(profiles(owner_sql, w)) == n
    finally:
        clear(owner_sql, w)


async def test_cap_reached_pauses_d_and_f_keeps_profile(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, cw
) -> None:
    w = await profiled_workspace(client, login, owner_sql, monkeypatch)
    accept(owner_sql, w)
    try:
        assert await run(w, DAY1) == "built"
        before = profiles(owner_sql, w)
        used = budget(owner_sql, w)[1]
        owner_sql(
            "UPDATE map_cw_budget SET cap_metrics = %s WHERE connection_id = %s",
            used + 1,
            w.connection,
        )
        cw.calls.clear()
        assert await run(w, DAY1 + timedelta(days=1)) == "paused"
        assert cw.calls == []  # the first call would go over: refused before it is made
        _cap, used_after, _, _, paused_at = budget(owner_sql, w)
        assert paused_at is not None and used_after == used
        assert profiles(owner_sql, w) == before  # the last profile stays readable
        # Paused for the rest of the month: no reads, even with room.
        owner_sql(
            "UPDATE map_cw_budget SET cap_metrics = 10000000 WHERE connection_id = %s", w.connection
        )
        assert await run(w, DAY1 + timedelta(days=2)) == "paused"
        assert cw.calls == []
    finally:
        clear(owner_sql, w)


async def test_failure_keeps_previous_profile(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, cw
) -> None:
    w = await profiled_workspace(client, login, owner_sql, monkeypatch)
    accept(owner_sql, w)
    try:
        assert await run(w, DAY1) == "built"
        before = profiles(owner_sql, w)
        cw.error = "InternalServiceError"
        assert await run(w, DAY1 + timedelta(days=1)) == "failed"
        assert profiles(owner_sql, w) == before
        cw.error = None
        assert await run(w, DAY1 + timedelta(days=1)) == "refreshed"  # the retry runs
    finally:
        clear(owner_sql, w)


async def test_profile_retention_last_three_plus_used(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, cw
) -> None:
    w = await profiled_workspace(client, login, owner_sql, monkeypatch)
    accept(owner_sql, w)
    try:
        assert await run(w, DAY1) == "built"
        owner_sql("UPDATE map_profile SET pinned = true WHERE connection_id = %s", w.connection)
        for i in range(1, 6):
            assert await run(w, DAY1 + timedelta(days=i)) == "refreshed"
        rows = profiles(owner_sql, w)
        by: dict[str, list[tuple[Any, ...]]] = {}
        for r in rows:
            by.setdefault(r[0], []).append(r)
        for kept in by.values():
            assert len(kept) == 4  # the last three, plus the one a report pinned
            assert sum(1 for r in kept if r[5]) == 1
            assert [r[1] for r in kept if not r[5]][-1] == DAY1 + timedelta(days=5)
    finally:
        clear(owner_sql, w)


async def test_cw_cost_from_rate_card(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, cw
) -> None:
    w = await profiled_workspace(client, login, owner_sql, monkeypatch)
    accept(owner_sql, w)
    rate_row(owner_sql)
    try:
        assert await run(w, DAY1) == "built"
        metrics = sum(len(c["MetricDataQueries"]) for c in cw.calls)
        _cap, used, spent, unpriced, _ = budget(owner_sql, w)
        assert used == metrics and unpriced == 0
        assert spent == (RATE * metrics).quantize(Decimal("0.000001"))
        for _, _, n, usd, version, _, _ in profiles(owner_sql, w):
            assert version == VERSION
            assert usd == (RATE * n).quantize(Decimal("0.000001"))
        # Without a rate the charge is unknown, never zero.
        clear(owner_sql)
        assert await run(w, DAY1 + timedelta(days=1)) == "refreshed"
        _cap, used2, spent2, unpriced2, _ = budget(owner_sql, w)
        assert unpriced2 == used2 - used > 0 and spent2 == spent
        latest = owner_sql(
            "SELECT cw_cost_usd, cw_price_version FROM map_profile WHERE connection_id = %s "
            "AND computed_at = %s",
            w.connection,
            DAY1 + timedelta(days=1),
        )
        assert latest and all(r == (None, None) for r in latest)
    finally:
        clear(owner_sql, w)


DOLLARS = re.compile(r"\$\s?\d")
SMALL = re.compile(r"\b0\.0{2,}\d+")


def _money(value: str) -> bool:
    """A dollar amount, or a per-unit price: a number under 0.01 that is not a power of ten
    (``"0.000001"`` is a rounding step, ``"0.00001"`` would be... also a power of ten, so a
    rate like the GetMetricData one is caught by its name below, not here)."""
    if DOLLARS.search(value):
        return True
    return any(Decimal(m).normalize().as_tuple().digits != (1,) for m in SMALL.findall(value))


PRICE_NAME = re.compile(r"(usd|price|rate|cost|charge)", re.IGNORECASE)


def _money_literals(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    docstrings = {
        id(node.body[0].value)
        for node in ast.walk(tree)
        if isinstance(node, ast.Module | ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef)
        and node.body
        and isinstance(node.body[0], ast.Expr)
        and isinstance(node.body[0].value, ast.Constant)
    }
    found = []
    for node in ast.walk(tree):
        text_ = isinstance(node, ast.Constant) and isinstance(node.value, str)
        if text_ and id(node) not in docstrings and _money(node.value):  # type: ignore[attr-defined]
            found.append(f"{path.name}:{node.lineno} {node.value!r}")
        if isinstance(node, ast.Assign | ast.AnnAssign):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            names = [t.id for t in targets if isinstance(t, ast.Name)]
            value = node.value
            number = (
                isinstance(value, ast.Constant)
                and isinstance(value.value, int | float)
                and value.value != 0
            )
            decimal = (
                isinstance(value, ast.Call)
                and getattr(value.func, "id", "") == "Decimal"
                and bool(value.args)
                and isinstance(value.args[0], ast.Constant)
                and str(value.args[0].value) not in ("0", "0.0")
            )
            if (number or decimal) and any(PRICE_NAME.search(n) for n in names):
                found.append(f"{path.name}:{node.lineno} {names}")
    return found


def test_no_price_literals() -> None:
    """DC2: no money amount or rate is written in code; prices come from the rate card."""
    paths = [
        *sorted((COSTMAP / "profile").rglob("*.py")),
        *sorted((COSTMAP / "deploy").rglob("*.py")),
        *sorted((COSTMAP / "options").rglob("*.py")),
        COSTMAP / "profile_jobs.py",
        COSTMAP / "deploy_routes.py",
        COSTMAP / "cw_reader.py",
    ]
    found = [hit for p in paths for hit in _money_literals(p)]
    assert found == []
    # The checker itself finds one.
    probe = COSTMAP.parent.parent.parent / "tests" / "__money_probe__.py"
    try:
        probe.write_text('RATE_USD = Decimal("0.00001")\nLABEL = "$0.01 a metric"\n', "utf-8")
        assert len(_money_literals(probe)) == 2
    finally:
        probe.unlink(missing_ok=True)


async def test_tick_queues_due_accepted_connections(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch
) -> None:
    w = await profiled_workspace(client, login, owner_sql, monkeypatch)
    queued: list[tuple[str, str]] = []
    drifts: list[tuple[str, str, datetime]] = []

    async def fake_defer(app: Any, tenant_id: str, connection_id: str) -> None:
        queued.append((tenant_id, connection_id))

    async def fake_drift(app: Any, tenant_id: str, connection_id: str, at: datetime) -> None:
        drifts.append((tenant_id, connection_id, at))

    monkeypatch.setattr(costmap_jobs, "defer_profile", fake_defer)
    monkeypatch.setattr(costmap_jobs, "defer_drift", fake_drift)
    monkeypatch.setattr("cloudoptics.platform.jobs.get_job_app", lambda: object())
    slot = plan.slot_minute(uuid.UUID(w.connection))
    due = DAY1.replace(hour=4, minute=0) + timedelta(minutes=slot)
    stamp = int(due.timestamp())
    assert await costmap_jobs.profile_tick(stamp) == 0
    accept(owner_sql, w)
    assert await costmap_jobs.profile_tick(stamp) == 1
    assert (w.tenant, w.connection) in queued
    # X8: the drift check 20 minutes after the slot (plan Task 37).
    assert (w.tenant, w.connection, due + timedelta(minutes=20)) in drifts
    later = int((due + timedelta(minutes=10)).timestamp())
    queued.clear()
    drifts.clear()
    await costmap_jobs.profile_tick(later)
    assert (w.tenant, w.connection) not in queued
    assert [d for d in drifts if d[1] == w.connection] == []


async def test_new_application_gets_tier_h_for_its_workloads_only(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, cw
) -> None:
    """Review I1: the tier is chosen per workload; one with no stored series gets the year."""
    w = await profiled_workspace(client, login, owner_sql, monkeypatch)
    second = split_db(owner_sql, w)
    accept(owner_sql, w)
    try:
        assert await run(w, DAY1) == "built"
        assert all("AWS/RDS" not in namespaces(c) for c in cw.calls)
        owner_sql(
            "UPDATE map_group SET status = 'confirmed', confirmed_at = now() WHERE id = %s", second
        )
        f_day = plan.slot_minute(uuid.UUID(w.connection)) % 7
        day = next_day(DAY1, f_day, weekly=False)
        cw.calls.clear()
        assert await run(w, day) == "refreshed"
        hourly = [c for c in cw.calls if periods([c]) == {3600}]
        long = [c for c in hourly if c["EndTime"] - c["StartTime"] > timedelta(hours=48)]
        assert long and all(namespaces(c) == {"AWS/RDS"} for c in long)  # tier H: the db only
        short = [c for c in hourly if c not in long]
        assert short and all("AWS/RDS" not in namespaces(c) for c in short)  # tier D: the rest
        dates = {
            p[0]: p[6]["read_dates"] for p in profiles(owner_sql, w) if p[1] == day.replace(hour=5)
        }
        [db_workload] = owner_sql(
            "SELECT workload_id FROM map_workload WHERE group_id = %s", second
        )
        assert dates[db_workload[0]]["H"] == day.date().isoformat()
        assert all(d["H"] == "2026-12-21" for k, d in dates.items() if k != db_workload[0])
    finally:
        clear(owner_sql, w)


async def test_spend_counts_reserved_calls_that_fail(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, cw
) -> None:
    """Review I2: a reserved call is billed by AWS whether or not the run completes, so the
    month's spend is counted with the reservation, not after a successful read."""
    w = await profiled_workspace(client, login, owner_sql, monkeypatch)
    accept(owner_sql, w)
    rate_row(owner_sql)

    def priced() -> tuple[int, Decimal, int]:
        _cap, used, spent, unpriced, _ = budget(owner_sql, w)
        return used, spent, unpriced

    try:
        assert await run(w, DAY1) == "built"
        used, spent, _ = priced()
        assert spent == (RATE * used).quantize(Decimal("0.000001"))
        cw.error = "InternalServiceError"  # GetMetricData fails after the reservation
        assert await run(w, DAY1 + timedelta(days=1)) == "failed"
        used2, spent2, unpriced2 = priced()
        assert used2 > used and unpriced2 == 0
        assert spent2 == (RATE * used2).quantize(Decimal("0.000001"))
        cw.error = None

        async def broken(*args: Any, **kwargs: Any) -> None:
            raise RuntimeError("database went away")

        monkeypatch.setattr(profile_jobs.cw_reader, "store_series", broken)
        with pytest.raises(RuntimeError):
            await run(w, DAY1 + timedelta(days=2))
        used3, spent3, _ = priced()
        assert used3 > used2
        assert spent3 == (RATE * used3).quantize(Decimal("0.000001"))
    finally:
        clear(owner_sql, w)


@pytest.mark.parametrize("change", ["rejected", "deleted"])
async def test_group_gone_mid_job_is_left_out(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, cw, change: str
) -> None:
    """Review I3: the write takes the connection lock and re-reads the confirmed applications,
    so one rejected or deleted while the job reads is left out, without a foreign key error."""
    w = await profiled_workspace(client, login, owner_sql, monkeypatch)
    second = split_db(owner_sql, w)
    owner_sql(
        "UPDATE map_group SET status = 'confirmed', confirmed_at = now() WHERE id = %s", second
    )
    accept(owner_sql, w)
    rate_row(owner_sql)

    def gone() -> None:
        if change == "rejected":
            owner_sql(
                "UPDATE map_group SET status = 'rejected', rejected_at = now() WHERE id = %s",
                second,
            )
        else:
            owner_sql("DELETE FROM map_group WHERE id = %s", second)

    cw.on_call = gone
    try:
        assert await run(w, DAY1) == "built"
        groups = {
            str(r[0])
            for r in owner_sql(
                "SELECT group_id FROM map_workload WHERE snapshot_id = %s", str(w.snapshot)
            )
        }
        assert groups and second not in groups
        assert len(profiles(owner_sql, w)) == len(groups)  # one workload left, one profile
        _cap, used, spent, _, _ = budget(owner_sql, w)
        assert used == sum(len(c["MetricDataQueries"]) for c in cw.calls)
        assert spent == (RATE * used).quantize(Decimal("0.000001"))  # the reads are still paid
    finally:
        clear(owner_sql, w)


async def test_retention_keeps_three_unpinned_besides_a_recent_pin(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, cw
) -> None:
    """Review M4: a pinned profile does not take one of the three places of the newest."""
    w = await profiled_workspace(client, login, owner_sql, monkeypatch)
    accept(owner_sql, w)
    try:
        for i in range(4):
            assert await run(w, DAY1 + timedelta(days=i)) in ("built", "refreshed")
        owner_sql(
            "UPDATE map_profile SET pinned = true WHERE connection_id = %s AND computed_at = %s",
            w.connection,
            DAY1 + timedelta(days=3),
        )
        for i in (4, 5):
            assert await run(w, DAY1 + timedelta(days=i)) == "refreshed"
        by: dict[str, list[tuple[Any, ...]]] = {}
        for r in profiles(owner_sql, w):
            by.setdefault(r[0], []).append(r)
        for kept in by.values():
            unpinned = [r[1] for r in kept if not r[5]]
            assert unpinned == [DAY1 + timedelta(days=i) for i in (2, 4, 5)]
            assert [r[1] for r in kept if r[5]] == [DAY1 + timedelta(days=3)]
    finally:
        clear(owner_sql, w)


async def test_tier_d_reads_back_to_the_last_read(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, cw
) -> None:
    """Review M1: after days without a read (paused, failed), tier D starts from the end of
    what is stored, not 48 hours back, so no hole is left; at most 455 days (the retention of
    hourly points)."""
    w = await profiled_workspace(client, login, owner_sql, monkeypatch)
    accept(owner_sql, w)
    try:
        assert await run(w, DAY1) == "built"
        f_day = plan.slot_minute(uuid.UUID(w.connection)) % 7
        day = next_day(DAY1 + timedelta(days=4), f_day, weekly=False)
        cw.calls.clear()
        assert await run(w, day) == "refreshed"
        assert periods(cw.calls) == {3600}
        assert windows(cw.calls) == {day - DAY1}
        # A store that ends long ago: D goes back 455 days, no further.
        owner_sql(
            "UPDATE map_metric_series SET start_at = start_at - interval '600 days' "
            "WHERE connection_id = %s AND period_s = 3600",
            w.connection,
        )
        later = next_day(day, f_day, weekly=False)
        cw.calls.clear()
        assert await run(w, later) == "refreshed"
        assert windows(cw.calls) == {timedelta(days=455)}
    finally:
        clear(owner_sql, w)


# --- Judges follow-up A: the accepted cap and the back-test's group counts ------------------

GROUP_COUNTS = {"GroupTotalInstances", "GroupStandbyInstances", "GroupAndWarmPoolTotalCapacity"}
WARM_POOL = "GroupAndWarmPoolTotalCapacity"


def metric_names(calls: list[dict[str, Any]]) -> set[str]:
    return {q["MetricStat"]["Metric"]["MetricName"] for c in calls for q in c["MetricDataQueries"]}


def counts_skipped(owner_sql, w: W) -> bool:  # type: ignore[no-untyped-def]
    [(skipped,)] = owner_sql(
        "SELECT counts_skipped FROM map_cw_budget WHERE connection_id = %s "
        "AND month = '2026-12-01'",
        w.connection,
    )
    return bool(skipped)


async def needed_cap(w: W) -> int:
    """The cap the connection's plan needs, as the opt-in shows it."""
    from cloudoptics.platform.db import get_sessionmaker, scope

    async with get_sessionmaker()() as db, db.begin():
        await scope(db, tenant_id=uuid.UUID(w.tenant))
        e = await profile_jobs.estimate(db, uuid.UUID(w.connection), now=DAY1)
    return max(plan.cap_for(e.monthly_metrics), profile_jobs.MIN_CAP)


async def test_over_the_accepted_cap_the_group_counts_go_first(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, cw
) -> None:
    """Follow-up A: a carried cap below what the plan needs is never raised by the job. The
    back-test's group counts are left out first, so the month is not paused and every profile
    keeps its reads; once an admin raises the cap, they are read again."""
    w = await profiled_workspace(client, login, owner_sql, monkeypatch)
    needed = await needed_cap(w)
    accept(owner_sql, w, cap=needed - 1)
    try:
        assert await run(w, DAY1) == "built"
        assert metric_names(cw.calls)  # it read
        assert not metric_names(cw.calls) & GROUP_COUNTS
        cap, _used, _, _, paused_at = budget(owner_sql, w)
        assert (cap, paused_at) == (needed - 1, None)  # never raised, never paused
        # The month is marked, so the back-test can say why its counts are missing.
        assert counts_skipped(owner_sql, w) is True
        # The next day: still refreshed, still without them (not built again for them).
        f_day = plan.slot_minute(uuid.UUID(w.connection)) % 7
        day = next_day(DAY1, f_day, weekly=False)
        cw.calls.clear()
        assert await run(w, day) == "refreshed"
        assert periods(cw.calls) == {3600}
        assert not metric_names(cw.calls) & GROUP_COUNTS
        # An admin raises the cap (the opt-in panel's "raise the limit"): read again.
        owner_sql(
            "UPDATE map_cw_budget SET cap_metrics = %s WHERE connection_id = %s",
            needed,
            w.connection,
        )
        cw.calls.clear()
        assert await run(w, next_day(day, f_day, weekly=False)) in ("built", "refreshed")
        assert {"GroupTotalInstances", "GroupStandbyInstances"} <= metric_names(cw.calls)
    finally:
        clear(owner_sql, w)


async def test_with_room_under_the_cap_the_group_counts_are_read(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, cw
) -> None:
    w = await profiled_workspace(client, login, owner_sql, monkeypatch)
    accept(owner_sql, w, cap=await needed_cap(w))
    try:
        assert await run(w, DAY1) == "built"
        assert metric_names(cw.calls) >= GROUP_COUNTS
        assert counts_skipped(owner_sql, w) is False
    finally:
        clear(owner_sql, w)


def no_warm_pool(owner_sql, w: W) -> None:  # type: ignore[no-untyped-def]
    """The snapshot's settings of the account's Auto Scaling group: read, no warm pool."""
    [(node,)] = owner_sql(
        "SELECT node_id FROM map_node WHERE snapshot_id = %s AND kind = 'asg'", str(w.snapshot)
    )
    owner_sql(
        "INSERT INTO map_scaling_config (tenant_id, snapshot_id, node_id, source, config, "
        "coverage, fetched_at) VALUES (%s, %s, %s, 'asg', '{\"MinSize\": 2}', 'ok', now())",
        w.tenant,
        str(w.snapshot),
        node,
    )


async def test_warm_pool_capacity_read_weekly_for_a_group_without_a_pool(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, cw
) -> None:
    """Follow-up A(1) and C: a group whose settings show no warm pool has its pool capacity read
    in the first build (a year back), then on the tier-F day only, from where its series ends,
    so the stored series has no hole: a pool added and removed between snapshots is seen."""
    w = await profiled_workspace(client, login, owner_sql, monkeypatch)
    no_warm_pool(owner_sql, w)
    accept(owner_sql, w)
    try:
        assert await run(w, DAY1) == "built"
        assert WARM_POOL in metric_names(cw.calls)
        f_day = plan.slot_minute(uuid.UUID(w.connection)) % 7
        day = next_day(DAY1, f_day, weekly=False)
        cw.calls.clear()
        assert await run(w, day) == "refreshed"
        assert "GroupTotalInstances" in metric_names(cw.calls)
        assert WARM_POOL not in metric_names(cw.calls)
        fday = next_day(day, f_day, weekly=True)
        cw.calls.clear()
        assert await run(w, fday) == "refreshed"
        [warm] = [c for c in cw.calls if WARM_POOL in metric_names([c])]
        assert warm["StartTime"] <= DAY1  # back to the end of the first build's read
    finally:
        clear(owner_sql, w)


def hourly_queries_besides_warm_pool(call: dict[str, Any]) -> bool:
    """The call reads an hourly series other than the warm pool's (the packer puts queries with
    the same window in one call, so a call can hold both)."""
    return any(
        q["MetricStat"]["Period"] == 3600 and q["MetricStat"]["Metric"]["MetricName"] != WARM_POOL
        for q in call["MetricDataQueries"]
    )


@pytest.mark.parametrize("f_day", [1, 2, 4])
async def test_weekly_warm_pool_series_keeps_the_daily_window_at_48_hours(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, cw, f_day: int
) -> None:
    """The weekly-read warm pool series has its own start, so on the days between
    its reads tier D still reads 48 hours, not back to where the weekly series ends.

    Fix round 1, 10 (was flaky): the tier-F weekday is ``slot_minute % 7`` of the connection's
    random id. On the first two days after the build (Tuesday and Wednesday from Monday's
    DAY1) the warm pool's own start is inside tier D's 48 hours, so the packer reads both in
    one call, and the test, which classed a whole call as warm pool, saw no daily call. Calls
    are now classed by their queries, and the weekday is pinned: those two days and a later
    one, every run."""
    monkeypatch.setattr(plan, "slot_minute", lambda _connection: f_day)
    w = await profiled_workspace(client, login, owner_sql, monkeypatch)
    no_warm_pool(owner_sql, w)
    accept(owner_sql, w)
    try:
        assert await run(w, DAY1) == "built"
        assert plan.slot_minute(uuid.UUID(w.connection)) % 7 == f_day
        day, last_warm = DAY1, DAY1
        for _ in range(9):
            day += timedelta(days=1)
            cw.calls.clear()
            assert await run(w, day) == "refreshed"
            warm = [c for c in cw.calls if WARM_POOL in metric_names([c])]
            daily = [c for c in cw.calls if hourly_queries_besides_warm_pool(c)]
            assert windows(daily) == {timedelta(hours=48)}, day
            if day.weekday() == f_day:
                [call] = warm
                assert call["StartTime"] <= last_warm  # no hole in the weekly series
                last_warm = day
            else:
                assert warm == []
    finally:
        clear(owner_sql, w)


# --- The opt-in's price date --------------------------------------------------------------------


class _NoBudgetRow:
    """A session whose only read, the month's budget row, finds none."""

    async def execute(self, *_: Any, **__: Any) -> Any:
        class Result:
            def first(self) -> None:
                return None

        return Result()


@pytest.mark.parametrize("hours", [-10, 1, 14])
async def test_price_date_is_the_utc_day_whatever_zone_it_was_read_in(
    monkeypatch: pytest.MonkeyPatch, hours: int
) -> None:
    """The Price List's ``publicationDate`` is a UTC time (midnight here) and comes back in the
    database session's zone. The opt-in's price date is its UTC day: read 10 hours behind UTC,
    the date in that zone was the day before."""
    published = datetime(2026, 12, 11, tzinfo=UTC)
    read = published.astimezone(timezone(timedelta(hours=hours)))
    assert read.utcoffset() == timedelta(hours=hours)
    rate = Rate("FAKESKUCW", RATE, "Metrics", VERSION, read, read)

    async def no_workloads(*_: Any) -> tuple[None, list[Any], dict[str, Any]]:
        return None, [], {}

    async def card(_db: Any, _regions: Any, today: date) -> RateCard:
        return RateCard([], [], today)

    monkeypatch.setattr(profile_jobs, "load_workloads", no_workloads)
    monkeypatch.setattr(profile_jobs.price_source, "load_rate_card", card)
    monkeypatch.setattr(profile_jobs, "price", lambda _card, _regions: (Decimal(0), rate, None))
    got = await profile_jobs.estimate(_NoBudgetRow(), uuid.uuid4(), now=DAY1)  # type: ignore[arg-type]
    assert got.price_date == date(2026, 12, 11)
