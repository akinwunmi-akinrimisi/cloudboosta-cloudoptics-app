"""The break-even route's 12-week traffic range, end to end (PRD 3d-4; ADR-024 §4.5.1, "The
12-week traffic range").

The e2e application of ``test_deploy_report_e2e`` (gate passed, ε 0), with its ALB request
series stored the way the profile job stores it (``map_metric_series``, hourly) and rewritten
here day by day. The real report job (no AWS call: ``_no_aws``) works the range out from the
stored series and stores it in the plan; the break-even route serves it as ``range12w``.

- **Gaps.** The series starts on 1 Oct, so the 24 oldest days of the 84-day window (7 to 30
  Sep) have no reading: left out, never zero.
- **The newest day.** The bill's newest day (30 Nov) is still filling, so the window ends on 29
  Nov, where today's traffic month ends; from 30 Nov on the series reads 3 times today's
  traffic, which must not reach the range.
- **Too little history.** A second workspace whose series starts on 5 Nov has 25 days of
  readings: its stored range is null with the reason ``history``.
- **RLS.** The two workspaces store the same metric keys (the same fixture account); each
  report reads only its own, and neither workspace reaches the other's route.
"""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from typing import Any

from httpx import AsyncClient
from test_deploy_report_e2e import INST_A, INST_B, R_H, VERSION, Seeded, seed
from test_deploy_report_job import _no_aws, report
from test_profile_job import DAY1

from cloudoptics.costmap.collectors import network
from cloudoptics.platform.settings import get_settings

__all__ = ["_no_aws"]  # the fixture, used by name

REQUESTS = "%|AWS/ApplicationELB|RequestCount|%"


def path(tenant: str, group: str, rest: str) -> str:
    return f"/v1/tenants/{tenant}/map/applications/{group}{rest}"


def answer_and_scan(owner_sql: Any, got: Seeded) -> None:
    """The application's answers (so M24's options are worked out) and A's and B's instances
    as the scan records them: Linux, no GPU; A's CPU p95 is low (M24 detected), as in
    ``test_m24_detected_from_the_scanned_platform``."""
    import json

    owner_sql(
        "INSERT INTO map_group_answer (group_id, tenant_id, live, downtime, sensitivity, "
        "busiest, replaceable, first_request_delay) VALUES (%s, %s, 'live', 'day', 'internal', "
        "'around_the_clock', 'yes', 'yes')",
        str(got.group),
        got.w.tenant,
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


def rewrite_requests(owner_sql: Any, got: Seeded, start: datetime, level: Any) -> None:
    """Every stored ALB request series of the connection, hourly from ``start`` to the profile
    run (DAY1), at R_H times ``level(day)``."""
    hours = int((DAY1 - start).total_seconds() // 3600)
    values = [R_H * level((start + timedelta(hours=h)).date()) for h in range(hours)]
    n = owner_sql(
        "UPDATE map_metric_series SET start_at = %s, values = %s "
        "WHERE connection_id = %s AND period_s = 3600 AND metric_key LIKE %s RETURNING 1",
        start,
        values,
        got.w.connection,
        REQUESTS,
    )
    assert n, "no stored request series to rewrite"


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
        answer_and_scan(owner_sql, one)
        end = bill_end(owner_sql, one)
        last = (end - timedelta(days=1)).date()
        assert last == date(2026, 11, 29)
        quiet, busy = date(2026, 10, 3), date(2026, 10, 2)  # before the traffic month's days

        def level(d: date) -> float:
            if d > last:
                return 3.0  # the bill's day still filling, and every day after it
            return {quiet: 0.5, busy: 2.0}.get(d, 1.0)

        rewrite_requests(owner_sql, one, datetime(2026, 10, 1, tzinfo=UTC), level)
        assert await report(one.w, str(one.group)) == "ready"
        owner_sql("DELETE FROM aws_price_rate WHERE version = %s", VERSION)

        # A second workspace, the same fixture account and keys, 25 days of readings.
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
        assert r.json()["range12w"] == [0.5, 2.0]

        mine = stored_ranges(owner_sql, str(one.group))[one.wa.workload_id]
        assert (mine["lo"], mine["hi"], mine["days"], mine["reason"]) == ("0.5", "2", 60, None)
        assert (mine["first_day"], mine["last_day"]) == ("2026-09-07", "2026-11-29")
        short = stored_ranges(owner_sql, str(two.group))[two.wa.workload_id]
        assert (short["lo"], short["hi"], short["days"], short["reason"]) == (
            None,
            None,
            25,
            "history",
        )
        # The route sends null for it (the page then draws no band and no line).
        option2, variant2 = first_option(owner_sql, str(two.group), two.wa.workload_id)
        r = await client.get(
            path(
                two.w.tenant, str(two.group), f"/options/{two.wa.workload_id}/{option2}/break-even"
            ),
            headers=two.w.headers,
            params={"variant": variant2} if variant2 else {},
        )
        assert r.status_code == 200, r.text
        assert r.json()["range12w"] is None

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
