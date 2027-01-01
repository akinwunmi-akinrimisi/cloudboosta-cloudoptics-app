"""Judges (a), (b) and (c), the staff acceptance API and C1 effort reports (ADR-024 §8; plan
Task 38).

- Judge (a) passes only at |ε| ≤ 5% for ≥ 90% of judged applications, with ≥ 70% of confirmed
  applications judged and ≥ 20 judged; below 20 it is always "not yet passed".
- The back-test (b) fits on months 1-9 and prices months 10-12; it is reported, never a gate.
- Compute Optimizer (c): every disagreement gets one reason code.
- ``costmap.judge`` writes one ``map_judge_run`` row per kind, only with ``costmap_deploy_judges``
  on (off by default) and deployment advice on for the workspace.
- ``GET /v1/admin/costmap/acceptance``: staff with MFA, counts only, no workspace named.
- The done route records ``actualEngineerDays`` (0-365).
"""

from __future__ import annotations

import json
import re
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, fields
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, get_args

import pytest
from fake_aws import client_error
from httpx import AsyncClient
from test_analytics import staff_email  # noqa: F401 - pytest fixture
from test_compute_optimizer import Session, fixture
from test_costmap_routes import as_role
from test_deploy_routes_done import MOVE, WORKLOAD, done_path, done_rows, ready_app
from test_ingestion import connected

from cloudoptics.connectors import service as connectors
from cloudoptics.costmap import deploy_jobs
from cloudoptics.costmap.deploy.gate import GateResult
from cloudoptics.costmap.deploy.judges import (
    CO_REASONS,
    MOVE_CAPACITY,
    PRICING_MOVES,
    BacktestResult,
    BacktestStatus,
    CoFacts,
    CoRecommendation,
    JudgeA,
    Priced,
    backtest,
    compare_co,
    judge_a,
    judge_a_counts,
    unchecked,
)
from cloudoptics.costmap.deploy.tune import MoveEval
from cloudoptics.costmap.deploy.types import Range
from cloudoptics.costmap.moves.catalogue import load_moves
from cloudoptics.costmap.report.copy import (
    BACKTEST_MONTH_REASON,
    BACKTEST_PRICE_REASON,
    BACKTEST_REASON,
    CO_ACCOUNT_REASON,
    backtest_price_reason,
)
from cloudoptics.platform.settings import get_settings

PATH = "/v1/admin/costmap/acceptance"
D = Decimal


def gates(passed: int, failed: int = 0, not_judged: int = 0) -> list[GateResult]:
    return (
        [GateResult("pass", D("0.01"), D("0.9"), None)] * passed
        + [GateResult("fail", D("0.12"), D("0.9"), "eps")] * failed
        + [GateResult("not_judged", None, D("0.2"), "coverage")] * not_judged
    )


# --- Judge (a) -----------------------------------------------------------------------------


def test_judge_a_not_yet_passed_below_twenty() -> None:
    assert judge_a(gates(19)) == JudgeA(confirmed=19, judged=19, within=19, status="not_yet_passed")
    # Even a run of failures below 20 is never "failed" yet.
    assert judge_a(gates(0, failed=19)).status == "not_yet_passed"
    assert judge_a([]).status == "not_yet_passed"
    assert judge_a(gates(20)).status == "passed"


def test_judge_a_needs_seventy_percent_judged() -> None:
    # 20 of 29 judged (69%): not yet; 20 of 28 (71%): passed.
    assert judge_a(gates(20, not_judged=9)) == JudgeA(29, 20, 20, "not_yet_passed")
    assert judge_a(gates(20, not_judged=8)) == JudgeA(28, 20, 20, "passed")
    assert judge_a_counts(confirmed=10, judged=7, within=7).status == "not_yet_passed"


def test_judge_a_passes_at_ninety_percent_within() -> None:
    assert judge_a(gates(18, failed=2)).status == "passed"  # 90%
    assert judge_a(gates(17, failed=3)).status == "failed"  # 85%
    assert judge_a(gates(26, failed=3)).status == "failed"  # 26/29 = 89.7%
    # |ε| is what counts: a pass at exactly 5% is within, a "pass" without ε is not judged.
    edge = [GateResult("pass", D("0.05"), D("0.9"), None)] * 20
    assert judge_a(edge).within == 20
    assert judge_a_counts(confirmed=40, judged=30, within=26).status == "failed"
    assert judge_a_counts(confirmed=40, judged=30, within=27).status == "passed"


# --- Judge (b): the back-test --------------------------------------------------------------


SPREAD = Decimal("0.1")
MONTHS = (744, 672, 744, 720, 744, 720, 744, 744, 720, 744, 720, 744)


def year_series() -> list[float | None]:
    out: list[float | None] = []
    for m, hours in enumerate(MONTHS, start=1):
        out += [float(m)] * hours
    return out


class Recorder:
    def __init__(self, per_unit: Decimal, spread: Decimal = SPREAD) -> None:
        self.per_unit = per_unit
        self.spread = spread
        self.seen: list[tuple[int, int, float | None]] = []

    def __call__(self, month: int, demand: list[float | None]) -> Range:
        self.seen.append((month, len(demand), demand[0]))
        mid = self.per_unit * D(len(demand)) * D(str(demand[0]))
        return Range(mid * (1 - self.spread), mid, mid * (1 + self.spread))


def test_backtest_out_of_sample_split() -> None:
    series = year_series()
    present, option = Recorder(D("1")), Recorder(D("0.5"))
    trained: list[int] = []

    def fit(train: list[float | None]) -> tuple[Recorder, Recorder]:
        trained.append(len(train))
        assert train[-1] == 9.0 and 10.0 not in train  # months 1-9 only
        return present, option

    billed = [D(744 * 10), D(720 * 11) * D("1.2"), None]
    got = backtest(series, month_hours=MONTHS, fit=fit, billed=billed)
    assert trained == [sum(MONTHS[:9])]
    # The models price months 7-9 (as the report would have at month 9) and 10-12, nothing
    # from the fit months is priced as out-of-sample.
    assert sorted({m for m, _, _ in present.seen}) == [7, 8, 9, 10, 11, 12]
    assert all(first == float(m) for m, _, first in present.seen)
    assert all(n == MONTHS[m - 1] for m, n, _ in present.seen)
    # Out-of-sample error over the billed months only (10 and 11): predicted vs billed.
    predicted = D(744 * 10) + D(720 * 11)
    actual = sum(b for b in billed if b is not None)
    assert got.present_error == ((predicted - actual) / actual).quantize(D("0.000001"))
    assert (got.months_billed, got.months_in_band) == (2, 1)  # month 11 is 20% over: outside
    assert got.band_coverage == D("0.5")
    # The option was never billed: its drift is model on model, months 10-12 against 7-9.
    before = D("0.5") * (744 * 7 + 744 * 8 + 720 * 9)
    after = D("0.5") * (744 * 10 + 720 * 11 + 744 * 12)
    assert got.option_drift == ((after - before) / before).quantize(D("0.000001"))
    assert got.still_holds is True
    assert got.status == "reported"


def test_backtest_needs_twelve_months() -> None:
    got = backtest(
        year_series()[: sum(MONTHS[:11])],
        month_hours=MONTHS[:11],
        fit=lambda _: pytest.fail("no fit without 12 months"),
        billed=[None, None, None],
    )
    assert got.status == "not_enough_history"
    assert got.present_error is None and got.band_coverage is None


def test_backtest_leaves_out_months_not_billed_or_not_comparable() -> None:
    """#180 review I2: the present is priced only on the months compared; with none compared the
    status says why."""
    present = Recorder(D("1"))
    billed = [D(744 * 10), None, D(744 * 12)]
    got = backtest(
        year_series(),
        month_hours=MONTHS,
        fit=lambda _: (present, None),
        billed=billed,
        comparable=[True, True, False],
    )
    assert got.status == "reported" and got.months_billed == 1
    assert sorted({m for m, _, _ in present.seen}) == [10]
    assert got.present_error == D(0)
    none = [None, None, None]
    fit = lambda _: (Recorder(D("1")), None)  # noqa: E731
    assert backtest(year_series(), month_hours=MONTHS, fit=fit, billed=none).status == "not_billed"
    got = backtest(
        year_series(), month_hours=MONTHS, fit=fit, billed=none, comparable=[True, False, True]
    )
    assert got.status == "not_comparable"


def test_backtest_band_coverage_needs_a_band() -> None:
    """#180 review M4: a zero-width band (no calibration: P10 = P50 = P90) is no band, so band
    coverage is None, never "0 of 3 inside". A month whose band edges couldn't be modelled but
    whose middle priced still counts in the error, not in the coverage."""
    flat = Recorder(D("1"), spread=D(0))
    billed = [D(744 * 10), D(720 * 11), D(744 * 12)]
    got = backtest(year_series(), month_hours=MONTHS, fit=lambda _: (flat, None), billed=billed)
    assert got.status == "reported" and got.present_error == D(0)
    assert (got.band_coverage, got.months_in_band, got.months_banded) == (None, 0, 0)

    def part(month: int, demand: list[float | None]) -> Priced:
        mid = D(len(demand)) * D(str(demand[0]))
        band = None if month == 11 else (mid * D("0.9"), mid * D("1.1"))
        return Priced(mid, band)

    got = backtest(year_series(), month_hours=MONTHS, fit=lambda _: (part, None), billed=billed)
    assert (got.months_billed, got.months_banded, got.months_in_band) == (3, 2, 2)
    assert got.band_coverage == D(1)


def test_backtest_never_gates() -> None:
    names = {f.name for f in fields(BacktestResult)}
    assert not names & {"passed", "pass", "ok", "gate"}
    assert set(get_args(BacktestStatus)) == {
        "reported",
        "not_enough_history",
        "not_billed",
        "not_comparable",
        "couldnt_price",
    }  # no status says it passed or failed

    def fit(_: list[float | None]) -> tuple[Recorder, None]:
        return Recorder(D("100")), None

    # A 10,000% error is still only reported: no status says it failed.
    got = backtest(year_series(), month_hours=MONTHS, fit=fit, billed=[D(1), D(1), D(1)])
    assert got.status == "reported" and got.present_error is not None
    assert got.present_error > 100
    assert got.still_holds is None and got.option_drift is None


# --- Judge (c): reason codes ---------------------------------------------------------------


def co(direction: str, **kw: Any) -> CoRecommendation:
    base: dict[str, Any] = {
        "arn": "arn:aws:ec2:us-east-1:111122223333:instance/i-1",
        "kind": "ec2",
        "finding": {"down": "Overprovisioned", "up": "Underprovisioned"}.get(
            direction, "Optimized"
        ),
        "reasons": (),
        "direction": direction,
        "lookback_days": 14,
        "cpu_max": None,
        "memory_seen": True,
    }
    return CoRecommendation(**{**base, **kw})


def move(move_id: str, saving: str = "10") -> MoveEval:
    s = D(saving)
    return MoveEval(
        move_id=move_id,
        workload_id="w-0123456789abcdef",
        status="recommended",
        reason_key=None,
        saving=Range(s, s, s),
        one_off=None,
        payback=None,
        effort_days=None,
        confidence="medium",
        evidence=(),
        config_after=None,
        before_you_move=(),
    )


def test_co_agreement_is_no_reason() -> None:
    """The same capacity direction agrees (#180 re-review 4): we cut the floor and it says
    over-provisioned; a pricing move keeps the size, as it does."""
    assert compare_co(None, co("keep")) is None
    assert compare_co(move("M18"), co("down")) is None
    assert compare_co(move("M19"), co("keep")) is None
    assert compare_co(move("M18", saving="0"), co("keep")) is None


@pytest.mark.parametrize(
    ("ours", "theirs", "facts", "reason"),
    [
        # Outside Compute Optimizer's coverage: no answer, Unavailable, or our facts say so.
        (None, None, CoFacts(), "co_excluded"),
        (None, co("unavailable", finding="Unavailable"), CoFacts(), "co_excluded"),
        (None, co("down"), CoFacts(covered=False), "co_excluded"),
        # Our move changes the scaling policy (M13 target tracking).
        (move("M13"), co("keep"), CoFacts(), "scaling_policy"),
        # It sized on memory we couldn't read.
        (
            None,
            co("down", reasons=("MemoryOverprovisioned",)),
            CoFacts(memory_read=False),
            "memory_blind",
        ),
        # It downsized without a memory metric where we read one (#180 review I3: both blind
        # to memory is not a memory difference).
        (None, co("down", memory_seen=False), CoFacts(memory_read=True), "memory_blind"),
        # Its five-minute maximum sees a peak our hourly view smooths out.
        (None, co("up", cpu_max=97.0), CoFacts(hourly_cpu_max=60.0), "sampling"),
        # Traffic in its 14 days differs from our 28.
        (None, co("up"), CoFacts(window_change=1.3), "lookback"),
        # It sizes; we price (Graviton changes the price, not the size).
        (move("M19"), co("down"), CoFacts(), "objective"),
        # We recommend nothing for it: no claim (#180 re-review 4), not "unexplained".
        (None, co("up"), CoFacts(), "no_claim"),
        # Our move cuts capacity, it says under-provisioned, and no check explains it.
        (move("M18"), co("up"), CoFacts(), "unexplained"),
    ],
)
def test_co_reason_codes(ours: Any, theirs: Any, facts: CoFacts, reason: str) -> None:
    assert compare_co(ours, theirs, facts) == reason


SAVING = Range(D(5), D(10), D(15))


@dataclass(frozen=True)
class Option:
    option_id: str
    status: str = "recommended"
    saving: Range | None = SAVING


@pytest.mark.parametrize(
    ("ours", "theirs", "facts", "reason"),
    [
        # #180 re-review 4: our capacity direction against its. Real disagreement: we cut
        # capacity (M14 schedule, M18 floor, M20 ECS floor), it says under-provisioned, and
        # memory, sampling and lookback don't explain it: unexplained, never scaling_policy.
        (move("M14"), co("up"), CoFacts(), "unexplained"),
        (move("M18"), co("up"), CoFacts(memory_read=True), "unexplained"),
        (move("M20"), co("up", kind="ecs"), CoFacts(), "unexplained"),
        # ... unless a check explains it first.
        (move("M18"), co("up", cpu_max=97.0), CoFacts(hourly_cpu_max=60.0), "sampling"),
        (move("M14"), co("up"), CoFacts(window_change=1.3), "lookback"),
        (
            move("M20"),
            co("up", kind="ecs", reasons=("MemoryUnderprovisioned",)),
            CoFacts(memory_read=False),
            "memory_blind",
        ),
        # We cut capacity through the policy and it keeps the size: the policy is the
        # difference (it judges the configuration, not the policy).
        (move("M18"), co("keep"), CoFacts(), "scaling_policy"),
        (move("M13"), co("keep"), CoFacts(), "scaling_policy"),
        # Our saving is a price, not a size (Spot, Graviton, provisioned concurrency, EKS
        # support, Aurora storage, another option, a re-platform): it sizes, we price.
        (move("M17"), co("down"), CoFacts(), "objective"),
        (move("M19"), co("up"), CoFacts(), "objective"),
        (move("M21"), co("down"), CoFacts(), "objective"),
        (move("M22"), co("down"), CoFacts(), "objective"),
        (move("M23"), co("up"), CoFacts(), "objective"),
        (move("M24"), co("down"), CoFacts(), "objective"),
        (Option("ecs_fargate"), co("down"), CoFacts(), "objective"),
        # We recommend nothing (or nothing that saves): no claim, counted apart.
        (None, co("down"), CoFacts(memory_read=True), "no_claim"),
        (None, co("down", memory_seen=False), CoFacts(memory_read=False), "no_claim"),
        (move("M18", saving="0"), co("down"), CoFacts(), "no_claim"),
        # Its window saw different traffic: lookback, before anything else of ours.
        (None, co("down"), CoFacts(memory_read=True, window_change=0.7), "lookback"),
    ],
)
def test_co_capacity_direction_decides_disagreement(
    ours: Any, theirs: Any, facts: CoFacts, reason: str
) -> None:
    assert compare_co(ours, theirs, facts) == reason


def test_co_judges_every_recommended_item_not_only_the_top() -> None:
    """#180 round 4 N3: the top saving is Spot (M17, a price, direction none) but we also cut
    the floor (M18, down) and Compute Optimizer says under-provisioned: that is a real
    disagreement (unexplained once the checks have run), not "objective"."""
    spot, floor = move("M17", saving="20"), move("M18", saving="5")
    assert compare_co(spot, co("up"), CoFacts()) == "objective"  # the top item alone
    assert compare_co(spot, co("up"), CoFacts(), also=(floor,)) == "unexplained"
    # The checks still run first.
    sampled = CoFacts(hourly_cpu_max=60.0)
    assert compare_co(spot, co("up", cpu_max=97.0), sampled, also=(floor,)) == "sampling"
    assert compare_co(spot, co("up"), CoFacts(window_change=1.3), also=(floor,)) == "lookback"
    # No item opposes it: the top item is judged.
    assert compare_co(floor, co("down"), CoFacts(), also=(spot,)) is None
    assert compare_co(spot, co("keep"), CoFacts(), also=(floor,)) is None


def test_co_another_item_cutting_with_co_agrees() -> None:
    """Judges follow-up E: the top item is Spot (none) and we also cut the floor (down), as
    Compute Optimizer does: our cut agrees with it, so it is not "objective". Only an item that
    sizes the same way counts: a keep is still judged on the top item, and an item with no
    likely saving makes no claim."""
    spot, floor = move("M17", saving="20"), move("M18", saving="5")
    assert compare_co(spot, co("down"), CoFacts(), also=(floor,)) is None
    assert compare_co(spot, co("down"), CoFacts()) == "objective"  # the top item alone
    no_saving = move("M18", saving="0")
    assert compare_co(spot, co("down"), CoFacts(), also=(no_saving,)) == "objective"
    assert compare_co(floor, co("keep"), CoFacts(), also=(spot,)) == "scaling_policy"


def test_co_targets_keep_every_recommended_item() -> None:
    """Every recommended row of a workload is kept, the largest likely saving first."""
    from types import SimpleNamespace

    rows = [
        SimpleNamespace(
            workload_id="w-1",
            move_id="M17",
            option_id=None,
            saving_p10="10",
            saving_p50="20",
            saving_p90="30",
        ),
        SimpleNamespace(
            workload_id="w-1",
            move_id="M18",
            option_id=None,
            saving_p10="1",
            saving_p50="5",
            saving_p90="9",
        ),
        SimpleNamespace(
            workload_id="w-2",
            move_id=None,
            option_id="ecs_fargate",
            saving_p10=None,
            saving_p50="3",
            saving_p90="4",
        ),
    ]
    got = deploy_jobs.recommended_by_workload(rows)
    assert [r.move_id for r in got["w-1"]] == ["M17", "M18"]
    assert got["w-2"][0].option_id == "ecs_fargate" and got["w-2"][0].saving is None
    resource = SimpleNamespace(
        workload_id="w-1", arn="arn:x", account_id="111122223333 ", region=None
    )
    [target] = deploy_jobs.co_targets_of([resource], got, {"w-1": True})
    assert (target.ours, target.also) == (got["w-1"][0], (got["w-1"][1],))
    assert target.facts == CoFacts(memory_read=True) and target.account_id == "111122223333"
    [bare] = deploy_jobs.co_targets_of([resource], {}, {})
    assert (bare.ours, bare.also) == (None, ())


def test_every_move_has_a_capacity_direction() -> None:
    """#180 re-review 4: each move of the catalogue says which way it moves capacity. The
    ADR-023 architecture moves (M1-M12) are not in S5b reports, so the judges never see them."""
    moves = {i for i, m in load_moves().moves.items() if m.kind != "architecture"}
    assert set(MOVE_CAPACITY) == moves
    assert set(MOVE_CAPACITY.values()) <= {"down", "up", "none"}
    # Round 4 N5: every scaling move that lowers the capacity held is down, M15 too (its
    # floor is lowered to M18's level once the forecast is trusted, m15.yaml).
    assert {m for m, d in MOVE_CAPACITY.items() if d == "down"} == {
        "M13",
        "M14",
        "M15",
        "M16",
        "M18",
        "M20",
    }
    assert not {m for m, d in MOVE_CAPACITY.items() if d != "none"} & PRICING_MOVES
    assert "no_claim" in CO_REASONS


def test_co_unchecked_names_the_checks_facts_were_missing_for() -> None:
    assert unchecked(co("up"), CoFacts()) == ("sampling", "lookback")
    assert unchecked(co("up", cpu_max=90.0), CoFacts(hourly_cpu_max=80.0, window_change=1.0)) == ()
    assert unchecked(co("down", memory_seen=False), CoFacts(window_change=1.0)) == ("memory",)
    assert unchecked(co("down", lookback_days=93), CoFacts(memory_read=True)) == ()


# --- The job --------------------------------------------------------------------------------


class Factory:
    def __init__(self, status: str = "get_enrollment_status_active") -> None:
        self.status = status
        self.assumed: list[str] = []

    def assume(self, role_arn: str, external_id: str, name: str) -> Session:
        self.assumed.append(role_arn)
        return Session([("get_enrollment_status", fixture(self.status))])


@pytest.fixture
def co_factory() -> Any:
    factory = Factory()
    connectors.set_session_factory(factory)
    yield factory
    connectors.set_session_factory(None)


async def judged_workspace(
    client: AsyncClient, login, owner_sql, monkeypatch
) -> tuple[str, str, str]:  # type: ignore[no-untyped-def]
    """Deployment advice on, one confirmed application with a passed gate, another confirmed
    with no report, a move marked done with its actual days, and one account."""
    tenant, group, _, conn = await ready_app(client, login, owner_sql, monkeypatch)
    owner_sql(
        "UPDATE map_report SET gate = %s::jsonb WHERE group_id = %s AND status = 'ready'",
        json.dumps({"status": "pass", "eps": "0.010000", "coverage": "0.9"}),
        group,
    )
    owner_sql(
        "INSERT INTO map_group (id, tenant_id, connection_id, seed_key, name, signal, rules, "
        "status, confirmed_at, confirmed_without_edit) VALUES (%s, %s, %s, 'stack:two', "
        "'two', 'stack', '{}', 'confirmed', now(), true)",
        uuid.uuid4(),
        tenant,
        conn,
    )
    owner_sql(
        "INSERT INTO map_move_done (tenant_id, group_id, workload_id, move_id, done_at, "
        "actual_engineer_days) VALUES (%s, %s, %s, 'M18', now(), 2.5)",
        tenant,
        group,
        WORKLOAD,
    )
    owner_sql(
        "INSERT INTO cloud_account (id, tenant_id, connection_id, provider_account_id, "
        "account_type, resource_access) VALUES (gen_random_uuid(), %s, %s, '444455556666', "
        "'member', true)",
        tenant,
        conn,
    )
    return tenant, group, conn


def judge_rows(owner_sql, conn: str) -> dict[str, Any]:  # type: ignore[no-untyped-def]
    return {
        kind: results
        for kind, results in owner_sql(
            "SELECT kind, results FROM map_judge_run WHERE connection_id = %s ORDER BY kind",
            conn,
        )
    }


async def test_judge_job_off_by_default(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, co_factory
) -> None:
    tenant, _, conn = await judged_workspace(client, login, owner_sql, monkeypatch)
    assert get_settings().costmap_deploy_judges is False
    t, c = uuid.UUID(tenant), uuid.UUID(conn)
    assert await deploy_jobs.judge_run(t, c) == "skipped"
    assert judge_rows(owner_sql, conn) == {}
    assert co_factory.assumed == []
    # With judges on but deployment advice off for the workspace: still nothing.
    monkeypatch.setattr(get_settings(), "costmap_deploy_judges", True)
    monkeypatch.setattr(get_settings(), "costmap_deploy_workspaces", "")
    assert await deploy_jobs.judge_run(t, c) == "skipped"
    assert judge_rows(owner_sql, conn) == {}
    # The periodic task is monthly, on the 1st at 06:00 UTC.
    from cloudoptics.platform import jobs as platform_jobs

    app = platform_jobs.get_job_app()
    periodic = {p.task.name: p.cron for p in app.periodic_registry.periodic_tasks.values()}
    # Names are re-prefixed per get_job_app() call (see test_price_source).
    assert [c for n, c in periodic.items() if n.endswith("costmap.judge_month")] == ["0 6 1 * *"]
    assert any(name.endswith("costmap.judge") for name in deploy_jobs.blueprint.tasks)
    assert "costmap:costmap.judge" in platform_jobs.TASK_TIMEOUTS


async def test_judge_job_writes_one_row_per_kind(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, co_factory
) -> None:
    tenant, _, conn = await judged_workspace(client, login, owner_sql, monkeypatch)
    monkeypatch.setattr(get_settings(), "costmap_deploy_judges", True)
    at = datetime(2027, 1, 1, 6, tzinfo=UTC)
    assert await deploy_jobs.judge_run(uuid.UUID(tenant), uuid.UUID(conn), now=at) == "judged"
    rows = judge_rows(owner_sql, conn)
    assert sorted(rows) == ["backtest", "compute_optimizer", "present"]
    present = rows["present"]
    assert (present["confirmed"], present["judged"], present["within"]) == (2, 1, 1)
    assert present["status"] == "not_yet_passed"
    [effort] = present["effort"]
    assert (effort["move_id"], effort["actual_days"]) == ("M18", "2.50")
    # The pinned PR 9b shape: one entry per account, a GetEnrollmentStatus value.
    assert rows["compute_optimizer"]["enrolment"] == {"444455556666": "Active"}
    assert rows["compute_optimizer"]["skipped_not_opted_in"] == 0
    assert rows["backtest"]["gates"] is False
    # PR 9b's reader sees it.
    from cloudoptics.platform.db import get_sessionmaker, scope

    async with get_sessionmaker()() as db, db.begin():
        await scope(db, tenant_id=uuid.UUID(tenant))
        assert await deploy_jobs.co_enrolled(db, uuid.UUID(conn)) is True
    # A not-opted-in account is recorded as such and counted.
    co_factory.status = "get_enrollment_status_inactive"
    later = datetime(2027, 2, 1, 6, tzinfo=UTC)
    assert await deploy_jobs.judge_run(uuid.UUID(tenant), uuid.UUID(conn), now=later) == "judged"
    [(newest,)] = owner_sql(
        "SELECT results FROM map_judge_run WHERE connection_id = %s AND kind = "
        "'compute_optimizer' ORDER BY run_at DESC LIMIT 1",
        conn,
    )
    assert newest["enrolment"] == {"444455556666": "Inactive"}
    assert newest["skipped_not_opted_in"] == 1


async def test_judge_rows_older_than_400_days_go(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, co_factory
) -> None:
    tenant, _, conn = await judged_workspace(client, login, owner_sql, monkeypatch)
    monkeypatch.setattr(get_settings(), "costmap_deploy_judges", True)
    owner_sql(
        "INSERT INTO map_judge_run (id, tenant_id, connection_id, kind, run_at, results) "
        "VALUES (gen_random_uuid(), %s, %s, 'present', %s, '{}')",
        tenant,
        conn,
        datetime(2025, 11, 1, tzinfo=UTC),
    )
    # A round-trip row (Task 39) is not the monthly judge's to delete (#180 review M2).
    owner_sql(
        "INSERT INTO map_judge_run (id, tenant_id, connection_id, kind, run_at, results) "
        "VALUES (gen_random_uuid(), %s, %s, 'roundtrip', %s, '{}')",
        tenant,
        conn,
        datetime(2025, 11, 1, tzinfo=UTC),
    )
    at = datetime(2027, 1, 1, 6, tzinfo=UTC)
    await deploy_jobs.judge_run(uuid.UUID(tenant), uuid.UUID(conn), now=at)
    old = owner_sql(
        "SELECT kind FROM map_judge_run WHERE connection_id = %s AND run_at < %s",
        conn,
        datetime(2026, 1, 1, tzinfo=UTC),
    )
    assert old == [("roundtrip",)]


async def test_judge_month_queues_even_when_the_trim_fails(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, capsys, caplog
) -> None:
    """#180 re-review 5: the trim runs after the judges are queued, and a failing trim stops
    neither the queueing nor the job (its error is logged by class name only)."""
    await judged_workspace(client, login, owner_sql, monkeypatch)
    monkeypatch.setattr(get_settings(), "costmap_deploy_judges", True)
    order: list[str] = []

    async def queued(*args: Any, **kw: Any) -> None:
        order.append("queue")

    async def broken(now: datetime) -> int:
        order.append("trim")
        raise RuntimeError("SECRET-trim-1234")

    from cloudoptics.platform import jobs

    monkeypatch.setattr(jobs, "defer_once", queued)
    monkeypatch.setattr(jobs, "get_job_app", lambda: None)
    monkeypatch.setattr(deploy_jobs, "trim_judges", broken)
    at = datetime(2027, 1, 1, 6, tzinfo=UTC)
    assert await deploy_jobs.judge_month(int(at.timestamp())) >= 1
    assert order[-1] == "trim" and "queue" in order
    out = capsys.readouterr()
    logged = out.out + out.err + caplog.text
    assert "SECRET" not in logged and "RuntimeError" in logged


async def test_trim_judges_one_workspace_failing_spares_the_others(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch
) -> None:
    """#180 re-review 5: each workspace's trim is its own transaction; one that fails is
    logged and the others are still trimmed."""
    first, _, conn_a = await judged_workspace(client, login, owner_sql, monkeypatch)
    second, _, conn_b = await judged_workspace(client, login, owner_sql, monkeypatch)
    old = datetime(2025, 11, 1, tzinfo=UTC)
    for tenant, conn in ((first, conn_a), (second, conn_b)):
        add_run(owner_sql, tenant, conn, "present", {}, old)
    real = deploy_jobs.scope

    async def failing(db: Any, *, tenant_id: Any) -> None:
        if str(tenant_id) == first:
            raise RuntimeError("SECRET-scope-1234")
        await real(db, tenant_id=tenant_id)

    monkeypatch.setattr(deploy_jobs, "scope", failing)
    await deploy_jobs.trim_judges(datetime(2027, 1, 1, 6, tzinfo=UTC))
    left = {
        c
        for (c,) in owner_sql(
            "SELECT connection_id::text FROM map_judge_run WHERE run_at = %s "
            "AND connection_id::text IN (%s, %s)",
            old,
            conn_a,
            conn_b,
        )
    }
    assert left == {conn_a}


async def test_judge_month_trims_connections_no_longer_judged(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch
) -> None:
    """#180 review M2: the monthly tick trims judge rows older than 400 days of every workspace,
    also of a connection no longer judged; round-trip rows are left alone."""
    tenant, _, conn = await judged_workspace(client, login, owner_sql, monkeypatch)
    owner_sql("UPDATE cloud_connection SET map_access = 'off' WHERE id = %s", conn)
    monkeypatch.setattr(get_settings(), "costmap_deploy_judges", True)
    at = datetime(2027, 1, 1, 6, tzinfo=UTC)
    for kind, when in (
        ("present", datetime(2025, 11, 1, tzinfo=UTC)),
        ("compute_optimizer", datetime(2025, 11, 1, tzinfo=UTC)),
        ("roundtrip", datetime(2025, 11, 1, tzinfo=UTC)),
        ("present", datetime(2026, 12, 1, tzinfo=UTC)),
    ):
        add_run(owner_sql, tenant, conn, kind, {}, when)
    await deploy_jobs.judge_month(int(at.timestamp()))
    left = owner_sql(
        "SELECT kind, run_at FROM map_judge_run WHERE connection_id = %s ORDER BY run_at, kind",
        conn,
    )
    assert left == [
        ("roundtrip", datetime(2025, 11, 1, tzinfo=UTC)),
        ("present", datetime(2026, 12, 1, tzinfo=UTC)),
    ]


# --- C1: actual engineer-days on the done route ------------------------------------------------


async def test_actual_days_recorded(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch
) -> None:
    tenant, group, admin, _ = await ready_app(client, login, owner_sql, monkeypatch)
    member = await as_role(client, login, owner_sql, tenant, "member")
    body = {"workloadId": WORKLOAD, "done": True, "actualEngineerDays": 2.5}
    r = await client.post(done_path(tenant, group), headers=member, json=body)
    assert r.status_code == 204, r.text
    [(_, move_id, _, _, actual)] = done_rows(owner_sql, group)
    assert (move_id, actual) == (MOVE, D("2.50"))
    # Changing the days of a move already done records the new figure, audited.
    r = await client.post(
        done_path(tenant, group), headers=admin, json={**body, "actualEngineerDays": 4}
    )
    assert r.status_code == 204
    assert done_rows(owner_sql, group)[0][4] == D("4.00")
    [*_, (after,)] = owner_sql(
        "SELECT after FROM audit_log WHERE tenant_id = %s AND action = 'costmap.move_done' "
        "ORDER BY id",
        tenant,
    )
    assert after == {
        "workloadId": WORKLOAD,
        "moveId": MOVE,
        "done": True,
        "actualEngineerDays": "4",
    }
    # Done again without days keeps the recorded days.
    r = await client.post(
        done_path(tenant, group), headers=admin, json={"workloadId": WORKLOAD, "done": True}
    )
    assert r.status_code == 204 and done_rows(owner_sql, group)[0][4] == D("4.00")
    # 0 to 365, at most two decimals, and only with done = true.
    for bad in (-1, 365.01, 400, 1.234, "x"):
        r = await client.post(
            done_path(tenant, group), headers=admin, json={**body, "actualEngineerDays": bad}
        )
        assert r.status_code == 422, bad
    r = await client.post(
        done_path(tenant, group),
        headers=admin,
        json={"workloadId": WORKLOAD, "done": False, "actualEngineerDays": 1},
    )
    assert r.status_code == 422
    assert done_rows(owner_sql, group)[0][4] == D("4.00")


# --- The acceptance API ----------------------------------------------------------------------


KEYS = {
    "judgeA",
    "roundtrip",
    "backtest",
    "computeOptimizer",
    "judgeD",
    "priceChecks",
    "effortReports",
}
FUTURE = datetime(2099, 3, 1, 5, 10, tzinfo=UTC)


def add_run(
    owner_sql, tenant: str, conn: str, kind: str, results: dict[str, Any], at: datetime
) -> None:  # type: ignore[no-untyped-def]
    owner_sql(
        "INSERT INTO map_judge_run (id, tenant_id, connection_id, kind, run_at, results) "
        "VALUES (gen_random_uuid(), %s, %s, %s, %s, %s::jsonb)",
        tenant,
        conn,
        kind,
        at,
        json.dumps(results),
    )


async def two_judged(client: AsyncClient, login, owner_sql) -> list[tuple[str, str]]:  # type: ignore[no-untyped-def]
    out = []
    for confirmed, judged, within, reason in ((3, 2, 2, "lookback"), (5, 4, 3, "objective")):
        tenant, conn, _ = await connected(client, login, owner_sql)
        add_run(
            owner_sql,
            tenant,
            conn,
            "present",
            {
                "schema": "judge-a-1",
                "confirmed": confirmed,
                "judged": judged,
                "within": within,
                "effort": [
                    {"move_id": "M18", "actual_days": "3.00", "estimate": ["0.5", "1", "2"]}
                ],
            },
            FUTURE,
        )
        # An older present row of the same connection never counts twice.
        add_run(
            owner_sql,
            tenant,
            conn,
            "present",
            {"confirmed": 99, "judged": 99, "within": 0},
            datetime(2098, 1, 1, tzinfo=UTC),
        )
        add_run(
            owner_sql,
            tenant,
            conn,
            "compute_optimizer",
            {
                "schema": "co-1",
                "enrolment": {"111122223333": "Active"},
                "compared": 3,
                "agree": 2,
                "by_reason": {reason: 1},
                "not_checkable": {"sampling": 1, "bogus": 5},
                "skipped_not_opted_in": 1,
                "compared_workloads": 2,
                "unread": 3,
                "unread_by_reason": {"no_access": 1, "kind_not_read": 2, "bogus": 9},
            },
            FUTURE,
        )
        add_run(
            owner_sql,
            tenant,
            conn,
            "backtest",
            {
                "schema": "backtest-1",
                "gates": False,
                "workloads": [
                    {
                        "status": "reported",
                        "present_error": "-0.04",
                        "months_billed": 3,
                        "months_banded": 3,
                        "months_in_band": 2,
                        "still_holds": True,
                    },
                    {"status": "not_enough_history"},
                    {"status": "not_comparable", "reason_key": "ecs_tasks"},
                    {"status": "not_comparable", "reason_key": "bogus"},
                    {"status": "failed"},
                ],
            },
            FUTURE,
        )
        out.append((tenant, conn))
    return out


async def test_acceptance_staff_only_counts_only(  # type: ignore[no-untyped-def]
    client: AsyncClient,
    login,
    owner_sql,
    monkeypatch,
    staff_email: str,  # noqa: F811
) -> None:
    monkeypatch.setattr(get_settings(), "costmap_deploy", True)
    # Not staff: 403; staff without MFA: the MFA problem; nobody signed in: 401.
    assert (await client.get(PATH, headers=await login(mfa=True))).status_code == 403
    r = await client.get(PATH, headers=await login(staff_email))
    assert r.status_code == 401 and r.json()["code"] == "mfa_required"
    assert (await client.get(PATH)).status_code == 401
    staff = await login(staff_email, mfa=True)
    before = (await client.get(PATH, headers=staff)).json()
    seeded = await two_judged(client, login, owner_sql)
    owner_sql(
        "INSERT INTO catalogue_price_check (run_at, option_id, region, ok, reason) VALUES "
        "(%s, 'lambda_event', 'eu-west-2', false, 'no_sku'), "
        "(%s, 'ecs_fargate', 'eu-west-2', true, '')",
        FUTURE,
        FUTURE,
    )
    try:
        r = await client.get(PATH, headers=staff)
    finally:
        owner_sql("DELETE FROM catalogue_price_check WHERE run_at = %s", FUTURE)
    assert r.status_code == 200, r.text
    body = r.json()
    assert set(body) == KEYS
    a, b = body["judgeA"], before["judgeA"]
    assert (a["confirmed"] - b["confirmed"], a["judged"] - b["judged"]) == (8, 6)
    assert a["within"] - b["within"] == 5
    assert a["status"] in ("not_yet_passed", "passed", "failed")
    c, cb = body["computeOptimizer"], before["computeOptimizer"]
    assert (c["compared"] - cb["compared"], c["agree"] - cb["agree"]) == (6, 4)
    assert c["skippedNotOptedIn"] - cb["skippedNotOptedIn"] == 2
    assert c["byReason"]["lookback"] - cb["byReason"].get("lookback", 0) == 1
    assert c["byReason"]["objective"] - cb["byReason"].get("objective", 0) == 1
    nc, ncb = c["notCheckable"], cb["notCheckable"]
    assert set(nc) == {"memory", "sampling", "lookback"}  # unknown keys are dropped
    assert (nc["sampling"] - ncb["sampling"], nc["lookback"] - ncb["lookback"]) == (2, 0)
    assert c["comparedWorkloads"] - cb["comparedWorkloads"] == 4
    ur, urb = c["unreadByReason"], cb["unreadByReason"]
    assert set(ur) == {"no_access", "kind_not_read", "read_failed", "internal_error", "timeout"}
    assert (ur["no_access"] - urb["no_access"], ur["kind_not_read"] - urb["kind_not_read"]) == (
        2,
        4,
    )
    assert c["unread"] - cb["unread"] == 6  # the sum of the known reasons, never "bogus"
    bt, bb = body["backtest"], before["backtest"]
    assert bt["reported"] - bb["reported"] == 2
    assert bt["notEnoughHistory"] - bb["notEnoughHistory"] == 2
    assert bt["monthsInBand"] - bb["monthsInBand"] == 4
    assert bt["monthsBanded"] - bb["monthsBanded"] == 6
    # #180 re-review 5: not comparable is counted apart, by reason (unknown reasons dropped).
    assert bt["notComparable"] - bb["notComparable"] == 4
    nb, nbb = bt["notComparableByReason"], bb["notComparableByReason"]
    assert set(nb) == set(BACKTEST_MONTH_REASON)
    assert nb["ecs_tasks"] - nbb["ecs_tasks"] == 2
    assert bt["other"] - bb["other"] == 2  # the failed ones
    assert body["judgeD"]["ciUrl"].startswith("https://github.com/")
    assert body["priceChecks"] == [
        {
            "optionId": "lambda_event",
            "region": "eu-west-2",
            "runAt": FUTURE.isoformat().replace("+00:00", "Z"),
            "reason": "no_sku",
        }
    ]
    assert {
        "moveId": "M18",
        "estimate": {"low": "0.5", "likely": "1", "high": "2"},
        "actualDays": "3.00",
    } in body["effortReports"]
    # Counts only: no workspace, connection or account is named anywhere in the answer.
    text = r.text
    for tenant, conn in seeded:
        assert tenant not in text and conn not in text
    assert "111122223333" not in text


async def test_acceptance_not_available_while_deploy_is_off(  # type: ignore[no-untyped-def]
    client: AsyncClient,
    login,
    staff_email: str,  # noqa: F811
) -> None:
    assert get_settings().costmap_deploy is False
    r = await client.get(PATH, headers=await login(staff_email, mfa=True))
    assert (r.status_code, r.json()) == (404, {"detail": "Not available for this workspace."})
    # Still staff first: a non-staff user learns nothing either way.
    assert (await client.get(PATH, headers=await login(mfa=True))).status_code == 403


async def test_co_counts_per_account_and_reason() -> None:
    """Resources of an opted-in account are compared; a not-opted-in account's are not, and
    the account is counted once."""
    ec2 = "arn:aws:ec2:us-east-1:111122223333:instance/i-0abcdef1234567890"
    other = "arn:aws:ec2:us-east-1:444455556666:instance/i-0fedcba9876543210"

    class Two:
        def __init__(self) -> None:
            self.assumed: list[str] = []

        def assume(self, role_arn: str, external_id: str, name: str) -> Session:
            self.assumed.append(role_arn)
            if ":444455556666:" in role_arn:
                return Session(
                    [("get_enrollment_status", fixture("get_enrollment_status_inactive"))]
                )
            return Session(
                [
                    ("get_enrollment_status", fixture("get_enrollment_status_active")),
                    (
                        "get_ec2_instance_recommendations",
                        fixture("get_ec2_instance_recommendations"),
                    ),
                ]
            )

    factory = Two()
    connectors.set_session_factory(factory)
    try:
        got = await deploy_jobs._compute_optimizer(
            uuid.uuid4(),
            "cloudoptics-access",
            "external",
            {"111122223333": True, "444455556666": True, "777788889999": False},
            [
                deploy_jobs.CoTarget(
                    "w-1", ec2, "111122223333", "us-east-1", None, CoFacts(memory_read=True)
                ),
                deploy_jobs.CoTarget("w-2", other, "444455556666", "us-east-1", None, CoFacts()),
            ],
        )
    finally:
        connectors.set_session_factory(None)
    assert got["enrolment"] == {
        "111122223333": "Active",
        "444455556666": "Inactive",
        "777788889999": "unknown",  # no resource role: never assumed
    }
    assert len(factory.assumed) == 2
    # It downsized an instance without a memory metric where we read one; we keep it.
    assert (got["compared"], got["agree"], got["by_reason"]) == (1, 0, {"memory_blind": 1})
    assert got["not_checkable"] == {}
    assert got["skipped_not_opted_in"] == 1


async def test_co_job_passes_every_recommended_item(monkeypatch: Any) -> None:
    """#180 round 4 N3: the job hands the comparison all of a workload's recommended items."""
    ec2 = "arn:aws:ec2:us-east-1:111122223333:instance/i-0abcdef1234567890"
    seen: list[Any] = []
    real = deploy_jobs.compare_co

    def spy(ours: Any, co: Any, facts: Any = None, *, also: Any = ()) -> Any:
        seen.append((ours, tuple(also)))
        return real(ours, co, facts, also=also)

    monkeypatch.setattr(deploy_jobs, "compare_co", spy)
    spot = deploy_jobs.Recommended("M17", "", SAVING)
    floor = deploy_jobs.Recommended("M18", "", SAVING)

    class One:
        def assume(self, role_arn: str, external_id: str, name: str) -> Session:
            return Session(
                [
                    ("get_enrollment_status", fixture("get_enrollment_status_active")),
                    (
                        "get_ec2_instance_recommendations",
                        fixture("get_ec2_instance_recommendations"),
                    ),
                ]
            )

    connectors.set_session_factory(One())
    try:
        await deploy_jobs._compute_optimizer(
            uuid.uuid4(),
            "cloudoptics-access",
            "external",
            {"111122223333": True},
            [
                deploy_jobs.CoTarget(
                    "w-1", ec2, "111122223333", "us-east-1", spot, CoFacts(), also=(floor,)
                )
            ],
        )
    finally:
        connectors.set_session_factory(None)
    assert seen == [(spot, (floor,))]


# --- #180 review I1: judge (a) is never lost to (b) or (c) -----------------------------------


async def test_present_written_before_the_backtest_and_kept_when_it_fails(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, co_factory, capsys, caplog
) -> None:
    """The ``present`` row commits in its own transaction before any back-test runs. An
    application whose back-test raises is recorded as ``failed`` (no exception text stored or
    logged: the logs reach a public CI); the job still writes (b) and (c)."""
    tenant, _, conn = await judged_workspace(client, login, owner_sql, monkeypatch)
    monkeypatch.setattr(get_settings(), "costmap_deploy_judges", True)
    seen: list[int] = []

    async def boom(*args: Any, **kw: Any) -> list[dict[str, Any]]:
        seen.append(
            owner_sql(
                "SELECT count(*) FROM map_judge_run WHERE connection_id = %s AND kind = 'present'",
                conn,
            )[0][0]
        )
        raise RuntimeError("SECRET-app-output-1234")

    monkeypatch.setattr(deploy_jobs, "_backtest_group", boom)
    at = datetime(2027, 1, 1, 6, tzinfo=UTC)
    assert await deploy_jobs.judge_run(uuid.UUID(tenant), uuid.UUID(conn), now=at) == "judged"
    assert seen == [1]  # present was already committed when the back-test started
    rows = judge_rows(owner_sql, conn)
    assert sorted(rows) == ["backtest", "compute_optimizer", "present"]
    assert rows["present"]["judged"] == 1
    statuses = sorted(w["status"] for w in rows["backtest"]["workloads"])
    assert statuses == ["failed", "not_ready"]  # the app with a report failed; the other has none
    assert "SECRET" not in json.dumps(rows)
    out = capsys.readouterr()
    logged = out.out + out.err + caplog.text
    assert "SECRET" not in logged
    # #180 re-review 5: the exception's class name only, safe for public logs.
    assert "RuntimeError" in logged


async def test_judge_deadline_records_timeout_and_keeps_present(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, co_factory
) -> None:
    """One job-wide deadline, checked before each application and each account: past it, the
    rest are recorded as ``timeout`` (or ``unknown`` enrolment) and every row is still written."""
    tenant, _, conn = await judged_workspace(client, login, owner_sql, monkeypatch)
    monkeypatch.setattr(get_settings(), "costmap_deploy_judges", True)
    monkeypatch.setattr(deploy_jobs, "JUDGE_DEADLINE_S", 0)

    async def never(*args: Any, **kw: Any) -> list[dict[str, Any]]:
        pytest.fail("no back-test starts after the deadline")

    monkeypatch.setattr(deploy_jobs, "_backtest_group", never)
    at = datetime(2027, 1, 1, 6, tzinfo=UTC)
    assert await deploy_jobs.judge_run(uuid.UUID(tenant), uuid.UUID(conn), now=at) == "judged"
    rows = judge_rows(owner_sql, conn)
    assert rows["present"]["judged"] == 1
    assert sorted(w["status"] for w in rows["backtest"]["workloads"]) == ["not_ready", "timeout"]
    assert rows["compute_optimizer"]["enrolment"] == {"444455556666": "unknown"}
    assert co_factory.assumed == []  # no account is read after the deadline
    # A resource of that account is counted as unread for the deadline.
    target = deploy_jobs.CoTarget(
        "w-1",
        "arn:aws:ec2:us-east-1:444455556666:instance/i-1",
        "444455556666",
        "us-east-1",
        None,
        CoFacts(),
    )
    got = await deploy_jobs._compute_optimizer(
        uuid.UUID(tenant), "s", "e", {"444455556666": True}, [target], deadline=0.0
    )
    assert got["unread_by_reason"] == {"timeout": 1} and got["compared"] == 0


async def test_backtest_entries_name_their_application_and_keep_partial_results(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, co_factory
) -> None:
    """#180 review M5: not ready, timeout and failed entries carry the application (and the
    workload where there is one); a failure keeps the workloads already back-tested."""
    tenant, group, conn = await judged_workspace(client, login, owner_sql, monkeypatch)
    monkeypatch.setattr(get_settings(), "costmap_deploy_judges", True)

    async def half(*args: Any, out: list[dict[str, Any]], **kw: Any) -> list[dict[str, Any]]:
        out.append({"group_id": str(args[2]), "workload_id": "w-done", "status": "reported"})
        raise RuntimeError("later workload")

    monkeypatch.setattr(deploy_jobs, "_backtest_group", half)
    at = datetime(2027, 1, 1, 6, tzinfo=UTC)
    await deploy_jobs.judge_run(uuid.UUID(tenant), uuid.UUID(conn), now=at)
    entries = judge_rows(owner_sql, conn)["backtest"]["workloads"]
    [(other,)] = owner_sql(
        "SELECT id FROM map_group WHERE connection_id = %s AND id <> %s", conn, group
    )
    assert sorted(entries, key=lambda e: (e["group_id"], e["status"])) == sorted(
        [
            {"group_id": group, "workload_id": "w-done", "status": "reported"},
            {"group_id": group, "status": "failed"},
            {"group_id": str(other), "status": "not_ready"},
        ],
        key=lambda e: (e["group_id"], e["status"]),
    )


def test_series_facts_from_the_stored_profile() -> None:
    """#180 review I3: our highest hourly mean CPU over the last 28 days (per instance where the
    series is per instance) and the last 14 days' mean demand over the 28 days'."""
    from cloudoptics.costmap.profile.series import Series

    now = datetime(2027, 1, 1, 6, 30, tzinfo=UTC)
    end = datetime(2027, 1, 1, 6, tzinfo=UTC)
    start = end - timedelta(days=40)
    n = 40 * 24
    acct, region = "111122223333", "us-east-1"
    req = f"{acct}|{region}|AWS/ApplicationELB|RequestCount|LoadBalancer=app/w/1;TargetGroup=tg|Sum"
    cpu_a = f"{acct}|{region}|AWS/EC2|CPUUtilization|InstanceId=i-a|Average"
    cpu_b = f"{acct}|{region}|AWS/EC2|CPUUtilization|InstanceId=i-b|Average"
    # 100 an hour, 150 in the last 14 days; i-a peaks at 70% 20 days ago, 99% 35 days ago
    # (outside our 28).
    requests = [150.0 if i >= n - 14 * 24 else 100.0 for i in range(n)]
    cpu = [99.0 if i == n - 35 * 24 else 70.0 if i == n - 20 * 24 else 10.0 for i in range(n)]
    stored = {
        (req, 3600): Series(start, 3600, tuple(requests)),
        (cpu_a, 3600): Series(start, 3600, tuple(cpu)),
        (cpu_b, 3600): Series(start, 3600, tuple([None] * n)),
    }
    got = deploy_jobs.series_facts(stored, now)
    assert got.cpu_max == {"i-a": 70.0}
    assert got.window_change == pytest.approx(150 / 125)
    assert deploy_jobs.series_facts({}, now) == deploy_jobs.SeriesFacts({}, None)
    # Filled into the targets: per instance, else the workload's own series.
    ec2 = "arn:aws:ec2:us-east-1:111122223333:instance/i-a"
    t = deploy_jobs.CoTarget("w-1", ec2, acct, region, None, CoFacts(memory_read=True))
    [filled] = deploy_jobs.with_facts([t], {"w-1": got})
    assert filled.facts == CoFacts(memory_read=True, hourly_cpu_max=70.0, window_change=1.2)
    [same] = deploy_jobs.with_facts([t], {})
    assert same.facts == t.facts


def test_series_facts_door_newer_than_our_window_is_unknown_not_a_change() -> None:
    """YEAR-DEMAND: a load balancer first reported 10 days ago, in front of instances with CPU
    for 40 days. The 18 days of our 28 before it existed are unknown, not zero traffic, so the
    first half of the window has no demand and the window change is unknown (None: the
    ``lookback`` check is unchecked), never the 2.8 times a zero-filled start would say."""
    from cloudoptics.costmap.profile.series import Series

    now = datetime(2027, 1, 1, 6, 30, tzinfo=UTC)
    end = datetime(2027, 1, 1, 6, tzinfo=UTC)
    start = end - timedelta(days=40)
    n = 40 * 24
    born = n - 10 * 24
    acct, region = "111122223333", "us-east-1"
    req = f"{acct}|{region}|AWS/ApplicationELB|RequestCount|LoadBalancer=app/w/2;TargetGroup=tg|Sum"
    cpu = f"{acct}|{region}|AWS/EC2|CPUUtilization|InstanceId=i-a|Average"
    stored = {
        (req, 3600): Series(start, 3600, tuple(None if i < born else 100.0 for i in range(n))),
        (cpu, 3600): Series(start, 3600, tuple(10.0 for _ in range(n))),
    }
    got = deploy_jobs.series_facts(stored, now)
    assert got.window_change is None
    assert got.cpu_max == {"i-a": 10.0}


async def test_judge_fills_co_facts_from_the_backtest_read(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, co_factory
) -> None:
    """#180 review I3: the series the back-test read give judge (c) its facts."""
    tenant, _, conn = await judged_workspace(client, login, owner_sql, monkeypatch)
    monkeypatch.setattr(get_settings(), "costmap_deploy_judges", True)
    arn = "arn:aws:ec2:us-east-1:444455556666:instance/i-a"
    target = deploy_jobs.CoTarget("w-x", arn, "444455556666", "us-east-1", None, CoFacts())

    async def targets(*args: Any) -> list[Any]:
        return [target]

    async def group(*args: Any, facts: dict[str, Any], **kw: Any) -> list[Any]:
        facts["w-x"] = deploy_jobs.SeriesFacts({"i-a": 55.0}, 1.3)
        return []

    seen: list[Any] = []

    async def co(*args: Any, **kw: Any) -> dict[str, Any]:
        seen.extend(args[4])
        return {"schema": "co-1", "enrolment": {}}

    monkeypatch.setattr(deploy_jobs, "_co_targets", targets)
    monkeypatch.setattr(deploy_jobs, "_backtest_group", group)
    monkeypatch.setattr(deploy_jobs, "_compute_optimizer", co)
    at = datetime(2027, 1, 1, 6, tzinfo=UTC)
    await deploy_jobs.judge_run(uuid.UUID(tenant), uuid.UUID(conn), now=at)
    assert [t.facts for t in seen] == [CoFacts(hourly_cpu_max=55.0, window_change=1.3)]


async def test_co_counts_what_was_not_read_and_why() -> None:
    """#180 review M3: a resource in an account without resource access (or not listed at all)
    is unread (no access); an Auto Scaling group, a Lambda function or an ARN Compute Optimizer
    doesn't cover is unread (kind not read), never compared. Instance-set instances are
    counted per resource, and the workloads compared are counted apart."""
    a = "111122223333"
    ec2 = f"arn:aws:ec2:us-east-1:{a}:instance/i-0abcdef1234567890"
    ec2b = f"arn:aws:ec2:us-east-1:{a}:instance/i-0bbbbbbbbbbbbbbbb"
    asg = (
        f"arn:aws:autoscaling:us-east-1:{a}:autoScalingGroup:"
        "11111111-2222-3333-4444-555555555555:autoScalingGroupName/web"
    )
    volume = f"arn:aws:ec2:us-east-1:{a}:volume/vol-0abc"

    class One:
        def assume(self, role_arn: str, external_id: str, name: str) -> Session:
            return Session(
                [
                    ("get_enrollment_status", fixture("get_enrollment_status_active")),
                    (
                        "get_ec2_instance_recommendations",
                        fixture("get_ec2_instance_recommendations"),
                    ),
                ]
            )

    def target(wid: str, arn: str, account: str = a) -> Any:
        return deploy_jobs.CoTarget(wid, arn, account, "us-east-1", None, CoFacts())

    connectors.set_session_factory(One())
    try:
        got = await deploy_jobs._compute_optimizer(
            uuid.uuid4(),
            "cloudoptics-access",
            "external",
            {a: True, "777788889999": False},
            [
                target("w-set", ec2),
                target("w-set", ec2b),
                target("w-asg", asg),
                target("w-odd", volume),
                target("w-far", ec2.replace(a, "444455556666"), "444455556666"),  # not listed
                target("w-off", ec2.replace(a, "777788889999"), "777788889999"),  # no access
            ],
        )
    finally:
        connectors.set_session_factory(None)
    assert got["compared"] == 2 and got["compared_workloads"] == 1
    assert got["unread_by_reason"] == {"kind_not_read": 2, "no_access": 2}
    assert got["unread"] == 4


# --- #180 review I4: why an account or a back-test could not be read ---------------------------


async def test_co_unexpected_error_is_internal_for_that_region_only(  # type: ignore[no-untyped-def]
    monkeypatch, capsys, caplog, expect_co_internal_error
) -> None:
    """#180 re-review 5 and round 4 N6: an exception other than an AWS error or a timeout from
    one Region's read (or one account's sign-in) is a bug of ours: that Region's (or account's)
    ``internal_error``, counted apart from ``read_failed``; the other Regions and accounts are
    still read and the row is still written. Logged at error level with the class name and the
    raising frame (file:line), never the message."""
    ok, broken = "111122223333", "222233334444"

    def ec2(account: str, region: str = "us-east-1") -> str:
        return f"arn:aws:ec2:{region}:{account}:instance/i-0abcdef1234567890"

    class Two:
        def assume(self, role_arn: str, external_id: str, name: str) -> Any:
            if f":{broken}:" in role_arn:
                raise ValueError("SECRET-assume-1234")
            return Sessions(
                {
                    "us-east-1": [
                        ("get_enrollment_status", fixture("get_enrollment_status_active")),
                        (
                            "get_ec2_instance_recommendations",
                            fixture("get_ec2_instance_recommendations"),
                        ),
                    ],
                    "eu-west-1": [],
                }
            )

    real = deploy_jobs.cw_reader.co_recommendations

    async def flaky(session: Any, region: str, arns: Any) -> Any:
        if region == "eu-west-1":
            raise KeyError("SECRET-region-1234")
        return await real(session, region, arns)

    monkeypatch.setattr(deploy_jobs.cw_reader, "co_recommendations", flaky)

    def target(account: str, region: str = "us-east-1") -> Any:
        return deploy_jobs.CoTarget(
            "w-" + account, ec2(account, region), account, region, None, CoFacts(memory_read=True)
        )

    connectors.set_session_factory(Two())
    try:
        got = await deploy_jobs._compute_optimizer(
            uuid.uuid4(),
            "cloudoptics-access",
            "external",
            {ok: True, broken: True},
            [target(ok), target(ok, "eu-west-1"), target(broken)],
        )
    finally:
        connectors.set_session_factory(None)
    assert got["enrolment"] == {ok: "Active", broken: "unknown"}
    assert got["regions_unread"] == {ok: {"eu-west-1": "internal_error"}}
    assert got["unknown_reason"] == {broken: "internal_error"}
    assert got["compared"] == 1
    assert got["unread_by_reason"]["internal_error"] == 2
    assert got["unread_by_reason"].get("read_failed", 0) == 0
    out = capsys.readouterr()
    logged = out.out + out.err + caplog.text
    assert "SECRET" not in logged and "KeyError" in logged and "ValueError" in logged
    assert "test_deploy_judges.py:" in logged  # the raising frame
    assert sorted(e["error"] for e in expect_co_internal_error) == ["KeyError", "ValueError"]
    assert all(e["where"].startswith("test_deploy_judges.py:") for e in expect_co_internal_error)


async def test_co_says_why_an_account_was_not_read() -> None:
    """Each account whose enrolment is ``unknown`` gets a reason the fix text keys on; a Region
    that failed while another answered leaves the account's enrolment to the Regions that
    answered and is listed with its own reason."""
    ok, slow, denied, gone, off = (
        "111122223333",
        "222233334444",
        "333344445555",
        "444455556666",
        "777788889999",
    )

    def ec2(account: str, region: str = "us-east-1") -> str:
        return f"arn:aws:ec2:{region}:{account}:instance/i-0abcdef1234567890"

    class Many:
        def assume(self, role_arn: str, external_id: str, name: str) -> Session:
            if f":{gone}:" in role_arn:
                raise client_error("AccessDenied", "AssumeRole")
            if f":{denied}:" in role_arn:
                return Session([("get_enrollment_status", "AccessDeniedException")])
            if f":{slow}:" in role_arn:
                return Session([("get_enrollment_status", "ThrottlingException")])
            return Sessions(
                {
                    "us-east-1": [
                        ("get_enrollment_status", fixture("get_enrollment_status_active")),
                        (
                            "get_ec2_instance_recommendations",
                            fixture("get_ec2_instance_recommendations"),
                        ),
                    ],
                    "eu-west-1": [("get_enrollment_status", "ThrottlingException")],
                }
            )

    def target(account: str, region: str = "us-east-1") -> Any:
        return deploy_jobs.CoTarget(
            "w-" + account, ec2(account, region), account, region, None, CoFacts(memory_read=True)
        )

    connectors.set_session_factory(Many())
    try:
        got = await deploy_jobs._compute_optimizer(
            uuid.uuid4(),
            "cloudoptics-access",
            "external",
            {ok: True, slow: True, denied: True, gone: True, off: False},
            [target(ok), target(ok, "eu-west-1"), target(slow), target(denied), target(gone)],
        )
    finally:
        connectors.set_session_factory(None)
    assert got["enrolment"] == {
        ok: "Active",  # us-east-1 answered; eu-west-1 is listed apart
        slow: "unknown",
        denied: "unknown",
        gone: "unknown",
        off: "unknown",
    }
    assert got["unknown_reason"] == {
        slow: "throttled",
        denied: "access_denied",
        gone: "assume_failed",
        off: "no_resource_access",
    }
    assert got["regions_unread"] == {ok: {"eu-west-1": "throttled"}}
    assert got["compared"] == 1
    assert got["unread_by_reason"] == {"read_failed": 4}
    # Every reason the job can write has its text and a fix that clears it.
    for reason in {
        *got["unknown_reason"].values(),
        "timeout",
        "read_failed",
        "internal_error",
        "Inactive",
    }:
        text, fix = CO_ACCOUNT_REASON[reason]
        assert text and fix
    assert "unknown" not in CO_ACCOUNT_REASON  # split by cause
    assert "2.0.4" in CO_ACCOUNT_REASON["access_denied"][0]
    assert "Update the Cloudoptics stack" in CO_ACCOUNT_REASON["access_denied"][1]
    # #180 re-review 5: a service control policy or a permissions boundary gives the same code.
    denied = " ".join(CO_ACCOUNT_REASON["access_denied"])
    assert "service control polic" in denied and "permissions boundary" in denied
    assert "may be older" in CO_ACCOUNT_REASON["access_denied"][0]
    assert "next month" in CO_ACCOUNT_REASON["throttled"][1]


def test_backtest_copy_covers_every_status_and_price_reason() -> None:
    """Every status the job writes has its text; a couldn't-price month's reason maps to text
    that names what clears it, never a generic line for a reason we know."""
    statuses = set(get_args(BacktestStatus)) - {"reported"}
    assert statuses | {"not_modelled", "not_ready", "timeout", "failed"} <= set(BACKTEST_REASON)
    known = [
        "calibration",
        "price_mapping",
        "list_cost_missing",
        "unmapped_driver",
        "unmatched_lines",
        "not_modelled",
        "couldnt_price",
        "no_sku",
        "many_skus",
        "region_missing",
        "stale",
        "refresh_failed",
        "tiered",
    ]
    for key in known:
        assert backtest_price_reason(key) != BACKTEST_PRICE_REASON["other"], key
    assert backtest_price_reason("something new") == BACKTEST_PRICE_REASON["other"]
    assert "Reload" in backtest_price_reason("list_cost_missing")[1]
    assert "changed" in backtest_price_reason("price_mapping")[0]


def test_report_copy_shows_no_code_names() -> None:
    """#180 round 4 N9: text shown to people never carries a code name (``BACKTEST_...``)."""
    from cloudoptics.costmap.report import copy as report_copy

    for name in dir(report_copy):
        table = getattr(report_copy, name)
        if not (name.isupper() and isinstance(table, Mapping)):
            continue
        for key, value in table.items():
            texts = value if isinstance(value, tuple) else (value,)
            for text in texts:
                if isinstance(text, str):
                    assert not re.search(r"\b[A-Z][A-Z0-9]*_[A-Z0-9_]+\b", text), (name, key)


def test_backtest_month_reasons_have_honest_text() -> None:
    """#180 re-review 1: every reason a month is not comparable has its text, and none (nor
    "not billed") claims the workload wasn't running: we only know what the bill shows."""
    reasons = {
        *deploy_jobs.UNSTABLE_REASON.values(),
        deploy_jobs.UNMAPPED_IDS,
        "function_ids_changed",
        "instances_unseen",
        "counts_over_limit",
        "instances_changed",
        "bill_incomplete",
        "map_older",
        "lines_not_mapped",
        "no_complete_bill",
    }
    assert reasons <= set(BACKTEST_MONTH_REASON)
    assert "map is refreshed" in BACKTEST_MONTH_REASON["map_older"][1]
    # The read limit's reason sends an admin to raise it, not to group metrics.
    text, fix = BACKTEST_MONTH_REASON["counts_over_limit"]
    assert "read limit" in text and "Raise the limit" in fix and "group metrics" not in fix
    # Judges follow-up F: compared once we have processed a complete day, not on delivery.
    assert BACKTEST_MONTH_REASON["no_complete_bill"][1].endswith(
        "once the first complete day of the bill has been processed."
    )
    for text, fix in [*BACKTEST_MONTH_REASON.values(), BACKTEST_REASON["not_billed"]]:
        assert text and fix
        assert "wasn't running" not in text + fix
    assert "task" in BACKTEST_MONTH_REASON["ecs_tasks"][0]
    # #180 re-review 2: replacement, not absence.
    assert "first billed" in BACKTEST_MONTH_REASON["instances_changed"][0]
    assert "Stopping and starting" in BACKTEST_MONTH_REASON["instances_changed"][1]


class Sessions:
    """An assumed session whose Compute Optimizer client answers per Region."""

    def __init__(self, by_region: dict[str, list[tuple[str, Any]]]) -> None:
        self.by_region = by_region

    def client(self, service: str, region: str = "us-east-1") -> Any:
        return Session(self.by_region[region]).client(service, region)


async def test_acceptance_counts_recent_runs_only(  # type: ignore[no-untyped-def]
    client: AsyncClient,
    login,
    owner_sql,
    monkeypatch,
    staff_email: str,  # noqa: F811
) -> None:
    """#180 review M2: a connection whose newest run is older than 45 days (no longer judged)
    is not counted on the acceptance page."""
    monkeypatch.setattr(get_settings(), "costmap_deploy", True)
    staff = await login(staff_email, mfa=True)
    before = (await client.get(PATH, headers=staff)).json()["judgeA"]
    tenant, _, conn = await judged_workspace(client, login, owner_sql, monkeypatch)
    stale = {"schema": "judge-a-1", "confirmed": 7, "judged": 7, "within": 7}
    add_run(owner_sql, tenant, conn, "present", stale, datetime.now(UTC) - timedelta(days=60))
    after = (await client.get(PATH, headers=staff)).json()["judgeA"]
    assert after["confirmed"] == before["confirmed"]
    add_run(owner_sql, tenant, conn, "present", stale, datetime.now(UTC) - timedelta(days=10))
    recent = (await client.get(PATH, headers=staff)).json()["judgeA"]
    assert recent["confirmed"] - before["confirmed"] == 7
