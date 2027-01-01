"""Stay and tune: M13-M23 against the tuned present (plan Task 19, ADR-024 §5; S40, S44, S45, S49).

Each move has a fixture ``fixtures/deploy/tune_m*.json`` with its inputs and a hand-computed
detect and likely (P50) saving (its ``_about`` shows the sums). Every draw of the shared draws
here is the same month, so P10 = P50 = P90 and the hand sums are exact. Rates are fake Price
List rows (none is an AWS price).
"""

from __future__ import annotations

import inspect
import json
import re
from collections.abc import Callable, Mapping
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from deploy_helpers import (
    EC2_T3_LARGE,
    FARGATE_ARM_GB,
    FARGATE_ARM_VCPU,
    FARGATE_GB,
    FARGATE_VCPU,
    REGION,
    TODAY,
    ec2_rows,
    lambda_rows,
    row,
    static,
)
from deploy_helpers import workload as make_workload

from cloudoptics.costmap.deploy import tune
from cloudoptics.costmap.deploy.draws import (
    PROFILE_OUTDATED,
    PROFILE_OUTDATED_OVER_LIMIT,
    PROFILE_OUTDATED_STOPPED,
    SharedDraws,
)
from cloudoptics.costmap.deploy.gate import GateResult
from cloudoptics.costmap.deploy.simulate import SCALING_CHECK
from cloudoptics.costmap.deploy.tune import (
    BILL_BASED,
    TUNE_ORDER,
    MoveEval,
    draws_or_reason,
    evaluate_tune,
    reason_text,
    tuned_present,
)
from cloudoptics.costmap.deploy.types import (
    Answers,
    CouldntCheck,
    DeployContext,
    Held,
    OptionConfig,
    ScalingRule,
    UnitSize,
)
from cloudoptics.costmap.moves.catalogue import load_moves
from cloudoptics.costmap.options.catalogue import load_catalogue
from cloudoptics.costmap.options.rates import RateCard, SpotPoint
from cloudoptics.costmap.profile.calibrate import Calibration
from cloudoptics.costmap.profile.features import Features
from cloudoptics.costmap.report.copy import TUNE_BEFORE, TUNE_REASON

FIXTURES = Path(__file__).parent / "fixtures" / "deploy"
CAT = load_catalogue()
MOVES = load_moves()
N = 8
PASS = GateResult("pass", Decimal("0.01"), Decimal("0.95"), None)
FAIL = GateResult("fail", Decimal("0.2"), Decimal("0.95"), "eps")
NOT_JUDGED = GateResult("not_judged", None, Decimal("0.5"), "coverage")
FETCHED = datetime(2026, 12, 21, tzinfo=UTC)
NAMES = ("m13", "m14", "m15", "m16", "m17", "m18", "m19", "m20", "m21", "m22", "m23")
BANNED = ("finops", "topology", "allocation key", "showback", "monte carlo", "p50", "missing")


def fixture(name: str) -> dict[str, Any]:
    data: dict[str, Any] = json.loads((FIXTURES / f"tune_{name}.json").read_text("utf-8"))
    return data


#: (type, $/h, vCPU, GiB) of the M19 twin tests (#176 review I4): x86 types and Graviton
#: candidates. Sizes and memory follow the instance types; the rates are made up, and two
#: are set to catch a rule that slips: m6g.metal is cheaper than m6g.16xlarge (same vCPUs and
#: memory, another size) and r6g.large than r6gd.large (another options letter).
GRAVITON = (
    ("m4.large", "0.1", 2, 8),
    ("m5.large", "0.096", 2, 8),
    ("m7i.large", "0.1008", 2, 8),
    ("r5d.large", "0.144", 2, 16),
    ("c5n.large", "0.108", 2, 5.25),
    ("m5.16xlarge", "3.072", 64, 256),
    ("t2.large", "0.0928", 2, 8),
    ("m6g.large", "0.077", 2, 8),
    ("m7g.large", "0.0816", 2, 8),
    ("m8g.large", "0.0898", 2, 8),
    ("r6g.large", "0.1008", 2, 16),
    ("r6gd.large", "0.1152", 2, 16),
    ("c6gn.large", "0.0864", 2, 4),
    ("t4g.micro", "0.0084", 2, 1),
    ("m6g.16xlarge", "2.464", 64, 256),
    ("m6g.metal", "2.4", 64, 256),
)


def graviton_rows() -> list[Any]:
    out = []
    for name, usd, vcpu, mem in GRAVITON:
        attrs = {
            **EC2_T3_LARGE,
            "instanceType": name,
            "usagetype": f"BoxUsage:{name}",
            "vcpu": str(vcpu),
            "memory": f"{mem:g} GiB",
        }
        out.append(row("AmazonEC2", f"SKU-{name}", usd, attrs))
    return out


def rates() -> RateCard:
    t4g = {**EC2_T3_LARGE, "instanceType": "t4g.large", "usagetype": "BoxUsage:t4g.large"}
    m5 = {**EC2_T3_LARGE, "instanceType": "t4g.medium", "usagetype": "BoxUsage:t4g.medium"}
    m5.update({"memory": "4 GiB"})

    def fargate(kind: str, arch: str, usd: str) -> Any:
        # The real row shapes (deploy_helpers): Arm rows have their own usage type and
        # cpuArchitecture "ARM"; x86 rows have no cpuArchitecture attribute.
        attrs = {
            ("vCPU", "x86_64"): FARGATE_VCPU,
            ("GB", "x86_64"): FARGATE_GB,
            ("vCPU", "arm64"): FARGATE_ARM_VCPU,
            ("GB", "arm64"): FARGATE_ARM_GB,
        }[(kind, arch)]
        return row("AmazonECS", f"SKU-FG-{kind}-{arch}", usd, attrs)

    def rds(sku: str, usd: str, attrs: Mapping[str, str], unit: str) -> Any:
        return row("AmazonRDS", sku, usd, attrs, unit=unit)

    rows = [
        *ec2_rows(),
        row("AmazonEC2", "SKU-T4GL", "0.0672", t4g),
        row("AmazonEC2", "SKU-T4GM", "0.0336", m5),
        *graviton_rows(),
        fargate("vCPU", "x86_64", "0.04"),
        fargate("GB", "x86_64", "0.004"),
        fargate("vCPU", "arm64", "0.032"),
        fargate("GB", "arm64", "0.0035"),
        *lambda_rows(),
        row("AmazonEKS", "SKU-EKS-STD", "0.10", {"usagetype": "USE1-AmazonEKS-Hours:perCluster"}),
        row(
            "AmazonEKS",
            "SKU-EKS-EXT",
            "0.60",
            {"usagetype": "USE1-AmazonEKS-Hours:extendedSupport"},
        ),
        # Real us-east-1 rows (AmazonRDS 20261218175724; tests/fixtures/pricing/
        # price_list_rds_four_regions.json, PRICES-2): each engine and storage configuration
        # has its own instance product; storage and I/O are priced from the "Any" engine rows.
        *(
            rds(
                sku,
                usd,
                {
                    "productFamily": "Database Instance",
                    "instanceType": "db.r6g.large",
                    "databaseEngine": engine,
                    "usagetype": f"{usage}:db.r6g.large",
                },
                "Hrs",
            )
            for sku, usd, engine, usage in (
                ("SVB4AAU3H83DPGMK", "0.26", "Aurora MySQL", "InstanceUsage"),
                ("WJD7AAF57MBUC6E6", "0.338", "Aurora MySQL", "InstanceUsageIOOptimized"),
                ("4U9P9G87PY8QVQH5", "0.26", "Aurora PostgreSQL", "InstanceUsage"),
                ("7CFEGM5J3GVAWQ6J", "0.338", "Aurora PostgreSQL", "InstanceUsageIOOptimized"),
            )
        ),
        rds(
            "VCW4CP6PUZ5JN68T",
            "0.10",
            {
                "productFamily": "Database Storage",
                "databaseEngine": "Any",
                "usagetype": "Aurora:StorageUsage",
            },
            "GB-Mo",
        ),
        rds(
            "657RUPPEV3YQSGDA",
            "0.225",
            {
                "productFamily": "Database Storage",
                "databaseEngine": "Any",
                "usagetype": "Aurora:IO-OptimizedStorageUsage",
            },
            "GB-Mo",
        ),
        rds(
            "Z9GWDW2S5DY72YDV",
            "0.0000002",
            {
                "productFamily": "System Operation",
                "databaseEngine": "Any",
                "usagetype": "Aurora:StorageIOUsage",
            },
            "IOs",
        ),
    ]
    before = datetime(2026, 11, 1, tzinfo=UTC)
    spot = [
        SpotPoint(REGION, "use1-az1", "t3.large", "Linux/UNIX", before, Decimal("0.03")),
        SpotPoint(REGION, "use1-az1", "t4g.large", "Linux/UNIX", before, Decimal("0.025")),
    ]
    return RateCard(rows=rows, spot=spot, today=TODAY, spot_fetched={REGION: FETCHED})


def demand(spec: Mapping[str, Any]) -> list[float]:
    day = [spec["busy"]] * spec["busy_hours"] + [spec["quiet"]] * (24 - spec["busy_hours"])
    return day * 30


def present_of(spec: Mapping[str, Any] | None) -> OptionConfig | CouldntCheck:
    if spec is None:
        return CouldntCheck("not_modelled", "this kind of workload isn't modelled yet")
    vcpu, mem, label = spec["unit"]
    context: tuple[tuple[str, str], ...] = ()
    if "instance_type" in spec:
        context = (("$instance_type", spec["instance_type"]), ("$operating_system", "Linux"))
    return OptionConfig(
        option_id=spec["option_id"],
        variant=spec["variant"],
        unit=UnitSize(vcpu, mem, label),
        floor_how=(spec["min"],) * 168,
        ceiling=spec["max"],
        rule=ScalingRule(**spec["rule"]),
        min_units=spec["min"],
        mem_gb=None,
        provisioned_concurrency=0,
        front_door="none",
        price_context=context,
        platform="linux",
    )


def _bill(raw: Mapping[str, Any]) -> dict[str, Any]:
    return {k: v if isinstance(v, bool) else Decimal(str(v)) for k, v in raw.items()}


def build(name: str, *, off: bool = False, **over: Any) -> DeployContext:
    fx = fixture(name)
    features = dict(fx.get("features") or {})
    extra = dict(fx.get("extra") or {})
    static_over = dict(fx.get("static") or {})
    bill = dict(fx.get("bill") or {})
    if off:
        features.update(fx["off"].get("features") or {})
        extra.update(fx["off"].get("extra") or {})
        static_over.update(fx["off"].get("static") or {})
        bill.update(fx["off"].get("bill") or {})
    kind = fx["workload"]
    calib = Calibration(a=0.0, b=fx.get("b", 1.0), r2=0.95, se_b=0.01, n=672, se_b_hac=0.01)
    ctx = DeployContext(
        workload=make_workload(kind=kind, primary=f"aws:111122223333:us-east-1:{kind}:app"),
        features=Features(**features),
        static=static(**static_over),
        calib=calib,
        present=present_of(fx["present"]),
        scaling_coverage="ok",
        answers=Answers(**fx["answers"]),
        rates=rates(),
        catalogue=CAT,
        moves=MOVES,
        held=(),
        region=REGION,
        day_rate_usd=None,
        demand_h=tuple(demand(fx["demand"])),
        weekday_h=(True,) * 720,
        bill=_bill(bill),
        extra_facts=extra,
    )
    return replace(ctx, **over) if over else ctx


def shared_for(ctx: DeployContext) -> SharedDraws:
    month = np.asarray(ctx.demand_h, dtype=np.float64)
    b = ctx.calib.b if ctx.calib else 0.0
    return SharedDraws(months=np.tile(month, (N, 1)), b=np.full(N, b), eps=np.zeros(N))


def run(
    ctx: DeployContext,
    only: tuple[str, ...] | None = None,
    gate: GateResult = PASS,
    shared: SharedDraws | CouldntCheck | None = None,
) -> dict[str, MoveEval]:
    got = evaluate_tune(ctx, shared_for(ctx) if shared is None else shared, gate=gate, only=only)
    return {e.move_id: e for e in got}


def _detect(name: str) -> Callable[[], None]:
    def test() -> None:
        move = name.upper()
        assert move in run(build(name), (move,))
        assert move not in run(build(name, off=True), (move,))

    test.__name__ = f"test_{name}_detect"
    return test


def _saving(name: str) -> Callable[[], None]:
    def test() -> None:
        move = name.upper()
        want = fixture(name)["expect"]
        got = run(build(name), (move,))[move]
        assert got.status == want["status"], got
        assert got.confidence == want["confidence"]
        if want["saving_p50"] is None:
            assert got.saving is None
            assert got.reason_key == want["reason_key"]
        else:
            assert got.saving is not None
            assert got.saving.p50 == Decimal(want["saving_p50"])
            assert got.saving.p10 <= got.saving.p50 <= got.saving.p90
        assert got.effort_days == tuple(float(x) for x in MOVES.moves[move].effort_days or ())
        assert got.workload_id == build(name).workload.workload_id

    test.__name__ = f"test_{name}_saving"
    return test


for _name in NAMES:
    globals()[f"test_{_name}_detect"] = _detect(_name)
    globals()[f"test_{_name}_saving"] = _saving(_name)


def test_order_and_bill_based_constants() -> None:
    assert TUNE_ORDER == (
        "M13",
        "M14",
        "M15",
        "M16",
        "M18",
        "M20",
        "M21",
        "M22",
        "M23",
        "M19",
        "M17",
    )
    assert frozenset({"M19", "M21", "M22", "M23"}) == BILL_BASED
    assert set(TUNE_ORDER) == {m for m, mv in MOVES.moves.items() if mv.kind == "tune"}


def test_m13_couldnt_check_on_old_template() -> None:
    old: dict[str, object] = {k: None for k in fixture("m13")["extra"] if k.startswith("scaling.")}
    asg = build("m13", present=SCALING_CHECK, scaling_coverage="template_too_old", extra_facts=old)
    got = run(asg)["M13"]
    assert got.status == "couldnt_check"
    assert "2.3.0" in reason_text(got.reason_key or "")
    assert got.saving is None
    for name, move in (("m21", "M21"), ("m22", "M22"), ("m23", "M23")):
        other = build(name, scaling_coverage="template_too_old")
        assert run(other)[move].status == "recommended", move


def test_m16_degrades_to_warmup_then_couldnt_check() -> None:
    extra = dict(fixture("m16")["extra"])
    extra["scaling.boot_time_s"] = None
    extra["scaling.default_warmup_s"] = 400.0
    got = run(build("m16", extra_facts=extra), ("M16",))["M16"]
    assert got.confidence == "low"
    assert got.status == "listed" and got.reason_key == "low_confidence"
    assert got.saving is not None and got.saving.p50 == Decimal("87.904000")
    assert any("warmup" in line for line in got.before_you_move)
    extra["scaling.default_warmup_s"] = None
    got = run(build("m16", extra_facts=extra), ("M16",))["M16"]
    assert got.status == "couldnt_check" and got.reason_key == "boot_time"
    assert got.saving is None


def test_m17_hidden_until_question_5() -> None:
    answers = replace(build("m17").answers, replaceable=None)
    got = run(build("m17", answers=answers), ("M17",))["M17"]
    assert got.status == "couldnt_check"
    assert got.reason_key == "answer_q5"
    assert "question 5" in reason_text("answer_q5")
    answers = replace(answers, replaceable="no")
    got = run(build("m17", answers=answers), ("M17",))["M17"]
    assert got.status == "blocked" and got.saving is None


def test_m19_before_m17_on_same_instances() -> None:
    ctx = build(
        "m17",
        static=static(
            platform="linux", arch="x86_64", nonroot_volumes=0, single_instance=False, in_asg=True
        ),
    )
    got = evaluate_tune(ctx, shared_for(ctx), gate=PASS, only=("M17", "M19"))
    assert [e.move_id for e in got] == ["M19", "M17"]
    m19, m17 = got
    assert m19.status == "recommended" and m19.config_after is not None
    assert m19.config_after.context["$instance_type"] == "t4g.large"
    # Spot priced on the Arm type: 360 h x (0.0672 - 0.025) = 15.192 over 720 h, 15.403 a month
    assert m17.saving is not None and m17.saving.p50 == Decimal("15.403000")


def test_tune_moves_compound_not_double_counted() -> None:
    ctx = build(
        "m14",
        features=Features(
            diurnal_amplitude=2.0,
            weekend_ratio=1.0,
            history_days=95,
            floor_util=0.3,
            peak_to_mean_h=2.0,
        ),
    )
    alone = run(ctx, ("M18",))["M18"]
    assert alone.saving is not None and alone.saving.p50 == Decimal("30.368000")
    both = run(ctx, ("M14", "M18"))
    assert both["M14"].status == "recommended"
    m18 = both["M18"]
    assert m18.saving is not None and m18.saving.p50 == Decimal("0.000000")
    assert m18.status == "listed" and m18.reason_key == "no_saving"


@pytest.mark.parametrize("gate", [FAIL, NOT_JUDGED], ids=["fail", "not_judged"])
def test_bill_based_moves_survive_gate_fail(gate: GateResult) -> None:
    for name in ("m13", "m14", "m15", "m16", "m17", "m18", "m20"):
        move = name.upper()
        got = run(build(name), (move,), gate=gate)[move]
        assert got.status == "listed" and got.reason_key == "gate_failed", move
        assert got.saving is None
    for name in ("m21", "m22", "m23"):
        move = name.upper()
        want = fixture(name)["expect"]
        got = run(build(name), (move,), gate=gate)[move]
        assert got.status == "recommended", move
        assert got.saving is not None and got.saving.p50 == Decimal(want["saving_p50"])
    # M19 keeps its bill-based saving (billed instance-hours), not the simulated present's.
    got = run(build("m19"), ("M19",), gate=gate)["M19"]
    assert got.status == "recommended"
    assert got.saving is not None
    assert got.saving.p50 == Decimal(fixture("m19")["expect"]["bill_saving_p50"])


def test_m15_no_saving_before_forecast_measured() -> None:
    got = run(build("m15"), ("M15",))["M15"]
    assert got.saving is None and got.payback is None
    assert got.reason_key == "forecast_first"
    assert "7 days" in reason_text("forecast_first")


def test_no_up_to_figure_in_any_saving() -> None:
    src = inspect.getsource(tune)
    assert not re.search(r"up to \d", src, re.IGNORECASE)
    assert "claims" not in src  # savings never read a move's AWS claim
    for name in NAMES:
        for e in run(build(name)).values():
            assert e.saving is None or isinstance(e.saving.p50, Decimal)
            for line in e.before_you_move:
                assert not re.search(r"up to \d", line, re.IGNORECASE)


def test_profile_outdated_maps_reason_keys() -> None:
    ctx = build("m18")
    old = replace(ctx.calib, se_b_hac=None)  # type: ignore[type-var]
    hours = list(range(24)) * 30

    def draws(**kw: bool) -> SharedDraws | CouldntCheck:
        return draws_or_reason(
            ctx.workload.workload_id,
            ctx.demand_h,
            ctx.weekday_h,
            hours,
            old,
            0.01,
            **kw,
        )

    assert isinstance(draws(running=True, over_limit=False), CouldntCheck)
    assert draws(running=True, over_limit=False).reason_key == PROFILE_OUTDATED  # type: ignore[union-attr]
    assert draws(running=False, over_limit=False).reason_key == PROFILE_OUTDATED_STOPPED  # type: ignore[union-attr]
    assert draws(running=True, over_limit=True).reason_key == PROFILE_OUTDATED_OVER_LIMIT  # type: ignore[union-attr]
    reason = draws(running=True, over_limit=False)
    assert isinstance(reason, CouldntCheck)
    got = run(ctx, shared=reason)
    assert got["M18"].status == "couldnt_check" and got["M18"].reason_key == PROFILE_OUTDATED
    # A bill-based move does not need the draws.
    assert run(build("m22"), shared=reason)["M22"].status == "recommended"
    ok = draws_or_reason(
        ctx.workload.workload_id,
        ctx.demand_h,
        ctx.weekday_h,
        hours,
        ctx.calib,
        0.01,
        running=True,
        over_limit=False,
    )
    assert isinstance(ok, SharedDraws)


def test_conflicting_move_listed_after_a_kept_one() -> None:
    ctx = build(
        "m16",
        answers=Answers(
            live="live",
            downtime="hours",
            sensitivity="internal",
            busiest="business_hours",
            replaceable="yes",
        ),
        static=static(platform="linux", nonroot_volumes=0, single_instance=False, in_asg=True),
        extra_facts={**fixture("m16")["extra"], "node.az_ids": "use1-az1"},
    )
    got = run(ctx, ("M16", "M17"))
    assert got["M16"].status == "recommended"
    assert got["M17"].status == "listed" and got["M17"].reason_key == "conflicts"


def test_answers_needed_unless_safe_without_answers() -> None:
    got = run(build("m14", answers=Answers()), ("M14",))["M14"]
    assert got.status == "couldnt_check" and got.reason_key == "answer_four"
    # M13 is safe without answers; M20's target tracking part is too.
    assert run(build("m13", answers=Answers()), ("M13",))["M13"].status == "recommended"
    m20 = run(build("m20", answers=Answers()), ("M20",))["M20"]
    # Target tracking alone, the floor kept at 4: no saving, nothing to recommend.
    assert m20.status == "listed" and m20.reason_key == "no_saving"


def test_held_commitment_not_carried_lowers_m19_saving() -> None:
    held = Held("ri-1", "ec2_ri", Decimal("0.01"), datetime(2027, 6, 30, tzinfo=UTC), "t3", REGION)
    got = run(build("m19", held=(held,)), ("M19",))["M19"]
    # Worst case: the RI's whole $0.01/h x 730 = $7.30 a month is lost.
    assert got.saving is not None and got.saving.p50 == Decimal("21.900000")
    assert got.stranded_usd is not None and got.stranded_usd > 0
    assert any("reservation" in line for line in got.before_you_move)
    # A Compute Savings Plan carries over to Graviton: nothing lost.
    sp = replace(held, kind="compute_sp", family=None)
    got = run(build("m19", held=(sp,)), ("M19",))["M19"]
    assert got.saving is not None and got.saving.p50 == Decimal("29.200000")


def test_one_off_and_payback_with_a_day_rate() -> None:
    no_rate = run(build("m19"), ("M19",))["M19"]
    assert no_rate.payback is None
    assert no_rate.one_off is not None  # the cash part: dual run only
    rate = run(build("m19", day_rate_usd=Decimal("500")), ("M19",))["M19"]
    assert rate.payback is not None and rate.payback.p50 is not None
    assert rate.one_off is not None and rate.one_off.p50 > no_rate.one_off.p50


def test_tuned_present_applies_kept_moves() -> None:
    ctx = build(
        "m14",
        features=Features(
            diurnal_amplitude=2.0,
            weekend_ratio=1.0,
            history_days=95,
            floor_util=0.3,
            peak_to_mean_h=2.0,
        ),
    )
    evals = evaluate_tune(ctx, shared_for(ctx), gate=PASS)
    after = tuned_present(ctx, evals, n=N)
    assert isinstance(after.config, OptionConfig)
    assert min(after.config.floor_how) == 2 and max(after.config.floor_how) == 3
    assert after.offset_moves == ()  # every kept move here changes the configuration
    nothing = tuned_present(ctx, [], n=N)
    assert nothing.config == ctx.present
    assert nothing.offset_draws.shape == (N,) and not nothing.offset_draws.any()


def test_tuned_present_carries_spot_and_bill_savings_per_draw() -> None:
    """#176 review I1 (A7): a kept M17 leaves the configuration On-Demand and a kept bill-based
    move has no configuration, so their savings ride along per draw (same draws): the tuned
    present's month is the configuration's month minus them, and a re-platform saving measured
    from it is never counted twice."""
    ctx = build("m17")
    evals = evaluate_tune(ctx, shared_for(ctx), gate=PASS, only=("M17",))
    (m17,) = evals
    assert m17.status == "recommended" and m17.saving_draws is not None
    tp = tuned_present(ctx, evals, n=N)
    assert tp.config == ctx.present
    assert tp.offset_moves == ("M17",)
    assert np.array_equal(tp.offset_draws, m17.saving_draws)
    present_month = np.full(N, 149.76)  # 1,800 instance-hours x $0.0832
    assert np.allclose(tp.month(present_month), present_month - m17.saving_draws)
    m22 = build("m22")
    evals = evaluate_tune(m22, shared_for(m22), gate=PASS, only=("M22",))
    tp = tuned_present(m22, evals, n=N)
    assert tp.offset_moves == ("M22",) and float(tp.offset_draws[0]) == 360.0


def test_tune_is_deterministic() -> None:
    a = evaluate_tune(build("m14"), shared_for(build("m14")), gate=PASS)
    b = evaluate_tune(build("m14"), shared_for(build("m14")), gate=PASS)
    assert [(e.move_id, e.status, e.saving, e.reason_key) for e in a] == [
        (e.move_id, e.status, e.saving, e.reason_key) for e in b
    ]


def test_every_reason_has_text_without_banned_words() -> None:
    keys: set[str] = set()
    for name in NAMES:
        for e in run(build(name)).values():
            if e.reason_key:
                keys.add(e.reason_key)
    keys |= set(tune.REASONS)
    for key in sorted(keys):
        text = reason_text(key).lower()
        assert text, key
        for word in BANNED:
            assert word not in text, (key, word)


def test_scaling_facts_from_the_map_role_reads() -> None:
    from cloudoptics.costmap.model import ScalingRow

    node = "aws:111122223333:us-east-1:asg:web"
    start = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)
    launches = [
        {
            "StatusCode": "Successful",
            "Description": "Launching a new EC2 instance: i-1",
            "StartTime": start,
            "EndTime": start.replace(minute=6, second=40),
        },
        {
            "StatusCode": "Successful",
            "Description": "Launching a new EC2 instance: i-2",
            "StartTime": start,
            "EndTime": start.replace(minute=5),
        },
        {
            "StatusCode": "Successful",
            "Description": "Terminating EC2 instance: i-0",
            "StartTime": start,
            "EndTime": start.replace(minute=30),
        },
        {
            "StatusCode": "Failed",
            "Description": "Launching a new EC2 instance",
            "StartTime": start,
            "EndTime": start.replace(minute=50),
        },
    ]
    rows = [
        ScalingRow(
            node,
            "asg",
            {
                "MinSize": 3,
                "DefaultInstanceWarmup": 120,
                "Instances": [{"InstanceId": "i-1"}, {"InstanceId": "i-2"}],
            },
            "ok",
        ),
        ScalingRow(node, "asg_policies", {"items": [{"PolicyType": "StepScaling"}]}, "ok"),
        ScalingRow(node, "asg_activities", {"items": launches}, "ok"),
        ScalingRow(node, "asg_scheduled", {}, "denied"),
    ]
    got = tune.scaling_facts(rows, "asg")
    assert got["scaling.has_target_tracking"] is False
    assert got["scaling.has_step_or_simple"] is True
    assert got["scaling.warmup_configured"] is True and got["scaling.default_warmup_s"] == 120.0
    assert got["scaling.instances"] == 2 and got["scaling.min_capacity"] == 3
    assert got["scaling.boot_time_s"] == 350.0  # median of 400 s and 300 s
    assert "scaling.has_schedule" not in got  # not read: unknown, never "no schedule"


def test_m17_reservation_on_the_on_demand_base_is_not_lost() -> None:
    """#176 review B1: an RI that covers exactly the 2-unit On-Demand base still covers it after
    M17 (only the units above the base move to Spot), so nothing is lost: the saving stays the
    fixture's 360 h x (0.0832 - 0.03) = $19.152 over 720 h, $19.418 a 730-hour month."""
    base_hourly = Decimal("0.1664")  # 2 x t3.large at 0.0832
    held = Held("ri-base", "ec2_ri", base_hourly, datetime(2027, 6, 30, tzinfo=UTC), "t3", REGION)
    bill = {**_bill(fixture("m17").get("bill") or {}), "commitment_covered_usd": Decimal("119.808")}
    got = run(build("m17", held=(held,), bill=bill), ("M17",))["M17"]
    assert got.saving is not None and got.saving.p50 == Decimal("19.418000"), got.saving
    assert got.status == "recommended"
    assert not got.stranded_usd
    # Covered beyond the base: only the part above it (capped at what moves) is lost.
    bill["commitment_covered_usd"] = Decimal("131.472")  # $10 above the base's 730-hour month
    got = run(build("m17", held=(replace(held, hourly_usd=Decimal("0.5")),), bill=bill), ("M17",))[
        "M17"
    ]
    assert got.saving is not None
    assert got.saving.p50 == Decimal("19.418000") - Decimal("10.000000")
    # Never more than what moves: 365 h x $0.0832 = $30.368 a 730-hour month, however much is
    # covered.
    bill["commitment_covered_usd"] = Decimal("1000")
    got = run(build("m17", held=(replace(held, hourly_usd=Decimal("2")),), bill=bill), ("M17",))[
        "M17"
    ]
    assert got.saving is not None
    assert got.saving.p50 == Decimal("19.418000") - Decimal("30.368000")


def test_m17_not_shown_on_a_group_with_a_warm_pool() -> None:
    """#176 review B2: "Warm pools don't support Spot Instances within mixed instance groups."
    (ec2-auto-scaling-warm-pools.html, read 22 Dec 2026). Unread, it is couldn't check."""
    extra = {**fixture("m17")["extra"], "scaling.has_warm_pool": True}
    assert "M17" not in run(build("m17", extra_facts=extra), ("M17",))
    extra["scaling.has_warm_pool"] = None
    got = run(build("m17", extra_facts=extra), ("M17",))["M17"]
    assert got.status == "couldnt_check" and got.reason_key == "scaling"


def test_m17_commitment_loss_comes_off_the_saving() -> None:
    """#176 review I6: a reservation that covers more than the On-Demand base loses what covered
    the units moving to Spot. Not knowing how much it covers, the worst case: all it can,
    here more than the $30.368 that moves, so the whole of that is lost."""
    held = Held("ri-big", "ec2_ri", Decimal("0.3"), datetime(2027, 6, 30, tzinfo=UTC), "t3", REGION)
    got = run(build("m17", held=(held,)), ("M17",))["M17"]
    assert got.saving is not None
    assert got.saving.p50 == Decimal("19.418000") - Decimal("30.368000")
    assert got.status == "listed" and got.reason_key == "costs_more"
    assert got.stranded_usd is not None and got.stranded_usd > 0
    assert any("couldn't see how much" in line for line in got.before_you_move)


def test_m22_unknown_until_the_bill_is_read() -> None:
    """#176 review I2: extended-support hours missing from a bill that was read are none; from a
    bill not read yet they are unknown, so M22 is couldn't check "bill" (like M21 and M23)."""
    got = run(build("m22", bill={}), ("M22",))["M22"]
    assert got.status == "couldnt_check" and got.reason_key == "bill"
    assert "M22" not in run(build("m22", bill={"read": True}), ("M22",))
    assert (
        run(build("m22", bill={"read": True, "extended_support_hours": Decimal(720)}))["M22"].status
        == "recommended"
    )
    # Only an EKS cluster can be on extended support: other workloads never show M22.
    assert "M22" not in run(build("m14", bill={}))


def test_snapshot_facts_unread_name_what_clears_them() -> None:
    """#176 review I3, plan Task 25: the report job now reads the AZs, root-volume size and DB
    class from the snapshot, so an unknown one is the snapshot's to clear: a map refresh (the
    volumes one while the servers run), never "not read yet"."""
    extra = {k: v for k, v in fixture("m17")["extra"].items() if k != "node.az_ids"}
    got = run(build("m17", extra_facts=extra), ("M17",))["M17"]
    assert (got.status, got.reason_key) == ("couldnt_check", "snapshot")
    extra = {k: v for k, v in fixture("m16")["extra"].items() if k != "node.ebs_gb_per_instance"}
    got = run(build("m16", extra_facts=extra), ("M16",))["M16"]
    assert (got.status, got.reason_key) == ("couldnt_check", "volumes")
    extra = {k: v for k, v in fixture("m23")["extra"].items() if k != "node.db_class"}
    got = run(build("m23", extra_facts=extra), ("M23",))["M23"]
    assert (got.status, got.reason_key) == ("couldnt_check", "snapshot")
    for key in ("snapshot", "volumes"):
        assert "refresh the map" in reason_text(key).lower()
    assert "not_read_yet" not in TUNE_REASON


def test_m23_prices_the_clusters_own_engine() -> None:
    """PRICES-2: Aurora MySQL and Aurora PostgreSQL are separate instance products (real
    us-east-1 rows, the same price today), so M23 prices the cluster's own engine: with only
    one engine's rows cached, that engine's cluster prices and the other's says couldn't price,
    never the other engine's price (review #262 N9). An engine not read, or one that is not
    Aurora MySQL or PostgreSQL, is the snapshot's to clear."""
    extra = fixture("m23")["extra"]
    full = rates()
    for engine, listed, other in (
        ("aurora-postgresql", "Aurora PostgreSQL", "aurora-mysql"),
        ("aurora-mysql", "Aurora MySQL", "aurora-postgresql"),
    ):
        rows = [
            r
            for r in full.rows
            if r.attrs.get("productFamily") != "Database Instance"
            or r.attrs.get("databaseEngine") == listed
        ]
        card = replace(full, rows=rows)
        got = run(
            build("m23", rates=card, extra_facts={**extra, "node.db_engine": engine}), ("M23",)
        )
        assert got["M23"].status == "recommended", engine
        assert str(got["M23"].saving.p50) == fixture("m23")["expect"]["saving_p50"]  # type: ignore[union-attr]
        got = run(
            build("m23", rates=card, extra_facts={**extra, "node.db_engine": other}), ("M23",)
        )
        assert got["M23"].status == "couldnt_price", other
    for engine in (None, "", "aurora", "mysql"):
        facts = {**extra, "node.db_engine": engine}
        got = run(build("m23", extra_facts=facts), ("M23",))
        assert (got["M23"].status, got["M23"].reason_key) == ("couldnt_check", "snapshot"), engine


def test_tune_facts_are_declared() -> None:
    """#176 review I3: every fact the tune moves read is in facts.yaml with a source."""
    from cloudoptics.costmap.options.expr import fact_specs

    specs = fact_specs()
    for name in (
        "node.az_ids",
        "node.ebs_gb_per_instance",
        "node.db_class",
        "node.db_engine",
        "scaling.default_warmup_s",
        "bill.read",
    ):
        assert name in specs, name


def _on(itype: str) -> OptionConfig:
    vcpu, mem = next(((v, m) for n, _, v, m in GRAVITON if n == itype), (2, 8))  # t3.large
    present = present_of(fixture("m19")["present"])
    assert isinstance(present, OptionConfig)
    context = (("$instance_type", itype), ("$operating_system", "Linux"))
    return replace(present, unit=UnitSize(float(vcpu), float(mem), itype), price_context=context)


def _twin(itype: str) -> str | None:
    got = run(build("m19", present=_on(itype)), ("M19",), gate=FAIL).get("M19")
    if got is None:
        return None
    assert got.config_after is not None, got
    return got.config_after.context["$instance_type"]


@pytest.mark.parametrize(
    ("x86", "arm"),
    [
        ("m5.large", "m6g.large"),  # the cheapest of m6g, m7g and m8g
        ("m4.large", "m6g.large"),  # never the cheaper t4g.large: another series
        ("m7i.large", "m7g.large"),  # the same generation or newer first: not m6g
        ("r5d.large", "r6gd.large"),  # the same options (d), not the cheaper r6g
        ("m5.16xlarge", "m6g.16xlarge"),  # the same size, not the cheaper metal
        ("c5n.large", None),  # c6gn.large has 4 GiB, not 5.25: no twin, M19 not shown
        ("t3.large", "t4g.large"),
    ],
)
def test_m19_graviton_twin(x86: str, arm: str | None) -> None:
    """#176 review I4: the twin is the same series, size and options with "g" and the same vCPUs
    and memory, the same Graviton generation or newer when there is one, the cheapest wins."""
    assert _twin(x86) == arm


def test_m19_detect_reads_its_own_twin_fact() -> None:
    """``price.arm_twin``, not ``price.region_priced`` (a veto's fact)."""
    src = MOVES.moves["M19"].detect
    assert "price.arm_twin" in src and "region_priced" not in src


def test_m19_from_t2_warns_about_unlimited_credits() -> None:
    """T4g launches as unlimited by default, so the switch from t2 can bring surplus-credit
    charges (burstable-performance-instances-unlimited-mode.html, read 22 Dec 2026)."""
    got = run(build("m19", present=_on("t2.large")), ("M19",), gate=FAIL)["M19"]
    assert got.config_after is not None
    assert got.config_after.context["$instance_type"] == "t4g.large"
    assert any("unlimited" in line for line in got.before_you_move)
    other = run(build("m19", present=_on("m5.large")), ("M19",), gate=FAIL)["M19"]
    assert not any("unlimited" in line for line in other.before_you_move)


def test_m14_floor_is_the_95th_percentile_of_each_hour_of_the_week() -> None:
    """#176 review I5: demand that varies within an hour of the week. Busy hours need 3 servers
    in the first week and 2 after, so each busy hour of the week has [3, 2, 2, 2(, 2)]: the 95th
    percentile is 3 (the median would be 2). Floors 3 busy, 2 quiet: 2,160 -> 1,800
    instance-hours, $29.952 over 720 h ($30.368 a 730-hour month). A median floor would give
    1,524 and $52.9152 over 720 h."""
    hours = [
        (10800.0 if d < 7 else 7200.0) if h < 12 else 0.0 for d in range(30) for h in range(24)
    ]
    got = run(build("m14", demand_h=tuple(hours)), ("M14",))["M14"]
    assert got.saving is not None and got.saving.p50 == Decimal("30.368000")


def test_m14_capped_at_medium_until_eight_weeks_are_read() -> None:
    """#176 review I5: M14's percentiles read the stored 30 days, not 8 weeks, so its
    confidence is at most medium whatever the profile's history."""
    got = run(build("m14"), ("M14",))["M14"]
    assert build("m14").features.history_days >= 56
    assert got.confidence == "medium"
    eight_weeks = tuple(build("m14").demand_h) * 2  # 60 days
    got = run(build("m14", demand_h=eight_weeks, weekday_h=(True,) * 1440), ("M14",))["M14"]
    assert got.confidence == "high"


def test_m19_on_an_old_template_is_priced_from_the_snapshot_and_bill() -> None:
    """#176 review minor: a present we couldn't build (scaling settings unread) doesn't stop M19,
    which needs no scaling settings: the snapshot's instance type and the billed instance-hours
    price it (2,000 h x (0.0832 - 0.0672) = $32)."""
    old = {k: None for k in fixture("m19")["extra"] if k.startswith("scaling.")}
    ctx = build(
        "m19",
        present=SCALING_CHECK,
        scaling_coverage="template_too_old",
        extra_facts={**old, "node.instance_type": "t3.large"},
    )
    got = run(ctx, ("M19",), gate=NOT_JUDGED)["M19"]
    assert got.status == "recommended", got
    assert got.saving is not None
    assert got.saving.p50 == Decimal(fixture("m19")["expect"]["bill_saving_p50"])
    assert got.config_after is not None
    assert got.config_after.context["$instance_type"] == "t4g.large"
    # Without the snapshot's instance type it stays couldn't check, with the present's reason.
    got = run(build("m19", present=SCALING_CHECK, extra_facts=old), ("M19",), gate=NOT_JUDGED)[
        "M19"
    ]
    assert (got.status, got.reason_key) == ("couldnt_check", "scaling")


def test_m17_saving_text_matches_one_spot_price_per_report() -> None:
    """#176 review minor: the Spot P50 is one figure per report, not drawn per draw."""
    text = MOVES.moves["M17"].saving
    assert "per draw" not in text and "one figure per report" in text


def test_m23_at_exactly_a_quarter_and_never_costs_more_where_it_is() -> None:
    """#176 review minor: AWS says I/O-Optimized "can reduce your costs when your I/O spending
    is 25% or more" (StorageReliability.html, read 22 Dec 2026), so 25% exactly detects. A
    cluster already on I/O-Optimized that is cheaper there is not shown ("costs more" would
    tell it to stay where it is)."""
    bill = {**_bill(fixture("m23")["bill"]), "io_share": Decimal("0.25")}
    assert run(build("m23", bill=bill), ("M23",))["M23"].status == "recommended"
    on_io = {**bill, "aurora_io_optimized": True}
    assert "M23" not in run(build("m23", bill=on_io), ("M23",))


def test_m23_without_the_class_count_of_the_bill_is_couldnt_check() -> None:
    """Review #262 B1: M23 prices one instance class's hours, so a bill that does not say
    whether it holds one class (``bill.aurora_mixed`` unknown) is couldn't check, never priced
    as if it did."""
    bill = {k: v for k, v in _bill(fixture("m23")["bill"]).items() if k != "aurora_mixed"}
    got = run(build("m23", bill=bill), ("M23",))["M23"]
    assert (got.status, got.reason_key) == ("couldnt_check", "bill")


def test_m18_not_shown_below_28_days() -> None:
    """#176 review minor (§5 M18): below 28 days of history M18 is not shown at all."""
    ctx = build("m18")
    short = replace(ctx.features, history_days=20)
    assert "M18" not in run(build("m18", features=short), ("M18",))
    assert "M18" not in run(build("m18", features=short), ("M18",), gate=FAIL)
    assert "M18" in run(ctx, ("M18",))


def test_m21_leaves_unused_provisioned_concurrency_to_r16() -> None:
    """Review of #235, S1: provisioned concurrency billed with no provisioned duration served
    no request. Rule R16_lambda_provisioned_idle says remove it; M21 (schedule it off in quiet
    hours) would say the opposite, so it says nothing. Any provisioned duration: M21's."""
    bill = dict(fixture("m21")["bill"])
    bill["qty:provisioned_duration_gb_seconds"] = "0"
    assert "M21" not in run(build("m21", bill=_bill(bill)), ("M21",))
    bill["qty:provisioned_duration_gb_seconds"] = "1"
    assert run(build("m21", bill=_bill(bill)), ("M21",))["M21"].status == "recommended"
    # No provisioned concurrency on the bill either: nothing to defer, M21's own outcome.
    bill = {"qty:provisioned_duration_gb_seconds": "0", "qty:provisioned_gb_seconds": "0"}
    assert "M21" in run(build("m21", bill=_bill(bill)), ("M21",))


def test_m21_says_its_amount_is_one_figure_from_the_bill() -> None:
    """#176 review minor: M21's P10, P50 and P90 are one bill figure; the card says so."""
    got = run(build("m21"), ("M21",))["M21"]
    assert got.saving is not None and got.saving.p10 == got.saving.p90
    assert TUNE_BEFORE["bill_figure"] in got.before_you_move


@pytest.mark.parametrize(
    ("warmup", "configured", "seconds"),
    [(0, True, None), (-1, False, None), (None, False, None), (300, True, 300.0)],
)
def test_scaling_facts_warmup(warmup: int | None, configured: bool, seconds: float | None) -> None:
    """#176 review minor. AWS: "specify a value, in seconds, from 0 to 3600. After it's
    enabled, a value of -1 will turn this setting off." (enable-default-instance-warmup.html,
    read 22 Dec 2026). So 0 is set, but is no start time for M16; -1 and absent are not set."""
    from cloudoptics.costmap.model import ScalingRow

    group: dict[str, object] = {"MinSize": 2, "Instances": []}
    if warmup is not None:
        group["DefaultInstanceWarmup"] = warmup
    got = tune.scaling_facts([ScalingRow("n", "asg", group, "ok")], "asg")
    assert got["scaling.warmup_configured"] is configured
    assert got["scaling.default_warmup_s"] == seconds


def test_scaling_facts_simple_scaling_counts_as_step_or_simple() -> None:
    from cloudoptics.costmap.model import ScalingRow

    rows = [ScalingRow("n", "asg_policies", {"items": [{"PolicyType": "SimpleScaling"}]}, "ok")]
    got = tune.scaling_facts(rows, "asg")
    assert got["scaling.has_step_or_simple"] is True
    assert got["scaling.has_target_tracking"] is False
