"""The weekly digest's drift lines (ADR-024 §7 as amended by PR 11's fix round 1, ADR-014; plan
Task 37).

At most one line per application per digest, never an email per event: an application may get
a line when an item of it became ``crossed`` during the digest's week (``since`` in the week).
Visibility is the customer read routes' own (#192, ``item_view``): the latest ready report's
option, its stored review and ``costmap_deploy_review`` as it is now (``deploy_views.is_hidden``),
so a rejected option, or one the gate hides since review was turned on, shows nothing; an item
the report holds no option for is hidden (fail closed).

- The line names the saving that report shows for the crossed item with the largest one, when
  that saving is positive, the item isn't hidden, and the report's gate passed (S43: no number
  is advice otherwise).
- Otherwise, when a crossed item is hidden with its review ``pending``, the line says
  Cloudboosta is checking it, with no number.
- Otherwise there is no line.

The text is ``report.copy``'s (S45). Reads only, inside the digest's tenant-scoped transaction;
bounded by the week's crossings (S14).
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import TYPE_CHECKING

from sqlalchemy import text

from cloudoptics.costmap import deploy_views as views
from cloudoptics.costmap.deploy.drift import followed, split_item

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

__all__ = ["DriftLine", "item_view", "latest_stored", "lines"]

WEEK_CROSSINGS = text(
    "SELECT connection_id, workload_id, option_id FROM map_drift_state "
    "WHERE state = 'crossed' AND since BETWEEN :start AND :end "
    "ORDER BY connection_id, workload_id, option_id"
)
CONFIRMED_GROUPS = text(
    "SELECT id, name FROM map_group WHERE connection_id = ANY(:c) AND status = 'confirmed' "
    "ORDER BY name, id"
)
LATEST_REPORT = text(
    "SELECT id, created_at, plan FROM map_report WHERE group_id = :g AND status = 'ready' "
    "ORDER BY created_at DESC, id DESC LIMIT 1"
)
REPORT_REVIEWS = text(
    "SELECT workload_id, option_id, variant, review FROM map_option_eval WHERE report_id = :r"
)


@dataclass(frozen=True)
class DriftLine:
    """One application's line: its name and the saving a month to name (None: no number)."""

    group_id: uuid.UUID
    application: str
    saving_usd: Decimal | None


async def latest_stored(
    session: AsyncSession, group_id: uuid.UUID, *, review_on: bool
) -> views.Stored | None:
    """The application's latest ready report as the customer read routes read it (its plan and
    its option rows' reviews, 0074), with ``review_on`` as it is now; None without one."""
    report = (await session.execute(LATEST_REPORT, {"g": group_id})).first()
    if report is None:
        return None
    reviews = {
        (r.workload_id, r.option_id, r.variant): r.review
        for r in await session.execute(REPORT_REVIEWS, {"r": report.id})
    }
    return views.Stored(
        report_id=str(report.id),
        created_at=report.created_at,
        plan=dict(report.plan or {}),
        reviews=reviews,
        labels={},
        review_on=review_on,
    )


def item_view(stored: views.Stored | None) -> Callable[[str, str], tuple[bool, bool]]:
    """(hidden, pending) of a drift item (workload, item id): hidden by the customer read
    routes' rule (``deploy_views.is_hidden``); pending when hidden with its review ``pending``
    (being checked by Cloudboosta). With no report, or no option of the report for the item,
    it is hidden and not pending (fail closed)."""

    def view(workload_id: str, item: str) -> tuple[bool, bool]:
        if stored is None:
            return True, False
        option, variant = split_item(item)
        o = views.find_option(stored, workload_id, option, variant)
        if o is None:
            return True, False
        if not views.is_hidden(stored, o):
            return False, False
        key = (workload_id, option, variant)
        return True, stored.reviews.get(key) == "pending"

    return view


async def lines(
    session: AsyncSession, week_start: date, week_end: date, *, review_on: bool
) -> list[DriftLine]:
    """The week's drift lines (module docstring), by application name then id."""
    crossed = (await session.execute(WEEK_CROSSINGS, {"start": week_start, "end": week_end})).all()
    if not crossed:
        return []
    by_workload: dict[str, set[str]] = {}
    for r in crossed:
        by_workload.setdefault(r.workload_id, set()).add(r.option_id)
    connections = sorted({r.connection_id for r in crossed})
    out: list[DriftLine] = []
    for g in (await session.execute(CONFIRMED_GROUPS, {"c": connections})).all():
        stored = await latest_stored(session, g.id, review_on=review_on)
        if stored is None or not stored.plan:
            continue
        plan = stored.plan
        mine = {str(w["workload_id"]) for w in plan.get("workloads", [])}
        items = [(w, i) for w in sorted(mine & set(by_workload)) for i in sorted(by_workload[w])]
        if not items:
            continue
        view = item_view(stored)
        passed = (plan.get("gate") or {}).get("status") == "pass"
        saving_p50 = followed(plan).saving_p50
        best: Decimal | None = None
        pending = False
        for wid, item in items:
            hidden, is_pending = view(wid, item)
            if hidden:
                pending = pending or is_pending
                continue
            saving = saving_p50.get((wid, item))
            if not passed or saving is None or saving <= 0:
                continue
            if best is None or saving > best:
                best = saving
        if best is not None or pending:
            out.append(DriftLine(g.id, str(g.name), best))
    return out
