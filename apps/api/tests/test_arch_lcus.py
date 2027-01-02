"""M9's capacity units through the route and ``costmap.arch_lcus`` (5b-MOVES PR A2; ADR-023 §6).

The three-tier fixture account is stored, built and costed as ``test_arch_routes`` does, with a
second ALB in the same VPC (a copy of ``shop-alb``'s row under another name and id, as the
collector would store it) in the same application. CloudWatch answers through real boto3
clients with a Stubber behind the ``costmap_stub`` guard (``role="resource"``;
``test_profile_job.CloudWatch``, shaped like the GetMetricData reference), each hour's
``ConsumedLCUs`` 0.25 and each request metric 90. The route never calls AWS: it reads what is
stored and says why an ALB has no capacity units; the job reads only the series a card shown
waits for and not stored fresh (review n-r1-7), within the accepted monthly limit and the daily
budget. The read's job state (PR #279 reviews S2, N7, n-r1-3, n-r1-4, n-r1-6) is driven through
real Procrastinate rows where the route reads it (``work``).
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, time, timedelta
from decimal import Decimal
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy.exc import OperationalError
from structlog.testing import capture_logs
from test_arch_routes import QUIET, answer, by_move, get, on, path, price_list, tier_bill
from test_costmap_cost_routes import WEB1, W, member_group, without_node_ids, workspace
from test_profile_job import CloudWatch, Factory

from cloudoptics.connectors import service as connectors
from cloudoptics.connectors.aws import RenewalInProgress
from cloudoptics.costmap import arch_jobs, arch_routes, cw_reader
from cloudoptics.costmap import jobs as costmap_jobs
from cloudoptics.costmap.arch import detect, lcus
from cloudoptics.costmap.profile.series import Series
from cloudoptics.metrics.puller import BUDGET_API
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


def queue_into(  # type: ignore[no-untyped-def]
    monkeypatch,
    lcu: list[tuple[str, ...]],
    prices: list[str],
    recorded: list[dict[str, str]] | None = None,
) -> None:
    """The reads queued as (tenant, connection, group, attempt, when, why it waits); what a
    rest job records into ``recorded``."""

    async def defer_lcus(
        t: uuid.UUID,
        c: uuid.UUID,
        g: uuid.UUID,
        *,
        attempt: int = 0,
        at: Any = None,
        wait: str = "",
        **kw: str,
    ) -> None:
        lcu.append((str(t), str(c), str(g), str(attempt), str(at), wait))
        if recorded is not None:
            recorded.append(kw)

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
    assert lcu == [(w.tenant, w.connection, gid, "0", "None", "")]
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
    ``ConsumedLCUs`` (one call, two metrics, reserved first), a second run reads nothing, and
    the move is priced: one ALB hour a month saved, 0.02646 x 730 = 19.32. shop-admin has no
    listener of its own, so no listener is shared, no rule is added and no request metric is
    asked for (review n-r1-7)."""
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
            ("ConsumedLCUs", "Sum", 3600)
        }
        assert sorted(s["Metric"]["Dimensions"][0]["Value"] for s in stats) == [
            f"app/{ADMIN}",
            f"app/{SHOP}",
        ]
        [(arn, name)] = cw.assumed
        assert ":role/" in arn and name.endswith("-map-moves")
        assert used(owner_sql, w) == (2, False)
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
    two-metric call, nothing is read and the month is paused, as the profile pauses it. A
    refused daily budget reads nothing either and queues the same try for 00:05 UTC tomorrow:
    a wait uses up no try (review n-r1-6)."""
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
    assert lcu == [(w.tenant, w.connection, gid, "0", str(tomorrow), "day")]
    assert await run(w, gid, now=now, attempt=2) == "deferred"
    assert lcu[-1] == (w.tenant, w.connection, gid, "2", str(tomorrow), "day")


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
    ) == [(700, 2)]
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


async def test_a_failed_read_logs_its_code_only_backs_off_then_rests_a_week(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, cw
) -> None:
    w, gid = await two_albs(client, login, owner_sql, monkeypatch)
    accept(owner_sql, w)
    lcu: list[tuple[str, ...]] = []
    recorded: list[dict[str, str]] = []
    queue_into(monkeypatch, lcu, [], recorded)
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
    ids = (w.tenant, w.connection, gid)
    assert lcu == [
        *((*ids, str(i + 1), str(now + wait), "retry") for i, wait in enumerate(arch_jobs.BACKOFF)),
        (*ids, str(arch_jobs.HELD), str(now + arch_jobs.FAILED_WAIT), "held"),
    ]
    assert recorded == [{}] * (len(arch_jobs.BACKOFF) + 1)
    # The held try failing too: a new round a week later (review n-r1-6), recording what a view
    # compares to start it sooner (this month's limit and the stack's version).
    lcu.clear()
    recorded.clear()
    assert await run(w, gid, now=now, attempt=arch_jobs.HELD) == "failed"
    assert lcu == [(*ids, "0", str(now + arch_jobs.REST), "rest")]
    [(stack,)] = owner_sql(
        "SELECT coalesce(stack_version, '') FROM cloud_connection WHERE id = %s", w.connection
    )
    assert recorded == [{"since": now.isoformat(), "cap": "1000", "stack": stack}]
    assert len(arch_jobs.BACKOFF) + 2 == arch_jobs.TRIES
    assert timedelta(days=7) == arch_jobs.REST  # the controller's week (review n-r1-6)
    # The reserved calls still count in the month's spend.
    assert used(owner_sql, w)[0] == 2 * arch_jobs.TRIES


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
    """PR #279 reviews S2, N7 and n-r1-6 (the reviewer's probe F, with the jobs as rows). Every
    read fails: each back-off is said with its time, then that every try so far failed and when
    it is tried once more. No view queues a job beside the one waiting or running, or starts the
    tries again. After the held try failed too, the next round waits a week and the card says
    so (never "being read"); a view starts it sooner only once the customer raised the limit."""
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
    assert await work(owner_sql, w, gid, now, taken) == "failed"
    rest = now + arch_jobs.REST
    gave_up = detect.LCU_GAVE_UP.format(
        tries=arch_jobs.TRIES, day=arch_jobs._day(now), when=arch_jobs._when(rest)
    )
    for _ in range(2):
        reason = (await m9(client, w, gid))["reason"]
        assert reason == gave_up and "being read" not in reason
        assert jobs(owner_sql, gid) == [("todo", "0", rest)]
    assert f"({arch_jobs.TRIES} tries, the last on {now.day} " in gave_up
    # The customer raised this month's limit: the week's job is dropped, the read queued now.
    owner_sql("UPDATE map_cw_budget SET cap_metrics = 2000 WHERE connection_id = %s", w.connection)
    assert (await m9(client, w, gid))["reason"] == detect.LCU_READING
    assert jobs(owner_sql, gid) == [("todo", "0", None)]
    assert len(cw.calls) == arch_jobs.TRIES


async def test_m9_says_the_read_waits_for_tomorrow_when_the_days_budget_is_spent(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, cw, real_jobs
) -> None:
    """PR #279 reviews S2 and n-r1-6 (the reviewer's probe G). Today's CloudWatch budget can't
    cover the read: the card says it waits for 00:05 UTC tomorrow and the job is queued for
    then; were it run sooner, the budget refuses it and the same try waits for tomorrow again
    (a wait is no try). Nothing is read."""
    w, gid = await two_albs(client, login, owner_sql, monkeypatch)
    real_jobs(w.tenant)
    accept(owner_sql, w)
    monkeypatch.setattr(get_settings(), "metrics_daily_budget", 1)  # two series to read
    now = datetime.now(UTC)
    tomorrow = arch_jobs.next_day(now)
    wait = detect.LCU_WAIT_DAY.format(when=arch_jobs._when(tomorrow))
    for _ in range(2):
        assert (await m9(client, w, gid))["reason"] == wait
        assert jobs(owner_sql, gid) == [("todo", "0", tomorrow)]
    assert await work(owner_sql, w, gid, now) == "deferred"
    assert jobs(owner_sql, gid) == [("todo", "0", tomorrow)]
    assert (await m9(client, w, gid))["reason"] == wait
    assert cw.calls == []
    # With the two in the budget, the read is queued to run now.
    owner_sql("DELETE FROM procrastinate_jobs WHERE args->>'tenant_id' = %s", w.tenant)
    monkeypatch.setattr(get_settings(), "metrics_daily_budget", 2)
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
    # Today's budget covers the one series the job reads, not the one past the limit (X27).
    monkeypatch.setattr(get_settings(), "metrics_daily_budget", 1)
    reason = (await m9(client, w, gid))["reason"]
    assert reason == f"{detect.LCU_READING} {detect.LCU_TOO_MANY.format(limit=1)}"
    assert len(lcu) == 1
    assert await run(w, gid) == "read"
    [call] = cw.calls
    stats = [q["MetricStat"] for q in call["MetricDataQueries"]]
    assert [s["Metric"]["Dimensions"][0]["Value"] for s in stats] == [f"app/{ADMIN}"]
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
    await arch_jobs.defer_lcus(t, c, g, attempt=1, at=at, wait="retry")
    await arch_jobs.defer_lcus(t, c, g, at=at, wait="rest", since="x", cap="5", stack="1.2.0")
    (n1, lock1, run1, kw1), (n2, lock2, run2, kw2), (_, _, _, kw3) = calls
    assert n1 == n2 == arch_jobs.LCU_TASK
    assert lock1 == lock2 == f"{arch_jobs.LCU_LOCK}:{g}"
    assert run1 == run2 == f"{arch_jobs.LCU_LOCK}:{c}"
    ids = {"tenant_id": str(t), "connection_id": str(c), "group_id": str(g)}
    assert kw1 == {**ids, "attempt": "0", "wait": "", "schedule_at": None, "lock_mode": None}
    assert kw2 == {**ids, "attempt": "1", "wait": "retry", "schedule_at": at, "lock_mode": "mutex"}
    assert kw3 == {
        **ids,
        "attempt": "0",
        "wait": "rest",
        "since": "x",
        "cap": "5",
        "stack": "1.2.0",
        "schedule_at": at,
        "lock_mode": "mutex",
    }


async def test_the_task_reads_its_ids_and_has_a_deadline(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    seen: list[tuple[uuid.UUID, uuid.UUID, uuid.UUID, int]] = []

    async def fake(t: uuid.UUID, c: uuid.UUID, g: uuid.UUID, *, attempt: int = 0) -> str:
        seen.append((t, c, g, attempt))
        return "fresh"

    monkeypatch.setattr(arch_jobs, "arch_lcus_run", fake)
    t, c, g = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    assert await arch_jobs.arch_lcus(str(t), str(c), str(g), attempt="2") == "fresh"
    assert await arch_jobs.arch_lcus(str(t), str(c), str(g), "0", "rest", "x", "5", "") == "fresh"
    assert await arch_jobs.arch_lcus(str(t), "nope", str(g)) == "skipped"
    assert seen == [(t, c, g, 2), (t, c, g, 0)]
    assert platform_jobs.TASK_TIMEOUTS[arch_jobs.LCU_TASK] == 5 * 60
    # The read stops itself inside the worker's deadline, so running out of time backs off.
    assert platform_jobs.TASK_TIMEOUTS[arch_jobs.LCU_TASK] > arch_jobs.READ_DEADLINE_S
    assert any(n.endswith("costmap.arch_lcus") for n in platform_jobs.get_job_app().tasks)


# --- PR #279 round 2: why the read waits, any error backs off, the week's rest ------------------


def _at(monkeypatch, when: datetime) -> None:  # type: ignore[no-untyped-def]
    """The route's clock (``arch_routes.datetime.now`` only)."""

    class Later(datetime):
        @classmethod
        def now(cls, tz=None):  # type: ignore[no-untyped-def, override]
            return when if tz is None else when.astimezone(tz)

    monkeypatch.setattr(arch_routes, "datetime", Later)


async def test_a_read_waiting_for_the_days_budget_is_never_said_to_have_failed(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, cw, real_jobs
) -> None:
    """Review n-r1-3 (the reviewer's red probe). Today's budget can't cover the two series (one
    left), so the read waits for 00:05 UTC tomorrow. The card says so from why the job waits,
    not from today's budget: after the budget is raised, and at 00:01 UTC tomorrow when the new
    day's budget is whole, it still says the read waits for the budget, never that one failed."""
    w, gid = await two_albs(client, login, owner_sql, monkeypatch)
    real_jobs(w.tenant)
    accept(owner_sql, w)
    monkeypatch.setattr(get_settings(), "metrics_daily_budget", 2)
    now = datetime.now(UTC)
    tomorrow = arch_jobs.next_day(now)
    if tomorrow.date().replace(day=1) != month():
        owner_sql(
            "INSERT INTO map_cw_budget (tenant_id, connection_id, month, cap_metrics) "
            "VALUES (%s, %s, %s, 1000)",
            w.tenant,
            w.connection,
            tomorrow.date().replace(day=1),
        )
    owner_sql(
        "INSERT INTO aws_api_usage (tenant_id, day, api, units) VALUES (%s, %s, %s, 1)",
        w.tenant,
        now.date(),
        BUDGET_API,
    )
    wait = detect.LCU_WAIT_DAY.format(when=arch_jobs._when(tomorrow))
    assert (await m9(client, w, gid))["reason"] == wait
    assert jobs(owner_sql, gid) == [("todo", "0", tomorrow)]
    monkeypatch.setattr(get_settings(), "metrics_daily_budget", 1000)
    assert (await m9(client, w, gid))["reason"] == wait
    _at(monkeypatch, tomorrow - timedelta(minutes=4))
    reason = (await m9(client, w, gid))["reason"]
    assert reason == wait and "failed" not in reason
    assert jobs(owner_sql, gid) == [("todo", "0", tomorrow)]  # nothing queued beside it
    assert cw.calls == []


async def test_a_back_off_is_said_at_its_own_time_whatever_todays_budget(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, cw, real_jobs
) -> None:
    """Review n-r1-8 (X1): a retry waiting after a failed try is said as that, at its own time,
    even when today's budget could not cover the read now."""
    w, gid = await two_albs(client, login, owner_sql, monkeypatch)
    real_jobs(w.tenant)
    accept(owner_sql, w)
    cw.error = "AccessDenied"
    await m9(client, w, gid)
    now = datetime.now(UTC)
    assert await work(owner_sql, w, gid, now) == "failed"
    due = now + arch_jobs.BACKOFF[0]
    monkeypatch.setattr(get_settings(), "metrics_daily_budget", 1)
    assert (await m9(client, w, gid))["reason"] == detect.LCU_RETRY.format(
        when=arch_jobs._when(due)
    )
    assert jobs(owner_sql, gid) == [("todo", "1", due)]


class _Renewing:
    """Our own broker credentials are being renewed by another caller (transient, about us)."""

    def assume(self, role_arn: str, external_id: str, name: str):  # type: ignore[no-untyped-def]
        raise RenewalInProgress("renewal")


async def test_an_error_of_any_kind_backs_off_and_no_view_restarts_the_tries(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, cw, real_jobs
) -> None:
    """Review n-r1-4 (the reviewer's red probe): our broker's renewal still in progress (a
    ``TimeoutError`` of ours, not AWS's) is a failed try like any other. It is logged by class
    only, the job backs off and the card says when it is tried again; a view queues nothing."""
    w, gid = await two_albs(client, login, owner_sql, monkeypatch)
    real_jobs(w.tenant)
    accept(owner_sql, w)
    connectors.set_session_factory(_Renewing())
    await m9(client, w, gid)
    now = datetime.now(UTC)
    with capture_logs() as logs:
        assert await work(owner_sql, w, gid, now) == "failed"
    failed = [x["error"] for x in logs if x["event"] == "costmap.arch_lcus.read_failed"]
    assert failed == ["RenewalInProgress"]
    due = now + arch_jobs.BACKOFF[0]
    assert jobs(owner_sql, gid) == [("todo", "1", due)]
    card = await m9(client, w, gid)
    assert card["reason"] == detect.LCU_RETRY.format(when=arch_jobs._when(due))
    assert jobs(owner_sql, gid) == [("todo", "1", due)]


async def test_running_out_of_time_or_a_database_error_backs_off_and_cancelling_does_not(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, cw
) -> None:
    """Review n-r1-4: the read stops itself at ``READ_DEADLINE_S``, inside the worker's own
    deadline, so running out of time is a failed try that backs off, as is a database error.
    Cancellation (the worker stopping) is no failure: it is not caught and queues nothing."""
    import asyncio

    w, gid = await two_albs(client, login, owner_sql, monkeypatch)
    accept(owner_sql, w)
    lcu: list[tuple[str, ...]] = []
    queue_into(monkeypatch, lcu, [])
    now = datetime.now(UTC)

    async def slow(*args: Any) -> str:
        await asyncio.sleep(30)
        return "read"

    async def broken(*args: Any) -> str:
        raise OperationalError("SELECT 1", {}, Exception("gone"))

    async def cancelled(*args: Any) -> str:
        raise asyncio.CancelledError

    monkeypatch.setattr(arch_jobs, "READ_DEADLINE_S", 1)
    monkeypatch.setattr(arch_jobs, "_read_lcus", slow)
    with capture_logs() as logs:
        assert await run(w, gid, now=now) == "failed"
        monkeypatch.setattr(arch_jobs, "_read_lcus", broken)
        assert await run(w, gid, now=now, attempt=1) == "failed"
    failed = [x["error"] for x in logs if x["event"] == "costmap.arch_lcus.read_failed"]
    assert failed[0] == "TimeoutError" and failed[1].startswith("OperationalError")
    ids = (w.tenant, w.connection, gid)
    b = arch_jobs.BACKOFF
    assert lcu == [(*ids, "1", str(now + b[0]), "retry"), (*ids, "2", str(now + b[1]), "retry")]
    monkeypatch.setattr(arch_jobs, "_read_lcus", cancelled)
    with pytest.raises(asyncio.CancelledError):
        await run(w, gid, now=now)
    assert len(lcu) == 2
    assert cw.calls == []


async def test_the_weeks_rest_ends_early_only_on_a_change_the_code_can_see(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, cw, real_jobs
) -> None:
    """Review n-r1-6: after every try failed, the next round waits a week unless the customer
    changed something the code already sees (no new signal): this month's limit raised above the
    one the rest job recorded, or the stack's version other than it recorded. A lower limit
    changes nothing, and a rest job that could not record them is not started sooner."""
    w, gid = await two_albs(client, login, owner_sql, monkeypatch)
    real_jobs(w.tenant)
    accept(owner_sql, w)
    t, c, g = uuid.UUID(w.tenant), uuid.UUID(w.connection), uuid.UUID(gid)
    now = datetime.now(UTC)
    since = now - timedelta(days=1)
    rest = since + arch_jobs.REST
    [(stack,)] = owner_sql(
        "SELECT coalesce(stack_version, '') FROM cloud_connection WHERE id = %s", w.connection
    )
    kept = {"since": since.isoformat(), "wait": "rest", "at": rest}
    assert await arch_jobs.defer_lcus(t, c, g, **kept, cap="1000", stack=stack)  # type: ignore[arg-type]
    gave_up = detect.LCU_GAVE_UP.format(
        tries=arch_jobs.TRIES, day=arch_jobs._day(since), when=arch_jobs._when(rest)
    )
    assert (await m9(client, w, gid))["reason"] == gave_up
    owner_sql("UPDATE map_cw_budget SET cap_metrics = 500 WHERE connection_id = %s", w.connection)
    assert (await m9(client, w, gid))["reason"] == gave_up
    assert jobs(owner_sql, gid) == [("todo", "0", rest)]
    # The stack updated: the week's job is dropped and the read queued now.
    owner_sql("UPDATE cloud_connection SET stack_version = '99.0.0' WHERE id = %s", w.connection)
    assert (await m9(client, w, gid))["reason"] == detect.LCU_READING
    assert jobs(owner_sql, gid) == [("todo", "0", None)]
    # A rest job that recorded neither signal waits its week whatever changes.
    owner_sql("DELETE FROM procrastinate_jobs WHERE args->>'tenant_id' = %s", w.tenant)
    assert await arch_jobs.defer_lcus(t, c, g, **kept)  # type: ignore[arg-type]
    owner_sql("UPDATE map_cw_budget SET cap_metrics = 5000 WHERE connection_id = %s", w.connection)
    owner_sql("UPDATE cloud_connection SET stack_version = '100.0.0' WHERE id = %s", w.connection)
    assert (await m9(client, w, gid))["reason"] == gave_up
    assert jobs(owner_sql, gid) == [("todo", "0", rest)]
    assert cw.calls == []


async def test_another_applications_read_on_the_connection_is_not_this_ones(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, cw, real_jobs
) -> None:
    """Review n-r1-8 (X5): two applications on one connection. The other's retry, waiting under
    the connection's run lock, is not this application's: its own read is queued and said."""
    w, gid = await two_albs(client, login, owner_sql, monkeypatch)
    real_jobs(w.tenant)
    accept(owner_sql, w)
    other = uuid.uuid4()
    later = datetime.now(UTC) + timedelta(hours=1)
    t, c = uuid.UUID(w.tenant), uuid.UUID(w.connection)
    assert await arch_jobs.defer_lcus(t, c, other, attempt=1, at=later, wait="retry")
    assert (await m9(client, w, gid))["reason"] == detect.LCU_READING
    assert jobs(owner_sql, gid) == [("todo", "0", None)]
    assert jobs(owner_sql, str(other)) == [("todo", "1", later)]


async def test_a_stalled_read_is_being_read_then_backs_off_never_doubled(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, cw, real_jobs
) -> None:
    """Review n-r1-8 (X23, the reviewer's stalled probe). The read is taken and its worker dies:
    the card says being read and nothing is queued beside it; stall recovery puts the same row
    back (todo, due now), which is still "being read", never "tried again at" a past time; it
    runs, fails and backs off from its own attempt."""
    w, gid = await two_albs(client, login, owner_sql, monkeypatch)
    real_jobs(w.tenant)
    accept(owner_sql, w)
    cw.error = "AccessDenied"
    await m9(client, w, gid)
    take(owner_sql, gid)
    for _ in range(2):
        assert (await m9(client, w, gid))["reason"] == detect.LCU_READING
        assert jobs(owner_sql, gid) == [("doing", "0", None)]
    app = platform_jobs.get_job_app()
    async with app.open_async():
        assert await platform_jobs.recover_stalled_jobs(app) == 1
    # retry_job puts it back due now (a time, where the view's own job had none): still being
    # read, never "tried again at about" a time already past.
    [(status, attempt, due)] = jobs(owner_sql, gid)
    assert (status, attempt) == ("todo", "0") and due is not None
    assert (await m9(client, w, gid))["reason"] == detect.LCU_READING
    assert [j[:2] for j in jobs(owner_sql, gid)] == [("todo", "0")]
    now = datetime.now(UTC)
    assert await work(owner_sql, w, gid, now) == "failed"
    wait = now + arch_jobs.BACKOFF[0]
    assert jobs(owner_sql, gid) == [("todo", "1", wait)]
    card = await m9(client, w, gid)
    assert card["reason"] == detect.LCU_RETRY.format(when=arch_jobs._when(wait))


async def test_a_lambda_target_group_named_only_by_an_action_is_loaded_by_the_route(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, cw
) -> None:
    """Review n-r1-8 (X3). A Lambda target group has no VPC, so the route finds it only by the
    ARN a listener's action names; its targets are then counted. Without it the targets
    couldn't be checked, and the card says so."""
    w, gid = await two_albs(client, login, owner_sql, monkeypatch)
    snap = str(w.snapshot)
    fn_tg = f"arn:aws:elasticloadbalancing:us-east-1:{ACCT}:targetgroup/shop-fn-tg/0123456789abcdef"
    [(listener,)] = owner_sql(
        "SELECT node_id FROM map_node WHERE snapshot_id = %s AND kind = 'listener'", snap
    )
    forward = [{"Type": "forward", "TargetGroupArns": [fn_tg]}]
    owner_sql(
        "INSERT INTO map_node (tenant_id, snapshot_id, node_id, kind, arn, native_id, "
        "account_id, region, az, vpc_id, subnet_id, name, tags, cfn_stack, attrs) "
        "SELECT tenant_id, snapshot_id, replace(replace(node_id, %s, %s), %s, %s), kind, "
        "replace(replace(arn, %s, %s), %s, %s), replace(replace(native_id, %s, %s), %s, %s), "
        "account_id, region, az, vpc_id, subnet_id, name, tags, cfn_stack, "
        "replace(attrs::text, %s, %s)::jsonb || jsonb_build_object('Port', 8443, "
        "'Actions', %s::jsonb) FROM map_node WHERE snapshot_id = %s AND node_id = %s",
        *(SHOP, ADMIN, "f2f7dc8efc522ab2", "f2f7dc8efc522ab3") * 3,
        SHOP,
        ADMIN,
        json.dumps(forward),
        snap,
        listener,
    )
    [(tg,)] = owner_sql(
        "SELECT node_id FROM map_node WHERE snapshot_id = %s AND kind = 'target_group'", snap
    )
    targets = {"TargetType": "lambda", "LoadBalancerArns": [], "Targets": [{"Id": "fn"}]}
    owner_sql(
        "INSERT INTO map_node (tenant_id, snapshot_id, node_id, kind, arn, native_id, "
        "account_id, region, az, vpc_id, subnet_id, name, tags, cfn_stack, attrs) "
        "SELECT tenant_id, snapshot_id, %s, kind, %s, %s, account_id, region, NULL, NULL, "
        "NULL, 'shop-fn-tg', tags, cfn_stack, %s::jsonb FROM map_node "
        "WHERE snapshot_id = %s AND node_id = %s",
        f"{tg}-fn",
        fn_tg,
        fn_tg,
        json.dumps(targets),
        snap,
        tg,
    )
    card = await m9(client, w, gid)
    assert (card["status"], card["reason"]) == ("couldnt_check", detect.LCU_NOT_ACCEPTED)
    assert detect.TARGETS_UNREAD not in card["reason"]
    # The same action naming a target group the snapshot doesn't hold: couldn't check.
    owner_sql("DELETE FROM map_node WHERE snapshot_id = %s AND node_id = %s", snap, f"{tg}-fn")
    card = await m9(client, w, gid)
    assert card["reason"] == f"{detect.LCU_NOT_ACCEPTED} {detect.TARGETS_UNREAD}"
