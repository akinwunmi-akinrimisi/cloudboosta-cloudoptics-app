"""The daily drift check job (ADR-024 §7 as amended by PR 11's fix round 1, §10, X8; plan
Task 37, S5b.9).

``costmap.drift(connection)`` runs once a day, 20 minutes after the connection's profile slot
(``jobs.drift_at``): the profile job has then appended tier D (the last 48 hours of every
tier-H query) and written today's profiles, whose hourly features are recomputed on the rolling
28 days (tier F keeps its weekly value). The drift job makes no AWS call: it reads what the
profile job stored. It shares the profile's run lock, so it waits while a profile of the same
connection runs, but as a ``mutex`` job it holds nothing while it waits for its time.

0. **Really gone** (25b's rule, ``drift.gone``): after the connection's lock, rows whose
   option left the catalogue, whose workload is in none of the connection's latest ready plans,
   or whose workload's plan no longer holds the option, go, so a returning id can't inherit old
   state. Nothing else is ever deleted: a day the gate fails, or an item that drops out of the
   top three, keeps its state. A row whose item those plans still hold but no longer advise
   (blocked, couldn't price or check: ``drift.not_advised``) loses ``shown``, its run and its
   margin window, so when it is advised again it has to cross before it is recommended (N5); a
   withdrawal stays.

For each confirmed application with a ready report:

1. The items to follow per workload: the latest ready report's first three re-platform options
   (``drift.TOP_ALTERNATIVES``; recommended first, then by P50 saving, then option and variant:
   ``rank.order``'s order), any option waiting for its saving to hold
   (``rank.SAVING_NOT_STEADY``), and any recommendation the check withdrew, so it can be
   reinstated.
2. The contexts exactly as a report builds them now (``deploy_jobs._assemble``) and, in a
   thread, ``drift.app_readings``: the margin of each item against the report's own basis, the
   T-present with every tune move the planner keeps today (N = 2,000, stable seeds). No reading
   (fail closed) when the gate didn't pass (S43), or for a workload with no new tier-D data
   since its last step: the end of its profile's ``window_h`` must be within ``MAX_GAP_DAYS``
   and, per item, after the ``data_end`` of its last step (only those items are read).
3. In one scoped transaction, after the connection's lock (``build.lock_connection``, the order
   builds, regroups and the report job use): each item with a reading steps its state
   (``drift.step``), with ``shown`` true when the latest ready report recommends it (sticky in
   the state) and ``others`` the days the workload's other rows were last stepped, read once
   before the day's steps (a run restart keeps the margin window only across a gap the
   workload shared). The upsert is guarded on ``updated_at`` and ``data_end``, so a second run
   the same day, or on the same data, changes nothing (idempotent).
4. After the commit: a report is queued (``defer_once``) for each application with an item
   newly ``crossed`` or newly withdrawn; the report applies the state at its boundary
   (``rank.Boundary``) and a withdrawal through the review and build-request rules
   (``deploy_reviews.sync_report``).

The job stops itself at ``DRIFT_TIMEOUT_S`` (S50): workloads not reached have no reading.
Logs carry ids, counts and exception types only (public CI logs).
"""

from __future__ import annotations

import asyncio
import time as monotonic
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from typing import Any

import structlog
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from cloudoptics.costmap import build
from cloudoptics.costmap.deploy.drift import (
    MAX_GAP_DAYS,
    WITHDRAW_DAYS,
    DriftState,
    Reading,
    app_readings,
    followed,
    gone,
    item_of,
    not_advised,
    split_item,
    step,
)
from cloudoptics.costmap.deploy_jobs import (
    GROUP_ROW,
    ReportNotReadyError,
    _assemble,
    _defer_report,
)
from cloudoptics.costmap.options.catalogue import load_catalogue
from cloudoptics.inventory.scanner import USABLE
from cloudoptics.platform.db import get_sessionmaker, scope
from cloudoptics.platform.settings import get_settings

__all__ = [
    "DRIFT_TIMEOUT_S",
    "DriftRun",
    "drift_run",
    "utc",
]

log = structlog.get_logger(__name__)

_NEVER = datetime.min.replace(tzinfo=UTC)

#: S50: the job's own limit; the worker's deadline (``TASK_TIMEOUTS``) is above it.
DRIFT_TIMEOUT_S = 240

DRIFT_CONNECTION = text(
    "SELECT status, provider = 'aws' AND map_access = 'on' AS mapped, cw_accepted_at "
    "FROM cloud_connection WHERE id = :c"
)
DRIFT_GROUPS = text(
    "SELECT id FROM map_group WHERE connection_id = :c AND status = 'confirmed' ORDER BY id"
)
# The latest ready report's plan: its re-platform options per workload, in ``rank.order``'s
# order (``map_option_eval`` also holds the present rows, so the plan is read instead).
LATEST_PLAN = text(
    "SELECT id, plan FROM map_report WHERE group_id = :g AND status = 'ready' "
    "ORDER BY created_at DESC, id DESC LIMIT 1"
)
# Every confirmed application's latest ready plan on the connection (step 0).
CONNECTION_PLANS = text(
    "SELECT DISTINCT ON (r.group_id) r.group_id, r.plan FROM map_report r "
    "JOIN map_group g ON g.id = r.group_id "
    "WHERE g.connection_id = :c AND g.status = 'confirmed' AND r.status = 'ready' "
    "ORDER BY r.group_id, r.created_at DESC, r.id DESC"
)
CONNECTION_ROWS = text(
    "SELECT workload_id, option_id FROM map_drift_state WHERE connection_id = :c "
    "ORDER BY workload_id, option_id"
)
DROP_ROW = text(
    "DELETE FROM map_drift_state WHERE connection_id = :c AND workload_id = :w "
    "AND option_id = :item"
)
# N5: an item no longer advised loses ``shown`` and its run (its margin window too); a
# withdrawal is kept.
RESET_ROW = text(
    "UPDATE map_drift_state SET state = 'clear', days_in_state = 0, shown = false, "
    "margins = '{}', since = :today, withdraw_days = CASE WHEN withdraw_days >= :withdrawn "
    "THEN withdraw_days ELSE 0 END "
    "WHERE connection_id = :c AND workload_id = :w AND option_id = :item "
    "AND (state <> 'clear' OR shown)"
)
DRIFT_ROWS = text(
    "SELECT workload_id, option_id, state, days_in_state, last_margin, since, shown, "
    "withdraw_days, updated_at, data_end, margins FROM map_drift_state "
    "WHERE connection_id = :c AND workload_id = ANY(:w) ORDER BY workload_id, option_id"
)
UPSERT_DRIFT = text(
    "INSERT INTO map_drift_state (tenant_id, connection_id, workload_id, option_id, state, "
    "days_in_state, last_margin, since, shown, withdraw_days, updated_at, data_end, margins) "
    "VALUES (:t, :c, :w, :item, :state, :days, :margin, :since, :shown, :withdraw, :at, "
    ":data_end, CAST(:margins AS numeric(8, 5)[])) "
    "ON CONFLICT (tenant_id, connection_id, workload_id, option_id) DO UPDATE SET "
    "state = EXCLUDED.state, days_in_state = EXCLUDED.days_in_state, "
    "last_margin = EXCLUDED.last_margin, since = EXCLUDED.since, shown = EXCLUDED.shown, "
    "withdraw_days = EXCLUDED.withdraw_days, updated_at = EXCLUDED.updated_at, "
    "data_end = EXCLUDED.data_end, margins = EXCLUDED.margins "
    "WHERE map_drift_state.updated_at < :day_start "
    "AND map_drift_state.data_end < EXCLUDED.data_end"
)


@dataclass
class DriftRun:
    """What one run did, for the log and the tests."""

    status: str = "done"
    groups: int = 0
    readings: int = 0
    stepped: int = 0
    swept: int = 0
    #: Rows whose item is no longer advised, reset (N5).
    reset: int = 0
    #: Workloads whose numbers couldn't be worked out, and their exceptions' type names (N6).
    unreadable: int = 0
    unreadable_errors: set[str] = field(default_factory=set)
    crossed: list[tuple[str, str]] = field(default_factory=list)
    withdrawn: list[tuple[str, str]] = field(default_factory=list)
    reports: list[uuid.UUID] = field(default_factory=list)
    timed_out: bool = False


@dataclass(frozen=True)
class _Targets:
    report_id: uuid.UUID
    #: Workload -> the (option, variant) pairs followed.
    pairs: dict[str, list[tuple[str, str]]]
    #: Workload -> the recommended items of the latest report.
    recommended: dict[str, set[str]]
    #: (workload, item) -> the ``data_end`` of its last step.
    data_end: dict[tuple[str, str], datetime] = field(default_factory=dict)

    def new_data(self, ends: Mapping[str, datetime]) -> dict[str, list[tuple[str, str]]]:
        """The followed pairs with new tier-D data since their last step (S5)."""
        out: dict[str, list[tuple[str, str]]] = {}
        for wid, pairs in self.pairs.items():
            end = ends.get(wid)
            if end is None:
                continue
            fresh = [p for p in pairs if end > self.data_end.get((wid, item_of(*p)), _NEVER)]
            if fresh:
                out[wid] = fresh
        return out


def utc(at: datetime) -> datetime:
    """``at`` in UTC; a naive time is read as UTC (N1: the day boundaries are UTC days)."""
    return at.replace(tzinfo=UTC) if at.tzinfo is None else at.astimezone(UTC)


def _state(r: Any) -> DriftState:
    return DriftState(
        state=r.state,
        days_in_state=int(r.days_in_state),
        last_margin=Decimal(str(r.last_margin)),
        since=r.since,
        shown=bool(r.shown),
        withdraw_days=int(r.withdraw_days),
        updated=utc(r.updated_at).date(),
        margins=tuple(Decimal(str(m)) for m in r.margins),
    )


async def _sweep(db: AsyncSession, connection_id: uuid.UUID, today: date, run: DriftRun) -> None:
    """Step 0 of the module docstring, inside the caller's locked, scoped transaction."""
    plans = [r.plan or {} for r in await db.execute(CONNECTION_PLANS, {"c": connection_id})]
    rows = [
        (r.workload_id, r.option_id)
        for r in await db.execute(CONNECTION_ROWS, {"c": connection_id})
    ]
    out = gone(plans, rows, load_catalogue().options)
    for wid, item in out:
        await db.execute(DROP_ROW, {"c": connection_id, "w": wid, "item": item})
    run.swept = len(out)
    for wid, item in not_advised(plans, rows):
        done = await db.execute(
            RESET_ROW,
            {
                "c": connection_id,
                "w": wid,
                "item": item,
                "today": today,
                "withdrawn": WITHDRAW_DAYS,
            },
        )
        run.reset += done.rowcount  # type: ignore[attr-defined]


async def _targets(
    db: AsyncSession, group_id: uuid.UUID, connection_id: uuid.UUID
) -> _Targets | None:
    report = (await db.execute(LATEST_PLAN, {"g": group_id})).first()
    if report is None or not report.plan:
        return None
    got = followed(report.plan)
    pairs, recommended = got.pairs, got.recommended
    # A withdrawn recommendation is followed while the report still has it, to reinstate it.
    rows = await db.execute(DRIFT_ROWS, {"c": connection_id, "w": sorted(got.advised)})
    data_end: dict[tuple[str, str], datetime] = {}
    for r in rows:
        data_end[(r.workload_id, r.option_id)] = utc(r.data_end)
        pair = split_item(r.option_id)
        mine = pairs.setdefault(r.workload_id, [])
        advised = got.advised.get(r.workload_id, set())
        if r.withdraw_days >= WITHDRAW_DAYS and pair in advised and pair not in mine:
            mine.append(pair)
    return _Targets(report.id, pairs, recommended, data_end)


def _data_ends(profiles: Mapping[str, Any], now: datetime) -> dict[str, datetime]:
    """The workloads with recent tier-D data (step 2): the end of their latest profile's
    ``window_h``, when it is within ``MAX_GAP_DAYS`` of ``now``."""
    out: dict[str, datetime] = {}
    for wid, p in profiles.items():
        end = getattr(p, "he", None)
        if end is not None and utc(end) > now - timedelta(days=MAX_GAP_DAYS):
            out[wid] = utc(end)
    return out


async def _write(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    connection_id: uuid.UUID,
    targets: _Targets,
    got: Mapping[str, Sequence[Reading]],
    ends: Mapping[str, datetime],
    now: datetime,
    run: DriftRun,
) -> bool:
    """Step 3 of the module docstring; True when the application needs a report."""
    today = now.date()
    day_start = datetime.combine(today, time(0), UTC)
    prev = {
        (r.workload_id, r.option_id): r
        for r in await db.execute(DRIFT_ROWS, {"c": connection_id, "w": sorted(got)})
    }
    # Each workload's rows and their last step days, as they were before today's steps.
    last: dict[str, dict[str, date]] = {}
    for (row_wid, row_item), r in prev.items():
        last.setdefault(row_wid, {})[row_item] = utc(r.updated_at).date()
    queue = False
    for wid, found in sorted(got.items()):
        end = ends[wid]
        for reading in found:
            row = prev.get((wid, reading.item_id))
            if row is not None and (utc(row.updated_at) >= day_start or utc(row.data_end) >= end):
                continue  # stepped today, or no new data since: a second run changes nothing
            before = None if row is None else _state(row)
            shown = reading.item_id in targets.recommended.get(wid, set())
            others = [d for item, d in last.get(wid, {}).items() if item != reading.item_id]
            after = step(
                before,
                reading.margin,
                reading.p10_saving_positive,
                today,
                shown=shown,
                others=others,
            )
            await db.execute(
                UPSERT_DRIFT,
                {
                    "t": tenant_id,
                    "c": connection_id,
                    "w": wid,
                    "item": reading.item_id,
                    "state": after.state,
                    "days": after.days_in_state,
                    "margin": after.last_margin,
                    "since": after.since,
                    "shown": after.shown,
                    "withdraw": after.withdraw_days,
                    "at": now,
                    "data_end": end,
                    "margins": list(after.margins),
                    "day_start": day_start,
                },
            )
            run.stepped += 1
            if after.state == "crossed" and (before is None or before.state != "crossed"):
                run.crossed.append((wid, reading.item_id))
                queue = True
            if after.withdrawn and (before is None or not before.withdrawn):
                run.withdrawn.append((wid, reading.item_id))
                queue = True
    return queue


async def _one_group(
    db: AsyncSession,
    tenant_id: uuid.UUID,
    connection_id: uuid.UUID,
    group_id: uuid.UUID,
    *,
    now: datetime,
    stop_at: float,
    run: DriftRun,
) -> bool:
    async with db.begin():
        await scope(db, tenant_id=tenant_id)
        targets = await _targets(db, group_id, connection_id)
    if targets is None or not targets.pairs:
        return False
    try:
        read, assembled = await _assemble(db, tenant_id, group_id, now=now)
    except ReportNotReadyError:
        return False
    if assembled.gate.status != "pass":
        return False  # S43: no number is advice today; the states stay as they are
    ends = _data_ends(read.profiles, now)
    pairs = targets.new_data(ends)
    if not pairs:
        return False
    errors: dict[str, str] = {}
    got, timed_out = await asyncio.to_thread(
        app_readings,
        assembled.contexts,
        assembled.gate,
        pairs,
        running=read.running,
        stop_at=stop_at,
        errors=errors,
    )
    run.unreadable += len(errors)
    run.unreadable_errors.update(errors.values())
    run.timed_out = run.timed_out or timed_out
    run.readings += sum(len(v) for v in got.values())
    if not any(got.values()):
        return False
    async with db.begin():
        await scope(db, tenant_id=tenant_id)
        await build.lock_connection(db, connection_id)
        # A regroup that held the lock may have removed the application meanwhile.
        if (await db.execute(GROUP_ROW, {"g": group_id})).first() is None:
            return False
        return await _write(
            db,
            tenant_id=tenant_id,
            connection_id=connection_id,
            targets=targets,
            got=got,
            ends=ends,
            now=now,
            run=run,
        )


async def drift_run(
    tenant_id: uuid.UUID,
    connection_id: uuid.UUID,
    *,
    now: datetime | None = None,
    timeout_s: float = DRIFT_TIMEOUT_S,
) -> DriftRun:
    """One connection's daily drift check (module docstring): ``skipped`` when deployment
    advice is off for the workspace or the profile job doesn't run for the connection."""
    run = DriftRun()
    if not get_settings().deploy_enabled(tenant_id):
        run.status = "skipped"
        return run
    at = utc(now or datetime.now(UTC))
    stop_at = monotonic.monotonic() + timeout_s
    async with get_sessionmaker()() as db:
        async with db.begin():
            await scope(db, tenant_id=tenant_id)
            conn = (await db.execute(DRIFT_CONNECTION, {"c": connection_id})).first()
            groups = [r.id for r in await db.execute(DRIFT_GROUPS, {"c": connection_id})]
        if (
            conn is None
            or conn.status not in USABLE
            or not conn.mapped
            or conn.cw_accepted_at is None
        ):
            run.status = "skipped"
            return run
        async with db.begin():
            await scope(db, tenant_id=tenant_id)
            await build.lock_connection(db, connection_id)
            await _sweep(db, connection_id, at.date(), run)
        for group_id in groups:
            if monotonic.monotonic() >= stop_at:
                run.timed_out = True
                break
            run.groups += 1
            try:
                queue = await _one_group(
                    db, tenant_id, connection_id, group_id, now=at, stop_at=stop_at, run=run
                )
            except Exception as exc:
                # The type and ids only: a message can carry app output (public CI logs).
                if db.in_transaction():
                    await db.rollback()
                log.error(
                    "costmap.drift.failed",
                    connection_id=str(connection_id),
                    group_id=str(group_id),
                    error=type(exc).__name__,
                )
                run.status = "failed"
                continue
            if queue:
                await _defer_report(tenant_id, group_id)
                run.reports.append(group_id)
    log.info(
        "costmap.drift",
        connection_id=str(connection_id),
        status=run.status,
        groups=run.groups,
        readings=run.readings,
        stepped=run.stepped,
        swept=run.swept,
        reset=run.reset,
        unreadable=run.unreadable,
        unreadable_errors=sorted(run.unreadable_errors),
        crossed=len(run.crossed),
        withdrawn=len(run.withdrawn),
        timed_out=run.timed_out,
    )
    return run
