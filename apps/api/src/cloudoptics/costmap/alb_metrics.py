"""ALB request counts per target group, for the ALB cost split (ADR-023 section 4, rule a1).

The map role has no CloudWatch permission and gets none: request counts are read with the
customer's existing resource role, which already has ``cloudwatch:GetMetricData`` for usage
metrics (``metrics/puller.py``), under the same per-workspace daily budget of metric queries.

For each application load balancer of the snapshot and each target group it forwards to, one
``AWS/ApplicationELB`` ``RequestCount`` query (dimensions ``LoadBalancer`` and ``TargetGroup``,
statistic ``Sum``, one-day period) over the cost period. The daily values are summed and stored in
``map_metric_sum`` per (connection, target group ARN, period), so a re-cost of the same period
makes no call (S28). Network load balancers publish no ``RequestCount`` and are not queried.

Sources (read 16 Dec 2026): CloudWatch API Reference, GetMetricData (at most 500 queries per
call; NextToken; ScanBy) and MetricDataQuery; Elastic Load Balancing User Guide, "CloudWatch
metrics for your Application Load Balancer" (RequestCount; dimension values
``app/<name>/<id>`` and ``targetgroup/<name>/<id>``).
"""

from __future__ import annotations

import logging
import uuid
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from typing import Any, Literal

from botocore.exceptions import BotoCoreError, ClientError
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.concurrency import run_in_threadpool

from cloudoptics.connectors.aws import about_us, resource_role_arn, session_name
from cloudoptics.connectors.crypto import get_encryptor
from cloudoptics.connectors.service import get_connection, get_session_factory
from cloudoptics.costmap.allocation import RequestCounts
from cloudoptics.inventory.scanner import USABLE
from cloudoptics.metrics.puller import BUDGET_API, MAX_QUERIES
from cloudoptics.platform.db import get_sessionmaker, scope
from cloudoptics.platform.settings import get_settings

log = logging.getLogger(__name__)

NAMESPACE = "AWS/ApplicationELB"
METRIC = "RequestCount"
STAT = "Sum"
PERIOD_S = 86400
SESSION_JOB = "map-cost"
DENIED_CODES = frozenset({"AccessDenied", "AccessDeniedException"})

Status = Literal["ok", "denied", "no_role", "over_budget", "error"]
# When no target group of the snapshot was read, the one status the split reports.
WORST: tuple[str, ...] = ("no_role", "denied", "over_budget", "error", "missing")

PAIRS_SQL = (
    "SELECT a.account_id, a.region, a.attrs->>'Type' AS lb_type, "
    "coalesce(a.arn, a.native_id) AS lb_arn, coalesce(t.arn, t.native_id) AS tg_arn, "
    "t.node_id AS tg_node FROM map_edge e "
    "JOIN map_node a ON a.snapshot_id = e.snapshot_id AND a.node_id = e.src "
    "JOIN map_node t ON t.snapshot_id = e.snapshot_id AND t.node_id = e.dst "
    "WHERE e.snapshot_id = :s AND e.kind = 'targets' AND a.kind = 'alb' "
    "AND t.kind = 'target_group' ORDER BY a.account_id, a.region, lb_arn, tg_arn"
)
SUMS_SQL = (
    "SELECT target_group_arn, request_count, status FROM map_metric_sum "
    "WHERE connection_id = :c AND period = daterange(:start, :through, '[]')"
)
ACCESS_SQL = (
    "SELECT provider_account_id, resource_access FROM cloud_account WHERE connection_id = :c"
)
USED_SQL = "SELECT units FROM aws_api_usage WHERE tenant_id = :t AND day = :d AND api = :api"
# Reserve n units only if the day's total stays within the budget, in one statement: the row
# lock of ON CONFLICT DO UPDATE makes a concurrent pull wait and re-check, so two pulls can
# never both spend the last units (review of #148). No row back: over budget.
RESERVE_SQL = (
    "INSERT INTO aws_api_usage AS u (tenant_id, day, api, units) "
    "SELECT CAST(:t AS uuid), CAST(:d AS date), CAST(:api AS text), CAST(:n AS bigint) "
    "WHERE CAST(:n AS bigint) <= CAST(:budget AS bigint) "
    "ON CONFLICT (tenant_id, day, api) DO UPDATE SET units = u.units + EXCLUDED.units "
    "WHERE u.units + EXCLUDED.units <= CAST(:budget AS bigint) RETURNING u.units"
)
UPSERT_SQL = (
    "INSERT INTO map_metric_sum (tenant_id, connection_id, target_group_arn, period, "
    "request_count, status, fetched_at) VALUES (:t, :c, :tg, daterange(:start, :through, '[]'), "
    ":n, :status, now()) ON CONFLICT (connection_id, target_group_arn, period) DO UPDATE SET "
    "request_count = EXCLUDED.request_count, status = EXCLUDED.status, "
    "fetched_at = EXCLUDED.fetched_at"
)


def lb_dimension(alb_arn: str) -> str:
    """``arn:…:loadbalancer/app/n/id`` -> ``app/n/id`` (the ``LoadBalancer`` dimension)."""
    return alb_arn.split(":loadbalancer/", 1)[1]


def tg_dimension(tg_arn: str) -> str:
    """``arn:…:targetgroup/n/id`` -> ``targetgroup/n/id`` (the ``TargetGroup`` dimension)."""
    return "targetgroup/" + tg_arn.split(":targetgroup/", 1)[1]


def application_pairs(rows: Iterable[tuple[str | None, str, str]]) -> list[tuple[str, str]]:
    """(load balancer type, ALB ARN, target group ARN) -> the application-type pairs only."""
    return sorted({(lb, tg) for kind, lb, tg in rows if kind == "application"})


def queries(pairs: Sequence[tuple[str, str]]) -> tuple[list[dict[str, Any]], dict[str, str]]:
    """(ALB ARN, target group ARN) pairs -> (MetricDataQueries, query id -> target group ARN)."""
    if len(pairs) > MAX_QUERIES:
        raise ValueError(f"at most {MAX_QUERIES} queries per GetMetricData call")
    out: list[dict[str, Any]] = []
    ids: dict[str, str] = {}
    for lb, tg in pairs:
        qid = f"q{len(out)}"
        ids[qid] = tg
        out.append(
            {
                "Id": qid,
                "MetricStat": {
                    "Metric": {
                        "Namespace": NAMESPACE,
                        "MetricName": METRIC,
                        "Dimensions": [
                            {"Name": "LoadBalancer", "Value": lb_dimension(lb)},
                            {"Name": "TargetGroup", "Value": tg_dimension(tg)},
                        ],
                    },
                    "Period": PERIOD_S,
                    "Stat": STAT,
                },
                "ReturnData": True,
            }
        )
    return out, ids


def batches(
    pairs: Sequence[tuple[str, str]],
) -> list[tuple[list[dict[str, Any]], dict[str, str]]]:
    return [queries(pairs[i : i + MAX_QUERIES]) for i in range(0, len(pairs), MAX_QUERIES)]


def _window(period: tuple[date, date]) -> tuple[datetime, datetime]:
    start, through = period
    return (
        datetime.combine(start, time(), UTC),
        datetime.combine(through + timedelta(days=1), time(), UTC),
    )


def fetch(
    client: Any, pairs: Sequence[tuple[str, str]], period: tuple[date, date]
) -> dict[str, int]:
    """Sum(RequestCount) per target group ARN over the period (0 when CloudWatch has no data)."""
    start, end = _window(period)
    totals: dict[str, float] = {tg: 0.0 for _, tg in pairs}
    for batch, ids in batches(pairs):
        token = None
        while True:
            page = client.get_metric_data(
                MetricDataQueries=batch,
                StartTime=start,
                EndTime=end,
                ScanBy="TimestampAscending",
                **({"NextToken": token} if token else {}),
            )
            for result in page.get("MetricDataResults", []):
                tg = ids.get(result.get("Id", ""))
                if tg is not None:
                    totals[tg] += sum(float(v) for v in result.get("Values", []))
            token = page.get("NextToken")
            if not token:
                break
    return {tg: round(v) for tg, v in totals.items()}


def _code(exc: Exception) -> str:
    if isinstance(exc, ClientError):
        return str(exc.response.get("Error", {}).get("Code", "ClientError"))
    return type(exc).__name__


def _failure(exc: Exception) -> Status:
    """``denied`` only when AWS refused the customer's role; a denial about our own credentials
    (``aws.about_us``) is an error, read again next time (ADR-029 §8)."""
    return "denied" if _code(exc) in DENIED_CODES and not about_us(exc) else "error"


@dataclass
class _Pull:
    counts: dict[str, int] = field(default_factory=dict)
    statuses: dict[str, Status] = field(default_factory=dict)


async def _pairs(session: AsyncSession, snapshot_id: uuid.UUID) -> list[Any]:
    rows = (await session.execute(text(PAIRS_SQL), {"s": snapshot_id})).all()
    return [r for r in rows if r.lb_type == "application"]


async def pull_requests(
    tenant_id: uuid.UUID,
    connection_id: uuid.UUID,
    snapshot_id: uuid.UUID,
    period: tuple[date, date],
    now: datetime | None = None,
) -> Literal["ok", "partial", "skipped"]:
    """Read and store the request counts of the snapshot's ALB target groups for the period."""
    today = (now or datetime.now(UTC)).date()
    start, through = period
    maker = get_sessionmaker()
    pull = _Pull()
    async with maker() as session, session.begin():
        await scope(session, tenant_id=tenant_id)
        conn = await get_connection(session, connection_id)
        if conn.status not in USABLE:
            return "skipped"
        rows = await _pairs(session, snapshot_id)
        if not rows:
            return "skipped"
        cached = {
            r.target_group_arn
            for r in await session.execute(
                text(SUMS_SQL), {"c": connection_id, "start": start, "through": through}
            )
            if r.status == "ok"
        }
        access = {
            str(r.provider_account_id).strip(): bool(r.resource_access)
            for r in await session.execute(text(ACCESS_SQL), {"c": connection_id})
        }
        groups: dict[tuple[str, str], list[tuple[str, str]]] = defaultdict(list)
        for r in rows:
            if r.tg_arn not in cached:
                groups[(str(r.account_id).strip(), r.region)].append((r.lb_arn, r.tg_arn))
        if not groups:
            return "ok"
        used = (
            await session.execute(text(USED_SQL), {"t": tenant_id, "d": today, "api": BUDGET_API})
        ).scalar_one_or_none() or 0
        budget = get_settings().metrics_daily_budget
        remaining = max(budget - used, 0)
        planned: dict[tuple[str, str], list[tuple[str, str]]] = {}
        for key in sorted(groups):
            pairs = sorted(set(groups[key]))
            if not access.get(key[0], False):
                pull.statuses.update({tg: "no_role" for _, tg in pairs})
                continue
            # Reserved before calling AWS, and only within the budget (atomic: RESERVE_SQL).
            reserved = (
                None
                if len(pairs) > remaining
                else (
                    await session.execute(
                        text(RESERVE_SQL),
                        {
                            "t": tenant_id,
                            "d": today,
                            "api": BUDGET_API,
                            "n": len(pairs),
                            "budget": budget,
                        },
                    )
                ).scalar_one_or_none()
            )
            if reserved is None:
                pull.statuses.update({tg: "over_budget" for _, tg in pairs})
            else:
                remaining = budget - int(reserved)
                planned[key] = pairs
    if planned:
        external_id = get_encryptor().decrypt(bytes(conn.external_id_enc), tenant_id)
        factory = get_session_factory()
        by_account: dict[str, dict[str, list[tuple[str, str]]]] = defaultdict(dict)
        for (account_id, region), pairs in planned.items():
            by_account[account_id][region] = pairs

        def _account(account_id: str, regions: Mapping[str, list[tuple[str, str]]]) -> _Pull:
            # The client is built per workspace, account and Region in this thread, never cached.
            out = _Pull()
            try:
                aws = factory.assume(
                    resource_role_arn(account_id, conn.stack_name),
                    external_id,
                    session_name(tenant_id, SESSION_JOB),
                )
            except (ClientError, BotoCoreError) as exc:
                log.warning(
                    "costmap request counts: connection %s account %s assume failed (%s)",
                    connection_id,
                    account_id,
                    _code(exc),
                )
                for pairs in regions.values():
                    out.statuses.update({tg: _failure(exc) for _, tg in pairs})
                return out
            for region, pairs in sorted(regions.items()):
                try:
                    found = fetch(aws.client("cloudwatch", region), pairs, period)
                except (ClientError, BotoCoreError) as exc:
                    log.warning(
                        "costmap request counts: connection %s account %s %s failed (%s)",
                        connection_id,
                        account_id,
                        region,
                        _code(exc),
                    )
                    out.statuses.update({tg: _failure(exc) for _, tg in pairs})
                    continue
                out.counts.update(found)
                out.statuses.update({tg: "ok" for tg in found})
            return out

        for account_id, regions in sorted(by_account.items()):
            got = await run_in_threadpool(_account, account_id, regions)
            pull.counts.update(got.counts)
            pull.statuses.update(got.statuses)
    async with maker() as session, session.begin():
        await scope(session, tenant_id=tenant_id)
        await session.execute(
            text(UPSERT_SQL),
            [
                {
                    "t": tenant_id,
                    "c": connection_id,
                    "tg": tg,
                    "start": start,
                    "through": through,
                    "n": pull.counts.get(tg) if status == "ok" else None,
                    "status": status,
                }
                for tg, status in sorted(pull.statuses.items())
            ],
        )
    return "ok" if all(s == "ok" for s in pull.statuses.values()) else "partial"


async def request_counts(
    session: AsyncSession,
    connection_id: uuid.UUID,
    snapshot_id: uuid.UUID,
    period: tuple[date, date],
) -> RequestCounts:
    """The stored counts for the snapshot's ALB target groups, keyed by target group node id.

    ``statuses`` says, per target group, whether its count was read; ``status`` is ``ok`` when at
    least one was, else the reason none was (``missing`` = not read yet)."""
    rows = await _pairs(session, snapshot_id)
    node_of = {r.tg_arn: r.tg_node for r in rows}
    stored = {
        r.target_group_arn: r
        for r in await session.execute(
            text(SUMS_SQL), {"c": connection_id, "start": period[0], "through": period[1]}
        )
        if r.target_group_arn in node_of
    }
    counts: dict[str, int] = {}
    statuses: dict[str, str] = {}
    for arn, node in sorted(node_of.items()):
        row = stored.get(arn)
        statuses[node] = row.status if row is not None else "missing"
        if row is not None and row.status == "ok":
            counts[node] = int(row.request_count or 0)
    status = "ok" if not statuses or counts else min(statuses.values(), key=WORST.index)
    return RequestCounts(counts, status, statuses)  # type: ignore[arg-type]
