"""Staff routes for deployment advice (ADR-024 §8; plan Task 38; Task 27 adds the review queue).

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

from collections import defaultdict
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any

from fastapi import APIRouter
from fastapi.responses import JSONResponse
from sqlalchemy import text

from cloudoptics.analytics.routes import Staff
from cloudoptics.costmap.deploy.judges import CO_CHECKS, CO_REASONS, JudgeStatus, judge_a_counts
from cloudoptics.costmap.deploy_routes import not_available
from cloudoptics.costmap.report.copy import BACKTEST_MONTH_REASON
from cloudoptics.identity.deps import Session
from cloudoptics.platform.api import ApiModel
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


__all__ = ["router"]
