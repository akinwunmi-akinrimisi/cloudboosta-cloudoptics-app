"""The budgeted CloudWatch reader for the workload profile (ADR-024 §2.3, §9; plan Task 6).

Reads go through the customer's resource role (``ROLE_OPERATIONS["resource"]``:
``cloudwatch:GetMetricData`` and ``cloudwatch:ListMetrics``), never the map role, and only for a
connection whose admin accepted the CloudWatch charge (``cloud_connection.cw_accepted_at``, Q14;
the job checks it).

**Budgets.** Before each ``GetMetricData`` call the reader reserves the call's metrics in one
statement (``RESERVE_CW_SQL``) against two counters at once: the connection's monthly read limit
(``map_cw_budget``, FQ6) and the workspace's daily metrics budget (``aws_api_usage``
``cloudwatch.GetMetricData``, shared with usage metrics and ALB request counts). Either refusing
refuses both; the reservation commits before the call, so a crash after it still counts the spend.

**Rate.** At most 3 calls a second per assumed session and Region (``TokenBucket``, S41), far
below the documented quota.

**DC12** (read 21 Dec 2026):
- Quotas, https://docs.aws.amazon.com/AmazonCloudWatch/latest/monitoring/cloudwatch_limits.html:
  GetMetricData "396,000 Data points per second (DPS) for operations that query data older than
  three hours ... This quota can't be changed" and "500 Transactions per second (TPS)" are
  quotas "in this account in the current Region": per account and Region.
- Billing, https://aws.amazon.com/cloudwatch/pricing/: GetMetricData is charged per 1,000
  metrics requested (Price List usage type ``CW:GMD-Metrics``, unit "Metrics") and the free tier
  of API requests is "not including GetMetricData"; "each
  additional set of up to five statistics counts as a separate metric request". Each
  ``MetricDataQuery`` here asks one statistic, so counting one metric per query is exact for
  ``Average``/``Sum``/``Maximum`` and an upper bound for percentiles. The plan never pages
  (``pack`` keeps every call within 100,800 datapoints), so whether a paginated call is billed
  again per page does not arise: a ``NextToken`` is a ``PlanError``, never followed.
- Limits, https://docs.aws.amazon.com/AmazonCloudWatch/latest/APIReference/API_GetMetricData.html:
  "as many as 500 different metrics in a single request, with a total of as many as 100,800
  data points"; ``StatusCode`` "Complete | InternalError | PartialData | Forbidden".

The rate per metric is not written here: the opt-in and the profile price it from the rate card
(the ``cloudwatch_getmetricdata`` catalogue entry, DC2).
"""

from __future__ import annotations

import math
import uuid
import weakref
from collections.abc import Mapping, Sequence
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any, Literal

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.concurrency import run_in_threadpool

from cloudoptics.connectors.aws import AssumedSession
from cloudoptics.costmap import price_source
from cloudoptics.costmap.profile.plan import BASIC_PERIOD, PERIOD, Call
from cloudoptics.costmap.profile.series import Series, SeriesKey
from cloudoptics.metrics.puller import BUDGET_API
from cloudoptics.platform.db import scope
from cloudoptics.platform.settings import get_settings

CALLS_PER_S = 3.0
BURST = 3
# What is kept per series: tier H (hourly) 400 days, tier F (minute) 15 days (ADR-024 §9).
KEEP: dict[int, timedelta] = {
    PERIOD["H"]: timedelta(days=400),
    PERIOD["F"]: timedelta(days=15),
    BASIC_PERIOD: timedelta(days=15),  # tier F of a basic-monitoring CPU (review M7)
}
# The dimension each ListMetrics namespace answers with, and the metric that proves it is on.
LISTED: dict[str, tuple[str, tuple[str, ...]]] = {
    "CWAgent": ("mem_used_percent", ("InstanceId", "AutoScalingGroupName")),
    "ECS/ContainerInsights": ("RunningTaskCount", ("ClusterName", "ServiceName")),
}

# One statement: lock the month's budget row and the day's usage row, refuse when either would
# go over, else add :n to both. The day's DO UPDATE re-checks the budget, so a day row another
# connection created after it was read cannot go over: then the month is added but the day is
# not, and ``reserve`` rolls the transaction back (both or neither).
MICRO = Decimal("0.000001")
RESERVE_CW_SQL = (
    "WITH b AS (SELECT used_metrics, cap_metrics, paused_at FROM map_cw_budget "
    "WHERE tenant_id = CAST(:t AS uuid) AND connection_id = CAST(:c AS uuid) "
    "AND month = CAST(:m AS date) FOR UPDATE), "
    "d AS (SELECT coalesce((SELECT units FROM aws_api_usage WHERE tenant_id = CAST(:t AS uuid) "
    "AND day = CAST(:d AS date) AND api = CAST(:api AS text) FOR UPDATE), 0) AS units), "
    "ok AS (SELECT 1 AS one FROM b, d WHERE b.paused_at IS NULL "
    "AND b.used_metrics + CAST(:n AS bigint) <= b.cap_metrics "
    "AND d.units + CAST(:n AS bigint) <= CAST(:budget AS bigint)), "
    "month_row AS (UPDATE map_cw_budget AS m "
    "SET used_metrics = m.used_metrics + CAST(:n AS bigint), "
    "spent_usd = m.spent_usd + coalesce(CAST(:usd AS numeric), 0), "
    "unpriced_metrics = m.unpriced_metrics "
    "+ CASE WHEN CAST(:usd AS numeric) IS NULL THEN CAST(:n AS bigint) ELSE 0 END "
    "FROM ok WHERE m.tenant_id = CAST(:t AS uuid) AND m.connection_id = CAST(:c AS uuid) "
    "AND m.month = CAST(:m AS date) RETURNING m.used_metrics), "
    "day_row AS (INSERT INTO aws_api_usage AS u (tenant_id, day, api, units) "
    "SELECT CAST(:t AS uuid), CAST(:d AS date), CAST(:api AS text), CAST(:n AS bigint) FROM ok "
    "ON CONFLICT (tenant_id, day, api) DO UPDATE SET units = u.units + EXCLUDED.units "
    "WHERE u.units + EXCLUDED.units <= CAST(:budget AS bigint) RETURNING u.units) "
    "SELECT (SELECT used_metrics FROM month_row) AS month_used, "
    "(SELECT units FROM day_row) AS day_units, "
    "(SELECT paused_at IS NOT NULL OR used_metrics + CAST(:n AS bigint) > cap_metrics FROM b) "
    "AS month_full"
)
SERIES_SQL = (
    "SELECT metric_key, period_s, start_at, values FROM map_metric_series "
    "WHERE connection_id = :c AND metric_key = ANY(:keys) FOR UPDATE"
)
UPSERT_SERIES_SQL = (
    "INSERT INTO map_metric_series (tenant_id, connection_id, metric_key, period_s, start_at, "
    "values, fetched_at) VALUES (CAST(:t AS uuid), :c, :k, :p, :s, "
    "CAST(:v AS double precision[]), now()) "
    "ON CONFLICT (tenant_id, connection_id, metric_key, period_s) DO UPDATE SET "
    "start_at = EXCLUDED.start_at, values = EXCLUDED.values, fetched_at = EXCLUDED.fetched_at"
)


class BudgetExhausted(Exception):  # noqa: N818 - the plan's name
    """The month's read limit (``reason="month"``: paused, over the cap or no row) or the
    workspace's daily metrics budget (``reason="day"``) refused the reservation."""

    def __init__(self, reason: Literal["month", "day"]) -> None:
        super().__init__(f"CloudWatch {reason} budget exhausted")
        self.reason: Literal["month", "day"] = reason


class PlanError(Exception):
    """A response the plan should have made impossible (a page, partial or missing data)."""


__all__ = ["BudgetExhausted", "PlanError", "Series", "SeriesKey", "TokenBucket"]


class TokenBucket(price_source.TokenBucket):
    """``burst`` calls at once, then ``rate`` a second: 3 GetMetricData calls a second (S41)."""

    def __init__(
        self,
        rate_per_s: float = CALLS_PER_S,
        burst: int = BURST,
        **kw: Any,
    ) -> None:
        super().__init__(rate_per_s, burst, **kw)


_BUCKETS: weakref.WeakKeyDictionary[Any, dict[str, TokenBucket]] = weakref.WeakKeyDictionary()


def bucket(aws: AssumedSession, region: str) -> TokenBucket:
    """The one bucket of an assumed session in a Region (S41)."""
    per = _BUCKETS.setdefault(aws, {})
    return per.setdefault(region, TokenBucket())


def month_of(day: date) -> date:
    return day.replace(day=1)


async def reserve(
    db: AsyncSession,
    tenant_id: uuid.UUID,
    connection_id: uuid.UUID,
    n: int,
    *,
    now: datetime | None = None,
    usd: Decimal | None = None,
) -> None:
    """Reserve ``n`` metrics against both budgets in its own committed transaction, or raise
    ``BudgetExhausted`` with neither counter changed. ``db`` must have no transaction open.

    The month's charge is counted in the same statement (review I2): ``usd`` is what the ``n``
    metrics cost, or ``None`` when the Region has no rate (then they count as unpriced). AWS
    bills a request whether or not the run that made it completes."""
    today = (now or datetime.now(UTC)).date()
    async with db.begin():
        await scope(db, tenant_id=tenant_id)
        row = (
            await db.execute(
                text(RESERVE_CW_SQL),
                {
                    "t": tenant_id,
                    "c": connection_id,
                    "m": month_of(today),
                    "d": today,
                    "api": BUDGET_API,
                    "n": n,
                    "usd": usd,
                    "budget": get_settings().metrics_daily_budget,
                },
            )
        ).one()
        if row.month_used is not None and row.day_units is not None:
            return
        reason: Literal["month", "day"] = (
            "month" if row.month_full is None or row.month_full else "day"
        )
        # Raising inside ``begin()`` rolls back a month counter added without its day.
        raise BudgetExhausted(reason)


def metric_data_queries(call: Call) -> list[dict[str, Any]]:
    """The call's ``MetricDataQueries``: ids ``q0``, ``q1``… in the call's order."""
    return [
        {
            "Id": f"q{i}",
            "MetricStat": {
                "Metric": {
                    "Namespace": q.namespace,
                    "MetricName": q.metric,
                    "Dimensions": [{"Name": k, "Value": v} for k, v in q.dimensions],
                },
                "Period": q.period_s,
                "Stat": q.stat,
            },
            "ReturnData": True,
        }
        for i, q in enumerate(call.queries)
    ]


def read_call(client: Any, call: Call) -> dict[SeriesKey, Series]:
    """One GetMetricData call (blocking; run it in a thread). Every query's points on the call's
    grid, ``None`` where CloudWatch has none: a missing point is not a zero."""
    start, end = call.start, call.end
    period = call.period_s
    size = math.ceil((end - start).total_seconds() / period)
    page = client.get_metric_data(
        MetricDataQueries=metric_data_queries(call),
        StartTime=start,
        EndTime=end,
        ScanBy="TimestampAscending",
    )
    if page.get("NextToken"):
        raise PlanError("GetMetricData answered with a NextToken: the call was packed too big")
    results = {r.get("Id"): r for r in page.get("MetricDataResults", [])}
    out: dict[SeriesKey, Series] = {}
    for i, q in enumerate(call.queries):
        result = results.get(f"q{i}")
        if result is None:
            raise PlanError(f"q{i} missing from the GetMetricData response")
        status = result.get("StatusCode", "Complete")
        if status != "Complete":
            raise PlanError(f"q{i} {status}")
        values: list[float | None] = [None] * size
        for ts, value in zip(result.get("Timestamps", []), result.get("Values", []), strict=True):
            index = int((ts - start).total_seconds() // period)
            if 0 <= index < size:
                values[index] = float(value)
        out[(q.metric_key, period)] = Series(start, period, tuple(values))
    return out


async def run_calls(
    db: AsyncSession,
    aws: AssumedSession,
    connection_id: uuid.UUID,
    calls: Sequence[Call],
    *,
    tenant_id: uuid.UUID,
    now: datetime | None = None,
    rates: Mapping[str, Decimal] | None = None,
) -> dict[SeriesKey, Series]:
    """Each call: reserve its metrics and their charge (committed; ``rates`` is USD per metric
    by Region, a Region without one is unpriced), wait for the Region's bucket, then call.

    Raises ``BudgetExhausted`` before the first call the budgets refuse; the series already
    read are lost with it, so the caller stores per run, not per call."""
    out: dict[SeriesKey, Series] = {}
    for call in calls:
        n = len(call.queries)
        rate = (rates or {}).get(call.region)
        usd = None if rate is None else (rate * n).quantize(MICRO)
        await reserve(db, tenant_id, connection_id, n, now=now, usd=usd)
        await bucket(aws, call.region).take()
        client = aws.client("cloudwatch", call.region)
        out.update(await run_in_threadpool(read_call, client, call))
    return out


def _listed(client: Any, namespace: str) -> frozenset[str]:
    metric, dims = LISTED[namespace]
    found: set[str] = set()
    token: str | None = None
    while True:
        page = client.list_metrics(
            Namespace=namespace,
            MetricName=metric,
            **({"NextToken": token} if token else {}),
        )
        for m in page.get("Metrics", []):
            have = {d["Name"]: d["Value"] for d in m.get("Dimensions", [])}
            if namespace == "CWAgent":
                found |= {have[d] for d in dims if d in have}
            elif all(d in have for d in dims) and len(have) == len(dims):
                found.add("/".join(have[d] for d in dims))
        token = page.get("NextToken")
        if not token:
            return frozenset(found)


async def list_metrics(
    aws: AssumedSession,
    region: str,
    namespace: Literal["CWAgent", "ECS/ContainerInsights"],
) -> frozenset[str]:
    """The ids that publish the namespace: ``CWAgent`` memory per instance id or Auto Scaling
    group name; Container Insights per ``"<cluster>/<service>"``. ListMetrics pages are followed
    (it is not billed per metric)."""
    await bucket(aws, region).take()
    return await run_in_threadpool(_listed, aws.client("cloudwatch", region), namespace)


def _merge(old: Series | None, new: Series, now: datetime) -> Series:
    period = new.period_s
    step = timedelta(seconds=period)
    points: dict[datetime, float | None] = {}
    for s in (old, new):
        if s is None:
            continue
        for i, v in enumerate(s.values):
            at = s.start + i * step
            if v is not None or at not in points:
                points[at] = v
    first, last = min(points), max(points)
    keep = KEEP.get(period, KEEP[PERIOD["H"]])
    cut = now - keep
    if first < cut:
        # On the series' own grid, from the period that holds the cut.
        first = first + math.floor((cut - first) / step) * step
    size = max(int((last - first) / step) + 1, 0)
    limit = int(keep / step)
    if size > limit:
        first, size = last - (limit - 1) * step, limit
    return Series(first, period, tuple(points.get(first + i * step) for i in range(size)))


async def store_series(
    db: AsyncSession,
    connection_id: uuid.UUID,
    series: Mapping[SeriesKey, Series],
    *,
    tenant_id: uuid.UUID | None = None,
    now: datetime | None = None,
) -> None:
    """Merge into ``map_metric_series`` by timestamp (a new point wins, a missing one does not)
    and trim tier H to 400 days and tier F to 15, in one upsert. Runs in the caller's
    transaction, which has set the tenant scope."""
    if not series:
        return
    at = now or datetime.now(UTC)
    tenant = tenant_id or (await db.execute(text("SELECT app_current_tenant()"))).scalar_one()
    stored = {
        (r.metric_key, r.period_s): Series(
            r.start_at, r.period_s, tuple(None if v is None else float(v) for v in r.values)
        )
        for r in await db.execute(
            text(SERIES_SQL), {"c": connection_id, "keys": sorted({k for k, _ in series})}
        )
    }
    rows = []
    for (key, period), new in sorted(series.items()):
        if period != new.period_s:
            raise ValueError(f"{key}: keyed {period} s, series {new.period_s} s")
        merged = _merge(stored.get((key, period)), new, at)
        rows.append(
            {
                "t": tenant,
                "c": connection_id,
                "k": key,
                "p": merged.period_s,
                "s": merged.start,
                "v": list(merged.values),
            }
        )
    await db.execute(text(UPSERT_SERIES_SQL), rows)
