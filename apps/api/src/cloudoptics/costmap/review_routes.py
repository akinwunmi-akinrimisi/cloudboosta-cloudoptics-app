"""Staff routes for deployment advice (ADR-024 §8; plan Task 38; Task 27 adds the review queue).

**The review queue (plan Task 27; S47, X5, FQ1).** Every route depends on ``deploy_staff``:
``analytics_staff`` (platform-admin allowlist with an MFA session; customers get 403), then the
``app.deploy_review`` scope that 0071's reviewer policies read. Names (workspace, application,
workload) are read in that workspace's own scope, and every read is audited in its log:

- ``GET  /reviews?status=pending``: the reviews in one status, oldest first. A pending row is
  listed only while it can be decided: the application's latest ready report recommends its
  option, needing review, under the review's ``decision_key`` (the decision route's own test).
  Others stay live but unlisted. Names are read once per workspace, in its scope, and each
  workspace listed gets ``costmap.reviews_listed``, written after every read so the audit
  chains' locks are held briefly. A HEAD on any of these reads writes no audit row and carries
  no body length: it shows nothing (``platform/head.py``).
- ``GET  /reviews/{id}``: the option as worked out, every number, the workload's profile, the
  gate, the customer pack's facts and the stored wording. ``costmap.review_viewed`` in the
  workspace's chain and the platform's.
- ``POST /reviews/{id}`` ``{decision, note}`` (a note is required to reject): recorded only while
  the review is pending and the latest ready report recommends the option under the review's
  ``decision_key`` (0074), else 409 and nothing changes. ``costmap.review_decided`` in both
  chains: the workspace's records the decision, the item and what the customer now sees
  ("Reviewed by Cloudboosta" or "Not recommended after Cloudboosta's review"); the staff note
  goes in the platform chain only (#192 review). Approving or rejecting queues the report
  again (``defer_once``), and that report shows the figures or the rejection on every screen
  (``deploy_reviews`` step 4; rejecting too since the #192 follow-up).

**Build requests (plan Task 28; X6, FQ3 = a).** The same staff dependency and the same rules
for names and audit. Staff hear of each new request by a link-only email
(``jobs.build_request_email_after_commit``) and work from these routes:

- ``GET   /build-requests?status=``: oldest first; without ``status``, the open and contacted
  ones. Each row names the workspace, the application, the workload and the item, who asked
  (their sign-in email, read in the workspace's scope) and whether the advice moved since
  (``changed``). Each workspace listed gets ``costmap.build_requests_listed``.
- ``GET   /build-requests/{id}``: one request (the staff link of the email).
  ``costmap.build_request_viewed`` in the workspace's chain and the platform's.
- ``PATCH /build-requests/{id}`` ``{status: contacted | closed}``: open to contacted or closed,
  contacted to closed; anything else 409. ``costmap.build_request_updated`` with before and
  after, in both chains. A closed request stays closed: the team may ask again, as a new one.

``GET /v1/admin/costmap/acceptance``: the acceptance page's figures. Cloudoptics staff only
(platform-admin allowlist) with an MFA session, through the analytics read scope, exactly as the
stage 5a exit gate: a non-staff user gets 403 and staff without MFA the MFA problem. Every row it
reads is read under row-level security: ``map_judge_run`` through 0066's ``analytics_read``
policy, and ``catalogue_price_check``, which holds public Price List results and no workspace
data. While deployment advice is off everywhere (``costmap_deploy``) it answers the S5b 404
``{"detail": "Not available for this workspace."}``, after the staff check.

Counts only: no workspace, connection, account, application or workload is named. Each
connection counts once, by its newest run of each kind in the last 45 days.

- ``judgeA``: (a) summed over every connection's newest ``present`` run (``judges.judge_a_counts``).
- ``roundtrip``: (a2), the newest run of each pair (Task 39 writes them).
- ``backtest``: (b), reported, never a gate.
- ``computeOptimizer``: (c), compared resources (and their workloads), agreements, disagreements
  by reason, checks that couldn't run, accounts skipped as not opted in, and resources not read
  with why (Auto Scaling groups and Lambda functions are not read yet: ``kind_not_read``).
- ``judgeD``: (d) runs in CI (#177); the link to the CI runs on main.
- ``priceChecks``: the failures of the newest weekly catalogue price check (X7).
- ``effortReports``: C1, each move marked done with the team's actual engineer-days, beside our
  estimate (the move catalogue's low, likely and high engineer-days).
"""

from __future__ import annotations

import uuid
from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import JSONResponse
from pydantic import ConfigDict, Field, model_validator
from pydantic.alias_generators import to_camel
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from cloudoptics.analytics.routes import Staff
from cloudoptics.audit import log as audit
from cloudoptics.audit.log import Actor
from cloudoptics.costmap import build
from cloudoptics.costmap import jobs as costmap_jobs
from cloudoptics.costmap.deploy.judges import CO_CHECKS, CO_REASONS, JudgeStatus, judge_a_counts
from cloudoptics.costmap.deploy_routes import not_available
from cloudoptics.costmap.deploy_views import Gate, gate_view, usd_shown
from cloudoptics.costmap.group_routes import short_id
from cloudoptics.costmap.moves.catalogue import load_moves
from cloudoptics.costmap.options.catalogue import load_catalogue
from cloudoptics.costmap.report.copy import (
    BACKTEST_MONTH_REASON,
    BUILD_REQUEST_STATUS,
    REJECTED_LABEL,
    REVIEW_DECIDED,
    REVIEW_NOTE_NEEDED,
    REVIEW_STALE,
    REVIEWED_LABEL,
)
from cloudoptics.identity.deps import CurrentUser, Session
from cloudoptics.platform.api import ApiModel, client_ip
from cloudoptics.platform.db import scope
from cloudoptics.platform.head import is_head
from cloudoptics.platform.settings import get_settings

router = APIRouter(prefix="/v1/admin/costmap", tags=["deploy-staff"])

#: Judge (d) is a CI step (plan Task 24, #177): its result is the CI run on main.
JUDGE_D_CI_URL = (
    "https://github.com/akinwunmi-akinrimisi/cloudboosta-cloudoptics-app/actions/workflows/"
    "ci.yml?query=branch%3Amain"
)

# Each connection's newest run of a kind (all workspaces, through ``analytics_read``), from the
# last ``RECENT_DAYS`` only: a connection no longer judged drops out (#180 review M2).
NEWEST_RUNS = text(
    "SELECT DISTINCT ON (tenant_id, connection_id) results FROM map_judge_run "
    "WHERE kind = :kind AND run_at >= :since "
    "ORDER BY tenant_id, connection_id, run_at DESC, id DESC"
)
#: The judges run monthly; 45 days covers one missed or late run.
RECENT_DAYS = 45
# The newest run of each round-trip pair (Task 39: ``results ->> 'pair'``).
NEWEST_ROUNDTRIPS = text(
    "SELECT DISTINCT ON (results ->> 'pair') run_at, results FROM map_judge_run "
    "WHERE kind = 'roundtrip' AND jsonb_typeof(results) = 'object' "
    "AND results ->> 'pair' IS NOT NULL ORDER BY results ->> 'pair', run_at DESC, id DESC"
)
PRICE_FAILURES = text(
    "SELECT option_id, region, run_at, reason FROM catalogue_price_check "
    "WHERE run_at = (SELECT max(run_at) FROM catalogue_price_check) AND NOT ok "
    "ORDER BY option_id, region"
)


class JudgeACounts(ApiModel):
    confirmed: int
    judged: int
    within: int
    status: JudgeStatus


class RoundTrip(ApiModel):
    pair: str
    move: str | None
    option: str | None
    passed: bool | None
    error_share: str | None
    run_at: datetime


class Backtest(ApiModel):
    reported: int
    not_enough_history: int
    #: Workloads with no month comparable (#180 re-review 5), and why (the first month's
    #: reason, ``copy.BACKTEST_MONTH_REASON``; unknown reasons are dropped from the split).
    not_comparable: int
    not_comparable_by_reason: dict[str, int]
    #: Everything else: not billed, couldn't price, not modelled, not ready, timeout, failed.
    other: int
    months_billed: int
    #: Billed months with a P10-P90 band (#180 review M4): the denominator of the coverage.
    months_banded: int
    months_in_band: int
    #: Mean |error| of the present against the bill over the reported workloads.
    mean_abs_error: str | None
    still_holds: int
    no_longer_holds: int


#: Why a resource Compute Optimizer could speak about was not compared (#180 review M3).
CO_UNREAD = ("no_access", "kind_not_read", "read_failed", "internal_error", "timeout")


class ComputeOptimizer(ApiModel):
    """Counted per resource (each instance of an instance set is one); ``compared_workloads``
    counts the workloads they belong to. Auto Scaling groups and Lambda functions are not read
    yet (ADR-024 §8: the resource role lacks their dependent actions), so they count in
    ``unread`` under ``kind_not_read``, never as compared."""

    compared: int
    compared_workloads: int
    agree: int
    by_reason: dict[str, int]
    #: Disagreements left ``objective`` or ``unexplained`` where a check couldn't run for lack
    #: of facts (``judges.unchecked``: memory, sampling, lookback; #180 review I3).
    not_checkable: dict[str, int]
    skipped_not_opted_in: int
    unread: int
    unread_by_reason: dict[str, int]


class JudgeD(ApiModel):
    ci_url: str


class PriceCheckFailure(ApiModel):
    option_id: str
    region: str
    run_at: datetime
    reason: str


class Estimate(ApiModel):
    low: str
    likely: str
    high: str


class EffortReport(ApiModel):
    move_id: str
    estimate: Estimate | None
    actual_days: str


class Acceptance(ApiModel):
    judge_a: JudgeACounts
    roundtrip: list[RoundTrip]
    backtest: Backtest
    compute_optimizer: ComputeOptimizer
    judge_d: JudgeD
    price_checks: list[PriceCheckFailure]
    effort_reports: list[EffortReport]


def _int(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0


def _dec(value: Any) -> Decimal | None:
    if not isinstance(value, str | int | float) or isinstance(value, bool):
        return None
    try:
        out = Decimal(str(value))
    except InvalidOperation:
        return None
    return out if out.is_finite() else None


def _objects(rows: Any) -> list[Mapping[str, Any]]:
    """The ``results`` that are JSON objects; anything else (a malformed row) is left out."""
    return [r.results for r in rows if isinstance(r.results, Mapping)]


def _backtest(runs: list[Mapping[str, Any]]) -> Backtest:
    counts: dict[str, int] = defaultdict(int)
    by_reason = dict.fromkeys(BACKTEST_MONTH_REASON, 0)
    errors: list[Decimal] = []
    for run in runs:
        workloads = run.get("workloads")
        for w in workloads if isinstance(workloads, list) else []:
            if not isinstance(w, Mapping):
                continue
            status = w.get("status")
            if status == "reported":
                counts["reported"] += 1
                counts["billed"] += _int(w.get("months_billed"))
                counts["in_band"] += _int(w.get("months_in_band"))
                counts["banded"] += _int(w.get("months_banded"))
                if (e := _dec(w.get("present_error"))) is not None:
                    errors.append(abs(e))
                if w.get("still_holds") is True:
                    counts["holds"] += 1
                elif w.get("still_holds") is False:
                    counts["no_longer"] += 1
            elif status == "not_enough_history":
                counts["history"] += 1
            elif status == "not_comparable":
                counts["not_comparable"] += 1
                if (why := w.get("reason_key")) in by_reason:
                    by_reason[why] += 1
            else:
                counts["other"] += 1
    mean = None
    if errors:
        mean = str((sum(errors, Decimal(0)) / len(errors)).quantize(Decimal("0.0001")))
    return Backtest(
        reported=counts["reported"],
        not_enough_history=counts["history"],
        not_comparable=counts["not_comparable"],
        not_comparable_by_reason=by_reason,
        other=counts["other"],
        months_billed=counts["billed"],
        months_banded=counts["banded"],
        months_in_band=counts["in_band"],
        mean_abs_error=mean,
        still_holds=counts["holds"],
        no_longer_holds=counts["no_longer"],
    )


def _compute_optimizer(runs: list[Mapping[str, Any]]) -> ComputeOptimizer:
    by_reason = dict.fromkeys(CO_REASONS, 0)
    not_checkable = dict.fromkeys(CO_CHECKS, 0)
    unread_by = dict.fromkeys(CO_UNREAD, 0)
    compared = workloads = agree = skipped = 0
    for run in runs:
        compared += _int(run.get("compared"))
        workloads += _int(run.get("compared_workloads"))
        agree += _int(run.get("agree"))
        skipped += _int(run.get("skipped_not_opted_in"))
        reasons = run.get("by_reason")
        for key, n in reasons.items() if isinstance(reasons, Mapping) else []:
            if key in by_reason:
                by_reason[key] += _int(n)
        checks = run.get("not_checkable")
        for key, n in checks.items() if isinstance(checks, Mapping) else []:
            if key in not_checkable:
                not_checkable[key] += _int(n)
        unread = run.get("unread_by_reason")
        for key, n in unread.items() if isinstance(unread, Mapping) else []:
            if key in unread_by:
                unread_by[key] += _int(n)
    return ComputeOptimizer(
        compared=compared,
        compared_workloads=workloads,
        agree=agree,
        by_reason=by_reason,
        not_checkable=not_checkable,
        skipped_not_opted_in=skipped,
        unread=sum(unread_by.values()),
        unread_by_reason=unread_by,
    )


def _effort(runs: list[Mapping[str, Any]]) -> list[EffortReport]:
    out: list[EffortReport] = []
    for run in runs:
        rows = run.get("effort")
        for e in rows if isinstance(rows, list) else []:
            if not isinstance(e, Mapping) or not isinstance(e.get("move_id"), str):
                continue
            actual = _dec(e.get("actual_days"))
            if actual is None:
                continue
            raw = e.get("estimate")
            estimate = None
            if isinstance(raw, list) and len(raw) == 3 and all(_dec(x) is not None for x in raw):
                estimate = Estimate(low=str(raw[0]), likely=str(raw[1]), high=str(raw[2]))
            out.append(
                EffortReport(
                    move_id=e["move_id"][:16],
                    estimate=estimate,
                    actual_days=str(actual.quantize(Decimal("0.01"))),
                )
            )
    return sorted(out, key=lambda r: (r.move_id, Decimal(r.actual_days)))


def _roundtrips(rows: Any) -> list[RoundTrip]:
    out = []
    for r in rows:
        res = r.results if isinstance(r.results, Mapping) else {}
        pair = res.get("pair")
        if not isinstance(pair, str):
            continue
        share = _dec(res.get("error_share"))
        out.append(
            RoundTrip(
                pair=pair[:32],
                move=res["move"] if isinstance(res.get("move"), str) else None,
                option=res["option"] if isinstance(res.get("option"), str) else None,
                passed=res["passed"] if isinstance(res.get("passed"), bool) else None,
                error_share=None if share is None else str(share),
                run_at=r.run_at.astimezone(UTC),
            )
        )
    return out


@router.get("/acceptance", response_model=Acceptance)
async def acceptance(_: Staff, session: Session) -> Acceptance | JSONResponse:
    """The acceptance page (plan Task 35 draws it). Counts only."""
    if not get_settings().costmap_deploy:
        return not_available()
    since = datetime.now(UTC) - timedelta(days=RECENT_DAYS)
    present = _objects(await session.execute(NEWEST_RUNS, {"kind": "present", "since": since}))
    backtests = _objects(await session.execute(NEWEST_RUNS, {"kind": "backtest", "since": since}))
    co = _objects(await session.execute(NEWEST_RUNS, {"kind": "compute_optimizer", "since": since}))
    a = judge_a_counts(
        sum(_int(r.get("confirmed")) for r in present),
        sum(_int(r.get("judged")) for r in present),
        sum(_int(r.get("within")) for r in present),
    )
    return Acceptance(
        judge_a=JudgeACounts(
            confirmed=a.confirmed, judged=a.judged, within=a.within, status=a.status
        ),
        roundtrip=_roundtrips(await session.execute(NEWEST_ROUNDTRIPS)),
        backtest=_backtest(backtests),
        compute_optimizer=_compute_optimizer(co),
        judge_d=JudgeD(ci_url=JUDGE_D_CI_URL),
        price_checks=[
            PriceCheckFailure(
                option_id=r.option_id,
                region=r.region,
                run_at=r.run_at.astimezone(UTC),
                reason=r.reason,
            )
            for r in await session.execute(PRICE_FAILURES)
        ],
        effort_reports=_effort(present),
    )


# --- The review queue (plan Task 27; S47, X5, FQ1) -------------------------------------------

#: Lets the request read every workspace's reviews and the reports they rest on (0071), and
#: update reviews; set only after the staff check (platform admin with MFA).
DEPLOY_REVIEW_SCOPE = text("SELECT set_config('app.deploy_review', 'on', true)")
# A pending row is listed only while it can be decided (``_is_current``): the application's
# latest ready report recommends its option, needing review, under the review's key. Others stay
# live (the option may be listed for now, or its report not yet rebuilt) but aren't listed.
REVIEWS = text(
    "SELECT v.id, v.tenant_id, v.group_id, v.workload_id, v.option_id, v.variant, v.created_at "
    "FROM map_review v WHERE v.status = :status AND (v.status <> 'pending' OR EXISTS ("
    "SELECT 1 FROM map_option_eval e WHERE e.tenant_id = v.tenant_id AND e.report_id = ("
    "SELECT r.id FROM map_report r WHERE r.tenant_id = v.tenant_id AND r.group_id = v.group_id "
    "AND r.status = 'ready' ORDER BY r.created_at DESC, r.id DESC LIMIT 1) "
    "AND e.workload_id = v.workload_id AND e.option_id = v.option_id "
    "AND e.variant = v.variant AND e.status = 'recommended' AND e.review_needed "
    "AND e.decision_key = v.decision_key)) "
    "ORDER BY v.created_at, v.id LIMIT 500"
)
REVIEW = text(
    "SELECT id, tenant_id, group_id, report_id, workload_id, option_id, variant, decision_key, "
    "status, decided_by_email, decided_at, note, created_at FROM map_review WHERE id = :id"
)
REVIEW_FOR_UPDATE = text(
    "SELECT status, decision_key FROM map_review WHERE id = :id AND tenant_id = :t FOR UPDATE"
)
DECIDE = text(
    "UPDATE map_review SET status = :status, decided_by_email = :email, decided_at = now(), "
    "note = :note WHERE id = :id AND tenant_id = :t AND status = 'pending' RETURNING decided_at"
)
TENANT_NAME = text("SELECT name FROM tenant WHERE id = :t")
# One workspace's applications at once (#192 review 6); arrays are bare parameters.
GROUP_ROWS = text("SELECT id, name, connection_id FROM map_group WHERE id = ANY(:g)")
GROUP_SNAPSHOTS = text(
    "SELECT DISTINCT ON (w.group_id) w.group_id, w.snapshot_id FROM map_workload w "
    "JOIN map_snapshot s ON s.id = w.snapshot_id WHERE w.group_id = ANY(:g) "
    "ORDER BY w.group_id, s.started_at DESC, s.id DESC"
)
GROUPS_WORKLOADS = text(
    "SELECT w.group_id, w.snapshot_id, w.workload_id, n.name, n.native_id FROM map_workload w "
    "LEFT JOIN map_node n ON n.snapshot_id = w.snapshot_id AND n.node_id = w.primary_node "
    "WHERE w.group_id = ANY(:g) AND w.snapshot_id = ANY(:s)"
)
LATEST_REPORT = text(
    "SELECT id, created_at, plan, pack, narrative FROM map_report WHERE group_id = :g "
    "AND status = 'ready' ORDER BY created_at DESC, id DESC LIMIT 1"
)
# The review's option row in the latest ready report (0074: its key and review).
CURRENT_ROW = text(
    "SELECT status, review_needed, decision_key FROM map_option_eval WHERE report_id = :r "
    "AND workload_id = :w AND option_id = :option AND variant = :variant"
)
PROFILE = text(
    "SELECT features FROM map_profile WHERE connection_id = :c AND workload_id = :w "
    "ORDER BY computed_at DESC, id DESC LIMIT 1"
)
REVIEW_NOT_FOUND = "Review not found"


@dataclass(frozen=True)
class DeployStaff:
    user: CurrentUser
    actor: Actor


async def deploy_staff(user: Staff, request: Request, session: Session) -> DeployStaff:
    """Cloudoptics staff with a multi-factor session (``analytics_staff``: platform admin, MFA,
    the analytics read scope), then the deployment review scope (0071)."""
    await session.execute(DEPLOY_REVIEW_SCOPE)
    actor = Actor(
        type="staff",
        id=user.id,
        ip=client_ip(request),
        user_agent=request.headers.get("user-agent"),
    )
    return DeployStaff(user=user, actor=actor)


Reviewer = Annotated[DeployStaff, Depends(deploy_staff)]


class ReviewRow(ApiModel):
    review_id: str
    workspace_name: str
    application_name: str
    workload_id: str
    workload_label: str
    option_id: str
    option_title: str
    variant: str | None
    item_id: str
    created_at: datetime


class ReviewDetail(ReviewRow):
    status: str
    report_id: str | None
    #: The review's decision key is the latest report's: a decision can be recorded.
    current: bool
    decided_by_email: str | None
    decided_at: datetime | None
    note: str | None
    gate: Gate
    #: The option as the planner worked it out, every number (staff see the figures).
    option: dict[str, Any] | None
    #: The workload's latest measured profile (``map_profile.features``).
    profile: dict[str, Any] | None
    #: The customer pack's facts the wording may cite, and the stored wording.
    facts: dict[str, Any]
    narrative: dict[str, str]


class DecisionBody(ApiModel):
    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True, extra="forbid")

    decision: Literal["approved", "rejected"]
    note: str | None = Field(None, max_length=2000)

    @model_validator(mode="after")
    def _note_for_rejection(self) -> DecisionBody:
        if self.decision == "rejected" and not (self.note or "").strip():
            raise ValueError(REVIEW_NOTE_NEEDED)
        return self


class Decided(ApiModel):
    review_id: str
    status: str
    decided_at: datetime


@dataclass(frozen=True)
class _Names:
    workspace: str
    application: str
    connection_id: uuid.UUID | None
    labels: dict[str, str]


async def _names_for(
    session: AsyncSession,
    staff: DeployStaff,
    tenant_id: uuid.UUID,
    group_ids: list[uuid.UUID],
) -> dict[uuid.UUID, _Names]:
    """The workspace's name and each application's and workload's, read in that workspace's
    scope (the tenant and node tables have no reviewer policy), a fixed number of queries
    however many applications: the read is audited by the caller."""
    await scope(session, user_id=staff.user.id, tenant_id=tenant_id)
    workspace = (await session.execute(TENANT_NAME, {"t": tenant_id})).scalar_one_or_none()
    groups = {g.id: g for g in await session.execute(GROUP_ROWS, {"g": group_ids})}
    snapshots = {
        r.group_id: r.snapshot_id for r in await session.execute(GROUP_SNAPSHOTS, {"g": group_ids})
    }
    labels: dict[uuid.UUID, dict[str, str]] = defaultdict(dict)
    if snapshots:
        found = await session.execute(
            GROUPS_WORKLOADS, {"g": list(snapshots), "s": list(set(snapshots.values()))}
        )
        for r in found:
            if snapshots.get(r.group_id) == r.snapshot_id:
                labels[r.group_id][r.workload_id] = r.name or short_id(r.native_id or r.workload_id)
    out: dict[uuid.UUID, _Names] = {}
    for group_id in group_ids:
        group = groups.get(group_id)
        out[group_id] = _Names(
            workspace=str(workspace or ""),
            application=str(group.name)
            if group is not None and group.name
            else short_id(str(group_id)),
            connection_id=None if group is None else group.connection_id,
            labels=labels.get(group_id, {}),
        )
    return out


async def _names(
    session: AsyncSession, staff: DeployStaff, tenant_id: uuid.UUID, group_id: uuid.UUID
) -> _Names:
    """``_names_for`` of one application."""
    return (await _names_for(session, staff, tenant_id, [group_id]))[group_id]


def _camel(value: Any) -> Any:
    """Stored JSON (the plan's option, the profile's features) with camelCase keys, as every
    API answer has (docs/09 §3.1)."""
    if isinstance(value, Mapping):
        return {to_camel(str(k)): _camel(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_camel(v) for v in value]
    return value


def _row(r: Any, names: _Names) -> dict[str, Any]:
    option = load_catalogue().options.get(r.option_id)
    variant = r.variant or ""
    return {
        "review_id": str(r.id),
        "workspace_name": names.workspace,
        "application_name": names.application,
        "workload_id": r.workload_id,
        "workload_label": names.labels.get(r.workload_id, short_id(r.workload_id)),
        "option_id": r.option_id,
        "option_title": option.title if option is not None else r.option_id,
        "variant": variant or None,
        "item_id": f"{r.option_id}/{variant}" if variant else r.option_id,
        "created_at": r.created_at,
    }


async def _audit_both(
    session: AsyncSession,
    staff: DeployStaff,
    tenant_id: uuid.UUID,
    action: str,
    target_id: str,
    before: dict[str, Any] | None,
    after: dict[str, Any],
    staff_only: dict[str, Any] | None = None,
    target_type: str = "map_review",
) -> None:
    """The workspace's chain (the tenant sees it), then the platform chain, as support access.
    Always in that order: two requests take the chains' locks in the same order.
    ``staff_only`` (the staff note) goes in the platform chain only."""
    platform = {"tenantId": str(tenant_id), **(staff_only or {})}
    for chain, extra in ((tenant_id, {}), (None, platform)):
        await audit.record(
            session,
            tenant_id=chain,
            actor=staff.actor,
            action=action,
            target_type=target_type,
            target_id=target_id,
            before=before,
            after={**after, **extra},
        )


@router.get("/reviews", response_model=list[ReviewRow])
async def review_queue(
    request: Request,
    staff: Reviewer,
    session: Session,
    status_: Annotated[
        Literal["pending", "approved", "rejected", "superseded"], Query(alias="status")
    ] = "pending",
) -> list[ReviewRow] | JSONResponse:
    """The reviews in one status, oldest first. Each workspace listed gets an audit entry
    (not for a HEAD, which shows nothing: ``platform/head.py``)."""
    if not get_settings().costmap_deploy:
        return not_available()
    rows = (await session.execute(REVIEWS, {"status": status_})).all()
    by_tenant: dict[uuid.UUID, list[Any]] = defaultdict(list)
    for r in rows:
        by_tenant[r.tenant_id].append(r)
    out: dict[uuid.UUID, ReviewRow] = {}
    tenants = sorted(by_tenant.items())
    # Every read first, one workspace at a time in its own scope (#192 review 6)...
    for tenant_id, listed in tenants:
        names = await _names_for(session, staff, tenant_id, sorted({r.group_id for r in listed}))
        for r in listed:
            out[r.id] = ReviewRow(**_row(r, names[r.group_id]))
    # ...then the audit rows, in workspace id order: the chains' locks are held from here to
    # the commit only, and two requests take them in the same order, so they never deadlock.
    if not is_head(request, changes_body=True):  # no length either: platform/head.py
        await _audit_listed(
            session,
            staff,
            tenants,
            "costmap.reviews_listed",
            "map_review",
            {"status": status_},
            "reviewIds",
        )
    return [out[r.id] for r in rows]


async def _audit_listed(
    session: AsyncSession,
    staff: DeployStaff,
    tenants: list[tuple[uuid.UUID, list[Any]]],
    action: str,
    target_type: str,
    after: dict[str, Any],
    ids_key: str,
) -> None:
    """One audit row per workspace listed, each written in that workspace's scope."""
    for tenant_id, listed in tenants:
        await scope(session, user_id=staff.user.id, tenant_id=tenant_id)
        await audit.record(
            session,
            tenant_id=tenant_id,
            actor=staff.actor,
            action=action,
            target_type=target_type,
            after={**after, ids_key: [str(r.id) for r in listed]},
        )


async def _current(session: AsyncSession, review: Any) -> tuple[Any | None, Any | None]:
    """The application's latest ready report and the review's option row in it."""
    report = (await session.execute(LATEST_REPORT, {"g": review.group_id})).first()
    if report is None:
        return None, None
    row = (
        await session.execute(
            CURRENT_ROW,
            {
                "r": report.id,
                "w": review.workload_id,
                "option": review.option_id,
                "variant": review.variant,
            },
        )
    ).first()
    return report, row


def _is_current(review_key: bytes, row: Any | None) -> bool:
    """The latest report recommends the option under the review's decision key."""
    return (
        row is not None
        and row.status == "recommended"
        and bool(row.review_needed)
        and row.decision_key is not None
        and bytes(row.decision_key) == bytes(review_key)
    )


@router.get("/reviews/{review_id}", response_model=ReviewDetail)
async def review_detail(
    review_id: uuid.UUID, request: Request, staff: Reviewer, session: Session
) -> ReviewDetail | JSONResponse:
    """One review with what it rests on. Audited in the workspace's log (and the platform's),
    except for a HEAD."""
    if not get_settings().costmap_deploy:
        return not_available()
    review = (await session.execute(REVIEW, {"id": review_id})).first()
    if review is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, REVIEW_NOT_FOUND)
    names = await _names(session, staff, review.tenant_id, review.group_id)
    report, row = await _current(session, review)
    plan: dict[str, Any] = dict(report.plan or {}) if report is not None else {}
    option = None
    for wp in plan.get("workloads") or []:
        if wp.get("workload_id") != review.workload_id:
            continue
        option = next(
            (
                o
                for o in wp.get("options") or []
                if o.get("option_id") == review.option_id
                and (o.get("variant") or "") == review.variant
            ),
            None,
        )
    profile = None
    if names.connection_id is not None:
        found = (
            await session.execute(PROFILE, {"c": names.connection_id, "w": review.workload_id})
        ).first()
        profile = dict(found.features) if found is not None and found.features else None
    pack = dict(report.pack or {}) if report is not None else {}
    if not is_head(request, changes_body=True):  # no length either: platform/head.py
        await _audit_both(
            session,
            staff,
            review.tenant_id,
            "costmap.review_viewed",
            str(review.id),
            None,
            {"groupId": str(review.group_id), "workloadId": review.workload_id},
        )
    return ReviewDetail(
        **_row(review, names),
        status=review.status,
        report_id=None if report is None else str(report.id),
        current=_is_current(review.decision_key, row),
        decided_by_email=review.decided_by_email,
        decided_at=review.decided_at,
        note=review.note,
        gate=gate_view(plan.get("gate")),
        option=None if option is None else _camel(usd_shown(option)),
        profile=_camel(profile),
        facts=dict(pack.get("facts") or {}),
        narrative={str(k): str(v) for k, v in dict(report.narrative or {}).items()}
        if report is not None
        else {},
    )


@router.post("/reviews/{review_id}", response_model=Decided)
async def decide_review(
    review_id: uuid.UUID, body: DecisionBody, staff: Reviewer, session: Session
) -> Decided | JSONResponse:
    """Approve or reject a pending review, only while the latest report still recommends the
    option under the review's decision key (a stale decision is refused with 409 and changes
    nothing). Approving or rejecting queues the report again, so the customer sees the figures
    or the rejection (#192 follow-up). Audited with the note, before and after."""
    if not get_settings().costmap_deploy:
        return not_available()
    review = (await session.execute(REVIEW, {"id": review_id})).first()
    if review is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, REVIEW_NOT_FOUND)
    names = await _names(session, staff, review.tenant_id, review.group_id)
    # The group lock first, as the report job takes it, so a report being saved is either
    # read whole here or waits for this decision.
    if names.connection_id is not None:
        await build.lock_connection(session, names.connection_id)
    locked = (
        await session.execute(REVIEW_FOR_UPDATE, {"id": review_id, "t": review.tenant_id})
    ).first()
    if locked is None or locked.status != "pending":
        raise HTTPException(status.HTTP_409_CONFLICT, REVIEW_DECIDED)
    _, row = await _current(session, review)
    if not _is_current(locked.decision_key, row):
        raise HTTPException(status.HTTP_409_CONFLICT, REVIEW_STALE)
    note = (body.note or "").strip() or None
    decided_at = (
        await session.execute(
            DECIDE,
            {
                "id": review_id,
                "t": review.tenant_id,
                "status": body.decision,
                "email": staff.user.email,
                "note": note,
            },
        )
    ).scalar_one()
    await _audit_both(
        session,
        staff,
        review.tenant_id,
        "costmap.review_decided",
        str(review.id),
        {"status": "pending"},
        {
            "status": body.decision,
            "shown": REVIEWED_LABEL if body.decision == "approved" else REJECTED_LABEL,
            "groupId": str(review.group_id),
            "workloadId": review.workload_id,
            "itemId": _row(review, names)["item_id"],
        },
        staff_only={"note": note},
    )
    costmap_jobs.report_after_commit(session, review.tenant_id, review.group_id)
    return Decided(review_id=str(review.id), status=body.decision, decided_at=decided_at)


# --- Build requests (plan Task 28; X6, FQ3) ---------------------------------------------------

# The working list oldest first (the longest waiting first); closed requests newest first, so
# the latest aren't crowded out past the limit (#199 review 5).
BUILD_REQUESTS = text(
    "SELECT id, tenant_id, group_id, workload_id, item_id, kind, status, requested_at, "
    "changed_at, requested_by, contacted_at, closed_at, closed_by_email FROM map_build_request "
    "WHERE status = ANY(:statuses) ORDER BY requested_at, id LIMIT 500"
)
CLOSED_BUILD_REQUESTS = text(
    "SELECT id, tenant_id, group_id, workload_id, item_id, kind, status, requested_at, "
    "changed_at, requested_by, contacted_at, closed_at, closed_by_email FROM map_build_request "
    "WHERE status = 'closed' ORDER BY requested_at DESC, id DESC LIMIT 500"
)
BUILD_REQUEST = text(
    "SELECT id, tenant_id, group_id, workload_id, item_id, kind, status, requested_at, "
    "changed_at, requested_by, contacted_at, closed_at, closed_by_email FROM map_build_request "
    "WHERE id = :id"
)
BUILD_REQUEST_FOR_UPDATE = text(
    "SELECT status FROM map_build_request WHERE id = :id AND tenant_id = :t FOR UPDATE"
)
# Each status change records when, in the UPDATE that makes it (0096); closing also records
# who, the staff member's sign-in email, as ``DECIDE`` records ``decided_by_email``. The time is
# the statement's, not the transaction's start: a change that waited for the row lock records
# when it was made, so a close can't predate the contact it queued behind. Open to closed leaves
# ``contacted_at`` empty. A closed request stays closed (``BUILD_MOVES``), so neither time is
# ever overwritten.
SET_BUILD_CONTACTED = text(
    "UPDATE map_build_request SET status = 'contacted', contacted_at = statement_timestamp() "
    "WHERE id = :id AND tenant_id = :t AND status = :was"
)
SET_BUILD_CLOSED = text(
    "UPDATE map_build_request SET status = 'closed', closed_at = statement_timestamp(), "
    "closed_by_email = :email WHERE id = :id AND tenant_id = :t AND status = :was"
)
# Read in the workspace's scope: a member, or someone with an audit row there (0041).
REQUESTERS = text("SELECT id, email FROM app_user WHERE id = ANY(:ids)")
BUILD_REQUEST_NOT_FOUND = "Build request not found"
#: The working list: what staff still have to act on.
WORKING = ("open", "contacted")
#: The status changes staff may make; a closed request stays closed.
BUILD_MOVES = frozenset({("open", "contacted"), ("open", "closed"), ("contacted", "closed")})


class BuildRequestRow(ApiModel):
    #: The request's id, as the customer's ``BuildRequestOut.id`` (#199 review 3).
    id: str
    workspace_name: str
    application_name: str
    group_id: str
    workload_id: str
    workload_label: str
    item_id: str
    kind: Literal["option", "move"]
    item_title: str
    status: Literal["open", "contacted", "closed"]
    requested_at: datetime
    #: Who asked: their sign-in email, for staff to contact (None once the user is gone).
    requested_by_email: str | None
    #: The advice moved after the request (the report job set ``changed_at``).
    changed: bool
    changed_at: datetime | None
    #: When staff marked it contacted (0096): None until then, on a request closed straight
    #: from open, and on one contacted before 0096 (not recorded).
    contacted_at: datetime | None
    #: When staff closed it, and who: their sign-in email (0096; None while it isn't closed and
    #: on one closed before 0096). Not in the customer's ``BuildRequestOut``.
    closed_at: datetime | None
    closed_by_email: str | None


class BuildStatusBody(ApiModel):
    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True, extra="forbid")

    status: Literal["contacted", "closed"]


def _item_title(kind: str, item_id: str) -> str:
    if kind == "move":
        move = load_moves().moves.get(item_id)
        return move.title if move is not None else item_id
    option = load_catalogue().options.get(item_id.split("/", 1)[0])
    return option.title if option is not None else item_id


def _build_row(r: Any, names: _Names, emails: Mapping[uuid.UUID, str]) -> BuildRequestRow:
    return BuildRequestRow(
        id=str(r.id),
        workspace_name=names.workspace,
        application_name=names.application,
        group_id=str(r.group_id),
        workload_id=r.workload_id,
        workload_label=names.labels.get(r.workload_id, short_id(r.workload_id)),
        item_id=r.item_id,
        kind=r.kind,
        item_title=_item_title(r.kind, r.item_id),
        status=r.status,
        requested_at=r.requested_at,
        requested_by_email=emails.get(r.requested_by) if r.requested_by is not None else None,
        changed=r.changed_at is not None,
        changed_at=r.changed_at,
        contacted_at=r.contacted_at,
        closed_at=r.closed_at,
        closed_by_email=r.closed_by_email,
    )


async def _requesters(session: AsyncSession, rows: list[Any]) -> dict[uuid.UUID, str]:
    """The requesters' emails; call in the requests' workspace scope (``_names``)."""
    ids = sorted({r.requested_by for r in rows if r.requested_by is not None})
    if not ids:
        return {}
    return {u.id: str(u.email) for u in await session.execute(REQUESTERS, {"ids": ids})}


def _about(r: Any) -> dict[str, Any]:
    return {"groupId": str(r.group_id), "workloadId": r.workload_id, "itemId": r.item_id}


@router.get("/build-requests", response_model=list[BuildRequestRow])
async def build_request_list(
    request: Request,
    staff: Reviewer,
    session: Session,
    status_: Annotated[Literal["open", "contacted", "closed"] | None, Query(alias="status")] = None,
) -> list[BuildRequestRow] | JSONResponse:
    """Build requests: the working list (without ``status``) or one status, oldest first; closed
    ones newest first. Each workspace listed gets an audit entry (not for a HEAD)."""
    if not get_settings().costmap_deploy:
        return not_available()
    statuses = [status_] if status_ is not None else list(WORKING)
    if status_ == "closed":
        rows = (await session.execute(CLOSED_BUILD_REQUESTS)).all()
    else:
        rows = (await session.execute(BUILD_REQUESTS, {"statuses": statuses})).all()
    by_tenant: dict[uuid.UUID, list[Any]] = defaultdict(list)
    for r in rows:
        by_tenant[r.tenant_id].append(r)
    out: dict[uuid.UUID, BuildRequestRow] = {}
    tenants = sorted(by_tenant.items())
    # Every read first, a fixed number of queries per workspace in its own scope, then the
    # audit rows in workspace id order (as the review queue).
    for tenant_id, listed in tenants:
        names = await _names_for(session, staff, tenant_id, sorted({r.group_id for r in listed}))
        emails = await _requesters(session, listed)
        for r in listed:
            out[r.id] = _build_row(r, names[r.group_id], emails)
    if not is_head(request, changes_body=True):  # no length either: platform/head.py
        await _audit_listed(
            session,
            staff,
            tenants,
            "costmap.build_requests_listed",
            "map_build_request",
            {"statuses": statuses},
            "requestIds",
        )
    return [out[r.id] for r in rows]


@router.get("/build-requests/{request_id}", response_model=BuildRequestRow)
async def build_request_detail(
    request_id: uuid.UUID, request: Request, staff: Reviewer, session: Session
) -> BuildRequestRow | JSONResponse:
    """One build request (the email's staff link). Audited in the workspace's log and the
    platform's, except for a HEAD."""
    if not get_settings().costmap_deploy:
        return not_available()
    r = (await session.execute(BUILD_REQUEST, {"id": request_id})).first()
    if r is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, BUILD_REQUEST_NOT_FOUND)
    names = await _names(session, staff, r.tenant_id, r.group_id)
    emails = await _requesters(session, [r])
    if not is_head(request, changes_body=True):  # no length either: platform/head.py
        await _audit_both(
            session,
            staff,
            r.tenant_id,
            "costmap.build_request_viewed",
            str(r.id),
            None,
            _about(r),
            target_type="map_build_request",
        )
    return _build_row(r, names, emails)


@router.patch("/build-requests/{request_id}", response_model=BuildRequestRow)
async def update_build_request(
    request_id: uuid.UUID, body: BuildStatusBody, staff: Reviewer, session: Session
) -> BuildRequestRow | JSONResponse:
    """Contacted or closed, recording when (and, closing, who: 0096) in the same change.
    Audited with before and after in both chains, workspace first. Neither row's payload holds
    the staff member's email or 0096's columns; the workspace's log shows the staff actor, as for
    every staff action (0041)."""
    if not get_settings().costmap_deploy:
        return not_available()
    r = (await session.execute(BUILD_REQUEST, {"id": request_id})).first()
    if r is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, BUILD_REQUEST_NOT_FOUND)
    names = await _names(session, staff, r.tenant_id, r.group_id)
    locked = (
        await session.execute(BUILD_REQUEST_FOR_UPDATE, {"id": request_id, "t": r.tenant_id})
    ).first()
    if locked is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, BUILD_REQUEST_NOT_FOUND)
    if (locked.status, body.status) not in BUILD_MOVES:
        raise HTTPException(
            status.HTTP_409_CONFLICT, BUILD_REQUEST_STATUS.format(status=locked.status)
        )
    where = {"id": request_id, "t": r.tenant_id, "was": locked.status}
    if body.status == "contacted":
        await session.execute(SET_BUILD_CONTACTED, where)
    else:
        await session.execute(SET_BUILD_CLOSED, {**where, "email": staff.user.email})
    await _audit_both(
        session,
        staff,
        r.tenant_id,
        "costmap.build_request_updated",
        str(r.id),
        {"status": locked.status},
        {"status": body.status, **_about(r)},
        target_type="map_build_request",
    )
    now = (await session.execute(BUILD_REQUEST, {"id": request_id})).one()
    return _build_row(now, names, await _requesters(session, [now]))


__all__ = ["DeployStaff", "deploy_staff", "router"]
