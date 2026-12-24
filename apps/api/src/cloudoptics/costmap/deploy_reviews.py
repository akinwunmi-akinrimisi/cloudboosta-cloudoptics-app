"""Reviews, build requests and the customer pack for one report (plan Task 25, migration 0071).

After the report job saves a plan, in the same scoped transaction:

1. **Reviews (S47 as amended, review I4).** Each recommended option that needs review gets a
   ``pending`` ``map_review`` row unless a live row (pending or approved) of the same workload,
   option and variant has the same ``decision_key`` and ``plan.needs_regate`` is false for it;
   then the live row stands (an approval survives daily profile and weekly price refreshes).
   Otherwise the live rows of that option are ``superseded`` (``superseded_reason = changed``)
   and a new ``pending`` row records the saving under review. A live row whose item is really
   gone is ``superseded`` as ``withdrawn``, pending or approved (#185 review I3): its workload
   is not in the plan (as when an Auto Scaling group is recreated under a new workload id) or
   the workload's options no longer hold its option and variant. It then no longer pins its
   report through retention, and the option is reviewed again if it comes back. An option
   still in the plan but ``listed`` (or blocked) keeps its row live: ``decision_key`` includes
   the status, so the approval takes effect again only under the same key. Approving is Task
   27's. A **rejection** (Task 27) stands under its key the same way: while a rejected row has
   the option's key and ``needs_regate`` is false for it, no new pending row is made (the
   option stays hidden and out of the queue, and reads "Not recommended after Cloudboosta's
   review": step 4 writes ``review = rejected`` and the pack leaves it out); a new key queues
   it again. **It stands whatever the review setting** (#192 follow-up, #204 review): an option
   that needs no review (review off) opens and closes no review row, and nobody re-checks it, so
   the newest *decided* review under its current key decides, whatever the saving does (a moved
   saving doesn't release a rejection, as it would quietly undo a staff decision). Decided is
   rejected or approved, an approval superseded or withdrawn since included, newest by
   ``decided_at`` then id; a pending review, or one superseded before a decision, doesn't
   count. A rejection refuses it; an approval, or no decided review, doesn't.
2. **Build requests.** An open or contacted ``map_build_request`` whose item is gone (no longer
   in the plan, or there but neither recommended nor listed), whose option Cloudboosta's
   rejection now stands on (step 1; #199 review), or whose decision moved gets ``changed_at``
   (once), so the team sees the advice it asked about moved. The decision moved
   when the request's ``decision_key`` matches the item's key neither as recommended nor as
   listed: a listed/recommended flap is not a change, an answer or catalogue change is. With
   no workload context at all every open request's item is gone. ``changed_at`` is never
   cleared when an item comes back: it says the advice moved once, which the team should see.
   **Withdrawn by the drift check** (plan Task 37): an option the daily drift check withdrew
   (``rank.TRAFFIC_CHANGED``, 14 days in a row at or below zero while shown) is a change: the
   request on it is kept and marked. Its review rows stay live, since the option is still in
   the plan, so an approval comes back under the same key when the option is reinstated.

**Paused workloads (#185 fix rounds 2 and 3).** A workload whose plan has a ``reason_key``
(profile outdated, over the profiling limit, not enough history, ...) has no options this run,
which says nothing about whether its items are gone: its reviews are not withdrawn and its
requests are not marked. Every other run is read as it is, whatever its gate or the review
setting: a failed or not-judged gate and review off remove nothing from the plan (options and
non-bill moves become ``listed``, which keeps their rows and requests), so an item missing from
such a plan is really gone; and the recommended bill-based moves (M19, M21-M23) a not-judged
application still has keep their requests checked. Review off makes no new pending row (no
option needs review), but a rejection standing under an option's key still refuses it (step 1).
3. **The customer pack (review I5).** ``report/pack.build_pack`` with ``visible`` true for every
   option when review is off, else only for an option whose review is approved under its
   current key; a recommended option whose rejection stands (step 1) is left out whatever
   ``visible`` says. Stored on ``map_report.pack``; the staff pack is built on the review screen.
4. **Each option row's review (plan Task 27, migration 0074).** The same ``visible`` decision
   is written on the report's ``map_option_eval`` rows, with each option's ``decision_key``, in
   one statement: ``review`` is ``rejected`` for a recommended option whose rejection stands
   under its key (step 1), whatever the review setting; else ``approved`` or ``pending`` for a
   recommended option that needs review; NULL for every other row. The customer routes read
   it, so they hide everything the pack hides, and more at read time (``deploy_views``: the
   gate also covers a report made with review off once review is on again); the staff route
   refuses an approval whose key no longer matches the latest report's row. The label legend
   (label and the id it stands for) is stored on ``map_report.legend`` for the report's own
   rendering; the model never reads it. Each tune move row gets its ``decision_key`` too, in
   one statement (plan Task 28, migration 0077): a build request for a move keeps it, as one
   for an option keeps the option row's (step 2 compares them).

SQL is module-level (semgrep: never an f-string in ``text()``); the arrays are bare
parameters (PG 16.16 plans a leaky function of a parameter as a filter under FORCE RLS).
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from typing import TYPE_CHECKING, Literal

from sqlalchemy import text

from cloudoptics.costmap.deploy.plan import (
    Plan,
    ReviewRow,
    decision_key,
    needs_regate,
)
from cloudoptics.costmap.deploy.rank import TRAFFIC_CHANGED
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
    "option_review",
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
REJECTED_REVIEWS = text(
    "SELECT workload_id, option_id, variant, decision_key, approved_saving_p50, "
    "approved_saving_p10 FROM map_review WHERE group_id = :g AND status = 'rejected'"
)
#: Every decided review (rejected, or approved: an approval superseded or withdrawn since
#: included), oldest decision first; with review off the newest under the key decides (step 1).
DECIDED_REVIEWS = text(
    "SELECT workload_id, option_id, variant, decision_key, status FROM map_review "
    "WHERE group_id = :g AND decided_at IS NOT NULL ORDER BY decided_at, id"
)
NARRATIVE_NAMES = text("SELECT narrative_real_names FROM tenant WHERE id = :t")
SET_PACK = text("UPDATE map_report SET pack = CAST(:pack AS jsonb) WHERE id = :id")
SET_LEGEND = text("UPDATE map_report SET legend = CAST(:legend AS jsonb) WHERE id = :id")
# Every option row of the report at once (#192 review 11): the arrays are bare parameters.
SET_OPTION_REVIEWS = text(
    "UPDATE map_option_eval e SET decision_key = v.key, review = v.review "
    "FROM unnest(CAST(:w AS text[]), CAST(:option AS text[]), CAST(:variant AS text[]), "
    "CAST(:key AS bytea[]), CAST(:review AS text[])) AS v(workload_id, option_id, variant, key, "
    "review) WHERE e.report_id = :r AND e.workload_id = v.workload_id "
    "AND e.option_id = v.option_id AND e.variant = v.variant"
)
SET_MOVE_KEYS = text(
    "UPDATE map_move_eval e SET decision_key = v.key "
    "FROM unnest(CAST(:w AS text[]), CAST(:m AS text[]), CAST(:key AS bytea[])) "
    "AS v(workload_id, move_id, key) "
    "WHERE e.report_id = :r AND e.workload_id = v.workload_id AND e.move_id = v.move_id"
)

#: An item a build request can stay on: still advised. A request's key may match the item's
#: key under either status (a listed/recommended flap is not a change).
STILL_ADVISED: tuple[Literal["recommended", "listed"], ...] = ("recommended", "listed")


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
) -> dict[tuple[str, str], tuple[str, frozenset[bytes] | None]]:
    """(workload, item id) to (status, decision keys) of every plan item: the keys under each
    still-advised status for an advised item, else its own key; no keys without the
    application's answers."""

    def key(e: OptionEval | MoveEval) -> frozenset[bytes] | None:
        if answers is None:
            return None
        if e.status not in STILL_ADVISED:
            return frozenset({decision_key(e, answers, versions)})
        return frozenset(
            decision_key(replace(e, status=s), answers, versions) for s in STILL_ADVISED
        )

    out: dict[tuple[str, str], tuple[str, frozenset[bytes] | None]] = {}
    for wp in plan.workloads:
        for m in wp.tune:
            out[(m.workload_id, item_id(m))] = (m.status, key(m))
        for e in wp.options:
            out.setdefault((e.workload_id, item_id(e)), (e.status, key(e)))
    return out


def option_review(
    e: OptionEval,
    *,
    review_on: bool,
    visible: Callable[[OptionEval], bool],
    rejected: bool = False,
) -> Literal["pending", "approved", "rejected"] | None:
    """A report row's ``review`` (step 4): rejected while a rejection stands under its key
    (step 1), whatever the review setting; else approved or pending for a recommended option
    that needs review, by the pack's own ``visible``; None for every other row."""
    if rejected:
        return "rejected"
    if not review_on or e.status != "recommended" or not e.review_needed:
        return None
    return "approved" if visible(e) else "pending"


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
    """Steps 1 to 4 of the module docstring, inside the caller's scoped transaction."""
    answers = contexts[0].answers if contexts else None
    versions = _versions(plan)
    live: dict[tuple[str, str, str], list[tuple[uuid.UUID, ReviewRow, str]]] = {}
    for r in await db.execute(LIVE_REVIEWS, {"g": group_id}):
        row = ReviewRow(bytes(r.decision_key), r.approved_saving_p50, r.approved_saving_p10)
        live.setdefault((r.workload_id, r.option_id, r.variant), []).append((r.id, row, r.status))
    rejected: dict[tuple[str, str, str], list[ReviewRow]] = {}
    for r in await db.execute(REJECTED_REVIEWS, {"g": group_id}):
        row = ReviewRow(bytes(r.decision_key), r.approved_saving_p50, r.approved_saving_p10)
        rejected.setdefault((r.workload_id, r.option_id, r.variant), []).append(row)
    #: The newest decided review's status under each (workload, option, variant, key).
    decided: dict[tuple[str, str, str, bytes], str] = {}
    for r in await db.execute(DECIDED_REVIEWS, {"g": group_id}):
        decided[(r.workload_id, r.option_id, r.variant, bytes(r.decision_key))] = r.status
    created = superseded = kept = withdrawn = 0
    approved: set[tuple[str, str, str, bytes]] = set()
    #: Recommended options whose rejection stands under their current key (step 1).
    refused_now: set[tuple[str, str, str]] = set()
    wanted: set[tuple[str, str, str]] = set()
    # Paused workloads (module docstring): nothing of theirs is withdrawn or marked.
    paused = {wp.workload_id for wp in plan.workloads if wp.reason_key is not None}
    present = {
        (wp.workload_id, e.option_id, e.variant) for wp in plan.workloads for e in wp.options
    }
    for wp in plan.workloads:
        for e in wp.options:
            if answers is None:
                continue
            key = decision_key(e, answers, versions)
            rows = live.get((e.workload_id, e.option_id, e.variant), [])
            refused = rejected.get((e.workload_id, e.option_id, e.variant), [])
            if not e.review_needed:
                # No review to open or close (review off) and nobody re-checks: the newest
                # decided review under the key decides, whatever the saving does (#204).
                if decided.get((e.workload_id, e.option_id, e.variant, key)) == "rejected":
                    refused_now.add((e.workload_id, e.option_id, e.variant))
                continue
            wanted.add((e.workload_id, e.option_id, e.variant))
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
            live[(e.workload_id, e.option_id, e.variant)] = []
            if any(not needs_regate(row, e, key) for row in refused):
                kept += 1  # rejected under this key: it stays hidden, not queued again
                refused_now.add((e.workload_id, e.option_id, e.variant))
                continue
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
    # The item is really gone: its live rows close (#185 review I3, fix rounds 2 and 3).
    for k, rows in sorted(live.items()):
        if k in wanted or k in present or k[0] in paused:
            continue
        for rid, _, _ in rows:
            await db.execute(SUPERSEDE_REVIEW, {"id": rid, "why": "withdrawn"})
            withdrawn += 1
    changed = 0
    current = item_keys(plan, answers, versions)
    # Options the drift check withdrew (plan Task 37) or Cloudboosta rejected under their current
    # key (step 1): no longer advice.
    traffic = {
        (e.workload_id, item_id(e))
        for wp in plan.workloads
        for e in wp.options
        if e.reason_key == TRAFFIC_CHANGED
    }
    refused_items = {
        (e.workload_id, item_id(e))
        for wp in plan.workloads
        for e in wp.options
        if (e.workload_id, e.option_id, e.variant) in refused_now
    }
    for r in await db.execute(OPEN_REQUESTS, {"g": group_id}):
        if r.workload_id in paused:
            continue
        now = current.get((r.workload_id, r.item_id))
        moved = (
            now is None
            or now[0] not in STILL_ADVISED
            or (r.workload_id, r.item_id) in traffic
            or (r.workload_id, r.item_id) in refused_items
        )
        if not moved and now is not None and r.decision_key is not None and now[1] is not None:
            moved = bytes(r.decision_key) not in now[1]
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

    def stands_rejected(e: OptionEval) -> bool:
        return (e.workload_id, e.option_id, e.variant) in refused_now

    pack = build_pack(
        plan, contexts, labels, real_names=real_names, visible=visible, rejected=stands_rejected
    )
    await db.execute(SET_PACK, {"id": report_id, "pack": pack_json(pack)})
    await db.execute(
        SET_LEGEND, {"id": report_id, "legend": json.dumps([list(p) for p in labels.legend])}
    )
    stored: dict[tuple[str, str, str], tuple[bytes | None, str | None]] = {}
    for wp in plan.workloads:
        for e in wp.options:
            k = (e.workload_id, e.option_id, e.variant)
            if k in stored:  # the row holds the first of the plan's order (``plan_rows``)
                continue
            stored[k] = (
                None if answers is None else decision_key(e, answers, versions),
                option_review(e, review_on=review_on, visible=visible, rejected=stands_rejected(e)),
            )
    if stored:
        keys = sorted(stored)
        await db.execute(
            SET_OPTION_REVIEWS,
            {
                "r": report_id,
                "w": [k[0] for k in keys],
                "option": [k[1] for k in keys],
                "variant": [k[2] for k in keys],
                "key": [stored[k][0] for k in keys],
                "review": [stored[k][1] for k in keys],
            },
        )
    move_keys = {
        (m.workload_id, m.move_id): None if answers is None else decision_key(m, answers, versions)
        for wp in plan.workloads
        for m in wp.tune
    }
    if move_keys:
        ids = sorted(move_keys)
        await db.execute(
            SET_MOVE_KEYS,
            {
                "r": report_id,
                "w": [k[0] for k in ids],
                "m": [k[1] for k in ids],
                "key": [move_keys[k] for k in ids],
            },
        )
    return Synced(created, superseded, kept, changed, pack, withdrawn)
