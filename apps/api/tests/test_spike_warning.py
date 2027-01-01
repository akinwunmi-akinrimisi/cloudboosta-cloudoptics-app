"""4b-ALR: an early warning of AWS usage spikes, by email, switched off (ADR-039, PRD v2 ALR).

The checks run as on staging: ``spikes.check`` is queued (``defer_once``) and run by a
Procrastinate worker with the deadline middleware, over the real session factory seam
(``connectors.set_session_factory``) whose CloudWatch is a real boto3 client with a Stubber
behind the resource role's guard (``costmap_stub``, ``role="resource"``), so every call is checked
against botocore's model and the role's operations. ListMetrics and GetMetricData answer in the
API reference's shapes (Metrics with Namespace, MetricName, Dimensions; MetricDataResults with
Id, Label, Timestamps, Values, StatusCode). Prices are ``aws_price_rate`` rows shaped like the
Price List files read 1 Jan 2027 (AmazonBedrockFoundationModels 20261222182239, AmazonEC2),
deleted afterwards. The job's clock is ``spikes.service.clock``; email goes to the ``Outbox``.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable, Iterator
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest
import yaml
from costmap_stub import stubbed
from httpx import AsyncClient
from test_ingestion import connected
from test_ourside_alert import Outbox

from cloudoptics.connectors import service as connectors
from cloudoptics.costmap import price_source
from cloudoptics.notifications.email import set_mailer
from cloudoptics.platform.settings import Settings, get_settings

REPO = Path(__file__).resolve().parents[3]
# Tuesday 12 Jan 2027, 10:25 UTC (11:25 in Lagos, the default time zone).
NOW = datetime(2027, 1, 12, 10, 25, tzinfo=UTC)
HOUR = timedelta(hours=1)
REGION = "us-east-1"
OTHER = "eu-west-1"
SONNET = "us.anthropic.claude-sonnet-4-6"
LLAMA = "us.meta.llama3-3-70b-instruct-v1:0"
NAT = "nat-0123456789abcdef0"
NAT2 = "nat-0fedcba9876543210"
VERSION = "test-spike-20270101"
GIB = 1024**3
TASKS = ["spikes:spikes.check"]

# Price List rows as the files list them (us-east-1, read 1 Jan 2027).
PRICES: list[tuple[str, str, str, str, str, dict[str, str]]] = [
    (
        "AmazonBedrockFoundationModels",
        "KPFGPZJ8VWMREGAV",
        "1M tokens",
        "3.3000000000",
        "input",
        {
            "usagetype": "USE1-MP:USE1_InputTokenCount-Units",
            "feature": "On-demand Inference",
            "inferenceType": "Input tokens",
            "model": "Claude Sonnet 4.6",
            "provider": "Anthropic",
            "regionCode": REGION,
        },
    ),
    (
        "AmazonBedrockFoundationModels",
        "4BCSX42248MW35W4",
        "1M tokens",
        "3.0000000000",
        "input-global",
        {
            "usagetype": "USE1-MP:USE1_InputTokenCount_Global-Units",
            "feature": "On-demand Inference",
            "inferenceType": "Input tokens",
            "model": "Claude Sonnet 4.6",
            "provider": "Anthropic",
            "regionCode": REGION,
        },
    ),
    (
        "AmazonBedrockFoundationModels",
        "GMB9AQ5DYNAGYZEC",
        "1M tokens",
        "16.5000000000",
        "output",
        {
            "usagetype": "USE1-MP:USE1_OutputTokenCount-Units",
            "feature": "On-demand Inference",
            "inferenceType": "Output tokens",
            "model": "Claude Sonnet 4.6",
            "provider": "Anthropic",
            "regionCode": REGION,
        },
    ),
    (
        "AmazonEC2",
        "NATSKU",
        "GB",
        "0.0450000000",
        "nat",
        {
            "productFamily": "NAT Gateway",
            "usagetype": "USE1-NatGateway-Bytes",
            "regionCode": REGION,
        },
    ),
    (
        "AmazonEC2",
        "M5LSKU",
        "Hrs",
        "0.0960000000",
        "m5.large",
        {
            "instanceType": "m5.large",
            "operatingSystem": "Linux",
            "tenancy": "Shared",
            "preInstalledSw": "NA",
            "capacitystatus": "Used",
            "vcpu": "2",
            "usagetype": "BoxUsage:m5.large",
            "regionCode": REGION,
        },
    ),
    (
        "AmazonEC2",
        "C5XLSKU",
        "Hrs",
        "0.1700000000",
        "c5.xlarge",
        {
            "instanceType": "c5.xlarge",
            "operatingSystem": "Linux",
            "tenancy": "Shared",
            "preInstalledSw": "NA",
            "capacitystatus": "Used",
            "vcpu": "4",
            "usagetype": "BoxUsage:c5.xlarge",
            "regionCode": REGION,
        },
    ),
]


def hourly(at: datetime) -> datetime:
    return at.replace(minute=0, second=0, microsecond=0)


class CloudWatch:
    """CloudWatch as the resource role sees it. ``metrics`` per Region are what ListMetrics
    knows; ``usage(namespace, metric, dims, hour)`` is the hour's Sum (or Average for
    ``ResourceCount``), None for no point. Points exist up to ``clock``, the current hour's
    included: a partial hour is answered, as CloudWatch answers it."""

    def __init__(self, clock: Callable[[], datetime]) -> None:
        self.clock = clock
        self.metrics: dict[str, list[dict[str, Any]]] = {}
        self.spikes: dict[tuple[str, str], dict[datetime, float]] = {}
        self.listed: list[tuple[str, dict[str, Any]]] = []
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.error: str | None = None

    def add(self, region: str, namespace: str, metric: str, **dims: str) -> None:
        self.metrics.setdefault(region, []).append(
            {
                "Namespace": namespace,
                "MetricName": metric,
                "Dimensions": [{"Name": k, "Value": v} for k, v in dims.items()],
            }
        )

    def spike(self, item: str, metric: str, hour: datetime, value: float) -> None:
        self.spikes.setdefault((item, metric), {})[hour] = value

    def usage(self, metric: str, dims: dict[str, str], hour: datetime) -> float | None:
        item = dims.get("ModelId") or dims.get("NatGatewayId") or dims.get("Class", "")
        override = self.spikes.get((item, metric), {})
        if hour in override:
            return override[hour]
        normal = {
            "InputTokenCount": 100_000.0,
            "OutputTokenCount": 20_000.0,
            "BytesInFromSource": float(GIB),
            "BytesInFromDestination": float(GIB),
            "ResourceCount": 6.0,
        }
        return normal.get(metric)

    def client(self, region: str) -> Any:
        client, stub = stubbed("cloudwatch", region, role="resource")

        def answer(params: dict[str, Any], model: Any, **_: Any) -> None:
            if model.name == "ListMetrics":
                self.listed.append((region, dict(params)))
                wanted = {(d["Name"], d.get("Value")) for d in params.get("Dimensions", [])}
                found = [
                    m
                    for m in self.metrics.get(region, [])
                    if m["Namespace"] == params["Namespace"]
                    and m["MetricName"] == params.get("MetricName", m["MetricName"])
                    and all(
                        any(d["Name"] == n and v in (None, d["Value"]) for d in m["Dimensions"])
                        for n, v in wanted
                    )
                ]
                stub.add_response("list_metrics", {"Metrics": found})
                return
            self.calls.append((region, dict(params)))
            if self.error:
                stub.add_client_error("get_metric_data", self.error, self.error, 400)
                return
            start, end = params["StartTime"], params["EndTime"]
            until = self.clock()
            results = []
            for q in params["MetricDataQueries"]:
                stat = q["MetricStat"]
                dims = {d["Name"]: d["Value"] for d in stat["Metric"]["Dimensions"]}
                stamps, values = [], []
                at = start
                while at < end and at < until:
                    value = self.usage(stat["Metric"]["MetricName"], dims, at)
                    if value is not None:
                        stamps.append(at)
                        values.append(value)
                    at += timedelta(seconds=stat["Period"])
                results.append(
                    {
                        "Id": q["Id"],
                        "Label": stat["Metric"]["MetricName"],
                        "Timestamps": stamps,
                        "Values": values,
                        "StatusCode": "Complete",
                    }
                )
            stub.add_response("get_metric_data", {"MetricDataResults": results, "Messages": []})

        client.meta.events.register_first("before-parameter-build.*.*", answer)
        stub.activate()
        return client

    def queries(self) -> list[dict[str, Any]]:
        return [q for _, p in self.calls for q in p["MetricDataQueries"]]


class Session:
    def __init__(self, cw: CloudWatch) -> None:
        self.cw = cw

    def client(self, service: str, region: str = REGION) -> Any:
        if service != "cloudwatch":
            raise AssertionError(f"{service} is not read by the spike warning")
        return self.cw.client(region)


class Factory:
    def __init__(self, cw: CloudWatch) -> None:
        self.cw = cw
        self.assumed: list[tuple[str, str]] = []

    def assume(self, role_arn: str, external_id: str, name: str) -> Session:
        self.assumed.append((role_arn, name))
        return Session(self.cw)


class Clock:
    def __init__(self) -> None:
        self.now = NOW

    def __call__(self) -> datetime:
        return self.now


def clear(owner_sql) -> None:  # type: ignore[no-untyped-def]
    owner_sql("DELETE FROM aws_price_rate WHERE version = %s", VERSION)
    owner_sql(
        "DELETE FROM procrastinate_jobs WHERE task_name = ANY(%s) "
        "OR (queue_name = 'analysis' AND status = 'todo')",
        TASKS,
    )


@pytest.fixture
def outbox() -> Iterator[Outbox]:
    box = Outbox()
    set_mailer(box)
    yield box
    set_mailer(None)


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    from cloudoptics.spikes import service

    c = Clock()
    monkeypatch.setattr(service, "clock", c)
    return c


@pytest.fixture
def cw(app, owner_sql, clock: Clock, monkeypatch: pytest.MonkeyPatch) -> Iterator[CloudWatch]:  # type: ignore[no-untyped-def]
    """The switch on, the fake CloudWatch and prices in place, no Price List call possible."""
    monkeypatch.setattr(get_settings(), "spike_warning", True)
    fetched: list[tuple[str, str]] = []

    def no_fetch() -> Any:
        async def fetch(ref: Any, region: str) -> list[str]:
            fetched.append((ref.service, region))
            return []

        return fetch

    monkeypatch.setattr(price_source, "default_fetch", no_fetch)
    w = CloudWatch(clock)
    w.fetched = fetched  # type: ignore[attr-defined]
    connectors.set_session_factory(Factory(w))
    clear(owner_sql)
    prices(owner_sql)
    yield w
    connectors.set_session_factory(None)
    clear(owner_sql)


def prices(owner_sql, *, leave_out: tuple[str, ...] = ()) -> None:  # type: ignore[no-untyped-def]
    for service, sku, unit, usd, name, attrs in PRICES:
        if name in leave_out:
            continue
        owner_sql(
            "INSERT INTO aws_price_rate (service, region, sku, term, unit, usd, attrs, version, "
            "publication_date, effective_date, fetched_at) VALUES (%s, %s, %s, 'OnDemand', %s, "
            "%s, %s, %s, '2026-12-22T18:22:39Z', '2026-12-01T00:00:00Z', now())",
            service,
            REGION,
            sku,
            unit,
            Decimal(usd),
            json.dumps(attrs),
            VERSION,
        )


class W:
    def __init__(self, tenant: str, connection: str, account: str, headers: dict[str, str]):
        self.tenant, self.connection, self.account, self.headers = (
            tenant,
            connection,
            account,
            headers,
        )

    @property
    def settings(self) -> str:
        return f"/v1/tenants/{self.tenant}/spike-warnings/settings"

    @property
    def warnings(self) -> str:
        return f"/v1/tenants/{self.tenant}/spike-warnings"


def bill(owner_sql, w: W, day: date, usage_type: str, usd: str, region: str = REGION,  # type: ignore[no-untyped-def]
         service: str = "AmazonBedrock") -> None:  # fmt: skip
    owner_sql(
        "INSERT INTO cost_daily (tenant_id, connection_id, usage_date, billing_period, "
        "provider_account_id, service_code, service_name, service_category, region_id, usage_type, "
        "charge_category, billed_cost_usd, effective_cost_usd, net_cost_usd, data_version) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, 'AI', %s, %s, 'Usage', %s, %s, %s, 'v1')",
        w.tenant,
        w.connection,
        day,
        day.replace(day=1),
        w.account,
        service,
        service,
        region,
        usage_type,
        Decimal(usd),
        Decimal(usd),
        Decimal(usd),
    )


async def workspace(  # type: ignore[no-untyped-def]
    client: AsyncClient,
    login,
    owner_sql,
    cw: CloudWatch,
    *,
    tz: str = "Africa/Lagos",
    cap: int = 100_000,
    used: int = 0,
    nat: bool = True,
    bedrock: bool = True,
    enable: bool = True,
    **settings: Any,
) -> W:
    """A connected AWS account with the CloudWatch charge accepted and a read limit for
    January 2027, the resource role on, last week's bill showing Bedrock and NAT in us-east-1
    (and nothing in eu-west-1's CloudWatch being read), and the warning turned on by an admin."""
    tenant, connection, headers = await connected(client, login, owner_sql)
    [(account,)] = owner_sql(
        "SELECT provider_account_id FROM cloud_connection WHERE id = %s", connection
    )
    w = W(tenant, connection, str(account), headers)
    owner_sql("UPDATE cloud_connection SET cw_accepted_at = now() WHERE id = %s", connection)
    owner_sql("UPDATE tenant SET time_zone = %s WHERE id = %s", tz, tenant)
    owner_sql(
        "INSERT INTO cloud_account (id, tenant_id, connection_id, provider_account_id, "
        "account_type, resource_access) VALUES (gen_random_uuid(), %s, %s, %s, 'standalone', "
        "true)",
        tenant,
        connection,
        w.account,
    )
    owner_sql(
        "INSERT INTO map_cw_budget (tenant_id, connection_id, month, cap_metrics, used_metrics) "
        "VALUES (%s, %s, '2027-01-01', %s, %s)",
        tenant,
        connection,
        cap,
        used,
    )
    for day in (date(2027, 1, 10), date(2027, 1, 11)):
        if bedrock:
            bill(owner_sql, w, day, "USE1-MP:USE1_InputTokenCount-Units", "15.84")
        if nat:
            bill(owner_sql, w, day, "USE1-NatGateway-Bytes", "2.16", service="AmazonEC2")
    # Metrics CloudWatch knows: Sonnet through the US inference profile (and its long-context
    # subset, which would count the same tokens twice), the NAT gateway, and a Region the bill
    # shows no spend in.
    cw.add(REGION, "AWS/Bedrock", "InputTokenCount", ModelId=SONNET)
    cw.add(REGION, "AWS/Bedrock", "OutputTokenCount", ModelId=SONNET)
    cw.add(REGION, "AWS/Bedrock", "InputTokenCount", ModelId=SONNET, ContextWindow="200k-1M")
    cw.add(REGION, "AWS/NATGateway", "BytesInFromSource", NatGatewayId=NAT)
    cw.add(REGION, "AWS/NATGateway", "BytesInFromDestination", NatGatewayId=NAT)
    cw.add(OTHER, "AWS/NATGateway", "BytesInFromSource", NatGatewayId=NAT2)
    if enable:
        r = await client.put(w.settings, json={"enabled": True, **settings}, headers=headers)
        assert r.status_code == 200, r.text
    return w


async def run(w: W, clock: Clock, at: datetime) -> None:
    """One queued ``spikes.check`` of the workspace, run by a worker at ``at``."""
    from procrastinate.worker import Worker

    from cloudoptics.platform import jobs
    from cloudoptics.spikes import jobs as spike_jobs

    async def no_schedule(self: Worker) -> None:
        return None

    clock.now = at
    app = jobs.get_job_app()
    deferrer = Worker._periodic_deferrer
    Worker._periodic_deferrer = no_schedule  # type: ignore[method-assign]
    try:
        async with app.open_async():
            await spike_jobs.defer_check(app, w.tenant)
            await app.run_worker_async(
                queues=["analysis"],
                wait=False,
                install_signal_handlers=False,
                listen_notify=False,
                worker_middleware=[jobs.deadline_middleware],
            )
    finally:
        Worker._periodic_deferrer = deferrer  # type: ignore[method-assign]


def job_results(owner_sql) -> list[str]:  # type: ignore[no-untyped-def]
    return [
        str(s)
        for (s,) in owner_sql(
            "SELECT status FROM procrastinate_jobs WHERE task_name = ANY(%s) ORDER BY id", TASKS
        )
    ]


def episodes(owner_sql, w: W) -> list[tuple[Any, ...]]:  # type: ignore[no-untyped-def]
    return owner_sql(  # type: ignore[no-any-return]
        "SELECT source, item, started_at, ended_at FROM spike_episode WHERE tenant_id = %s "
        "ORDER BY started_at, item",
        w.tenant,
    )


def lines(owner_sql, w: W) -> list[tuple[Any, ...]]:  # type: ignore[no-untyped-def]
    return owner_sql(  # type: ignore[no-any-return]
        "SELECT dedupe_key, status FROM notification WHERE tenant_id = %s "
        "AND kind = 'spike_warning' ORDER BY dedupe_key",
        w.tenant,
    )


def check_row(owner_sql, w: W) -> tuple[Any, ...]:  # type: ignore[no-untyped-def]
    [row] = owner_sql(
        "SELECT status, reason, metrics, gaps, checked_hour FROM spike_check "
        "WHERE connection_id = %s",
        w.connection,
    )
    return row


def spike_sonnet(cw: CloudWatch, hour: datetime) -> None:
    """3M input and 1M output tokens in the hour: USD 26.40 at the US profile's price, against
    USD 0.66 in a usual hour."""
    cw.spike(SONNET, "InputTokenCount", hour, 3_000_000.0)
    cw.spike(SONNET, "OutputTokenCount", hour, 1_000_000.0)


# --- AC1: what is read, and only within the accepted limit -----------------------------------


async def test_alr_ac1_reads_hourly_usage_only_where_the_bill_shows_spend(
    client: AsyncClient, login, owner_sql, cw: CloudWatch, clock: Clock, outbox: Outbox
) -> None:
    w = await workspace(client, login, owner_sql, cw)
    await run(w, clock, NOW)
    assert job_results(owner_sql) == ["succeeded"]
    # Only us-east-1 (the bill's Region), only its services' namespaces, active metrics only.
    assert {r for r, _ in cw.listed} == {REGION}
    assert {(p["Namespace"], p["MetricName"]) for _, p in cw.listed} == {
        ("AWS/Bedrock", "InputTokenCount"),
        ("AWS/Bedrock", "OutputTokenCount"),
        ("AWS/NATGateway", "BytesInFromSource"),
        ("AWS/NATGateway", "BytesInFromDestination"),
    }
    assert all(p["RecentlyActive"] == "PT3H" for _, p in cw.listed)
    qs = cw.queries()
    assert sorted(
        (q["MetricStat"]["Metric"]["MetricName"], q["MetricStat"]["Stat"]) for q in qs
    ) == [
        ("BytesInFromDestination", "Sum"),
        ("BytesInFromSource", "Sum"),
        ("InputTokenCount", "Sum"),
        ("OutputTokenCount", "Sum"),
    ]
    # The long-context subset is not read (it would count the same tokens twice).
    assert all(len(q["MetricStat"]["Metric"]["Dimensions"]) == 1 for q in qs)
    assert {q["MetricStat"]["Period"] for q in qs} == {3600}
    [(_, params)] = cw.calls
    # Four weeks of hours before the newest complete hour, and that hour.
    assert params["EndTime"] == datetime(2027, 1, 12, 10, tzinfo=UTC)
    assert params["StartTime"] == datetime(2027, 1, 12, 9, tzinfo=UTC) - timedelta(days=28)
    # Each metric is counted in the accepted monthly limit and the daily budget.
    assert owner_sql(
        "SELECT used_metrics FROM map_cw_budget WHERE connection_id = %s", w.connection
    ) == [(4,)]
    assert owner_sql(
        "SELECT units FROM aws_api_usage WHERE tenant_id = %s AND api = 'cloudwatch.GetMetricData'",
        w.tenant,
    ) == [(4,)]
    status, reason, metrics, gaps, checked = check_row(owner_sql, w)
    assert (status, reason, metrics, gaps) == ("checked", None, 4, [])
    assert checked == datetime(2027, 1, 12, 9, tzinfo=UTC)
    assert outbox.sent == []  # a usual hour: nothing to say
    factory = connectors.get_session_factory()
    assert isinstance(factory, Factory)
    assert factory.assumed == [
        (f"arn:aws:iam::{w.account}:role/CloudopticsResourceReadOnly", factory.assumed[0][1])
    ]
    assert factory.assumed[0][1].endswith("-spike-warning")


async def test_alr_ac1_no_read_over_the_accepted_limit(
    client: AsyncClient, login, owner_sql, cw: CloudWatch, clock: Clock, outbox: Outbox
) -> None:
    # Three metrics left this month; the run needs four: nothing is read, the month pauses.
    w = await workspace(client, login, owner_sql, cw, cap=1000, used=997)
    spike_sonnet(cw, datetime(2027, 1, 12, 9, tzinfo=UTC))
    await run(w, clock, NOW)
    assert cw.calls == []
    assert owner_sql(
        "SELECT used_metrics, paused_at IS NOT NULL FROM map_cw_budget WHERE connection_id = %s",
        w.connection,
    ) == [(997, True)]
    status, reason, _, _, _ = check_row(owner_sql, w)
    assert (status, reason) == ("paused", "read_limit_reached")
    assert outbox.sent == []
    # A paused month reads nothing more until the admin raises the limit or the month ends.
    await run(w, clock, NOW + HOUR)
    assert cw.calls == []


async def test_alr_ac1_no_limit_row_is_never_made_up(
    client: AsyncClient, login, owner_sql, cw: CloudWatch, clock: Clock, outbox: Outbox
) -> None:
    w = await workspace(client, login, owner_sql, cw)
    owner_sql("DELETE FROM map_cw_budget WHERE connection_id = %s", w.connection)
    await run(w, clock, NOW)
    assert cw.calls == [] and cw.listed == []
    assert owner_sql(
        "SELECT count(*) FROM map_cw_budget WHERE connection_id = %s", w.connection
    ) == [(0,)]
    assert check_row(owner_sql, w)[:2] == ("couldnt_check", "no_read_limit")


async def test_alr_ac1_a_role_that_may_not_read_is_couldnt_check(
    client: AsyncClient, login, owner_sql, cw: CloudWatch, clock: Clock, outbox: Outbox
) -> None:
    """Every access template grants the resource role GetMetricData and ListMetrics; an
    organization policy can still deny them. Then the hour is "couldn't check" with its own
    reason, nothing is judged, and the hour is judged at the next run that can read."""
    w = await workspace(client, login, owner_sql, cw)
    spike_sonnet(cw, datetime(2027, 1, 12, 9, tzinfo=UTC))
    await run(w, clock, NOW - HOUR)  # 08:00 judged
    cw.error = "AccessDenied"
    await run(w, clock, NOW)
    status, reason, _, gaps, checked = check_row(owner_sql, w)
    assert (status, reason) == ("couldnt_check", "no_permission")
    assert checked == datetime(2027, 1, 12, 8, tzinfo=UTC)  # 09:00 not judged
    assert {g["reason"] for g in gaps} == {"no_permission"}
    assert episodes(owner_sql, w) == [] and outbox.sent == []
    r = await client.get(w.settings, headers=w.headers)
    [conn] = r.json()["connections"]
    assert "isn't allowed" in conn["reasonText"]
    cw.error = None
    await run(w, clock, NOW + HOUR)  # 10:00 is complete now; 09:00 is caught up too
    assert [e[:3] for e in episodes(owner_sql, w)] == [
        ("bedrock", SONNET, datetime(2027, 1, 12, 9, tzinfo=UTC))
    ]
    assert len(outbox.sent) == 1


# --- AC2: the estimate, the baseline, complete hours only ------------------------------------


async def test_alr_ac2_a_spike_in_a_complete_hour_is_warned_once(
    client: AsyncClient, login, owner_sql, cw: CloudWatch, clock: Clock, outbox: Outbox
) -> None:
    w = await workspace(client, login, owner_sql, cw)
    spike_sonnet(cw, datetime(2027, 1, 12, 9, tzinfo=UTC))
    await run(w, clock, NOW)
    [(source, item, started, ended)] = episodes(owner_sql, w)
    assert (source, item, started, ended) == (
        "bedrock",
        SONNET,
        datetime(2027, 1, 12, 9, tzinfo=UTC),
        None,
    )
    [email] = outbox.sent
    assert "26.40" in email.text and "0.66" in email.text
    assert email.subject.startswith("Early warning")
    r = await client.get(w.warnings, headers=w.headers)
    assert r.status_code == 200, r.text
    [item_] = r.json()["items"]
    assert item_["estimateUsd"] == "26.40" and item_["baselineUsd"] == "0.66"
    assert item_["isEstimate"] is True and item_["billed"] is None


async def test_alr_ac2_a_partial_hour_is_never_judged(
    client: AsyncClient, login, owner_sql, cw: CloudWatch, clock: Clock, outbox: Outbox
) -> None:
    """The spike is in 10:00-11:00. At 10:25 that hour has 25 minutes of points, and at 11:05
    it has ended but its points may still arrive (ADR-039 §3: 20 minutes): neither judges it."""
    w = await workspace(client, login, owner_sql, cw)
    spike_sonnet(cw, datetime(2027, 1, 12, 10, tzinfo=UTC))
    await run(w, clock, NOW)
    await run(w, clock, datetime(2027, 1, 12, 11, 5, tzinfo=UTC))
    assert episodes(owner_sql, w) == []
    assert outbox.sent == []
    await run(w, clock, datetime(2027, 1, 12, 11, 25, tzinfo=UTC))
    assert [e[:3] for e in episodes(owner_sql, w)] == [
        ("bedrock", SONNET, datetime(2027, 1, 12, 10, tzinfo=UTC))
    ]
    assert len(outbox.sent) == 1


async def test_alr_ac2_a_spike_needs_the_dollar_floor_too(
    client: AsyncClient, login, owner_sql, cw: CloudWatch, clock: Clock, outbox: Outbox
) -> None:
    """USD 2.85 in the hour is four times usual, but only USD 2.19 above it: under the USD 5
    floor, so no warning."""
    w = await workspace(client, login, owner_sql, cw)
    cw.spike(SONNET, "InputTokenCount", datetime(2027, 1, 12, 9, tzinfo=UTC), 500_000.0)
    cw.spike(SONNET, "OutputTokenCount", datetime(2027, 1, 12, 9, tzinfo=UTC), 72_727.0)
    await run(w, clock, NOW)
    assert episodes(owner_sql, w) == []
    assert outbox.sent == []


async def test_alr_ac2_a_missing_price_is_couldnt_estimate_never_zero(
    client: AsyncClient, login, owner_sql, cw: CloudWatch, clock: Clock, outbox: Outbox
) -> None:
    """A model the table doesn't map, and a mapped model whose price AWS doesn't list: each
    line is "couldn't estimate" with its reason, never USD 0; the NAT gateway, priced, is still
    judged on its own (no sum mixes a priced line with an unpriced one)."""
    owner_sql("DELETE FROM aws_price_rate WHERE version = %s AND sku = 'GMB9AQ5DYNAGYZEC'", VERSION)
    w = await workspace(client, login, owner_sql, cw)
    cw.add(REGION, "AWS/Bedrock", "InputTokenCount", ModelId=LLAMA)
    cw.add(REGION, "AWS/Bedrock", "OutputTokenCount", ModelId=LLAMA)
    hour = datetime(2027, 1, 12, 9, tzinfo=UTC)
    spike_sonnet(cw, hour)
    cw.spike(LLAMA, "InputTokenCount", hour, 90_000_000.0)
    cw.spike(NAT, "BytesInFromSource", hour, 400.0 * GIB)
    await run(w, clock, NOW)
    gaps = {(g["source"], g["item"], g["reason"]) for g in check_row(owner_sql, w)[3]}
    assert ("bedrock", LLAMA, "model_not_mapped") in gaps
    assert ("bedrock", SONNET, "no_price") in gaps
    # The Price List was asked for the missing price (our account, never the customer's).
    assert ("AmazonBedrockFoundationModels", REGION) in cw.fetched  # type: ignore[attr-defined]
    assert [(e[0], e[1]) for e in episodes(owner_sql, w)] == [("nat", NAT)]
    [email] = outbox.sent
    assert SONNET not in email.text and LLAMA not in email.text
    r = await client.get(w.settings, headers=w.headers)
    [conn] = r.json()["connections"]
    assert {(g["item"], g["reason"]) for g in conn["gaps"]} >= {
        (LLAMA, "model_not_mapped"),
        (SONNET, "no_price"),
    }


async def test_alr_ac2_a_line_that_cant_be_priced_now_keeps_its_episode_open(
    client: AsyncClient, login, owner_sql, cw: CloudWatch, clock: Clock, outbox: Outbox
) -> None:
    """An episode's line that can't be estimated any more is unknown, not back to usual: its
    episode is neither extended nor ended by those hours."""
    w = await workspace(client, login, owner_sql, cw)
    spike_sonnet(cw, datetime(2027, 1, 12, 9, tzinfo=UTC))
    await run(w, clock, NOW)
    owner_sql("DELETE FROM aws_price_rate WHERE version = %s AND sku = 'GMB9AQ5DYNAGYZEC'", VERSION)
    for h in (11, 12, 13):
        await run(w, clock, datetime(2027, 1, 12, h, 25, tzinfo=UTC))
    assert [(e[1], e[3]) for e in episodes(owner_sql, w)] == [(SONNET, None)]
    assert check_row(owner_sql, w)[4] == datetime(2027, 1, 12, 12, tzinfo=UTC)
    assert len(outbox.sent) == 1


async def test_alr_ac2_compute_is_priced_from_the_accounts_own_instances(
    client: AsyncClient, login, owner_sql, cw: CloudWatch, clock: Clock, outbox: Outbox
) -> None:
    """AWS/Usage vCPUs of the Standard on-demand class, priced per vCPU-hour from the account's
    running instances of that class in the Region (m5.large 2 vCPUs USD 0.096, c5.xlarge 4
    vCPUs USD 0.17: USD 0.04433 a vCPU-hour): 300 vCPUs for the hour is USD 13.30."""
    w = await workspace(client, login, owner_sql, cw, nat=False, bedrock=False)
    bill(owner_sql, w, date(2027, 1, 11), "USE1-BoxUsage:m5.large", "2.30", service="AmazonEC2")
    for itype in ("m5.large", "c5.xlarge"):
        owner_sql(
            "INSERT INTO resource (id, tenant_id, connection_id, provider_account_id, region_id, "
            "resource_type, resource_id, state, config) VALUES (gen_random_uuid(), %s, %s, %s, "
            "%s, 'ec2_instance', %s, 'running', %s)",
            w.tenant,
            w.connection,
            w.account,
            REGION,
            f"i-{uuid.uuid4().hex[:17]}",
            json.dumps({"instanceType": itype, "platform": "Linux/UNIX", "lifecycle": "on-demand"}),
        )
    usage = {"Service": "EC2", "Type": "Resource", "Resource": "vCPU"}
    cw.add(REGION, "AWS/Usage", "ResourceCount", **usage, Class="Standard/OnDemand")
    cw.add(REGION, "AWS/Usage", "ResourceCount", **usage, Class="P/OnDemand")
    cw.spike("Standard/OnDemand", "ResourceCount", datetime(2027, 1, 12, 9, tzinfo=UTC), 300.0)
    await run(w, clock, NOW)
    [(_, params)] = cw.calls
    assert {q["MetricStat"]["Stat"] for q in params["MetricDataQueries"]} == {"Average"}
    assert [(e[0], e[1]) for e in episodes(owner_sql, w)] == [("compute", "Standard/OnDemand")]
    [email] = outbox.sent
    assert "13.30" in email.text
    # No P instance runs in the account: that class is "couldn't estimate", never zero.
    gaps = {(g["item"], g["reason"]) for g in check_row(owner_sql, w)[3]}
    assert ("P/OnDemand", "no_instances_of_class") in gaps


async def test_alr_ac2_the_billed_figure_shows_once_the_days_bill_is_in(
    client: AsyncClient, login, owner_sql, cw: CloudWatch, clock: Clock, outbox: Outbox
) -> None:
    w = await workspace(client, login, owner_sql, cw)
    spike_sonnet(cw, datetime(2027, 1, 12, 9, tzinfo=UTC))
    await run(w, clock, NOW)
    # 12 Jan's bill has come in, but a connection's newest bill day is still filling.
    bill(owner_sql, w, date(2027, 1, 12), "USE1-MP:USE1_InputTokenCount-Units", "40.10")
    [item] = (await client.get(w.warnings, headers=w.headers)).json()["items"]
    assert item["billed"] is None and item["isEstimate"] is True
    bill(owner_sql, w, date(2027, 1, 13), "USE1-MP:USE1_InputTokenCount-Units", "15.00")
    [item] = (await client.get(w.warnings, headers=w.headers)).json()["items"]
    assert item["isEstimate"] is True  # the hour's figure stays an estimate ...
    assert item["billed"] == {  # ... and AWS's bill for the day is shown next to it
        "day": "2027-01-12",
        "amountUsd": "40.10",
        "scope": "bedrock",
    }


# --- AC3: email, once per episode, never twice -------------------------------------------------


async def test_alr_ac3_one_email_per_episode_which_ends_after_three_quiet_hours(
    client: AsyncClient, login, owner_sql, cw: CloudWatch, clock: Clock, outbox: Outbox
) -> None:
    w = await workspace(client, login, owner_sql, cw)
    for h in (9, 10, 11):
        spike_sonnet(cw, datetime(2027, 1, 12, h, tzinfo=UTC))
    spike_sonnet(cw, datetime(2027, 1, 12, 16, tzinfo=UTC))
    await run(w, clock, NOW)
    assert len(outbox.sent) == 1
    # 10:00 and 11:00 are the same episode; 12:00, 13:00 and 14:00 are usual: it ends at 15:00.
    await run(w, clock, datetime(2027, 1, 12, 15, 25, tzinfo=UTC))
    assert len(outbox.sent) == 1
    [(_, _, started, ended)] = episodes(owner_sql, w)
    assert (started, ended) == (
        datetime(2027, 1, 12, 9, tzinfo=UTC),
        datetime(2027, 1, 12, 15, tzinfo=UTC),
    )
    # A new spike after it ended is a new episode, with its own email.
    await run(w, clock, datetime(2027, 1, 12, 17, 25, tzinfo=UTC))
    assert [e[2] for e in episodes(owner_sql, w)] == [
        datetime(2027, 1, 12, 9, tzinfo=UTC),
        datetime(2027, 1, 12, 16, tzinfo=UTC),
    ]
    assert len(outbox.sent) == 2
    assert [s for _, s in lines(owner_sql, w)].count("sent") == 4  # 2 episodes + 2 slots


async def test_alr_ac3_an_unclear_outcome_is_never_sent_again(
    client: AsyncClient, login, owner_sql, cw: CloudWatch, clock: Clock, outbox: Outbox
) -> None:
    w = await workspace(client, login, owner_sql, cw)
    spike_sonnet(cw, datetime(2027, 1, 12, 9, tzinfo=UTC))
    outbox.hang = True
    await run(w, clock, NOW)
    assert outbox.sent == [] and len(outbox.tried) == 1
    assert {s for _, s in lines(owner_sql, w)} == {"sending"}
    outbox.hang = False
    await run(w, clock, NOW + HOUR)
    assert outbox.sent == [] and len(outbox.tried) == 1
    # A later spike of another line goes on its own: the stuck one is neither sent again nor
    # holding it back.
    cw.spike(NAT, "BytesInFromSource", datetime(2027, 1, 12, 11, tzinfo=UTC), 400.0 * GIB)
    await run(w, clock, NOW + 2 * HOUR)
    [email] = outbox.sent
    assert NAT in email.text and SONNET not in email.text


async def test_alr_ac3_a_refused_email_is_tried_again(
    client: AsyncClient, login, owner_sql, cw: CloudWatch, clock: Clock, outbox: Outbox
) -> None:
    w = await workspace(client, login, owner_sql, cw)
    spike_sonnet(cw, datetime(2027, 1, 12, 9, tzinfo=UTC))
    outbox.refuse = True
    await run(w, clock, NOW)
    assert outbox.sent == [] and {s for _, s in lines(owner_sql, w)} == {"failed"}
    outbox.refuse = False
    await run(w, clock, NOW + HOUR)
    assert len(outbox.sent) == 1
    assert {s for _, s in lines(owner_sql, w)} == {"sent"}


async def test_alr_ac3_recipients_are_the_anomaly_alerts_recipients(
    client: AsyncClient, login, owner_sql, cw: CloudWatch, clock: Clock, outbox: Outbox
) -> None:
    w = await workspace(client, login, owner_sql, cw)
    r = await client.put(
        f"/v1/tenants/{w.tenant}/alert-settings",
        json={"anomalyEmails": ["oncall@example.com"]},
        headers=w.headers,
    )
    assert r.status_code == 200, r.text
    # The admin turned anomaly emails off: they get no spike email either.
    r = await client.put(
        f"/v1/tenants/{w.tenant}/notification-preferences/me",
        json={"anomalyAlert": False},
        headers=w.headers,
    )
    assert r.status_code == 200, r.text
    spike_sonnet(cw, datetime(2027, 1, 12, 9, tzinfo=UTC))
    await run(w, clock, NOW)
    [email] = outbox.sent
    assert email.to == ["oncall@example.com"]


async def test_alr_ac3_no_recipient_marks_the_episode_skipped(
    client: AsyncClient, login, owner_sql, cw: CloudWatch, clock: Clock, outbox: Outbox
) -> None:
    w = await workspace(client, login, owner_sql, cw)
    owner_sql(
        "UPDATE membership SET role = 'viewer' WHERE tenant_id = %s", w.tenant
    )  # viewers read the page; nobody is emailed
    spike_sonnet(cw, datetime(2027, 1, 12, 9, tzinfo=UTC))
    await run(w, clock, NOW)
    assert outbox.sent == []
    [(key, status)] = lines(owner_sql, w)
    assert key.startswith("spike:") and status == "skipped"


# --- AC5: quiet hours, the daily cap ---------------------------------------------------------


async def test_alr_ac5_quiet_hours_hold_then_one_summary(
    client: AsyncClient, login, owner_sql, cw: CloudWatch, clock: Clock, outbox: Outbox
) -> None:
    """New York in January is UTC-5: quiet 22:00-07:00 there is 03:00-12:00 UTC."""
    w = await workspace(client, login, owner_sql, cw, tz="America/New_York")
    spike_sonnet(cw, datetime(2027, 1, 12, 9, tzinfo=UTC))  # 04:00 in New York
    cw.spike(NAT, "BytesInFromSource", datetime(2027, 1, 12, 10, tzinfo=UTC), 400.0 * GIB)
    await run(w, clock, NOW)  # 05:25 there
    await run(w, clock, datetime(2027, 1, 12, 11, 25, tzinfo=UTC))  # 06:25
    assert outbox.sent == []
    assert [(e[0], e[1]) for e in episodes(owner_sql, w)] == [("bedrock", SONNET), ("nat", NAT)]
    await run(w, clock, datetime(2027, 1, 12, 12, 25, tzinfo=UTC))  # 07:25: quiet hours over
    [email] = outbox.sent
    assert SONNET in email.text and NAT in email.text
    await run(w, clock, datetime(2027, 1, 12, 13, 25, tzinfo=UTC))
    assert len(outbox.sent) == 1


async def test_alr_ac5_the_daily_cap_holds_the_rest_for_the_next_allowed_message(
    client: AsyncClient, login, owner_sql, cw: CloudWatch, clock: Clock, outbox: Outbox
) -> None:
    w = await workspace(client, login, owner_sql, cw, dailyCap=2)
    cw.add(REGION, "AWS/NATGateway", "BytesInFromSource", NatGatewayId=NAT2)
    spike_sonnet(cw, datetime(2027, 1, 12, 9, tzinfo=UTC))
    cw.spike(NAT, "BytesInFromSource", datetime(2027, 1, 12, 11, tzinfo=UTC), 400.0 * GIB)
    cw.spike(NAT2, "BytesInFromSource", datetime(2027, 1, 12, 13, tzinfo=UTC), 400.0 * GIB)
    await run(w, clock, NOW)
    await run(w, clock, datetime(2027, 1, 12, 12, 25, tzinfo=UTC))
    assert len(outbox.sent) == 2
    await run(w, clock, datetime(2027, 1, 12, 14, 25, tzinfo=UTC))
    assert len(outbox.sent) == 2  # two a day in Lagos: the third waits
    # The next day in Lagos, after its quiet hours (07:00 there is 06:00 UTC).
    await run(w, clock, datetime(2027, 1, 13, 5, 25, tzinfo=UTC))
    assert len(outbox.sent) == 2
    await run(w, clock, datetime(2027, 1, 13, 6, 25, tzinfo=UTC))
    assert len(outbox.sent) == 3
    assert NAT2 in outbox.sent[2].text
    assert [k for k, _ in lines(owner_sql, w) if k.startswith("spike-msg:")] == [
        "spike-msg:2027-01-12:1",
        "spike-msg:2027-01-12:2",
        "spike-msg:2027-01-13:1",
    ]


def test_alr_ac5_quiet_hours_and_days_follow_the_zone_across_dst() -> None:
    from cloudoptics.spikes import detect

    ny = ZoneInfo("America/New_York")
    # Spring forward, 14 Mar 2027: 11:30 UTC is 07:30 EDT (not quiet); a fixed winter offset
    # would say 06:30 and hold it.
    assert detect.in_quiet_hours(datetime(2027, 3, 14, 6, 30, tzinfo=UTC), ny, 22, 7)
    assert not detect.in_quiet_hours(datetime(2027, 3, 14, 11, 30, tzinfo=UTC), ny, 22, 7)
    # Fall back, 7 Nov 2027: 01:30 happens twice (05:30 and 06:30 UTC), both quiet; 07:30 EST
    # is 12:30 UTC.
    assert detect.in_quiet_hours(datetime(2027, 11, 7, 5, 30, tzinfo=UTC), ny, 22, 7)
    assert detect.in_quiet_hours(datetime(2027, 11, 7, 6, 30, tzinfo=UTC), ny, 22, 7)
    assert detect.in_quiet_hours(datetime(2027, 11, 7, 11, 30, tzinfo=UTC), ny, 22, 7)
    assert not detect.in_quiet_hours(datetime(2027, 11, 7, 12, 30, tzinfo=UTC), ny, 22, 7)
    # The cap's day is the local day.
    assert detect.local_day(datetime(2027, 1, 13, 4, 30, tzinfo=UTC), ny) == date(2027, 1, 12)
    # The email names each hour as the clocks read it, either side of a change.
    from cloudoptics.spikes import alert

    spring = datetime(2027, 3, 14, 6, tzinfo=UTC)
    assert alert.hour_text(spring, ny) == "Sun 14 Mar, 01:00 EST to 03:00 EDT (America/New_York)"
    autumn = datetime(2027, 11, 7, 5, tzinfo=UTC)  # 01:00 happens twice
    assert alert.hour_text(autumn, ny) == "Sun 07 Nov, 01:00 EDT to 01:00 EST (America/New_York)"
    assert alert.hour_text(autumn + HOUR, ny) == "Sun 07 Nov, 01:00 to 02:00 (America/New_York)"
    lagos = ZoneInfo("Africa/Lagos")
    assert alert.hour_text(hourly(NOW), lagos) == "Tue 12 Jan, 11:00 to 12:00 (Africa/Lagos)"
    # A window inside one day, and none (start = end).
    assert detect.in_quiet_hours(datetime(2027, 1, 12, 13, tzinfo=UTC), ZoneInfo("UTC"), 12, 14)
    assert not detect.in_quiet_hours(datetime(2027, 1, 12, 14, tzinfo=UTC), ZoneInfo("UTC"), 12, 14)
    assert not detect.in_quiet_hours(datetime(2027, 1, 12, 3, tzinfo=UTC), ZoneInfo("UTC"), 5, 5)


# --- AC2 units: the complete hour, the baseline, the thresholds ------------------------------


def test_alr_ac2_the_newest_complete_hour_waits_for_late_points() -> None:
    from cloudoptics.spikes import detect

    assert timedelta(minutes=20) == detect.DELAY
    at = datetime(2027, 1, 12, 10, 19, 59, tzinfo=UTC)
    assert detect.newest_complete_hour(at) == datetime(2027, 1, 12, 8, tzinfo=UTC)
    at = datetime(2027, 1, 12, 10, 20, tzinfo=UTC)
    assert detect.newest_complete_hour(at) == datetime(2027, 1, 12, 9, tzinfo=UTC)


def test_alr_ac2_baseline_is_the_higher_of_the_hour_of_day_and_hour_of_week_medians() -> None:
    from cloudoptics.spikes import detect

    hour = datetime(2027, 1, 10, 3, tzinfo=UTC)  # a Sunday, 03:00
    day = timedelta(days=1)
    # A batch every Sunday at 03:00 (USD 40) and nothing at 03:00 on other days.
    series = {hour - w * 7 * day: Decimal(40) for w in range(1, 5)}
    assert detect.baseline(series, hour) == Decimal(40)  # the weekly median
    # Steady USD 2 at 03:00 every day for two weeks, a missing point counted as no use.
    series = {hour - d * day: Decimal(2) for d in range(1, 15) if d != 3}
    assert detect.baseline(series, hour) == Decimal(2)
    assert detect.baseline({}, hour) == Decimal(0)


def test_alr_ac2_a_spike_needs_both_the_ratio_and_the_floor() -> None:
    from cloudoptics.spikes import detect

    t = detect.Thresholds(ratio=Decimal(2), floor_usd=Decimal(5))
    assert detect.is_spike(Decimal(12), Decimal(5), t)
    assert not detect.is_spike(Decimal(9), Decimal(5), t)  # under twice usual
    assert not detect.is_spike(Decimal(4), Decimal(1), t)  # 4 times usual, USD 3 above
    assert detect.is_spike(Decimal(5), Decimal(0), t)  # new use, USD 5 above nothing
    assert not detect.is_spike(Decimal("4.99"), Decimal(0), t)


# --- The plan, the switch, the settings -------------------------------------------------------


async def test_alr_needs_growth_when_billing_is_on(
    client: AsyncClient, login, owner_sql, cw: CloudWatch, clock: Clock, outbox: Outbox,
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    w = await workspace(client, login, owner_sql, cw)
    spike_sonnet(cw, datetime(2027, 1, 12, 9, tzinfo=UTC))
    monkeypatch.setattr(get_settings(), "billing_enabled", True)
    await run(w, clock, NOW)
    assert cw.listed == [] and cw.calls == [] and outbox.sent == []
    r = await client.put(w.settings, json={"enabled": True}, headers=w.headers)
    assert r.status_code == 403, r.text
    assert r.json()["code"] == "plan_limit"
    r = await client.get(w.settings, headers=w.headers)
    assert r.json()["entitled"] is False
    # A design partner has every feature.
    monkeypatch.setattr(get_settings(), "billing_design_partners", w.tenant)
    await run(w, clock, NOW + HOUR)
    assert len(cw.calls) == 1


async def test_alr_settings_are_an_admins_and_checked(
    client: AsyncClient, login, owner_sql, cw: CloudWatch, clock: Clock
) -> None:
    w = await workspace(client, login, owner_sql, cw, enable=False)
    r = await client.get(w.settings, headers=w.headers)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["settings"] == {
        "enabled": False,
        "ratio": "2.00",
        "floorUsd": "5.00",
        "quietStart": 22,
        "quietEnd": 7,
        "dailyCap": 3,
    }
    assert body["defaults"] == body["settings"]
    for bad in ({"ratio": "1.0"}, {"floorUsd": "0"}, {"quietStart": 24}, {"dailyCap": 0}):
        r = await client.put(w.settings, json=bad, headers=w.headers)
        assert r.status_code == 422, (bad, r.text)
    r = await client.put(
        w.settings,
        json={"enabled": True, "ratio": "3", "floorUsd": "20", "quietStart": 23, "quietEnd": 6},
        headers=w.headers,
    )
    assert r.status_code == 200, r.text
    assert r.json()["settings"]["ratio"] == "3.00"
    assert owner_sql(
        "SELECT action FROM audit_log WHERE tenant_id = %s AND action = 'spike_settings.updated'",
        w.tenant,
    ) == [("spike_settings.updated",)]
    # A viewer reads them; only an admin changes them.
    owner_sql("UPDATE membership SET role = 'viewer' WHERE tenant_id = %s", w.tenant)
    assert (await client.get(w.settings, headers=w.headers)).status_code == 200
    r = await client.put(w.settings, json={"enabled": False}, headers=w.headers)
    assert r.status_code == 403


async def test_alr_switch_off_answers_404_and_checks_nothing(
    client: AsyncClient, login, owner_sql, cw: CloudWatch, clock: Clock, outbox: Outbox,
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    w = await workspace(client, login, owner_sql, cw)
    spike_sonnet(cw, datetime(2027, 1, 12, 9, tzinfo=UTC))
    monkeypatch.setattr(get_settings(), "spike_warning", False)
    await run(w, clock, NOW)
    assert cw.listed == [] and outbox.sent == []
    for url in (w.settings, w.warnings):
        assert (await client.get(url, headers=w.headers)).status_code == 404


def test_alr_switch_is_off_by_default_and_carried_by_both_setups() -> None:
    assert Settings.model_fields["spike_warning"].default is False
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "provision", REPO / "infra" / "digitalocean" / "provision.py"
    )
    assert spec is not None and spec.loader is not None
    provision = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(provision)
    assert provision.RUNTIME_SWITCHES["CLOUDOPTICS_SPIKE_WARNING"] == "SPIKE_WARNING"
    for name, var in (
        ("staging-setup.yml", "vars.SPIKE_WARNING"),
        ("production-setup.yml", "vars.PRODUCTION_SPIKE_WARNING"),
    ):
        text = (REPO / ".github" / "workflows" / name).read_text(encoding="utf-8")
        assert f"SPIKE_WARNING: ${{{{ {var} }}}}" in text
        loops = [line for line in text.splitlines() if "for switch in" in line]
        assert loops and all(" SPIKE_WARNING " in line for line in loops)
    for spec_name in ("app.yaml", "app.production.yaml"):
        spec_ = yaml.safe_load((REPO / "infra" / "digitalocean" / spec_name).read_text("utf-8"))
        keys = {
            e["key"]
            for part in ("services", "workers", "jobs")
            for c in spec_.get(part, [])
            for e in c.get("envs", [])
        }
        assert "CLOUDOPTICS_SPIKE_WARNING" not in keys  # never switched on by the spec


def test_alr_setting_defaults_match_the_migration() -> None:
    from cloudoptics.spikes import detect

    text = (REPO / "apps/api/migrations/versions/0099_spike_warning.py").read_text("utf-8")
    d = detect.DEFAULTS
    assert f"ratio        numeric(5, 2) NOT NULL DEFAULT {d.ratio:.2f}" in text
    assert f"DEFAULT {d.floor_usd:.2f}" in text
    assert f"quiet_start  smallint NOT NULL DEFAULT {d.quiet_start} " in text
    assert f"quiet_end    smallint NOT NULL DEFAULT {d.quiet_end} " in text
    assert f"daily_cap    smallint NOT NULL DEFAULT {d.daily_cap} " in text
    assert d.enabled is False and "enabled      boolean NOT NULL DEFAULT false" in text


# --- AC4: plain words -------------------------------------------------------------------------


def test_alr_ac4_the_email_says_estimate_not_charge_and_why_bills_come_later() -> None:
    from cloudoptics.costmap.report.copy import BANNED_WORDS
    from cloudoptics.spikes import words

    text = " ".join([words.ESTIMATE_NOTE, words.BILL_TIMING])
    assert "estimate" in words.ESTIMATE_NOTE and "not a charge" in words.ESTIMATE_NOTE
    assert "at least once a day" in words.BILL_TIMING
    for banned in (*BANNED_WORDS, "CUR", "GetMetricData", "CloudWatch metric", "baseline"):
        assert banned not in text


# --- The poll --------------------------------------------------------------------------------


async def test_alr_the_hourly_poll_queues_one_check_per_workspace_that_turned_it_on(
    client: AsyncClient, login, owner_sql, cw: CloudWatch, clock: Clock
) -> None:
    from cloudoptics.platform import jobs
    from cloudoptics.spikes import jobs as spike_jobs

    w = await workspace(client, login, owner_sql, cw)
    off = await workspace(client, login, owner_sql, cw, enable=False)  # accepted, not turned on
    app = jobs.get_job_app()
    async with app.open_async():
        queued = await spike_jobs.poll_run()
        assert queued >= 1
        await spike_jobs.poll_run()  # folded into the one waiting
    count = (
        "SELECT count(*) FROM procrastinate_jobs WHERE task_name = %s AND status = 'todo' "
        "AND args->>'tenant_id' = %s"
    )
    assert owner_sql(count, TASKS[0], w.tenant) == [(1,)]
    assert owner_sql(count, TASKS[0], off.tenant) == [(0,)]
    # The switch off: nothing is queued.
    clear(owner_sql)
    get_settings().spike_warning = False
    try:
        async with app.open_async():
            assert await spike_jobs.poll_run() == 0
    finally:
        get_settings().spike_warning = True
