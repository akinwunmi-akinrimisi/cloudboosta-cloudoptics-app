"""M9's capacity units through the route and ``costmap.arch_lcus`` (5b-MOVES PR A2; ADR-023 §6).

The three-tier fixture account is stored, built and costed as ``test_arch_routes`` does, with a
second ALB in the same VPC (a copy of ``shop-alb``'s row under another name and id, as the
collector would store it) in the same application. CloudWatch answers through real boto3
clients with a Stubber behind the ``costmap_stub`` guard (``role="resource"``;
``test_profile_job.CloudWatch``, shaped like the GetMetricData reference), each hour's
``ConsumedLCUs`` 0.25 and ``RequestCount`` 90. The route never calls AWS: it reads what is stored
and says why an ALB has no capacity units; the job reads only the series not stored fresh,
within the accepted monthly limit and the daily budget. The read's job state (PR #279 review
S2, N7) is driven through real Procrastinate rows where the route reads it (``work``).
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, time, timedelta
from decimal import Decimal
from typing import Any

import pytest
from httpx import AsyncClient
from structlog.testing import capture_logs
from test_arch_routes import QUIET, answer, by_move, get, on, path, price_list, tier_bill
from test_costmap_cost_routes import WEB1, W, member_group, without_node_ids, workspace
from test_profile_job import CloudWatch, Factory

from cloudoptics.connectors import service as connectors
from cloudoptics.costmap import arch_jobs, cw_reader
from cloudoptics.costmap import jobs as costmap_jobs
from cloudoptics.costmap.arch import detect, lcus
from cloudoptics.costmap.profile.series import Series
from cloudoptics.platform import jobs as platform_jobs
from cloudoptics.platform.db import get_sessionmaker, scope
from cloudoptics.platform.settings import get_settings

ACCT = "111122223333"
SHOP = "shop-alb/50dc6c495c0c9188"
ADMIN = "shop-admin/7a1b2c3d4e5f6a7b"
#: The ALB hour in eu-west-2 (``price_list_eu_west_2_other.json``, SKU 6AP766DZF74JPTE2).
ALB_HOUR = Decimal("0.02646")


class Quiet(CloudWatch):
    """Every hour of every ALB used a quarter of a capacity unit and served 90 requests."""

    @staticmethod
    def value(metric: str, at: datetime) -> float:
        assert metric in lcus.METRICS
        return 0.25 if metric == lcus.METRIC else 90.0


@pytest.fixture
def cw():  # type: ignore[no-untyped-def]
    w = Quiet()
    connectors.set_session_factory(Factory(w))
    yield w
    connectors.set_session_factory(None)


def month() -> Any:
    return datetime.now(UTC).date().replace(day=1)


async def two_albs(client: AsyncClient, login, owner_sql, monkeypatch) -> tuple[W, str]:  # type: ignore[no-untyped-def]
    """The three-tier account with ``shop-admin`` beside ``shop-alb``, both the web
    application's; every application answered (internal, a day down)."""
    w = await workspace(client, login, owner_sql, "three_tier", tier_bill())
    gid = member_group(owner_sql, w, WEB1)
    [(shop,)] = owner_sql(
        "SELECT node_id FROM map_node WHERE snapshot_id = %s AND kind = 'alb'", str(w.snapshot)
    )
    owner_sql(
        "INSERT INTO map_node (tenant_id, snapshot_id, node_id, kind, arn, native_id, "
        "account_id, region, az, vpc_id, subnet_id, name, tags, cfn_stack, attrs) "
        "SELECT tenant_id, snapshot_id, replace(node_id, %s, %s), kind, replace(arn, %s, %s), "
        "replace(native_id, %s, %s), account_id, region, az, vpc_id, subnet_id, 'shop-admin', "
        "tags, cfn_stack, attrs FROM map_node WHERE snapshot_id = %s AND node_id = %s",
        *(SHOP, ADMIN) * 3,
        str(w.snapshot),
        shop,
    )
    for node in (shop, shop.replace(SHOP, ADMIN)):
        owner_sql(
            "INSERT INTO map_membership (tenant_id, snapshot_id, group_id, node_id, role, reason, "
            "share) VALUES (%s, %s, %s, %s, 'member', 'test', 1) ON CONFLICT "
            "(snapshot_id, group_id, node_id) DO UPDATE SET share = 1",
            w.tenant,
            str(w.snapshot),
            gid,
            node,
        )
    for (group,) in owner_sql(
        "SELECT id FROM map_group WHERE connection_id = %s AND signal <> 'shared'", w.connection
    ):
        answer(owner_sql, w, str(group), QUIET)
    on(monkeypatch, w.tenant)
    return w, gid


def accept(owner_sql, w: W, *, cap: int = 1000, role: bool = True) -> None:  # type: ignore[no-untyped-def]
    """The admin accepted the CloudWatch charge with this month's limit; the fixture's account
    (a member account of the connection, as ``test_profile_job`` has it) has the resource role."""
    owner_sql("UPDATE cloud_connection SET cw_accepted_at = now() WHERE id = %s", w.connection)
    owner_sql(
        "INSERT INTO map_cw_budget (tenant_id, connection_id, month, cap_metrics) "
        "VALUES (%s, %s, %s, %s)",
        w.tenant,
        w.connection,
        month(),
        cap,
    )
    owner_sql(
        "INSERT INTO cloud_account (id, tenant_id, connection_id, provider_account_id, "
        "account_type, resource_access) VALUES (gen_random_uuid(), %s, %s, %s, 'member', %s)",
        w.tenant,
        w.connection,
        ACCT,
        role,
    )


def to_eu_west_2(owner_sql, w: W) -> None:  # type: ignore[no-untyped-def]
    """The fixture's prices are eu-west-2's: the nodes and the snapshot's coverage say so."""
    owner_sql("UPDATE map_node SET region = 'eu-west-2' WHERE snapshot_id = %s", str(w.snapshot))
    owner_sql(
        "UPDATE map_snapshot SET coverage = replace(coverage::text, '\"us-east-1\"', "
        "'\"eu-west-2\"')::jsonb WHERE id = %s",
        str(w.snapshot),
    )


def queue_into(monkeypatch, lcu: list[tuple[str, ...]], prices: list[str]) -> None:  # type: ignore[no-untyped-def]
    async def defer_lcus(
        t: uuid.UUID, c: uuid.UUID, g: uuid.UUID, *, attempt: int = 0, at: Any = None
    ) -> None:
        lcu.append((str(t), str(c), str(g), str(attempt), str(at)))

    async def defer_prices(payload: str) -> None:
        prices.append(payload)

    monkeypatch.setattr(get_settings(), "jobs_mode", "queue")
    monkeypatch.setattr(arch_jobs, "defer_lcus", defer_lcus)
    monkeypatch.setattr(arch_jobs, "defer_prices", defer_prices)


async def m9(client: AsyncClient, w: W, gid: str) -> dict[str, Any]:
    cards = by_move(await get(client, w, gid), "M9")
    await costmap_jobs.settle()
    [card] = cards
    return card


async def run(w: W, gid: str, **kw: Any) -> str:
    return await arch_jobs.arch_lcus_run(
        uuid.UUID(w.tenant), uuid.UUID(w.connection), uuid.UUID(gid), **kw
    )


def used(owner_sql, w: W) -> tuple[Any, ...]:  # type: ignore[no-untyped-def]
    [row] = owner_sql(
        "SELECT used_metrics, paused_at IS NOT NULL FROM map_cw_budget "
        "WHERE connection_id = %s AND month = %s",
        w.connection,
        month(),
    )
    return tuple(row)


async def test_map_ac8_m9_says_why_it_has_no_capacity_units_and_queues_the_read_only_when_it_may(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, cw
) -> None:
    """Not accepted, no resource role, the month's limit reached: each is said, and nothing is
    queued. Otherwise the read is queued once the request commits, with ids only."""
    w, gid = await two_albs(client, login, owner_sql, monkeypatch)
    lcu: list[tuple[str, ...]] = []
    queue_into(monkeypatch, lcu, [])
    card = await m9(client, w, gid)
    assert (card["status"], card["reason"]) == ("couldnt_check", detect.LCU_NOT_ACCEPTED)
    assert [s["label"] for s in card["subject"]] == ["shop-admin", "shop-alb"]
    accept(owner_sql, w, role=False)
    assert (await m9(client, w, gid))["reason"] == detect.LCU_NO_ROLE
    owner_sql(
        "UPDATE cloud_account SET resource_access = true WHERE connection_id = %s", w.connection
    )
    owner_sql("UPDATE map_cw_budget SET paused_at = now() WHERE connection_id = %s", w.connection)
    assert (await m9(client, w, gid))["reason"] == detect.LCU_MONTH_LIMIT
    assert lcu == [] and cw.calls == []
    owner_sql("UPDATE map_cw_budget SET paused_at = NULL WHERE connection_id = %s", w.connection)
    assert (await m9(client, w, gid))["reason"] == detect.LCU_READING
    assert lcu == [(w.tenant, w.connection, gid, "0", "None")]
    assert cw.calls == []  # the route itself never reads CloudWatch
    # A HEAD says the same and queues nothing (``platform/head.py``, #275).
    lcu.clear()
    head = await client.head(path(w, gid), headers=w.headers)
    await costmap_jobs.settle()
    assert head.status_code == 200 and lcu == []


async def test_map_ac5_m9_reads_each_albs_capacity_units_once_then_prices_the_move(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, cw
) -> None:
    """MAP-AC5 end to end: the read queues the job, the job reads both ALBs' hourly
    ``ConsumedLCUs`` and ``RequestCount`` (one call, four metrics, reserved first), a second run
    reads nothing, and the move is priced: one ALB hour a month saved, 0.02646 x 730 = 19.32
    (shop-admin has no listener of its own, so no listener is shared and no rule is added)."""
    w, gid = await two_albs(client, login, owner_sql, monkeypatch)
    accept(owner_sql, w)
    to_eu_west_2(owner_sql, w)
    owner_sql("TRUNCATE aws_price_rate, aws_price_miss")
    lcu: list[tuple[str, ...]] = []
    prices: list[str] = []
    queue_into(monkeypatch, lcu, prices)
    try:
        assert (await m9(client, w, gid))["reason"] == detect.LCU_READING
        assert len(lcu) == 1
        assert await run(w, gid) == "read"
        [call] = cw.calls
        # 14 days of whole hours (``lcus.window``), ending on the hour.
        start, end = call["StartTime"], call["EndTime"]
        assert end - start == timedelta(days=lcus.DAYS) and (end.minute, end.second) == (0, 0)
        stats = [q["MetricStat"] for q in call["MetricDataQueries"]]
        assert {(s["Metric"]["MetricName"], s["Stat"], s["Period"]) for s in stats} == {
            ("ConsumedLCUs", "Sum", 3600),
            ("RequestCount", "Sum", 3600),
        }
        assert sorted(s["Metric"]["Dimensions"][0]["Value"] for s in stats) == [
            f"app/{ADMIN}",
            f"app/{ADMIN}",
            f"app/{SHOP}",
            f"app/{SHOP}",
        ]
        [(arn, name)] = cw.assumed
        assert ":role/" in arn and name.endswith("-map-moves")
        assert used(owner_sql, w) == (4, False)
        # Stored: the next run and the next read ask CloudWatch nothing.
        assert await run(w, gid) == "fresh" and len(cw.calls) == 1
        lcu.clear()
        card = await m9(client, w, gid)
        assert (card["status"], card["reason"], lcu) == ("couldnt_check", detect.NOT_CACHED, [])
        payload = prices[-1]  # the first read's asked for the NAT gateway moves' prices too
        assert "AWSELB" in {r.service for r, _ in arch_jobs.decode(payload)}
        assert await arch_jobs.arch_prices_run(payload, fetch=price_list) >= 1
        card = await m9(client, w, gid)
        want = (ALB_HOUR * 730).quantize(Decimal("0.01"))
        assert (card["status"], card["money"]["highUsd"]) == ("recommended", str(want))
        assert card["money"]["basis"] == "price_list" and card["counted"] is True
        assert [p["sku"] for p in card["prices"]] == ["6AP766DZF74JPTE2"]
        assert card["money"]["lowUsd"] == str(want) and detect.RULES_FREE in card["assumptions"]
        assert [w_["id"] for w_ in card["waIds"]] == ["COST06-BP04"]
        # The rules were not all read in the Region: the quotas can't be checked.
        owner_sql(
            "UPDATE map_snapshot SET coverage = jsonb_set(coverage, "
            "'{calls,elasticloadbalancing:DescribeRules,eu-west-2}', '\"denied\"') WHERE id = %s",
            str(w.snapshot),
        )
        card = await m9(client, w, gid)
        assert (card["status"], card["reason"]) == ("couldnt_check", detect.PARTS_UNREAD)
        # Labels are names; an ARN is only in the node ids (the map's own, as every route's).
        assert "arn:aws" not in json.dumps(without_node_ids(card))
    finally:
        owner_sql("TRUNCATE aws_price_rate, aws_price_miss")


async def test_a_series_the_profile_stored_is_read_and_never_asked_again(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, cw
) -> None:
    """The profile's hourly ``ConsumedLCUs`` and ``RequestCount`` (``profile.plan._alb``, same
    series keys) are read as stored: no job is queued and the job asks CloudWatch nothing. A
    busy ALB (2 capacity units in one hour) is no candidate, so the other's series are never
    asked for."""
    w, gid = await two_albs(client, login, owner_sql, monkeypatch)
    accept(owner_sql, w)
    lcu: list[tuple[str, ...]] = []
    queue_into(monkeypatch, lcu, [])
    now = datetime.now(UTC)
    start, end = lcus.window(now)
    hours = int((end - start) / timedelta(hours=1))
    keys = [
        f"{ACCT}|us-east-1|AWS/ApplicationELB|{metric}|LoadBalancer=app/{lb}|Sum"
        for metric in ("ConsumedLCUs", "RequestCount")
        for lb in (SHOP, ADMIN)
    ]

    async def store(shop: list[float]) -> None:
        series = {
            (keys[0], 3600): Series(start, 3600, tuple(shop)),
            (keys[1], 3600): Series(start, 3600, tuple([0.5] * hours)),
            # No request in any hour: "Reported if there are registered targets", so none.
            (keys[2], 3600): Series(start, 3600, (None,) * hours),
            (keys[3], 3600): Series(start, 3600, tuple([40.0] * hours)),
        }
        async with get_sessionmaker()() as db, db.begin():
            await scope(db, tenant_id=uuid.UUID(w.tenant))
            await cw_reader.store_series(db, uuid.UUID(w.connection), series, now=now)

    await store([0.5] * hours)
    card = await m9(client, w, gid)
    # Read as stored: only the us-east-1 ALB price is missing now.
    assert (card["status"], card["reason"]) == ("couldnt_check", detect.NOT_CACHED)
    assert lcu == [] and await run(w, gid, now=now) == "fresh" and cw.calls == []
    await store([0.5] * (hours - 1) + [2.0])
    assert not by_move(await get(client, w, gid), "M9")
    # The other ALB's series gone: no card waits for them, so no read is queued (review N6).
    owner_sql(
        "DELETE FROM map_metric_series WHERE connection_id = %s AND metric_key = ANY(%s)",
        w.connection,
        [keys[1], keys[3]],
    )
    assert not by_move(await get(client, w, gid), "M9")
    await costmap_jobs.settle()
    assert lcu == []


async def test_the_months_limit_pauses_and_the_daily_budget_waits_for_tomorrow(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, cw
) -> None:
    """Every call is reserved first (``cw_reader``): a limit of one metric refuses the
    four-metric call, nothing is read and the month is paused, as the profile pauses it. A
    refused daily budget reads nothing either and queues the job for 00:05 UTC tomorrow."""
    w, gid = await two_albs(client, login, owner_sql, monkeypatch)
    accept(owner_sql, w, cap=1)
    lcu: list[tuple[str, ...]] = []
    queue_into(monkeypatch, lcu, [])
    now = datetime.now(UTC)
    assert await run(w, gid, now=now) == "paused"
    assert cw.calls == [] and used(owner_sql, w) == (0, True) and lcu == []
    owner_sql(
        "UPDATE map_cw_budget SET cap_metrics = 1000, paused_at = NULL WHERE connection_id = %s",
        w.connection,
    )
    monkeypatch.setattr(get_settings(), "metrics_daily_budget", 1)
    assert await run(w, gid, now=now) == "deferred" and cw.calls == []
    tomorrow = datetime.combine(now.date() + timedelta(days=1), time(0, 5), UTC)
    assert lcu == [(w.tenant, w.connection, gid, "1", str(tomorrow))]


async def test_a_new_month_starts_from_the_last_accepted_limit_and_none_is_never_made_up(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, cw
) -> None:
    w, gid = await two_albs(client, login, owner_sql, monkeypatch)
    accept(owner_sql, w, cap=700)
    owner_sql(
        "UPDATE map_cw_budget SET month = '2026-11-01' WHERE connection_id = %s", w.connection
    )
    assert await run(w, gid) == "read"
    assert owner_sql(
        "SELECT cap_metrics, used_metrics FROM map_cw_budget WHERE connection_id = %s "
        "AND month = %s",
        w.connection,
        month(),
    ) == [(700, 4)]
    owner_sql("DELETE FROM map_cw_budget WHERE connection_id = %s", w.connection)
    owner_sql("DELETE FROM map_metric_series WHERE connection_id = %s", w.connection)
    assert await run(w, gid) == "no_limit" and len(cw.calls) == 1
    assert owner_sql(
        "SELECT count(*) FROM map_cw_budget WHERE connection_id = %s", w.connection
    ) == [(0,)]


async def test_the_job_reads_nothing_unless_accepted_mapped_and_on(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, cw
) -> None:
    w, gid = await two_albs(client, login, owner_sql, monkeypatch)
    assert await run(w, gid) == "skipped"  # not accepted
    accept(owner_sql, w)
    assert await run(w, gid, now=datetime.now(UTC)) == "read"
    owner_sql("DELETE FROM map_metric_series WHERE connection_id = %s", w.connection)
    # Another connection's id as the group's: skipped.
    assert (
        await arch_jobs.arch_lcus_run(uuid.UUID(w.tenant), uuid.UUID(w.connection), uuid.uuid4())
        == "skipped"
    )
    owner_sql("UPDATE cloud_connection SET map_access = 'off' WHERE id = %s", w.connection)
    assert await run(w, gid) == "skipped"
    owner_sql("UPDATE cloud_connection SET map_access = 'on' WHERE id = %s", w.connection)
    monkeypatch.setattr(get_settings(), "costmap_moves", False)
    assert await run(w, gid) == "off"
    assert len(cw.calls) == 1


async def test_a_failed_read_logs_its_code_only_and_is_queued_again_then_left(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, cw
) -> None:
    w, gid = await two_albs(client, login, owner_sql, monkeypatch)
    accept(owner_sql, w)
    lcu: list[tuple[str, ...]] = []
    queue_into(monkeypatch, lcu, [])
    cw.error = "AccessDenied"
    now = datetime.now(UTC)
    with capture_logs() as logs:
        for attempt in range(len(arch_jobs.BACKOFF) + 1):
            assert await run(w, gid, now=now, attempt=attempt) == "failed"
    failed = [x for x in logs if x["event"] == "costmap.arch_lcus.read_failed"]
    assert len(failed) == 4 and {x["error"] for x in failed} == {
        "ClientError (AccessDenied, GetMetricData)"
    }
    said = json.dumps(logs, default=str)
    assert ACCT not in said and "shop-alb" not in said and "arn:aws" not in said
    # Three retries after 15 minutes, an hour and four hours; then once more a day later.
    assert lcu == [
        *(
            (w.tenant, w.connection, gid, str(i + 1), str(now + wait))
            for i, wait in enumerate(arch_jobs.BACKOFF)
        ),
        (w.tenant, w.connection, gid, str(arch_jobs.HELD), str(now + arch_jobs.FAILED_WAIT)),
    ]
    # The held try failing too is left: nothing more is queued.
    lcu.clear()
    assert await run(w, gid, now=now, attempt=arch_jobs.HELD) == "failed" and lcu == []
    # The reserved calls still count in the month's spend.
    assert used(owner_sql, w)[0] == 4 * (len(arch_jobs.BACKOFF) + 2)


@pytest.fixture
def real_jobs(owner_sql, monkeypatch):  # type: ignore[no-untyped-def]
    """The read queued as Procrastinate rows (``platform.jobs.defer_once``), the price reads
    kept in a list; the tenants' rows are deleted after (``procrastinate_jobs`` is shared)."""
    tenants: list[str] = []

    async def defer_prices(payload: str) -> None:
        return None

    monkeypatch.setattr(get_settings(), "jobs_mode", "queue")
    monkeypatch.setattr(arch_jobs, "defer_prices", defer_prices)
    yield tenants.append
    for t in tenants:
        owner_sql("DELETE FROM procrastinate_jobs WHERE args->>'tenant_id' = %s", t)


def jobs(owner_sql, gid: str) -> list[tuple[Any, ...]]:  # type: ignore[no-untyped-def]
    """The application's reads waiting or running: (status, attempt, when)."""
    return [
        tuple(r)
        for r in owner_sql(
            "SELECT status, args->>'attempt', scheduled_at FROM procrastinate_jobs "
            "WHERE task_name = %s AND args->>'group_id' = %s AND status IN ('todo', 'doing') "
            "ORDER BY id",
            arch_jobs.LCU_TASK,
            gid,
        )
    ]


def take(owner_sql, gid: str) -> tuple[int, int]:  # type: ignore[no-untyped-def]
    """A worker takes the application's waiting read (Procrastinate: todo, then doing)."""
    [(job, attempt)] = owner_sql(
        "SELECT id, args->>'attempt' FROM procrastinate_jobs WHERE task_name = %s "
        "AND args->>'group_id' = %s AND status = 'todo'",
        arch_jobs.LCU_TASK,
        gid,
    )
    owner_sql("UPDATE procrastinate_jobs SET status = 'doing' WHERE id = %s", job)
    return job, int(attempt)


async def work(owner_sql, w: W, gid: str, now: datetime, taken: Any = None) -> str:  # type: ignore[no-untyped-def]
    """Run the taken read as the task does (its own retry is queued while it is doing), then
    finish it (``retry=0``: the task returns, so the job succeeded)."""
    job, attempt = taken or take(owner_sql, gid)
    got = await run(w, gid, now=now, attempt=attempt)
    owner_sql("UPDATE procrastinate_jobs SET status = 'succeeded' WHERE id = %s", job)
    return got


async def test_m9_says_when_a_failed_read_is_tried_again_and_a_view_never_restarts_it(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, cw, real_jobs
) -> None:
    """PR #279 review S2 and N7 (the reviewer's probe F, with the jobs as rows). Every read
    fails: each back-off is said with its time, then that every try failed and when it is tried
    once more. No view queues a job beside the one waiting or running, or starts the tries
    again; only after the held try failed too does a view queue a new read."""
    w, gid = await two_albs(client, login, owner_sql, monkeypatch)
    real_jobs(w.tenant)
    accept(owner_sql, w)
    cw.error = "AccessDenied"
    now = datetime.now(UTC)
    for _ in range(2):  # queued once, then found waiting
        assert (await m9(client, w, gid))["reason"] == detect.LCU_READING
        assert jobs(owner_sql, gid) == [("todo", "0", None)]
    for i, wait in enumerate(arch_jobs.BACKOFF):
        assert await work(owner_sql, w, gid, now) == "failed"
        assert jobs(owner_sql, gid) == [("todo", str(i + 1), now + wait)]
        card = await m9(client, w, gid)
        assert card["reason"] == detect.LCU_RETRY.format(when=arch_jobs._when(now + wait))
    assert await work(owner_sql, w, gid, now) == "failed"
    held = now + arch_jobs.FAILED_WAIT
    failed = detect.LCU_FAILED.format(tries=len(arch_jobs.BACKOFF) + 1, when=arch_jobs._when(held))
    for _ in range(2):
        assert (await m9(client, w, gid))["reason"] == failed
        assert jobs(owner_sql, gid) == [("todo", str(arch_jobs.HELD), held)]
    # The held try running: being read, and nothing queued beside it.
    taken = take(owner_sql, gid)
    assert (await m9(client, w, gid))["reason"] == detect.LCU_READING
    assert jobs(owner_sql, gid) == [("doing", str(arch_jobs.HELD), held)]
    assert await work(owner_sql, w, gid, now, taken) == "failed" and jobs(owner_sql, gid) == []
    # Only now does a view queue the read again, from the first try.
    assert (await m9(client, w, gid))["reason"] == detect.LCU_READING
    assert jobs(owner_sql, gid) == [("todo", "0", None)]
    assert len(cw.calls) == len(arch_jobs.BACKOFF) + 2


async def test_m9_says_the_read_waits_for_tomorrow_when_the_days_budget_is_spent(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, cw, real_jobs
) -> None:
    """PR #279 review S2 (the reviewer's probe G). Today's CloudWatch budget can't cover the
    read: the card says it waits for 00:05 UTC tomorrow and the job is queued for then; were it
    run sooner, the budget refuses it and it waits for tomorrow again. Nothing is read."""
    w, gid = await two_albs(client, login, owner_sql, monkeypatch)
    real_jobs(w.tenant)
    accept(owner_sql, w)
    monkeypatch.setattr(get_settings(), "metrics_daily_budget", 3)  # four series to read
    now = datetime.now(UTC)
    tomorrow = arch_jobs.next_day(now)
    wait = detect.LCU_WAIT_DAY.format(when=arch_jobs._when(tomorrow))
    for _ in range(2):
        assert (await m9(client, w, gid))["reason"] == wait
        assert jobs(owner_sql, gid) == [("todo", "0", tomorrow)]
    assert await work(owner_sql, w, gid, now) == "deferred"
    assert jobs(owner_sql, gid) == [("todo", "1", tomorrow)]
    assert (await m9(client, w, gid))["reason"] == wait
    assert cw.calls == []
    # With the four in the budget, the read is queued to run now.
    owner_sql("DELETE FROM procrastinate_jobs WHERE args->>'tenant_id' = %s", w.tenant)
    monkeypatch.setattr(get_settings(), "metrics_daily_budget", 4)
    assert (await m9(client, w, gid))["reason"] == detect.LCU_READING
    assert jobs(owner_sql, gid) == [("todo", "0", None)]


async def test_a_view_while_the_read_runs_queues_nothing_and_a_dropped_retry_is_logged(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, cw, real_jobs
) -> None:
    """PR #279 review N7. A view while the read runs says it is being read and queues nothing
    beside it, so the back-off is never restarted. A read already waiting when the running one
    fails (one queued before this) takes its place: the dropped retry is logged, ids only."""
    w, gid = await two_albs(client, login, owner_sql, monkeypatch)
    real_jobs(w.tenant)
    accept(owner_sql, w)
    cw.error = "AccessDenied"
    await m9(client, w, gid)
    taken = take(owner_sql, gid)
    assert (await m9(client, w, gid))["reason"] == detect.LCU_READING
    assert jobs(owner_sql, gid) == [("doing", "0", None)]
    t, c, g = uuid.UUID(w.tenant), uuid.UUID(w.connection), uuid.UUID(gid)
    assert await arch_jobs.defer_lcus(t, c, g) is True
    assert await arch_jobs.defer_lcus(t, c, g) is False  # one waits at most
    with capture_logs() as logs:
        assert await work(owner_sql, w, gid, datetime.now(UTC), taken) == "failed"
    dropped = [x for x in logs if x["event"] == "costmap.arch_lcus.retry_dropped"]
    assert [(x["attempt"], x["connection_id"]) for x in dropped] == [(1, w.connection)]
    assert jobs(owner_sql, gid) == [("todo", "0", None)]


async def test_m9_says_which_albs_the_job_never_reads_past_its_limit(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, cw
) -> None:
    """PR #279 review N6. The job reads the first ``MAX_ALBS`` of an application's M9 ALBs (by
    id); the card names the rest as not read, and the job asks CloudWatch for the first only."""
    w, gid = await two_albs(client, login, owner_sql, monkeypatch)
    accept(owner_sql, w)
    lcu: list[tuple[str, ...]] = []
    queue_into(monkeypatch, lcu, [])
    monkeypatch.setattr(arch_jobs, "MAX_ALBS", 1)
    reason = (await m9(client, w, gid))["reason"]
    assert reason == f"{detect.LCU_READING} {detect.LCU_TOO_MANY.format(limit=1)}"
    assert len(lcu) == 1
    assert await run(w, gid) == "read"
    [call] = cw.calls
    stats = [q["MetricStat"] for q in call["MetricDataQueries"]]
    assert sorted(s["Metric"]["Dimensions"][0]["Value"] for s in stats) == [f"app/{ADMIN}"] * 2
    # Read: it says only why the other has none, and asks for nothing more.
    lcu.clear()
    reason = (await m9(client, w, gid))["reason"]
    assert reason == detect.LCU_TOO_MANY.format(limit=1) and lcu == []


async def test_an_alb_with_no_share_in_the_application_is_not_read(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, cw
) -> None:
    """PR #279 review R11: the job reads only the application's own ALBs (a share above 0); with
    one left, there is no M9 group and nothing to read."""
    w, gid = await two_albs(client, login, owner_sql, monkeypatch)
    accept(owner_sql, w)
    owner_sql(
        "UPDATE map_membership SET share = 0 WHERE group_id = %s AND node_id LIKE %s",
        gid,
        f"%{ADMIN}%",
    )
    assert await run(w, gid) == "fresh" and cw.calls == []


async def test_the_read_is_queued_once_per_application_with_ids_only(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    calls: list[tuple[str, str, str | None, dict[str, Any]]] = []

    async def record(
        app: Any, name: str, lock: str, run_lock: str | None = None, **kw: Any
    ) -> None:
        calls.append((name, lock, run_lock, kw))

    monkeypatch.setattr(platform_jobs, "defer_once", record)
    monkeypatch.setattr(platform_jobs, "get_job_app", lambda: None)
    t, c, g = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    at = datetime(2027, 1, 2, 0, 5, tzinfo=UTC)
    await arch_jobs.defer_lcus(t, c, g)
    await arch_jobs.defer_lcus(t, c, g, attempt=1, at=at)
    (n1, lock1, run1, kw1), (n2, lock2, run2, kw2) = calls
    assert n1 == n2 == arch_jobs.LCU_TASK
    assert lock1 == lock2 == f"{arch_jobs.LCU_LOCK}:{g}"
    assert run1 == run2 == f"{arch_jobs.LCU_LOCK}:{c}"
    ids = {"tenant_id": str(t), "connection_id": str(c), "group_id": str(g)}
    assert kw1 == {**ids, "attempt": "0", "schedule_at": None, "lock_mode": None}
    assert kw2 == {**ids, "attempt": "1", "schedule_at": at, "lock_mode": "mutex"}


async def test_the_task_reads_its_ids_and_has_a_deadline(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    seen: list[tuple[uuid.UUID, uuid.UUID, uuid.UUID, int]] = []

    async def fake(t: uuid.UUID, c: uuid.UUID, g: uuid.UUID, *, attempt: int = 0) -> str:
        seen.append((t, c, g, attempt))
        return "fresh"

    monkeypatch.setattr(arch_jobs, "arch_lcus_run", fake)
    t, c, g = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    assert await arch_jobs.arch_lcus(str(t), str(c), str(g), attempt="2") == "fresh"
    assert await arch_jobs.arch_lcus(str(t), "nope", str(g)) == "skipped"
    assert seen == [(t, c, g, 2)]
    assert platform_jobs.TASK_TIMEOUTS[arch_jobs.LCU_TASK] == 5 * 60
    assert any(n.endswith("costmap.arch_lcus") for n in platform_jobs.get_job_app().tasks)
