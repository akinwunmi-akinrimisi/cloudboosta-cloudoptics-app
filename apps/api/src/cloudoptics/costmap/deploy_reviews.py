"""Reviews, build requests and the customer pack for one report (plan Task 25, migration 0071).

After the report job saves a plan, in the same scoped transaction:

1. **Reviews (S47 as amended, review I4).** Each recommended option that needs review gets a
   ``pending`` ``map_review`` row unless a live row (pending or approved) of the same workload,
   option and variant has the same ``decision_key`` and ``plan.needs_regate`` is false for it;
   then the live row stands (an approval survives daily profile and weekly price refreshes).
   Otherwise the live rows of that option are ``superseded`` (``superseded_reason = changed``)
   and a new ``pending`` row records the saving under review. A live row whose option no
   longer needs review in this plan (gone, as when an Auto Scaling group is recreated under a
   new workload id, or no longer recommended) is ``superseded`` as ``withdrawn``, pending or
   approved (#185 review I3): it no longer pins its report through retention, and the option
   is reviewed again if it comes back. Approving is Task 27's.
2. **Build requests.** An open or contacted ``map_build_request`` whose item is withdrawn (no
   longer in the plan, or no longer recommended or listed) or whose ``decision_key`` changed
   gets ``changed_at`` (once), so the team sees the advice it asked about moved; with no
   workload context at all every open request's item is withdrawn.
3. **The customer pack (review I5).** ``report/pack.build_pack`` with ``visible`` true for every
   option when review is off, else only for an option whose review is approved under its
   current key. Stored on ``map_report.pack``; the staff pack is built on the review screen.

SQL is module-level (semgrep: never an f-string in ``text()``); the arrays are bare
parameters (PG 16.16 plans a leaky function of a parameter as a filter under FORCE RLS).
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import text

from cloudoptics.costmap.deploy.plan import (
    Plan,
    ReviewRow,
    decision_key,
    needs_regate,
)
from cloudoptics.costmap.report.labels import make_labels
from cloudoptics.costmap.report.pack import Pack, build_pack, pack_json, plan_item_id

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from cloudoptics.costmap.deploy.replatform import OptionEval
    from cloudoptics.costmap.deploy.tune import MoveEval
    from cloudoptics.costmap.deploy.types import Answers, DeployContext
    from cloudoptics.costmap.deploy.workloads import Workload
    from cloudoptics.costmap.model import MapNodeRecord

__all__ = [
    "Synced",
    "item_id",
    "item_keys",
    "sync_report",
]

LIVE_REVIEWS = text(
    "SELECT id, workload_id, option_id, variant, decision_key, approved_saving_p50, "
    "approved_saving_p10, status FROM map_review WHERE group_id = :g "
    "AND status IN ('pending', 'approved') ORDER BY created_at, id"
)
SUPERSEDE_REVIEW = text(
    "UPDATE map_review SET status = 'superseded', superseded_reason = :why WHERE id = :id "
    "AND status IN ('pending', 'approved')"
)
INSERT_REVIEW = text(
    "INSERT INTO map_review (id, tenant_id, group_id, report_id, workload_id, option_id, "
    "variant, decision_key, facts_hash, approved_saving_p50, approved_saving_p10, status, "
    "created_at) VALUES (:id, :t, :g, :r, :w, :option, :variant, :key, :hash, :p50, :p10, "
    "'pending', :at)"
)
OPEN_REQUESTS = text(
    "SELECT id, workload_id, item_id, kind, decision_key FROM map_build_request "
    "WHERE group_id = :g AND status <> 'closed' AND changed_at IS NULL ORDER BY id"
)
MARK_REQUEST = text(
    "UPDATE map_build_request SET changed_at = :at WHERE id = :id AND changed_at IS NULL"
)
NARRATIVE_NAMES = text("SELECT narrative_real_names FROM tenant WHERE id = :t")
SET_PACK = text("UPDATE map_report SET pack = CAST(:pack AS jsonb) WHERE id = :id")

#: An item a build request can stay on: still advised.
STILL_ADVISED = frozenset({"recommended", "listed"})


@dataclass(frozen=True)
class Synced:
    created: int
    superseded: int
    kept: int
    requests_changed: int
    pack: Pack
    #: Live reviews closed because their option left the plan or no longer needs review.
    withdrawn: int = 0


#: A build request's and a pack item's ``item_id`` (``report.pack.plan_item_id``).
item_id = plan_item_id


def item_keys(
    plan: Plan, answers: Answers | None, versions: Mapping[str, str]
) -> dict[tuple[str, str], tuple[str, bytes | None]]:
    """(workload, item id) to (status, decision key) of every plan item; no key without the
    application's answers."""

    def key(e: OptionEval | MoveEval) -> bytes | None:
        return None if answers is None else decision_key(e, answers, versions)

    out: dict[tuple[str, str], tuple[str, bytes | None]] = {}
    for wp in plan.workloads:
        for m in wp.tune:
            out[(m.workload_id, item_id(m))] = (m.status, key(m))
        for e in wp.options:
            out.setdefault((e.workload_id, item_id(e)), (e.status, key(e)))
    return out


def _versions(plan: Plan) -> dict[str, str]:
    return {k: str(plan.method[k]) for k in ("options", "vetoes", "moves") if k in plan.method}


async def sync_report(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    group_id: uuid.UUID,
    report_id: uuid.UUID,
    facts_hash: bytes,
    plan: Plan,
    contexts: Sequence[DeployContext],
    workloads: Sequence[Workload],
    nodes: Mapping[str, MapNodeRecord],
    review_on: bool,
    at: datetime,
) -> Synced:
    """Steps 1 to 3 of the module docstring, inside the caller's scoped transaction."""
    answers = contexts[0].answers if contexts else None
    versions = _versions(plan)
    live: dict[tuple[str, str, str], list[tuple[uuid.UUID, ReviewRow, str]]] = {}
    for r in await db.execute(LIVE_REVIEWS, {"g": group_id}):
        row = ReviewRow(bytes(r.decision_key), r.approved_saving_p50, r.approved_saving_p10)
        live.setdefault((r.workload_id, r.option_id, r.variant), []).append((r.id, row, r.status))
    created = superseded = kept = withdrawn = 0
    approved: set[tuple[str, str, str, bytes]] = set()
    wanted: set[tuple[str, str, str]] = set()
    for wp in plan.workloads:
        for e in wp.options:
            if answers is None or not e.review_needed:
                continue
            wanted.add((e.workload_id, e.option_id, e.variant))
            key = decision_key(e, answers, versions)
            rows = live.get((e.workload_id, e.option_id, e.variant), [])
            holds = [
                (rid, row, status) for rid, row, status in rows if not needs_regate(row, e, key)
            ]
            if holds:
                kept += 1
                if any(status == "approved" for _, _, status in holds):
                    approved.add((e.workload_id, e.option_id, e.variant, key))
                continue
            for rid, _, _ in rows:
                await db.execute(SUPERSEDE_REVIEW, {"id": rid, "why": "changed"})
                superseded += 1
            saving = e.saving
            await db.execute(
                INSERT_REVIEW,
                {
                    "id": uuid.uuid4(),
                    "t": tenant_id,
                    "g": group_id,
                    "r": report_id,
                    "w": e.workload_id,
                    "option": e.option_id,
                    "variant": e.variant,
                    "key": key,
                    "hash": facts_hash,
                    "p50": None if saving is None else saving.p50,
                    "p10": None if saving is None else saving.p10,
                    "at": at,
                },
            )
            live[(e.workload_id, e.option_id, e.variant)] = []
            created += 1
    # The option left the plan or needs no review now: its live rows close (#185 review I3).
    for k, rows in sorted(live.items()):
        if k in wanted:
            continue
        for rid, _, _ in rows:
            await db.execute(SUPERSEDE_REVIEW, {"id": rid, "why": "withdrawn"})
            withdrawn += 1
    changed = 0
    current = item_keys(plan, answers, versions)
    for r in await db.execute(OPEN_REQUESTS, {"g": group_id}):
        now = current.get((r.workload_id, r.item_id))
        moved = now is None or now[0] not in STILL_ADVISED
        if not moved and now is not None and r.decision_key is not None and now[1] is not None:
            moved = bytes(r.decision_key) != now[1]
        if moved:
            await db.execute(MARK_REQUEST, {"id": r.id, "at": at})
            changed += 1

    def visible(e: OptionEval) -> bool:
        if not review_on or answers is None:
            return True
        key = decision_key(e, answers, versions)
        return (e.workload_id, e.option_id, e.variant, key) in approved

    real_names = bool((await db.execute(NARRATIVE_NAMES, {"t": tenant_id})).scalar())
    labels = make_labels(
        [w for w in workloads if w.workload_id in {c.workload.workload_id for c in contexts}],
        nodes,
    )
    pack = build_pack(plan, contexts, labels, real_names=real_names, visible=visible)
    await db.execute(SET_PACK, {"id": report_id, "pack": pack_json(pack)})
    return Synced(created, superseded, kept, changed, pack, withdrawn)
