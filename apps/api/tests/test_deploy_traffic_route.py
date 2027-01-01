"""The break-even route's 12-week traffic range, end to end (PRD 3d-4; ADR-024 §4.5.1, "The
12-week traffic range").

The e2e application of ``test_deploy_report_e2e`` (gate passed, ε 0), with its ALB request
series stored the way the profile job stores it (``map_metric_series``, hourly, from the read's
start) and rewritten here hour by hour. The real report job (no AWS call: ``_no_aws``) works the
range out from the stored series and stores it in the plan; the break-even route serves it as
``range12w``, and why it is null as ``range12wWhy``.

- **Local days.** Workspace one's busiest hours are business hours in New York, so its days are
  New York days (review S3.1): the window ends on 28 Nov (29 Nov ends at 05:00 UTC on 30 Nov,
  after the bill's end) and 1 Nov, 25 hours long, is left out with the 7 weeks holding it.
- **A front door newer than the compute** (review S2). Workload A's CPU is stored from 1 Aug;
  its load balancer's requests are stored from 1 Aug too, as a 365-day read stores them, with no
  point until 15 Sep. Those hours are unknown, not zero traffic: the days from 6 to 14 Sep in
  the window are left out.
- **Weeks.** 15 to 21 Sep at half today's traffic, 22 to 28 Sep at twice: the range is 0.5 to 2,
  over the 10 whole weeks from the door's first day, not 12 (review S4).
- **The newest day.** From 30 Nov, the bill's day still filling, the series reads 3 times
  today's traffic, which must not reach the range.
- **Too little history.** A second workspace whose series starts on 5 Nov has 25 days of
  readings: its stored range is null with the reason ``history``, and the route says why.
- **RLS.** The two workspaces store the same metric keys (the same fixture account); each
  report reads only its own, and neither workspace reaches the other's route.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

from httpx import AsyncClient
from test_deploy_report_e2e import INST_A, INST_B, R_H, VERSION, Seeded, seed
from test_deploy_report_job import _no_aws, report
from test_profile_job import DAY1

from cloudoptics.costmap import build, profile_jobs
from cloudoptics.costmap.collectors import network
from cloudoptics.costmap.report.copy import RANGE12W_WHY
from cloudoptics.platform.db import get_sessionmaker, scope
from cloudoptics.platform.settings import get_settings

__all__ = ["_no_aws"]  # the fixture, used by name

REQUESTS = "%|AWS/ApplicationELB|RequestCount|%"
NEW_YORK = ZoneInfo("America/New_York")


def path(tenant: str, group: str, rest: str) -> str:
    return f"/v1/tenants/{tenant}/map/applications/{group}{rest}"


def answer_and_scan(owner_sql: Any, got: Seeded, tz: str | None = None) -> None:
    """The application's answers (so M24's options are worked out; with ``tz``, its busiest
    hours are business hours there) and A's and B's instances as the scan records them: Linux,
    no GPU; A's CPU p95 is low (M24 detected), as in
    ``test_m24_detected_from_the_scanned_platform``."""
    owner_sql(
        "INSERT INTO map_group_answer (group_id, tenant_id, live, downtime, sensitivity, "
        "busiest, busiest_tz, replaceable, first_request_delay) VALUES (%s, %s, 'live', 'day', "
        "'internal', %s, %s, 'yes', 'yes')",
        str(got.group),
        got.w.tenant,
        "around_the_clock" if tz is None else "business_hours",
        tz,
    )
    for inst in (INST_A, INST_B):
        scanned = {
            "InstanceId": inst["native"],
            "InstanceType": "t3.medium",
            "Architecture": "x86_64",
            "PlatformDetails": "Linux/UNIX",
            "State": {"Code": 16, "Name": "running"},
        }
        owner_sql(
            "UPDATE map_node SET attrs = %s WHERE node_id = %s AND tenant_id = %s",
            json.dumps(network.instance_attrs(scanned)),
            inst["node_id"],
            got.w.tenant,
        )
    owner_sql(
        "UPDATE map_profile SET features = %s WHERE workload_id = %s AND tenant_id = %s",
        json.dumps({"cpu_p95": 30.0}),
        got.wa.workload_id,
        got.w.tenant,
    )


def bill_end(owner_sql: Any, got: Seeded) -> datetime:
    """The end of the newest complete bill day: the snapshot's cost period ends there."""
    [(end,)] = owner_sql(
        "SELECT upper(cost_period) FROM map_snapshot WHERE id = %s", str(got.w.snapshot)
    )
    return datetime.combine(end, time(0), UTC)


def rewrite_requests(
    owner_sql: Any, got: Seeded, start: datetime, level: Callable[[datetime], float | None]
) -> None:
    """Every stored ALB request series of the connection, hourly from ``start`` to the profile
    run (DAY1), at R_H times ``level(hour)`` (``None``: no point that hour)."""
    hours = int((DAY1 - start).total_seconds() // 3600)
    values: list[float | None] = []
    for h in range(hours):
        x = level(start + timedelta(hours=h))
        values.append(None if x is None else R_H * x)
    n = owner_sql(
        "UPDATE map_metric_series SET start_at = %s, values = %s "
        "WHERE connection_id = %s AND period_s = 3600 AND metric_key LIKE %s RETURNING 1",
        start,
        values,
        got.w.connection,
        REQUESTS,
    )
    assert n, "no stored request series to rewrite"


async def store_cpu(owner_sql: Any, got: Seeded, start: datetime) -> None:
    """Workload A's hourly CPU, under the keys the profile plan reads, from ``start``: the
    compute is older than its front door."""
    async with get_sessionmaker()() as db, db.begin():
        await scope(db, tenant_id=uuid.UUID(got.w.tenant))
        nodes = {
            n.node_id: n
            for n in (
                build._record(r)
                for r in await db.execute(build.SELECT_NODES, {"s": str(got.w.snapshot)})
            )
        }
    keys = [
        q.metric_key
        for q in profile_jobs.plan_queries([got.wa], nodes, now=DAY1, tiers=frozenset({"H"}))
        if q.period_s == 3600 and "|CPUUtilization|" in q.metric_key
    ]
    assert keys, "no CPU key planned for workload A"
    hours = int((DAY1 - start).total_seconds() // 3600)
    for key in keys:
        owner_sql(
            "INSERT INTO map_metric_series (tenant_id, connection_id, metric_key, period_s, "
            "start_at, values, fetched_at) VALUES (%s, %s, %s, 3600, %s, %s, now())",
            got.w.tenant,
            got.w.connection,
            key,
            start,
            [30.0] * hours,
        )


def stored_ranges(owner_sql: Any, group: str) -> dict[str, Any]:
    [(plan,)] = owner_sql(
        "SELECT plan FROM map_report WHERE group_id = %s AND status = 'ready' "
        "ORDER BY created_at DESC LIMIT 1",
        group,
    )
    return {w["workload_id"]: w["traffic_range"] for w in plan["workloads"]}


def first_option(owner_sql: Any, group: str, workload: str) -> tuple[str, str | None]:
    """The first option of ``workload`` in the latest report. The range belongs to the
    workload, not to the option: the route serves it beside any option's curve (this fixture
    has no Fargate prices, so its options have none)."""
    [(plan,)] = owner_sql(
        "SELECT plan FROM map_report WHERE group_id = %s AND status = 'ready' "
        "ORDER BY created_at DESC LIMIT 1",
        group,
    )
    [wp] = [w for w in plan["workloads"] if w["workload_id"] == workload]
    assert wp["options"], "the workload has no options"
    o = wp["options"][0]
    return str(o["option_id"]), o.get("variant")


async def test_3d_4_break_even_serves_the_12_week_range_from_stored_series(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch
) -> None:
    monkeypatch.setattr(get_settings(), "costmap_deploy_review", False)
    try:
        one = await seed(client, login, owner_sql, monkeypatch, b_over=Decimal(1), hac=True)
        answer_and_scan(owner_sql, one, "America/New_York")
        assert bill_end(owner_sql, one) == datetime(2026, 11, 30, tzinfo=UTC)
        read_from = datetime(2026, 8, 1, tzinfo=UTC)
        await store_cpu(owner_sql, one, read_from)
        door = date(2026, 9, 15)  # the load balancer's first day (New York)
        quiet = {door + timedelta(days=i) for i in range(7)}  # 15 to 21 Sep
        busy = {door + timedelta(days=7 + i) for i in range(7)}  # 22 to 28 Sep

        def level(at: datetime) -> float | None:
            d = at.astimezone(NEW_YORK).date()
            if d < door:
                return None  # no point: the load balancer didn't exist yet
            if at >= datetime(2026, 11, 30, tzinfo=UTC):
                return 3.0  # the bill's day still filling, and every day after it
            return 0.5 if d in quiet else 2.0 if d in busy else 1.0

        rewrite_requests(owner_sql, one, read_from, level)
        assert await report(one.w, str(one.group)) == "ready"
        owner_sql("DELETE FROM aws_price_rate WHERE version = %s", VERSION)

        # A second workspace, the same fixture account and keys, 25 days of readings (UTC).
        two = await seed(client, login, owner_sql, monkeypatch, b_over=Decimal(1), hac=True)
        answer_and_scan(owner_sql, two)
        rewrite_requests(owner_sql, two, datetime(2026, 11, 5, tzinfo=UTC), lambda _: 1.0)
        assert await report(two.w, str(two.group)) == "ready"
        monkeypatch.setattr(
            get_settings(), "costmap_deploy_workspaces", f"{one.w.tenant},{two.w.tenant}"
        )

        option, variant = first_option(owner_sql, str(one.group), one.wa.workload_id)
        rest = f"/options/{one.wa.workload_id}/{option}/break-even"
        params = {"variant": variant} if variant else {}
        r = await client.get(
            path(one.w.tenant, str(one.group), rest), headers=one.w.headers, params=params
        )
        assert r.status_code == 200, r.text
        got = (r.json()["range12w"], r.json()["range12wWeeks"], r.json()["range12wWhy"])
        assert got == ([0.5, 2.0], 10, None)  # 15 Sep to 28 Nov: 75 days, 10 whole weeks

        mine = stored_ranges(owner_sql, str(one.group))[one.wa.workload_id]
        # 15 Sep to 28 Nov is 75 New York days; 1 Nov (25 hours) is left out: 74 days, and the
        # 69 weeks from 15 Sep less the 7 holding 1 Nov.
        assert (mine["lo"], mine["hi"], mine["days"], mine["blocks"], mine["reason"]) == (
            "0.5",
            "2",
            74,
            62,
            None,
        )
        assert (mine["first_day"], mine["last_day"], mine["from_day"]) == (
            "2026-09-06",
            "2026-11-28",
            "2026-09-15",
        )
        short = stored_ranges(owner_sql, str(two.group))[two.wa.workload_id]
        assert (short["lo"], short["hi"], short["days"], short["reason"]) == (
            None,
            None,
            25,
            "history",
        )
        # The route sends null for it, and why (the page shows that line instead).
        option2, variant2 = first_option(owner_sql, str(two.group), two.wa.workload_id)
        r = await client.get(
            path(
                two.w.tenant, str(two.group), f"/options/{two.wa.workload_id}/{option2}/break-even"
            ),
            headers=two.w.headers,
            params={"variant": variant2} if variant2 else {},
        )
        assert r.status_code == 200, r.text
        got = (r.json()["range12w"], r.json()["range12wWeeks"], r.json()["range12wWhy"])
        assert got == (None, None, RANGE12W_WHY["history"])

        # RLS: neither workspace reaches the other's application.
        for w, group in ((one.w, two.group), (two.w, one.group)):
            r = await client.get(path(w.tenant, str(group), rest), headers=w.headers, params=params)
            assert r.status_code == 404, r.text
        other = path(one.w.tenant, str(one.group), rest)
        r = await client.get(other, headers=two.w.headers, params=params)
        assert r.status_code in (403, 404), r.text
        assert uuid.UUID(one.w.tenant) != uuid.UUID(two.w.tenant)
    finally:
        owner_sql("DELETE FROM aws_price_rate WHERE version = %s", VERSION)
