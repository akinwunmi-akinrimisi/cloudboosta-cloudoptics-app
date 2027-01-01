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
before the export was created need AWS to backfill it through a support case). A manifest S3
did not give (SlowDown, InternalError, AccessDenied, a bad file) is ``failed`` with its code;
only one that is gone (NoSuchKey, ``service.is_absent``) is ``not_in_bucket``.

**"The same figures"** (``_Figures``): the export version, the mapping version of the period's
latest good batch (``ingest_batch.mapping_version``) against the current ``MAPPING_VERSION``,
the row counts, the cost sums, and the usage sums of ``cost_daily`` and ``cost_resource_daily``.
A mapping change that moves only quantities (``cur2-focus-2``: a Savings Plan negation carries no
usage) therefore reloads the month; before MAP-RELOAD it read "unchanged" and kept the old
quantities (review #227 round 3).

**After a mapping change** the 6-hourly poll (``jobs.poll``) queues, per AWS connection, an
automatic reload (``reason`` ``mapping_change``) of the months whose latest good batch was loaded
under another mapping (``stale_periods``). It is off until the owner turns it on
(``CLOUDOPTICS_MAPPING_RELOAD_ENABLED``, default false: it rewrites stored bill rows); off, the
poll queues none and a job queued before reloads nothing. Bounded:

- once an hour per connection, counted with the admins' reloads (``RELOAD_EVERY``), never while
  a manual reload request holds the connection's reload lock, and in the worker never at the
  same time as a load of the connection (the ``bills:<connection>`` run lock of ``cur.ingest``
  and ``cur.reload``);
- only months still in the bucket (the others read ``not_in_bucket`` and are not tried again for
  that mapping); a month that failed is tried again a day later, at most ``MAX_TRIES`` times. A
  run a worker started tried the months it read or began to read (``scope.attempted``, written
  before each: a run cut off by the deadline or a crash tried only those); one that stopped
  before it began any month (the bucket could not be listed) tried each month it set out to
  reload (``scope.stale``). A run that never started (not queued, or its job gone) is no try.
  A run that finds no month to read because those left wait for their next try (the platform
  ran a crashed job again) reads none and records them (``scope.held``), so the page says they
  wait rather than that nothing was left;
- only months from ``LOOKBACK_DAYS`` before the connection's last bill day: the longest window
  any job reads bills over (``lookback_start``; a test holds it to the readers' own constants).
  Older months, which only on-demand views (Cost Explorer months, exports) read, keep their
  figures until an admin reloads them.

**What goes wrong on one month** is that month's alone (CUR-CONTINUE), as in an ingest
(``service``): a read or checks failure, an error of our own code reading or storing the
month, and a database error its own values caused (``service.from_its_values``) (``failed``,
detail ``internal: <type>``, never the message), so such a month never stops the others. An
automatic run counts it as a try. Only the rest of the database's errors or a cancellation (the
job's deadline) stop the run: the run's row is left as a run cut off leaves it (``running``,
then ``interrupted`` or "did not finish"), and ``run_reload`` hands it back in ``stopped`` after
the months reloaded before it, whose follow-ups the job queues before it raises it
(``reload_connection`` raises it at once). So does a failure to record the run's outcome at the
end (review #277 S2): the months are reloaded, and ``cur.reload`` has no retry.

A reload is recorded in ``sync_run`` (``cur.reload``, ``scope.reason`` ``requested`` or
``mapping_change``, ``scope.mapping``): ``running`` from the request, committed before the job is
queued (the worker may start it at once), then the outcome per period in ``scope``. The job takes
over the row of the same request only (the same reason and month): when the queue already holds a
reload of the connection (Procrastinate keeps one waiting per queueing lock), a new request is not
queued, its row is removed and the admin is answered 409, never folded into the other.

At most one an hour per connection (``RELOAD_EVERY``). A reload counts while it runs and once it
read a bill (a period with an outcome other than ``not_in_bucket``), even if it failed: the
customer writes the bucket and could otherwise make every reload fail after the full read and
ask again at once. A reload that read no bill (the connection was not working, the bucket could
not be listed, the switch was off, or an automatic one found nothing left to reload) does not
count.
"""

from __future__ import annotations

import asyncio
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
from cloudoptics.platform.logs import error_summary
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
#: ``sync_run.error_code`` of an automatic run that found the switch off when it started.
SWITCHED_OFF = "switched_off"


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
    #: An automatic run: the months it set out to reload (``stale_periods`` when it started).
    stale: list[date] | None = None
    #: Why a run that did not start stopped (``sync_run.error_code``), when not the default.
    code: str | None = None
    #: An automatic run that found no month to read: the months still loaded under an older
    #: mapping that wait for their next try (``held_periods``), so the page does not say
    #: nothing was left (review #240 N9).
    held: list[date] = field(default_factory=list)
    #: What stopped the run (the database, a cancellation): ``reload_connection``
    #: raises it; the job raises it after queuing the follow-ups of ``reloaded`` (CUR-CONTINUE).
    stopped: BaseException | None = None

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
    "SELECT started_at, status, scope->>'queued' AS queued FROM sync_run "
    "WHERE connection_id = :c AND job_type = :job "
    "AND (status = 'running' OR EXISTS (SELECT 1 FROM "
    "jsonb_array_elements(CASE WHEN jsonb_typeof(scope->'periods') = 'array' "
    "THEN scope->'periods' ELSE CAST('[]' AS jsonb) END) AS p "
    "WHERE p->>'outcome' <> 'not_in_bucket')) "
    "ORDER BY started_at DESC LIMIT 1"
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


@dataclass(frozen=True)
class LastRequest:
    """The latest reload that counts towards the limit: when it was asked for, and whether it
    still waits in the queue, runs, or has finished (the 429's wording, review #240 N7)."""

    at: datetime
    state: Literal["queued", "running", "finished"]


async def last_request_state(session: AsyncSession, connection_id: uuid.UUID) -> LastRequest | None:
    row = (
        await session.execute(text(LAST_REQUEST_SQL), {"c": connection_id, "job": JOB_TYPE})
    ).one_or_none()
    if row is None:
        return None
    if row.status != "running":
        return LastRequest(row.started_at, "finished")
    return LastRequest(row.started_at, "queued" if row.queued == "true" else "running")


async def last_request(session: AsyncSession, connection_id: uuid.UUID) -> datetime | None:
    """When the latest reload that counts towards the limit was asked for."""
    last = await last_request_state(session, connection_id)
    return None if last is None else last.at


def next_allowed(last: datetime | None) -> datetime | None:
    return None if last is None else last + RELOAD_EVERY


async def queue_run(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    connection_id: uuid.UUID,
    period: date | None,
    reason: Reason = REQUESTED,
    stale: list[date] | None = None,
) -> uuid.UUID:
    """Show a queued reload as running at once. The caller commits it before it queues the
    job (the worker may start the job at once, and takes this row over), then removes it if
    the job was not queued (``drop_queued``, ``not_queued``)."""
    run_id = uuid7()
    await session.execute(
        text(
            "INSERT INTO sync_run (id, tenant_id, connection_id, job_type, scope, status, "
            "started_at) VALUES (:id, :t, :c, :job, CAST(:scope AS jsonb), 'running', now())"
        ),
        {
            "id": run_id,
            "t": tenant_id,
            "c": connection_id,
            "job": JOB_TYPE,
            "scope": json.dumps({"queued": True, **_why(period, reason, stale=stale)}),
        },
    )
    return run_id


DROP_QUEUED_SQL = "DELETE FROM sync_run WHERE id = :id AND status = 'running'"
NOT_QUEUED_SQL = (
    "UPDATE sync_run SET status = 'failed', finished_at = now(), records = 0, "
    "error_code = 'not_queued' WHERE id = :id AND status = 'running'"
)


async def drop_queued(session: AsyncSession, run_id: uuid.UUID) -> None:
    """Another reload of the connection already waits in the queue, so this one was not
    queued (Procrastinate allows one job per queueing lock in ``todo``): nothing of it stays."""
    await session.execute(text(DROP_QUEUED_SQL), {"id": run_id})


async def not_queued(session: AsyncSession, run_id: uuid.UUID) -> None:
    """Queueing the job failed: the row is not left ``running``."""
    await session.execute(text(NOT_QUEUED_SQL), {"id": run_id})


def _month(period: date | None) -> str | None:
    return None if period is None else f"{period:%Y-%m}"


def _why(
    period: date | None,
    reason: Reason,
    mapping: str | None = None,
    stale: list[date] | None = None,
) -> dict[str, Any]:
    """The run's ``scope``: the month asked for (None: every month), and why it ran. An
    automatic reload records the mapping it reloads for and the months it set out to reload
    (``stale``): ``stale_periods`` counts its tries from them."""
    if reason == MAPPING_CHANGE:
        mapping = mapping or MAPPING_VERSION
    why: dict[str, Any] = {"period": _month(period), "reason": reason, "mapping": mapping}
    if stale is not None:
        why["stale"] = [_month(p) for p in sorted(stale)]
    return why


# The newest queued row of the same request: the same reason (a row queued before reasons were
# recorded was an admin's) and the same month (null: every month).
TAKE_OVER_SQL = (
    "UPDATE sync_run SET scope = CAST(:scope AS jsonb) WHERE id = (SELECT id "
    "FROM sync_run WHERE connection_id = :c AND job_type = :job AND "
    "status = 'running' AND scope->>'queued' = 'true' "
    "AND coalesce(scope->>'reason', 'requested') = :reason "
    "AND scope->>'period' IS NOT DISTINCT FROM CAST(:period AS text) "
    "ORDER BY started_at DESC LIMIT 1) RETURNING id"
)
START_SQL = (
    "INSERT INTO sync_run (id, tenant_id, connection_id, job_type, scope, status, "
    "started_at) VALUES (:id, :t, :c, :job, CAST(:scope AS jsonb), 'running', now())"
)
# A run a worker started (no longer queued) that is still running did not finish: one reload of
# a connection runs at a time (the bills run lock). A queued row is another request, whose job
# may still wait in the queue: left alone, unless it is older than STALE_AFTER (its job then
# adds a row of its own when it starts).
INTERRUPTED_SQL = (
    "UPDATE sync_run SET status = 'failed', finished_at = now(), records = 0, "
    "error_code = 'interrupted' WHERE connection_id = :c AND job_type = :job "
    "AND status = 'running' AND id <> :id AND (scope->>'queued' IS DISTINCT FROM 'true' "
    "OR started_at < now() - :stale_after)"
)


async def _start_run(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    conn_id: uuid.UUID,
    period: date | None,
    reason: Reason = REQUESTED,
    stale: list[date] | None = None,
) -> uuid.UUID:
    """Take over the row the same request added when it was queued (same reason, same month),
    else add one: a job never relabels another request (review #240 B1)."""
    scope_json = json.dumps(_why(period, reason, stale=stale))
    run_id: uuid.UUID | None = (
        await session.execute(
            text(TAKE_OVER_SQL),
            {
                "c": conn_id,
                "job": JOB_TYPE,
                "scope": scope_json,
                "reason": reason,
                "period": _month(period),
            },
        )
    ).scalar_one_or_none()
    if run_id is None:
        run_id = uuid7()
        await session.execute(
            text(START_SQL),
            {"id": run_id, "t": tenant_id, "c": conn_id, "job": JOB_TYPE, "scope": scope_json},
        )
    await session.execute(
        text(INTERRUPTED_SQL),
        {"c": conn_id, "job": JOB_TYPE, "id": run_id, "stale_after": STALE_AFTER},
    )
    return run_id


ATTEMPTED_SQL = (
    "UPDATE sync_run SET scope = scope || jsonb_build_object('attempted', "
    "CAST(:attempted AS jsonb)) WHERE id = :id AND status = 'running'"
)


async def _attempted(
    maker: Any, tenant_id: uuid.UUID, run_id: uuid.UUID, months: list[date]
) -> None:
    """An automatic run records the months it began to read, committed before it reads the
    next, so a run cut off (the job deadline, a crash) counts as a try of those months only,
    not of every month it set out to reload (review #240 N5). ``_finish_run`` replaces it with
    each month's outcome."""
    async with maker() as session, session.begin():
        await scope(session, tenant_id=tenant_id)
        await session.execute(
            text(ATTEMPTED_SQL),
            {"id": run_id, "attempted": json.dumps([_month(m) for m in months])},
        )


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
                        **_why(result.period, result.reason, result.mapping, result.stale),
                        "periods": [p.as_json() for p in result.periods],
                        **({"held": [_month(p) for p in result.held]} if result.held else {}),
                    }
                ),
                "code": result.code
                or (
                    "not_ingestable"
                    if result.status == "skipped"
                    else ("reload_failed" if result.errors or failed else None)
                ),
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
    #: A failed or partial automatic run, or one that read no month because those left wait
    #: for their next try (``held``): how many more times the automatic reload tries the months
    #: that failed or wait (0: it stopped, an admin's Reload bills is the way); else None.
    tries_left: int | None = None
    #: An automatic run that read no month: the months that wait for their next try (YYYY-MM).
    held: list[str] = field(default_factory=list)


#: Why a reload did not run, as the admin reads it (``sync_run.error_code``).
ERRORS = {
    "not_ingestable": "The connection is not working, or has no export. Check it first.",
    SWITCHED_OFF: "Automatic reloads are switched off: nothing was reloaded.",
    "not_queued": "The reload could not be queued. Try again.",
}
#: The same for an automatic run, where it differs: no admin asked, and the poll asks again.
AUTOMATIC_ERRORS = {
    "not_queued": "The automatic reload could not be queued. Cloudoptics asks again at its "
    "next poll: there is nothing for you to do.",
}
#: A reload still shown running after ``STALE_AFTER``: it did not finish (the job deadline or
#: the worker stopped it), or, still queued, its job never came.
NOT_FINISHED = "The reload did not finish. Try again."
#: The same for an automatic run (review #240 N9): no admin asked. One a worker started was
#: cut off: the page's tries-left note says what follows and whether the admin must act. One
#: still queued never started, which is no try: the poll asks again.
AUTOMATIC_NOT_FINISHED = {
    "started": "The automatic reload stopped before it finished.",
    "queued": "The automatic reload did not start. Cloudoptics asks again at its next poll: "
    "there is nothing for you to do.",
}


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
    automatic = body.get("reason") == MAPPING_CHANGE
    if status == "running" and datetime.now(UTC) - row.started_at > STALE_AFTER:
        status, error = "failed", NOT_FINISHED
        if automatic:
            error = AUTOMATIC_NOT_FINISHED["queued" if body.get("queued") else "started"]
    elif row.error_code in ERRORS:
        error = (AUTOMATIC_ERRORS if automatic else ERRORS).get(
            row.error_code, ERRORS[row.error_code]
        )
    return RunView(
        status=status,
        period=parse_month(body["period"]) if body.get("period") else None,
        requested_at=row.started_at,
        finished_at=row.finished_at,
        periods=list(body.get("periods", [])),
        error=error,
        reason=MAPPING_CHANGE if automatic else REQUESTED,
        tries_left=await _tries_left(session, connection_id, status, body),
        held=[str(m) for m in body.get("held") or []] if automatic else [],
    )


# How many automatic runs for a mapping tried a month, by the predicate STALE_SQL counts with
# (written out in both, as text() takes no SQL built by concatenation; a test holds the two the
# same). A try of month ``mo.m`` (reviews #240 S2, N5, N6): only a run a worker started counts,
# as a row still ``queued`` was not queued or its job never came (and the worker reads this
# before it takes its own queued row over). A started run counts whether it ended or still
# shows ``running``: while it runs the hourly limit holds the next reload anyway, and one still
# running past the job deadline was cut off, which waits a day like any failure (round 2's
# review, K13). It tried the months it read (``periods``) or began to read
# (``attempted``, written before each month, so a run cut off tried only those); one that
# stopped before it began any month (the bucket could not be listed) tried every month it set
# out to reload (``stale``).
TRIES_SQL = (
    "SELECT count(*) FROM sync_run r CROSS JOIN (SELECT CAST(:m AS text) AS m) mo WHERE "
    "r.connection_id = :c AND r.job_type = :job "
    "AND r.scope->>'queued' IS DISTINCT FROM 'true' "
    "AND r.scope->>'reason' = :reason AND r.scope->>'mapping' = :mapping "
    "AND (r.scope->'periods' @> jsonb_build_array(jsonb_build_object('period', mo.m)) "
    "OR r.scope->'attempted' @> jsonb_build_array(mo.m) "
    "OR (r.scope->'stale' @> jsonb_build_array(mo.m) "
    "AND coalesce(jsonb_array_length(r.scope->'periods'), 0) = 0 "
    "AND coalesce(jsonb_array_length(r.scope->'attempted'), 0) = 0))"
)


async def _tries_left(
    session: AsyncSession, connection_id: uuid.UUID, status: str, body: dict[str, Any]
) -> int | None:
    """For a failed or partial automatic run a worker started: the tries the automatic reload
    has left for the months that failed (those it read and failed; when it read none, the month
    it was reading when it was cut off, or else those it set out to reload), as
    ``stale_periods`` counts them. For one that read no month because those left wait for their
    next try (``held``), the same for those months. 0 while the switch is off. None for a run
    that never started (no try: the poll asks again)."""
    if body.get("reason") != MAPPING_CHANGE or body.get("queued"):
        return None
    periods = body.get("periods") or []
    read_none = status == "succeeded" and not periods
    if status not in ("failed", "partial") and not read_none:
        return None
    months = [p["period"] for p in periods if p.get("outcome") == "failed"]
    if not periods:
        months = list(body.get("attempted") or [])[-1:] or list(body.get("stale") or [])
    if read_none:
        # Nothing to read: the months left wait for their next try (review #240 N9), or none.
        months = list(body.get("held") or [])
    if not months:
        return None
    if not get_settings().mapping_reload_enabled:
        return 0
    tries: list[int] = [
        int(
            (
                await session.execute(
                    text(TRIES_SQL),
                    {
                        "c": connection_id,
                        "job": JOB_TYPE,
                        "reason": MAPPING_CHANGE,
                        "mapping": body.get("mapping") or MAPPING_VERSION,
                        "m": month,
                    },
                )
            ).scalar_one()
        )
        for month in months
    ]
    return max(0, MAX_TRIES - min(tries))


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
    # Migration 0090 (PRD v2 4c-RULES, R22): a period loaded before has no capacity
    # reservation status or type on its resource rows, so it reloads even though its totals
    # are the same, when the export carries them (review of #240, N4). MAPPING_VERSION is not
    # changed: no CUR mapping change 4 to 11 Jan 2027.
    reservation_status_rows: int = 0
    reservation_type_rows: int = 0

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
            and self.reservation_status_rows == other.reservation_status_rows
            and self.reservation_type_rows == other.reservation_type_rows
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
        reservation_status_rows=sum(
            r.capacity_reservation_status is not None for r in loaded.resource_rows
        ),
        reservation_type_rows=sum(
            r.capacity_reservation_type is not None for r in loaded.resource_rows
        ),
    )


# The period's figures as stored: its latest good batch's version and mapping, and the sums.
STORED_SQL = (
    "SELECT b.export_version AS version, b.mapping_version AS mapping, "
    "d.n AS rows, d.effective, d.billed, d.usage, r.n AS resource_rows, "
    "r.effective AS resource_effective, r.usage AS resource_usage, s.n AS split_rows, "
    "s.cost AS split_cost, r.list AS resource_list, r.sp AS resource_sp, r.ri AS resource_ri, "
    "r.cr_status, r.cr_type "
    "FROM (SELECT count(*) AS n, coalesce(sum(effective_cost_usd), 0) AS effective, "
    "coalesce(sum(billed_cost_usd), 0) AS billed, sum(usage_quantity) AS usage FROM cost_daily "
    "WHERE connection_id = :c AND billing_period = :p) d "
    "CROSS JOIN (SELECT count(*) AS n, coalesce(sum(effective_cost_usd), 0) AS effective, "
    "coalesce(sum(usage_quantity), 0) AS usage, sum(list_cost_usd) AS list, "
    "sum(sp_effective_usd) AS sp, sum(ri_effective_usd) AS ri, "
    # Migration 0090 (4c-RULES, R22; review of #240, N4): the resource rows that carry a
    # capacity reservation status, and a type.
    "count(capacity_reservation_status) AS cr_status, "
    "count(capacity_reservation_type) AS cr_type "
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
        reservation_status_rows=int(row.cr_status),
        reservation_type_rows=int(row.cr_type),
    )


# --- the automatic reload after a mapping change ------------------------------------------

LAST_BILL_DAY_SQL = "SELECT max(usage_date) FROM cost_daily WHERE connection_id = :c"
# The months whose latest good batch was loaded under another mapping, from :since. Left out: a
# month an automatic reload for this mapping found gone from the bucket, tried MAX_TRIES times,
# or tried within RETRY_AFTER (a try as at TRIES_SQL). A tenant-scoped read: ingest_batch and
# sync_run have no cross-workspace policy, and get none.
STALE_SQL = (
    "SELECT b.billing_period FROM (SELECT DISTINCT ON (billing_period) billing_period, "
    "mapping_version FROM ingest_batch WHERE connection_id = :c AND status = 'succeeded' "
    "ORDER BY billing_period, created_at DESC) b "
    "CROSS JOIN LATERAL (SELECT to_char(b.billing_period, 'YYYY-MM') AS m) mo "
    "WHERE b.mapping_version <> :mapping AND b.billing_period >= :since "
    # MAPPING_VERSION is the CUR mapping: other clouds' months are never stale here.
    "AND EXISTS (SELECT 1 FROM cloud_connection k WHERE k.id = :c AND k.provider = 'aws') "
    "AND NOT EXISTS (SELECT 1 FROM sync_run r WHERE "
    "r.connection_id = :c AND r.job_type = :job "
    "AND r.scope->>'queued' IS DISTINCT FROM 'true' "
    "AND r.scope->>'reason' = :reason AND r.scope->>'mapping' = :mapping "
    "AND (r.scope->'periods' @> jsonb_build_array(jsonb_build_object('period', mo.m)) "
    "OR r.scope->'attempted' @> jsonb_build_array(mo.m) "
    "OR (r.scope->'stale' @> jsonb_build_array(mo.m) "
    "AND coalesce(jsonb_array_length(r.scope->'periods'), 0) = 0 "
    "AND coalesce(jsonb_array_length(r.scope->'attempted'), 0) = 0))"
    " HAVING bool_or(coalesce(r.scope->'periods' @> jsonb_build_array(jsonb_build_object("
    "'period', mo.m, 'outcome', 'not_in_bucket')), false)) "
    "OR count(*) >= :tries OR max(r.started_at) > now() - :retry) "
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


# The months STALE_SQL leaves out only for their tries: loaded under another mapping, from
# :since, an AWS connection's, and not found gone from the bucket by an automatic reload for
# this mapping. Each was tried within RETRY_AFTER (it waits for its next try) or MAX_TRIES times.
HELD_SQL = (
    "SELECT b.billing_period FROM (SELECT DISTINCT ON (billing_period) billing_period, "
    "mapping_version FROM ingest_batch WHERE connection_id = :c AND status = 'succeeded' "
    "ORDER BY billing_period, created_at DESC) b "
    "WHERE b.mapping_version <> :mapping AND b.billing_period >= :since "
    "AND EXISTS (SELECT 1 FROM cloud_connection k WHERE k.id = :c AND k.provider = 'aws') "
    "AND NOT EXISTS (SELECT 1 FROM sync_run r WHERE r.connection_id = :c "
    "AND r.job_type = :job AND r.scope->>'reason' = :reason "
    "AND r.scope->>'mapping' = :mapping AND r.scope->'periods' @> jsonb_build_array("
    "jsonb_build_object('period', to_char(b.billing_period, 'YYYY-MM'), "
    "'outcome', 'not_in_bucket'))) "
    "ORDER BY b.billing_period"
)


async def held_periods(
    session: AsyncSession, connection_id: uuid.UUID, today: date | None = None
) -> list[date]:
    """When ``stale_periods`` is empty: the months still loaded under an older mapping that
    automatic runs tried and that wait for their next try (or are out of tries), in the
    caller's tenant-scoped transaction. An automatic run that finds nothing to read records
    them, so the page says they wait, not that nothing was left (review #240 N9: a run
    cut off by a crash, run again by the platform, finds the month it was reading held)."""
    today = today or datetime.now(UTC).date()
    last: date | None = (
        await session.execute(text(LAST_BILL_DAY_SQL), {"c": connection_id})
    ).scalar_one()
    rows = await session.execute(
        text(HELD_SQL),
        {
            "c": connection_id,
            "mapping": MAPPING_VERSION,
            "since": lookback_start(last, today),
            "job": JOB_TYPE,
            "reason": MAPPING_CHANGE,
        },
    )
    return [r.billing_period for r in rows]


async def queue_mapping_reload(
    tenant_id: uuid.UUID, connection_id: uuid.UUID, today: date | None = None
) -> bool:
    """The poll's step after a mapping change: queue an automatic reload of the connection's
    ``stale_periods``, shown as running at once like an admin's queued reload. Nothing while
    the switch is off (``mapping_reload_enabled``), when no month is stale, while a reload
    request holds the connection's lock, or within ``RELOAD_EVERY`` of the last reload that
    counts. True when it queued one."""
    if not get_settings().mapping_reload_enabled:
        return False
    from cloudoptics.ingestion.jobs import defer_reload
    from cloudoptics.platform.jobs import get_job_app

    maker = get_sessionmaker()
    async with maker() as session, session.begin():
        await scope(session, tenant_id=tenant_id)
        # Stale first: most connections (and every other cloud's) have none, and then the poll
        # never takes the lock an admin's request would wait for.
        stale = await stale_periods(session, connection_id, today)
        if not stale:
            return False
        if not await try_lock(session, connection_id):
            return False
        last = await last_request(session, connection_id)
        if last is not None and datetime.now(UTC) < last + RELOAD_EVERY:
            return False
        run_id = await queue_run(session, tenant_id, connection_id, None, MAPPING_CHANGE, stale)
    # Committed before the job is queued: the worker may start it at once (review #240 N3).
    try:
        queued = await defer_reload(
            get_job_app(), str(tenant_id), str(connection_id), None, MAPPING_CHANGE
        )
    except Exception:
        async with maker() as session, session.begin():
            await scope(session, tenant_id=tenant_id)
            await not_queued(session, run_id)
        raise
    if not queued:
        async with maker() as session, session.begin():
            await scope(session, tenant_id=tenant_id)
            await drop_queued(session, run_id)
    return queued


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
    """``run_reload``, raising what stopped the run (the database, a cancellation)."""
    result = await run_reload(tenant_id, connection_id, period, reason=reason, today=today)
    if result.stopped is not None:
        raise result.stopped
    return result


def _ours(exc: Exception) -> str:
    """A month our own code could not read or store, as the run records it: ``internal`` and
    the error's type (``error_summary``), never its message."""
    return f"{service.INTERNAL}: {error_summary(exc)}"


async def run_reload(
    tenant_id: uuid.UUID,
    connection_id: uuid.UUID,
    period: date | None = None,
    *,
    reason: Reason = REQUESTED,
    today: date | None = None,
) -> ReloadResult:
    """Load the latest export version of ``period`` (every period in the bucket when
    ``None``) again. Each period is stored in its own transaction. What stopped the run comes
    back in ``stopped`` (module docstring).

    ``reason`` ``mapping_change`` (the poll's automatic reload, ``period`` None): the
    ``stale_periods`` instead, read when the run starts (an ingest that ran first may have
    loaded some under the new mapping already), and nothing when the switch is off.

    A month whose manifest could not be read is ``failed`` with the error code; only one that
    is gone (``service.is_absent``) is ``not_in_bucket`` (review #240 S1)."""
    maker = get_sessionmaker()
    switched_off = reason == MAPPING_CHANGE and not get_settings().mapping_reload_enabled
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
            if reason == MAPPING_CHANGE and not switched_off
            else None
        )
        months = None if stale is None else sorted(stale)
        # Nothing to read: the months that wait for their next try, if any (review #240 N9).
        held = await held_periods(session, connection_id, today) if months == [] else []
        run_id = await _start_run(session, tenant_id, connection_id, period, reason, months)
    result = ReloadResult(
        "succeeded", period=period, reason=reason, mapping=MAPPING_VERSION, stale=months
    )
    if switched_off:
        # Queued before the switch went off: nothing is read, and it counts as no try.
        result.status, result.code = "skipped", SWITCHED_OFF
        await _finish_run(maker, tenant_id, run_id, result)
        return result
    # The automatic reload reads CUR buckets only (other clouds keep their own mapping).
    other_cloud = stale is not None and conn.provider != "aws"
    if conn.status not in service.INGESTABLE or not conn.cur_bucket or other_cloud:
        result.status = "skipped"
        await _finish_run(maker, tenant_id, run_id, result)
        return result
    if stale is not None and not stale:
        # Nothing to reload now: recorded with no period, so it does not hold the hourly limit
        # and is no try. Either nothing is left, or the months left wait for their next try.
        result.held = held
        await _finish_run(maker, tenant_id, run_id, result)
        return result

    try:
        source = await run_in_threadpool(service._source_factory, conn, tenant_id)
        manifests, unreadable = await run_in_threadpool(service.discover, source, conn)
    except service.LOAD_ERRORS as exc:
        result.status = "failed"
        result.errors.append(service._error_code(exc))
        await _finish_run(maker, tenant_id, run_id, result)
        return result

    in_bucket = {m.billing_period for m in manifests}
    # A manifest S3 did not give (SlowDown, InternalError, AccessDenied, a bad file) is a
    # failure of this read, tried again like a data file; only a gone one is not in the bucket.
    unread = {
        p: service._error_code(exc) if isinstance(exc, service.LOAD_ERRORS) else _ours(exc)
        for p, (_, exc) in unreadable.items()
        if not service.is_absent(exc)
    }
    if period is not None:
        manifests = [m for m in manifests if m.billing_period == period]
        wanted = {period}
    elif stale is not None:
        manifests = [m for m in manifests if m.billing_period in stale]
        wanted = set(stale)
    else:
        # Every month: those loaded before (a gone one is "not in the bucket") and those the
        # bucket lists.
        wanted = {p for p, _ in loaded_before} | set(unread)
    unread = {p: code for p, code in unread.items() if p in wanted}
    missing = wanted - in_bucket - set(unread)
    result.periods.extend(
        PeriodResult(p, "failed", None, f"Could not read the export's manifest ({code})")
        for p, code in unread.items()
    )
    settings = get_settings()
    norm_base = (
        Path(settings.normalised_dir) / f"tenant={tenant_id}" if settings.normalised_dir else None
    )
    # An automatic run: the months begun so far (those whose manifest it could not read too).
    attempted = sorted(unread)
    try:
        for manifest in sorted(manifests, key=lambda m: m.billing_period):
            p, version = manifest.billing_period, manifest.export_version
            if stale is not None:
                attempted.append(p)
                await _attempted(maker, tenant_id, run_id, attempted)
            try:
                loaded = await run_in_threadpool(
                    load_export, source, manifest, norm_base, conn.provider
                )
            except service.STOPS_A_LOAD:
                raise
            except service.LOAD_ERRORS as exc:
                result.periods.append(PeriodResult(p, "failed", version, service._error_code(exc)))
                continue
            except Exception as exc:  # our own code on this month's bill
                result.periods.append(PeriodResult(p, "failed", version, _ours(exc)))
                continue
            try:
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
            except Exception as exc:
                if service.stops_a_store(exc):
                    raise
                # Our own code storing it, or a database error its own values caused: rolled
                # back with its transaction (the month is its own), and failed.
                result.periods.append(PeriodResult(p, "failed", version, _ours(exc)))
                continue
            if loaded.ok:
                result.periods.append(PeriodResult(p, "reloaded", version))
                result.records += loaded.row_count
            else:
                failed = sorted(c.id for c in loaded.checks if c.status == "error")
                result.periods.append(
                    PeriodResult(p, "failed", version, "Failed the checks: " + ", ".join(failed))
                )
    except (Exception, asyncio.CancelledError) as exc:
        # The database or a cancellation (the job's deadline) stopped the run.
        # Its row is left as a run cut off leaves it (``attempted``: a try of the months begun),
        # and the months reloaded before it are handed back with it, for their follow-ups.
        result.stopped = exc
        return result
    result.periods.extend(PeriodResult(p, "not_in_bucket") for p in sorted(missing))
    result.periods.sort(key=lambda r: r.period)
    result.status = _status(result, period)
    try:
        await _finish_run(maker, tenant_id, run_id, result)
    except (Exception, asyncio.CancelledError) as exc:
        # The months are reloaded: the run stops here, and the job still queues their
        # follow-ups (review #277 S2; ``cur.reload`` has no retry, and a second reload finds
        # them unchanged). The row is left as a run cut off leaves it.
        result.stopped = exc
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
    await alert_budgets(tenant_id, today)
    await detect_and_alert(tenant_id, today)
    from cloudoptics.costmap.jobs import cost_after_reload_inline

    await cost_after_reload_inline(tenant_id, connection_id)
    await run_analysis(tenant_id)
