"""Reload bills: read a connection's export again (admins, docs/11c §1.1 "Reload bills").

The poll loads each export version once. A reload loads the **latest** version of one
billing period, or of every period in the bucket, again, even when it is loaded already,
through the same ``_store`` as the poll: the period's ``cost_daily`` and
``cost_resource_daily`` are replaced in one transaction and the batch is recorded (with
``reload`` set when the version was loaded before, so the first load stays in the history
as ``superseded``). It is how months loaded before a mapping change (for example
``cost_resource_daily`` in Sprint 5) get the new data.

Per period the outcome is ``reloaded`` (stored again), ``unchanged`` (the same version gave
the same figures under the same mapping, nothing written), ``failed`` (could not be read, or
failed the checks; the previous data stays) or ``not_in_bucket`` (no export for it: months
before the export was created need AWS to backfill it through a support case).

**"The same figures"** (``_Figures``): the export version, the mapping version of the period's
latest good batch (``ingest_batch.mapping_version``) against the current ``MAPPING_VERSION``,
the row counts, the cost sums, and the usage sums of ``cost_daily`` and ``cost_resource_daily``.
A mapping change that moves only quantities (``cur2-focus-2``: a Savings Plan negation carries no
usage) therefore reloads the month; before MAP-RELOAD it read "unchanged" and kept the old
quantities (review #227 round 3).

**After a mapping change** the 6-hourly poll (``jobs.poll``) queues, per AWS connection, an
automatic reload (``reason`` ``mapping_change``) of the months whose latest good batch was loaded
under another mapping (``stale_periods``), bounded:

- once an hour per connection, counted with the admins' reloads (``RELOAD_EVERY``), never while
  a manual reload request holds the connection's reload lock, and in the worker never at the
  same time as a load of the connection (the ``bills:<connection>`` run lock of ``cur.ingest``
  and ``cur.reload``);
- only months still in the bucket (the others read ``not_in_bucket`` and are not tried again for
  that mapping); a month that failed is tried again a day later, at most ``MAX_TRIES`` times;
- only months from ``LOOKBACK_DAYS`` before the connection's last bill day: the longest window
  any job reads bills over (``lookback_start``; a test holds it to the readers' own constants).
  Older months, which only on-demand views (Cost Explorer months, exports) read, keep their
  figures until an admin reloads them.

A reload is recorded in ``sync_run`` (``cur.reload``, ``scope.reason`` ``requested`` or
``mapping_change``, ``scope.mapping``): ``running`` from the request (a queued one is taken over
by the worker), then the outcome per period in ``scope``. At most one an hour per connection
(``RELOAD_EVERY``). A reload counts while it runs and once it read a bill (a period with an
outcome other than ``not_in_bucket``), even if it failed: the customer writes the bucket and
could otherwise make every reload fail after the full read and ask again at once. A reload that
read no bill (the connection was not working, the bucket could not be listed, or an automatic
one found nothing left to reload) does not count.
"""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.concurrency import run_in_threadpool

from cloudoptics.connectors.service import get_connection
from cloudoptics.ingestion import service
from cloudoptics.ingestion.focus import MAPPING_VERSION
from cloudoptics.ingestion.pipeline import LoadedExport, load_export
from cloudoptics.platform.db import get_sessionmaker, scope
from cloudoptics.platform.ids import uuid7
from cloudoptics.platform.settings import get_settings

JOB_TYPE = "cur.reload"
RELOAD_EVERY = timedelta(hours=1)
#: A reload still marked running after this did not finish (the worker restarted).
STALE_AFTER = timedelta(hours=2)
#: Two figures this close count as the same.
SAME = Decimal("0.005")
#: How far back, from the connection's last bill day, an automatic reload after a mapping
#: change goes: the longest window any job reads bills over. Verification measures a verified
#: recommendation for 90 days after the change (``recommendations.verification.MEASURE_FOR``)
#: from 30 days before it (``WINDOW_DAYS``): 120 days. The others read less: commitment advice
#: 60 days (``commitments.advisor.BASELINE_DAYS``), anomalies 35 (7 days against the 4 weeks
#: before), map discovery 35, the map's costs and so S5b's price check and Lambda memory 31
#: (``costmap.costs.PERIOD_DAYS`` to the day before the last), the region planner, the data
#: map, the billing rules and the credits burn 30. ``test_map_reload`` holds it to them.
LOOKBACK_DAYS = 120
#: A month an automatic reload could not read is tried again this long after, at most
#: ``MAX_TRIES`` times per mapping version (a delivery that fails the checks fails every time).
RETRY_AFTER = timedelta(days=1)
MAX_TRIES = 3

Outcome = Literal["reloaded", "unchanged", "failed", "not_in_bucket"]
RunStatus = Literal["skipped", "succeeded", "partial", "failed"]
#: Why a reload ran: an admin asked (or Reload bills' job), or the mapping changed.
Reason = Literal["requested", "mapping_change"]
REQUESTED: Reason = "requested"
MAPPING_CHANGE: Reason = "mapping_change"


@dataclass
class PeriodResult:
    period: date
    outcome: Outcome
    version: str | None = None
    detail: str | None = None

    def as_json(self) -> dict[str, Any]:
        return {
            "period": f"{self.period:%Y-%m}",
            "outcome": self.outcome,
            "version": self.version,
            "detail": self.detail,
        }


@dataclass
class ReloadResult:
    status: RunStatus
    period: date | None = None
    periods: list[PeriodResult] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    records: int = 0
    reason: Reason = REQUESTED
    #: The mapping the run loaded with (AWS; other clouds keep their own).
    mapping: str | None = None

    @property
    def reloaded(self) -> list[date]:
        return [p.period for p in self.periods if p.outcome == "reloaded"]


def parse_month(month: str) -> date:
    """``YYYY-MM`` to the month's first day."""
    return date.fromisoformat(f"{month}-01")


# --- the rate limit and the run record ---------------------------------------------------


# A reload counts while it runs and once it read a bill (module docstring). A finished one
# without a period read no bill: it failed before (the bucket could not be listed), or an
# automatic one found nothing left to reload.
LAST_REQUEST_SQL = (
    "SELECT max(started_at) FROM sync_run WHERE connection_id = :c AND job_type = :job "
    "AND (status = 'running' OR EXISTS (SELECT 1 FROM "
    "jsonb_array_elements(CASE WHEN jsonb_typeof(scope->'periods') = 'array' "
    "THEN scope->'periods' ELSE CAST('[]' AS jsonb) END) AS p "
    "WHERE p->>'outcome' <> 'not_in_bucket'))"
)
#: One reload request per connection at a time: the route holds it until its transaction ends,
#: and the poll while it queues an automatic reload.
TRY_LOCK_SQL = "SELECT pg_try_advisory_xact_lock(hashtextextended(:k, 0))"


async def try_lock(session: AsyncSession, connection_id: uuid.UUID) -> bool:
    """Take the connection's reload lock for the transaction, if no one holds it."""
    free: bool = (
        await session.execute(text(TRY_LOCK_SQL), {"k": f"reload:{connection_id}"})
    ).scalar_one()
    return free


async def last_request(session: AsyncSession, connection_id: uuid.UUID) -> datetime | None:
    """When the latest reload that counts towards the limit was asked for."""
    value: datetime | None = (
        await session.execute(text(LAST_REQUEST_SQL), {"c": connection_id, "job": JOB_TYPE})
    ).scalar_one()
    return value


def next_allowed(last: datetime | None) -> datetime | None:
    return None if last is None else last + RELOAD_EVERY


async def queue_run(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    connection_id: uuid.UUID,
    period: date | None,
    reason: Reason = REQUESTED,
) -> None:
    """Show a queued reload as running at once (in the request's transaction)."""
    await session.execute(
        text(
            "INSERT INTO sync_run (id, tenant_id, connection_id, job_type, scope, status, "
            "started_at) VALUES (:id, :t, :c, :job, CAST(:scope AS jsonb), 'running', now())"
        ),
        {
            "id": uuid7(),
            "t": tenant_id,
            "c": connection_id,
            "job": JOB_TYPE,
            "scope": json.dumps({"queued": True, **_why(period, reason)}),
        },
    )


def _month(period: date | None) -> str | None:
    return None if period is None else f"{period:%Y-%m}"


def _why(period: date | None, reason: Reason, mapping: str | None = None) -> dict[str, Any]:
    """The run's ``scope``: the month asked for (None: every month), and why it ran. An
    automatic reload records the mapping it reloads for (``stale_periods`` counts its tries)."""
    if reason == MAPPING_CHANGE:
        mapping = mapping or MAPPING_VERSION
    return {"period": _month(period), "reason": reason, "mapping": mapping}


async def _start_run(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    conn_id: uuid.UUID,
    period: date | None,
    reason: Reason = REQUESTED,
) -> uuid.UUID:
    """Take over the row a queued request added, else add one. Any other reload of the
    connection still marked running did not finish."""
    scope_json = json.dumps(_why(period, reason))
    run_id: uuid.UUID | None = (
        await session.execute(
            text(
                "UPDATE sync_run SET scope = CAST(:scope AS jsonb) WHERE id = (SELECT id "
                "FROM sync_run WHERE connection_id = :c AND job_type = :job AND "
                "status = 'running' AND scope->>'queued' = 'true' "
                "ORDER BY started_at DESC LIMIT 1) RETURNING id"
            ),
            {"c": conn_id, "job": JOB_TYPE, "scope": scope_json},
        )
    ).scalar_one_or_none()
    if run_id is None:
        run_id = uuid7()
        await session.execute(
            text(
                "INSERT INTO sync_run (id, tenant_id, connection_id, job_type, scope, status, "
                "started_at) VALUES (:id, :t, :c, :job, CAST(:scope AS jsonb), 'running', "
                "now())"
            ),
            {"id": run_id, "t": tenant_id, "c": conn_id, "job": JOB_TYPE, "scope": scope_json},
        )
    await session.execute(
        text(
            "UPDATE sync_run SET status = 'failed', finished_at = now(), records = 0, "
            "error_code = 'interrupted' WHERE connection_id = :c AND job_type = :job "
            "AND status = 'running' AND id <> :id"
        ),
        {"c": conn_id, "job": JOB_TYPE, "id": run_id},
    )
    return run_id


async def _finish_run(
    maker: Any, tenant_id: uuid.UUID, run_id: uuid.UUID, result: ReloadResult
) -> None:
    failed = [p for p in result.periods if p.outcome == "failed"]
    async with maker() as session, session.begin():
        await scope(session, tenant_id=tenant_id)
        await session.execute(
            text(
                "UPDATE sync_run SET status = :status, finished_at = now(), records = :records, "
                "scope = CAST(:scope AS jsonb), error_code = :code, error_detail = :detail "
                "WHERE id = :id"
            ),
            {
                "id": run_id,
                # sync_run has no "skipped": a reload that could not start failed.
                "status": "failed" if result.status == "skipped" else result.status,
                "records": result.records,
                "scope": json.dumps(
                    {
                        **_why(result.period, result.reason, result.mapping),
                        "periods": [p.as_json() for p in result.periods],
                    }
                ),
                "code": "not_ingestable"
                if result.status == "skipped"
                else ("reload_failed" if result.errors or failed else None),
                "detail": "; ".join(result.errors)[:2000] or None,
            },
        )


@dataclass(frozen=True)
class RunView:
    status: Literal["running", "succeeded", "partial", "failed"]
    period: date | None
    requested_at: datetime
    finished_at: datetime | None
    periods: list[dict[str, Any]]
    error: str | None
    reason: Reason = REQUESTED


async def latest_run(session: AsyncSession, connection_id: uuid.UUID) -> RunView | None:
    row = (
        await session.execute(
            text(
                "SELECT status, scope, started_at, finished_at, error_code, error_detail "
                "FROM sync_run WHERE connection_id = :c AND job_type = :job "
                "ORDER BY started_at DESC LIMIT 1"
            ),
            {"c": connection_id, "job": JOB_TYPE},
        )
    ).one_or_none()
    if row is None:
        return None
    body: dict[str, Any] = row.scope or {}
    status = row.status
    error = row.error_detail
    if status == "running" and datetime.now(UTC) - row.started_at > STALE_AFTER:
        status, error = "failed", "The reload did not finish. Try again."
    elif row.error_code == "not_ingestable":
        error = "The connection is not working, or has no export. Check it first."
    return RunView(
        status=status,
        period=parse_month(body["period"]) if body.get("period") else None,
        requested_at=row.started_at,
        finished_at=row.finished_at,
        periods=list(body.get("periods", [])),
        error=error,
        reason=MAPPING_CHANGE if body.get("reason") == MAPPING_CHANGE else REQUESTED,
    )


# --- the reload ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Figures:
    version: str | None
    rows: int
    effective: Decimal
    billed: Decimal
    resource_rows: int
    resource_effective: Decimal
    # AWS split lines (stage 3): a period loaded before split support, or before the
    # customer turned split data on, reloads even though its totals are the same.
    split_rows: int = 0
    split_cost: Decimal = Decimal(0)
    # ADR-024 A1/X9 (migration 0062): a period loaded before has null list, SP and RI
    # cost on its resource rows, so it reloads even though its totals are the same (O12).
    resource_list: Decimal | None = None
    resource_sp: Decimal | None = None
    resource_ri: Decimal | None = None
    # MAP-RELOAD: the mapping the period was loaded under (its latest good batch's; a load
    # carries the current ``MAPPING_VERSION``), so a mapping change reloads a month whose sums
    # all match; and the usage sums (``cost_daily``: None when no row has a quantity), which a
    # mapping change can move alone (``cur2-focus-2``).
    mapping: str | None = None
    usage: Decimal | None = None
    resource_usage: Decimal = Decimal(0)

    def same_as(self, other: _Figures) -> bool:
        return (
            self.version == other.version
            and self.mapping == other.mapping
            and _same(self.usage, other.usage)
            and abs(self.resource_usage - other.resource_usage) <= SAME
            and self.rows == other.rows
            and self.resource_rows == other.resource_rows
            and abs(self.effective - other.effective) <= SAME
            and abs(self.billed - other.billed) <= SAME
            and abs(self.resource_effective - other.resource_effective) <= SAME
            and self.split_rows == other.split_rows
            and abs(self.split_cost - other.split_cost) <= SAME
            and _same(self.resource_list, other.resource_list)
            and _same(self.resource_sp, other.resource_sp)
            and _same(self.resource_ri, other.resource_ri)
        )


def _same(a: Decimal | None, b: Decimal | None) -> bool:
    """Both missing, or both there and within ``SAME``."""
    if a is None or b is None:
        return a is b
    return abs(a - b) <= SAME


def _sum_known(values: list[Decimal | None]) -> Decimal | None:
    """SQL ``sum``: the known values added, None when none is known."""
    known = [v for v in values if v is not None]
    return sum(known, Decimal(0)) if known else None


def _loaded_figures(loaded: LoadedExport) -> _Figures:
    return _Figures(
        version=loaded.manifest.export_version,
        rows=len(loaded.rows),
        effective=sum((r.effective_cost for r in loaded.rows), Decimal(0)),
        billed=sum((r.billed_cost for r in loaded.rows), Decimal(0)),
        resource_rows=len(loaded.resource_rows),
        resource_effective=sum((r.effective_cost for r in loaded.resource_rows), Decimal(0)),
        split_rows=len(loaded.split_rows),
        split_cost=sum((r.split_cost + r.unused_cost for r in loaded.split_rows), Decimal(0)),
        resource_list=_sum_known([r.list_cost for r in loaded.resource_rows]),
        resource_sp=_sum_known([r.sp_effective for r in loaded.resource_rows]),
        resource_ri=_sum_known([r.ri_effective for r in loaded.resource_rows]),
        mapping=loaded.mapping_version,
        usage=_sum_known([r.usage_quantity for r in loaded.rows]),
        resource_usage=sum((r.usage_quantity for r in loaded.resource_rows), Decimal(0)),
    )


# The period's figures as stored: its latest good batch's version and mapping, and the sums.
STORED_SQL = (
    "SELECT b.export_version AS version, b.mapping_version AS mapping, "
    "d.n AS rows, d.effective, d.billed, d.usage, r.n AS resource_rows, "
    "r.effective AS resource_effective, r.usage AS resource_usage, s.n AS split_rows, "
    "s.cost AS split_cost, r.list AS resource_list, r.sp AS resource_sp, r.ri AS resource_ri "
    "FROM (SELECT count(*) AS n, coalesce(sum(effective_cost_usd), 0) AS effective, "
    "coalesce(sum(billed_cost_usd), 0) AS billed, sum(usage_quantity) AS usage FROM cost_daily "
    "WHERE connection_id = :c AND billing_period = :p) d "
    "CROSS JOIN (SELECT count(*) AS n, coalesce(sum(effective_cost_usd), 0) AS effective, "
    "coalesce(sum(usage_quantity), 0) AS usage, sum(list_cost_usd) AS list, "
    "sum(sp_effective_usd) AS sp, sum(ri_effective_usd) AS ri "
    "FROM cost_resource_daily WHERE connection_id = :c AND billing_period = :p) r "
    "CROSS JOIN (SELECT count(*) AS n, coalesce(sum(split_cost_usd + unused_cost_usd), 0) AS cost "
    "FROM cost_split_daily WHERE connection_id = :c AND billing_period = :p) s "
    "LEFT JOIN LATERAL (SELECT export_version, mapping_version FROM ingest_batch "
    "WHERE connection_id = :c AND billing_period = :p AND status = 'succeeded' "
    "ORDER BY created_at DESC LIMIT 1) b ON true"
)


def _dec(value: Any) -> Decimal | None:
    return None if value is None else Decimal(value)


async def _stored_figures(session: AsyncSession, conn_id: uuid.UUID, period: date) -> _Figures:
    row = (await session.execute(text(STORED_SQL), {"c": conn_id, "p": period})).one()
    return _Figures(
        version=row.version,
        rows=int(row.rows),
        effective=Decimal(row.effective),
        billed=Decimal(row.billed),
        resource_rows=int(row.resource_rows),
        resource_effective=Decimal(row.resource_effective),
        split_rows=int(row.split_rows),
        split_cost=Decimal(row.split_cost),
        resource_list=_dec(row.resource_list),
        resource_sp=_dec(row.resource_sp),
        resource_ri=_dec(row.resource_ri),
        mapping=row.mapping,
        usage=_dec(row.usage),
        resource_usage=Decimal(row.resource_usage),
    )


# --- the automatic reload after a mapping change ------------------------------------------

LAST_BILL_DAY_SQL = "SELECT max(usage_date) FROM cost_daily WHERE connection_id = :c"
# The months whose latest good batch was loaded under another mapping, from :since. Left out: a
# month an automatic reload for this mapping found gone from the bucket, tried MAX_TRIES times,
# or tried within RETRY_AFTER (a tenant-scoped read: ingest_batch and sync_run have no
# cross-workspace policy, and get none).
STALE_SQL = (
    "SELECT b.billing_period FROM (SELECT DISTINCT ON (billing_period) billing_period, "
    "mapping_version FROM ingest_batch WHERE connection_id = :c AND status = 'succeeded' "
    "ORDER BY billing_period, created_at DESC) b "
    "WHERE b.mapping_version <> :mapping AND b.billing_period >= :since "
    # MAPPING_VERSION is the CUR mapping: other clouds' months are never stale here.
    "AND EXISTS (SELECT 1 FROM cloud_connection k WHERE k.id = :c AND k.provider = 'aws') "
    "AND NOT EXISTS (SELECT 1 FROM sync_run r CROSS JOIN LATERAL jsonb_array_elements("
    "CASE WHEN jsonb_typeof(r.scope->'periods') = 'array' THEN r.scope->'periods' "
    "ELSE CAST('[]' AS jsonb) END) AS p "
    "WHERE r.connection_id = :c AND r.job_type = :job AND r.scope->>'reason' = :reason "
    "AND r.scope->>'mapping' = :mapping "
    "AND p->>'period' = to_char(b.billing_period, 'YYYY-MM') "
    "HAVING bool_or(p->>'outcome' = 'not_in_bucket') OR count(*) >= :tries "
    "OR max(r.started_at) > now() - :retry) "
    "ORDER BY b.billing_period"
)


def lookback_start(last_bill_day: date | None, today: date) -> date:
    """The first month an automatic reload reads again: the month of ``LOOKBACK_DAYS`` before
    the connection's last bill day (the readers count back from the newest bill day; today
    when there is none)."""
    anchor = min(last_bill_day or today, today)
    return (anchor - timedelta(days=LOOKBACK_DAYS)).replace(day=1)


async def stale_periods(
    session: AsyncSession, connection_id: uuid.UUID, today: date | None = None
) -> list[date]:
    """The months an automatic reload reads again, in the caller's tenant-scoped transaction
    (module docstring)."""
    today = today or datetime.now(UTC).date()
    last: date | None = (
        await session.execute(text(LAST_BILL_DAY_SQL), {"c": connection_id})
    ).scalar_one()
    rows = await session.execute(
        text(STALE_SQL),
        {
            "c": connection_id,
            "mapping": MAPPING_VERSION,
            "since": lookback_start(last, today),
            "job": JOB_TYPE,
            "reason": MAPPING_CHANGE,
            "tries": MAX_TRIES,
            "retry": RETRY_AFTER,
        },
    )
    return [r.billing_period for r in rows]


class _AlreadyQueuedError(Exception):
    """A reload of the connection already waits in the queue: it runs instead."""


async def queue_mapping_reload(
    tenant_id: uuid.UUID, connection_id: uuid.UUID, today: date | None = None
) -> bool:
    """The poll's step after a mapping change: queue an automatic reload of the connection's
    ``stale_periods``, shown as running at once like an admin's queued reload. Nothing while a
    reload request holds the connection's lock, within ``RELOAD_EVERY`` of the last reload that
    counts, or when no month is stale. True when it queued one."""
    from cloudoptics.ingestion.jobs import defer_reload
    from cloudoptics.platform.jobs import get_job_app

    try:
        async with get_sessionmaker()() as session, session.begin():
            await scope(session, tenant_id=tenant_id)
            # Stale first: most connections (and every other cloud's) have none, and then the
            # poll never takes the lock an admin's request would wait for.
            if not await stale_periods(session, connection_id, today):
                return False
            if not await try_lock(session, connection_id):
                return False
            last = await last_request(session, connection_id)
            if last is not None and datetime.now(UTC) < last + RELOAD_EVERY:
                return False
            await queue_run(session, tenant_id, connection_id, None, MAPPING_CHANGE)
            # Queued while the lock and this transaction hold, as the route does.
            queued = await defer_reload(
                get_job_app(), str(tenant_id), str(connection_id), None, MAPPING_CHANGE
            )
            if not queued:
                raise _AlreadyQueuedError  # rolls the running row back
    except _AlreadyQueuedError:
        return False
    return True


def _status(result: ReloadResult, requested: date | None) -> RunStatus:
    good = [p for p in result.periods if p.outcome in ("reloaded", "unchanged")]
    # Not in the bucket counts against a reload of one month, not against "every month"
    # (older months may be gone from the bucket and stay as loaded).
    bad = [
        p
        for p in result.periods
        if p.outcome == "failed" or (p.outcome == "not_in_bucket" and requested is not None)
    ]
    if result.errors and not result.periods:
        return "failed"
    if bad or result.errors:
        return "partial" if good else "failed"
    return "succeeded" if good else "failed"


async def reload_connection(
    tenant_id: uuid.UUID,
    connection_id: uuid.UUID,
    period: date | None = None,
    *,
    reason: Reason = REQUESTED,
    today: date | None = None,
) -> ReloadResult:
    """Load the latest export version of ``period`` (every period in the bucket when
    ``None``) again. Each period is stored in its own transaction.

    ``reason`` ``mapping_change`` (the poll's automatic reload, ``period`` None): the
    ``stale_periods`` instead, read when the run starts (an ingest that ran first may have
    loaded some under the new mapping already)."""
    maker = get_sessionmaker()
    async with maker() as session, session.begin():
        await scope(session, tenant_id=tenant_id)
        conn = await get_connection(session, connection_id)
        loaded_before = {
            (r.billing_period, r.export_version)
            for r in await session.execute(
                text(
                    "SELECT DISTINCT billing_period, export_version FROM ingest_batch "
                    "WHERE connection_id = :c"
                ),
                {"c": connection_id},
            )
        }
        stale = (
            set(await stale_periods(session, connection_id, today))
            if reason == MAPPING_CHANGE
            else None
        )
        run_id = await _start_run(session, tenant_id, connection_id, period, reason)
    result = ReloadResult("succeeded", period=period, reason=reason, mapping=MAPPING_VERSION)
    # The automatic reload reads CUR buckets only (other clouds keep their own mapping).
    other_cloud = stale is not None and conn.provider != "aws"
    if conn.status not in service.INGESTABLE or not conn.cur_bucket or other_cloud:
        result.status = "skipped"
        await _finish_run(maker, tenant_id, run_id, result)
        return result
    if stale is not None and not stale:
        # Nothing left to reload: recorded with no period, so it does not hold the hourly limit.
        await _finish_run(maker, tenant_id, run_id, result)
        return result

    try:
        source = await run_in_threadpool(service._source_factory, conn, tenant_id)
        manifests, result.errors = await run_in_threadpool(service._discover, source, conn)
    except service.LOAD_ERRORS as exc:
        result.status = "failed"
        result.errors.append(service._error_code(exc))
        await _finish_run(maker, tenant_id, run_id, result)
        return result

    in_bucket = {m.billing_period for m in manifests}
    if period is not None:
        manifests = [m for m in manifests if m.billing_period == period]
        missing = set() if period in in_bucket else {period}
    elif stale is not None:
        manifests = [m for m in manifests if m.billing_period in stale]
        missing = stale - in_bucket
    else:
        # Months loaded before whose export is gone from the bucket.
        missing = {p for p, _ in loaded_before} - in_bucket
    settings = get_settings()
    norm_base = (
        Path(settings.normalised_dir) / f"tenant={tenant_id}" if settings.normalised_dir else None
    )
    for manifest in sorted(manifests, key=lambda m: m.billing_period):
        p, version = manifest.billing_period, manifest.export_version
        try:
            loaded = await run_in_threadpool(
                load_export, source, manifest, norm_base, conn.provider
            )
        except service.LOAD_ERRORS as exc:
            result.periods.append(PeriodResult(p, "failed", version, service._error_code(exc)))
            continue
        async with maker() as session, session.begin():
            await scope(session, tenant_id=tenant_id)
            if loaded.ok and _loaded_figures(loaded).same_as(
                await _stored_figures(session, connection_id, p)
            ):
                result.periods.append(PeriodResult(p, "unchanged", version))
                continue
            await service._store(
                session, tenant_id, conn, loaded, reload=(p, version) in loaded_before
            )
        if loaded.ok:
            result.periods.append(PeriodResult(p, "reloaded", version))
            result.records += loaded.row_count
        else:
            failed = sorted(c.id for c in loaded.checks if c.status == "error")
            result.periods.append(
                PeriodResult(p, "failed", version, "Failed the checks: " + ", ".join(failed))
            )
    result.periods.extend(PeriodResult(p, "not_in_bucket") for p in sorted(missing))
    result.periods.sort(key=lambda r: r.period)
    result.status = _status(result, period)
    await _finish_run(maker, tenant_id, run_id, result)
    return result


async def after_reload_inline(
    tenant_id: uuid.UUID, connection_id: uuid.UUID, periods: list[date]
) -> None:
    """What follows new bills, run now (inline jobs): reconciliation of each period, budgets,
    anomalies, the cost map's costs (map on only) and then the S5b reports queued, then the
    analysis (which ends with verification). The same follow-ups as a queued reload's
    (``ingestion.jobs._after_new_bills`` with the analysis, the cost run queuing the reports).
    Each in its own transactions, so the caller must not hold the tenant's audit-chain lock."""
    from cloudoptics.analysis.engine import run_analysis
    from cloudoptics.anomalies.service import detect_and_alert
    from cloudoptics.budgets.service import alert_budgets
    from cloudoptics.providers import capability_for

    check = await capability_for(tenant_id, connection_id, "reconcile")
    for p in sorted(set(periods)):
        if check is not None:
            await check.reconcile(tenant_id, connection_id, p)
    today = datetime.now(UTC).date()
    async with get_sessionmaker()() as session, session.begin():
        await scope(session, tenant_id=tenant_id)
        await alert_budgets(session, tenant_id, today)
    async with get_sessionmaker()() as session, session.begin():
        await scope(session, tenant_id=tenant_id)
        await detect_and_alert(session, tenant_id, today)
    from cloudoptics.costmap.jobs import cost_after_reload_inline

    await cost_after_reload_inline(tenant_id, connection_id)
    await run_analysis(tenant_id)
