"""Re-platform moves and the M25 front-door assemblies (plan Task 23, ADR-024 §6.1, §6.2).

Every rate here is made up for the test; none is an AWS price."""

from __future__ import annotations

import re
import uuid
from collections.abc import Mapping
from dataclasses import replace
from decimal import Decimal
from typing import Any

import numpy as np
from deploy_helpers import REGION, TODAY, card, ec2_rows, lambda_rows, row, static
from deploy_helpers import workload as make_workload
from test_deploy_draws import calendar, diurnal, midnight_draws

from cloudoptics.costmap.deploy import replatform as rp
from cloudoptics.costmap.deploy.draws import SharedDraws
from cloudoptics.costmap.deploy.gate import GateResult
from cloudoptics.costmap.deploy.rank import recommend
from cloudoptics.costmap.deploy.replatform import (
    REPLATFORM_MOVES,
    ROUNDTRIP_PAIRS,
    OptionEval,
    couldnt_check_text,
    evaluate_replatform,
    m25_assemblies,
)
from cloudoptics.costmap.deploy.types import (
    Answers,
    CouldntCheck,
    DeployContext,
    OptionConfig,
    ScalingRule,
    UnitSize,
)
from cloudoptics.costmap.deploy.vetoes import confidence_cap
from cloudoptics.costmap.moves.catalogue import load_moves
from cloudoptics.costmap.options.catalogue import load_catalogue
from cloudoptics.costmap.options.expr import UNKNOWN, compile_expr, fact_specs
from cloudoptics.costmap.profile.calibrate import Calibration
from cloudoptics.costmap.profile.features import Features
from cloudoptics.costmap.report.copy import AT_MORE_TRAFFIC, REASON_TEXT, VETO_FIX

CAT = load_catalogue()
MOVES = load_moves()
SPECS = frozenset(fact_specs())
N = 200
ALB_ID = "aws:111122223333:us-east-1:alb:web"
PASS = GateResult("pass", Decimal("0.02"), Decimal(1), None)
FAIL = GateResult("fail", Decimal("0.30"), Decimal(1), "eps")
BANNED = ("finops", "topology", "allocation key", "showback", "monte carlo", "p50", "missing")

FARGATE_VCPU = {"cpuArchitecture": "x86_64", "usagetype": "USE1-Fargate-vCPU-Hours:perCPU"}
FARGATE_GB = {"cpuArchitecture": "x86_64", "usagetype": "USE1-Fargate-GB-Hours"}
ALB_HOURS = {"productFamily": "Load Balancer-Application", "usagetype": "USE1-LoadBalancerUsage"}
ALB_LCU = {"productFamily": "Load Balancer-Application", "usagetype": "USE1-LCUUsage"}
HTTP_API = {"usagetype": "USE1-ApiGatewayHttpRequest"}


def rates() -> Any:
    return card(
        *ec2_rows(),
        *lambda_rows(),
        row("AmazonECS", "SKU-FV", "0.04048", FARGATE_VCPU),
        row("AmazonECS", "SKU-FG", "0.004445", FARGATE_GB),
        row("AWSELB", "SKU-ALB", "0.0225", ALB_HOURS),
        row("AWSELB", "SKU-LCU", "0.008", ALB_LCU),
        row("AmazonApiGateway", "SKU-API", "0.000001", HTTP_API, unit="Requests"),
    )


RATES = rates()


def asg_config(**over: Any) -> OptionConfig:
    base: dict[str, Any] = {
        "option_id": "ec2_on_demand",
        "variant": "on_demand",
        "unit": UnitSize(2.0, 8.0, "t3.large"),
        "floor_how": (2,) * 168,
        "ceiling": 10,
        "rule": ScalingRule("target_tracking", 0.5, None),
        "min_units": 2,
        "mem_gb": None,
        "provisioned_concurrency": 0,
        "front_door": "alb",
        "price_context": (("$instance_type", "t3.large"), ("$operating_system", "Linux")),
    }
    base.update(over)
    return OptionConfig(**base)


def lambda_config(**over: Any) -> OptionConfig:
    base: dict[str, Any] = {
        "option_id": "lambda_event",
        "variant": "x86_64",
        "unit": None,
        "floor_how": (0,) * 168,
        "ceiling": 0,
        "rule": ScalingRule("fixed", None, 0),
        "min_units": 0,
        "mem_gb": 1.0,
        "provisioned_concurrency": 0,
        "front_door": "none",
        "latency_avg_s": 0.1,
    }
    base.update(over)
    return OptionConfig(**base)


ANSWERED = Answers(
    live="live",
    downtime="day",
    sensitivity="normal",
    busiest="weekday",
    replaceable="yes",
    first_request_delay="yes",
)

FEATURES: dict[str, Any] = {
    "latency_avg_s": 0.1,
    "latency_max_s": 2.0,
    "concurrency_p99": 350.0,
    "rate_max_m": 600.0,
    "bytes_per_req_avg": 2048.0,
    "conn_lifetime_est_s": 1.0,
    "cpu_p95": 20.0,
    "zero_hour_share": 0.4,
    "busy_share": 0.05,
    "quiet_hour_share": 0.5,
    "history_days": 60,
    "coverage_share": 1.0,
}

STATIC: dict[str, Any] = {
    "vcpu": 2.0,
    "memory_gib": 8.0,
    "platform": "linux",
    "arch": "x86_64",
    "gpu_family": "",
    "nonroot_volumes": 0,
    "single_instance": False,
    "in_asg": True,
    "idle_timeout_s": 60,
    "lb_scheme": "internet-facing",
}


def ctx(
    kind: str = "asg",
    *,
    present: OptionConfig | CouldntCheck | None = None,
    answers: Answers = ANSWERED,
    features: Mapping[str, Any] | None = None,
    static_over: Mapping[str, Any] | None = None,
    extra: Mapping[str, Any] | None = None,
    calib: Calibration | None = None,
    caps: Mapping[str, Any] | None = None,
    bill: Mapping[str, Decimal] | None = None,
    front: tuple[str, ...] = (ALB_ID,),
    coverage: str = "ok",
) -> DeployContext:
    primary = f"aws:111122223333:us-east-1:{kind}:web"
    w = make_workload(kind, primary, front=front)
    got = DeployContext(
        workload=w,
        features=Features(**{**FEATURES, **(features or {})}),
        static=static(**{**STATIC, **(static_over or {})}),
        calib=calib or Calibration(a=360.0, b=0.2, r2=0.95, se_b=0.01, n=672, se_b_hac=0.02),
        present=present if present is not None else asg_config(),
        scaling_coverage=coverage,  # type: ignore[arg-type]
        answers=answers,
        rates=RATES,
        catalogue=CAT,
        moves=MOVES,
        held=(),
        region=REGION,
        day_rate_usd=None,
        demand_h=(),
        weekday_h=(),
        bill=bill or {},
        extra_facts={
            "node.http_front_door": True,
            "workload.mem_per_request_mb": 512.0,
            "workload.invocation": "sync",
            **(extra or {}),
        },
    )
    if caps is not None:
        got = replace(got, roundtrip_caps=caps)
    return got


def shared(c: DeployContext | None = None) -> SharedDraws:
    wid = c.workload.workload_id if c is not None else "wl:test"
    calib = c.calib if c is not None else None
    return midnight_draws(wid, diurnal(), calendar(), calib, 0.02, n=N)


def run(
    c: DeployContext, tuned: OptionConfig | CouldntCheck | None = None, **kw: Any
) -> list[OptionEval]:
    t = tuned if tuned is not None else c.present
    return evaluate_replatform(c, t, kw.pop("gate", PASS), shared(c), today=TODAY, **kw)


def by(evals: list[OptionEval], move: str, option: str | None = None, variant: str | None = None):  # type: ignore[no-untyped-def]
    got = [
        e
        for e in evals
        if e.move_id == move
        and (option is None or e.option_id == option)
        and (variant is None or e.variant == variant)
    ]
    assert got, (move, option, variant, [(e.move_id, e.option_id) for e in evals])
    return got


# --- detect (ADR-024 §6.1 predicates) ----------------------------------------------------------


def detects(move: str, facts: Mapping[str, object]) -> object:
    got = compile_expr(MOVES.moves[move].detect, SPECS).eval(facts)
    return None if got is UNKNOWN else got


ASG_FACTS: dict[str, object] = {
    "workload.kind": "asg",
    "node.platform": "linux",
    "node.gpu_family": "",
    "profile.cpu_p95": 20.0,
    "profile.floor_util": 0.9,
    "workload.units_mean": 2.0,
    "profile.zero_hour_share": 0.4,
    "profile.busy_share": 0.05,
    "profile.latency_max_s": 2.0,
}
LAMBDA_FACTS: dict[str, object] = {
    "workload.kind": "lambda",
    "profile.busy_share": 0.7,
    "profile.zero_hour_share": 0.0,
    "profile.quiet_hour_share": 0.05,
    "bill.lambda_compute_cost_share": 0.8,
}


def test_m24_detect() -> None:
    assert detects("M24", ASG_FACTS) is True
    assert detects("M24", {**ASG_FACTS, "workload.units_mean": 21.0}) is False
    assert detects("M24", {**ASG_FACTS, "profile.cpu_p95": 60.0}) is False
    assert detects("M24", {**ASG_FACTS, "workload.units_mean": None}) is None
    # The simulated mean units come from the T-present: M24 is evaluated without the caller
    # passing them.
    assert {e.move_id for e in run(ctx())} >= {"M24"}


def test_m25_detect() -> None:
    assert detects("M25", ASG_FACTS) is True
    assert detects("M25", {**ASG_FACTS, "workload.kind": "ecs_service"}) is True
    steady = {**ASG_FACTS, "profile.zero_hour_share": 0.1, "profile.busy_share": 0.5}
    assert detects("M25", steady) is False
    assert detects("M25", {**ASG_FACTS, "profile.latency_max_s": 1801.0}) is False


def test_m26_detect() -> None:
    assert detects("M26", LAMBDA_FACTS) is True
    assert detects("M26", {**LAMBDA_FACTS, "profile.busy_share": 0.4}) is False
    assert detects("M26", {**LAMBDA_FACTS, "workload.kind": "asg"}) is False


def test_m27_detect() -> None:
    assert detects("M27", LAMBDA_FACTS) is True
    assert detects("M27", {**LAMBDA_FACTS, "bill.lambda_compute_cost_share": 0.4}) is False


def test_m28_detect() -> None:
    facts = {
        "workload.kind": "ecs_service",
        "workload.launch_type": "fargate",
        "profile.busy_share": 0.7,
        "workload.service_vcpu_mean": 16.0,
        "node.platform": "linux",
    }
    assert detects("M28", facts) is True
    assert detects("M28", {**facts, "workload.service_vcpu_mean": 8.0}) is False
    assert detects("M28", {**facts, "workload.launch_type": "ec2"}) is False


def test_m29_detect() -> None:
    facts = {
        "workload.kind": "ecs_service",
        "workload.launch_type": "ec2",
        "workload.cluster_cpu_p95": 20.0,
        "workload.task_size_known": True,
    }
    assert detects("M29", facts) is True
    assert detects("M29", {**facts, "workload.launch_type": "managed_instances"}) is True
    assert detects("M29", {**facts, "workload.cluster_cpu_p95": 40.0}) is False
    assert detects("M29", {**facts, "workload.launch_type": "fargate"}) is False


def test_m31_detect() -> None:
    assert detects("M31", {"workload.kind": "apprunner_svc", "bill.bill_cost": 10.0}) is True
    assert detects("M31", {"workload.kind": "apprunner_svc", "bill.bill_cost": 0.0}) is False


def test_m32_detect() -> None:
    assert (
        detects("M32", {"bill.s3_internet_egress_cost": 5.0, "bill.cloudfront_in_app": False})
        is True
    )
    assert (
        detects(
            "M32",
            {
                "bill.s3_internet_egress_cost": 5.0,
                "bill.cloudfront_in_app": True,
                "bill.amplify_data_served_cost": 0.0,
            },
        )
        is False
    )
    amplify = {"bill.amplify_data_served_cost": 3.0, "bill.amplify_ssr_usage": 0.0}
    assert detects("M32", {**amplify, "bill.s3_internet_egress_cost": 0.0}) is True


def test_m35_detect() -> None:
    facts = {
        "workload.kind": "dynamodb",
        "workload.ddb_mode": "on_demand",
        "profile.ddb_steady_hour_share": 0.95,
    }
    assert detects("M35", facts) is True
    assert detects("M35", {**facts, "profile.ddb_steady_hour_share": 0.8}) is False


def test_m36_detect() -> None:
    facts = {
        "workload.kind": "dynamodb",
        "workload.ddb_mode": "provisioned",
        "workload.provisioned_util_mean": 0.2,
        "profile.ddb_throttled_hour_share": 0.0,
    }
    assert detects("M36", facts) is True
    assert detects("M36", {**facts, "workload.provisioned_util_mean": 0.5}) is False
    assert (
        detects(
            "M36",
            {
                **facts,
                "profile.ddb_throttled_hour_share": 0.1,
                "workload.provisioned_util_mean": 0.5,
            },
        )
        is True
    )


def test_only_detected_moves_are_evaluated() -> None:
    steady = ctx(features={"zero_hour_share": 0.0, "busy_share": 0.6})
    moves = {e.move_id for e in run(steady)}
    assert "M24" in moves and "M25" not in moves  # M25 needs spiky, low-duty traffic
    assert moves <= set(REPLATFORM_MOVES)


# --- the recommendation gates through the evaluation ------------------------------------------


def test_gate_fail_suppresses_replatform_keeps_tune() -> None:
    evals = run(ctx())
    assert any(e.status == "listed" and e.saving is not None for e in evals)
    got = recommend(evals, FAIL, day_rate_set=False, review_on=True)
    assert all(e.status != "recommended" for e in got)
    assert {e.reason_key for e in got if e.saving is not None} == {"gate_failed"}
    # Stay-and-tune moves are not re-platform options: ``recommend`` never sees them, and
    # ``rank.order`` keeps them (tested in test_deploy_rank.py).
    passed = recommend(evals, PASS, day_rate_set=False, review_on=True)
    assert sum(e.status == "recommended" for e in passed) == 1


def test_low_confidence_never_recommended() -> None:
    low = ctx(calib=Calibration(a=360.0, b=0.2, r2=0.4, se_b=0.01, n=672, se_b_hac=0.02))
    evals = run(low)
    assert {e.confidence for e in evals if e.saving is not None} == {"low"}
    got = recommend(evals, PASS, day_rate_set=False, review_on=False)
    assert all(e.status != "recommended" for e in got)
    short = ctx(features={"history_days": 20})
    got = recommend(run(short), PASS, day_rate_set=False, review_on=False)
    priced = [e for e in got if e.saving is not None]
    assert priced and {e.reason_key for e in priced} == {"not_enough_history"}


def test_one_recommendation_per_workload() -> None:
    evals = run(ctx())
    assert len([e for e in evals if e.status == "listed"]) >= 3
    got = recommend(evals, PASS, day_rate_set=False, review_on=False)
    assert sum(e.status == "recommended" for e in got) == 1
    assert {e.reason_key for e in got if e.status == "listed" and e.saving} <= {
        "lower_ranked",
        "costs_more",
        "low_confidence",
    }


def test_m31_shown_even_when_dearer() -> None:
    """App Runner has no present model yet, so M31 is couldn't check there; the ranking side
    (shown when dearer, the difference stated) is in test_deploy_rank.py."""
    runner = ctx(
        "apprunner_svc",
        present=CouldntCheck("not_modelled", "this kind of workload isn't modelled yet"),
        front=(),
    )
    for m31 in by(run(runner), "M31"):
        assert m31.status == "couldnt_check" and m31.reason_key == "couldnt_check:not_modelled"
        assert "nothing on your side" in couldnt_check_text(m31.reason_key)


# --- M25 front-door assemblies (§6.2) --------------------------------------------------------


def test_m25_cheapest_unblocked_assembly() -> None:
    """The workload is its ALB's only user, so the ALB leaves with assemblies 2 and 3: the
    function URL (no charge of its own) is the cheapest. An internal load balancer blocks it
    (V-PRIVATE), so the next cheapest unblocked assembly, the HTTP API, is chosen."""
    sole = {"node.alb_sole_user": True}
    c = ctx(extra=sole)
    s = shared(c)
    got = m25_assemblies(c, c.present, s, gate=PASS)  # type: ignore[arg-type]
    assert got.status == "listed" and got.front_door == "lambda_function_url"
    internal = ctx(static_over={"lb_scheme": "internal"}, extra=sole)
    alt = m25_assemblies(internal, internal.present, s, gate=PASS)  # type: ignore[arg-type]
    assert alt.status == "listed" and alt.front_door == "apigw_http"
    assert alt.list_month_usd is not None and got.list_month_usd is not None
    assert alt.list_month_usd > got.list_month_usd
    assert all(h.veto_id != "V-PRIVATE" for h in alt.vetoes)
    # When the ALB stays anyway, the existing ALB with a Lambda target costs no more than
    # leaving it unused behind a function URL: the existing ALB is chosen on a tie.
    shared_alb = m25_assemblies(ctx(), ctx().present, s, gate=PASS)  # type: ignore[arg-type]
    assert shared_alb.front_door == "alb"
    # evaluate_replatform reports M25 through the same choice.
    (m25,) = by(run(c), "M25", "lambda_event", "x86_64")
    assert m25.front_door == "lambda_function_url"


def test_alb_cost_leaves_only_when_sole_user() -> None:
    """With the function URL blocked: the HTTP API keeps the ALB's cost unless this workload is
    the ALB's only user; the existing ALB with a Lambda target always keeps it."""
    s = shared(ctx())
    shared_alb = ctx(static_over={"lb_scheme": "internal"})
    sole = ctx(static_over={"lb_scheme": "internal"}, extra={"node.alb_sole_user": True})
    kept = m25_assemblies(shared_alb, shared_alb.present, s, gate=PASS)  # type: ignore[arg-type]
    left = m25_assemblies(sole, sole.present, s, gate=PASS)  # type: ignore[arg-type]
    assert kept.front_door == "alb"  # the HTTP API plus the ALB costs more
    assert left.front_door == "apigw_http"  # the ALB leaves, so the HTTP API is cheapest
    assert left.saving is not None and kept.saving is not None
    assert left.saving.p50 > kept.saving.p50
    # No ALB in front today: no ALB assembly, and no ALB cost on either side.
    bare = ctx(present=asg_config(front_door="none"), front=())
    alone = m25_assemblies(bare, bare.present, s, gate=PASS)  # type: ignore[arg-type]
    assert alone.front_door is None


# --- answers, templates and safety ------------------------------------------------------------


def test_lambda_and_apprunner_only_workloads_get_m21_m26_m27_m31_on_old_template() -> None:
    """Review Focus 1: an access template older than 2.3.0 hides scaling settings, which only
    Auto Scaling groups and ECS services need. A Lambda-only or App Runner-only application
    still gets its moves."""
    steady = {"busy_share": 0.7, "zero_hour_share": 0.0, "quiet_hour_share": 0.05}
    lam = ctx(
        "lambda_fn",
        present=lambda_config(),
        coverage="template_too_old",
        features=steady,
        front=(),
        bill={"lambda_compute_cost_share": Decimal("0.8")},
        extra={"workload.provisioned_concurrency": True, "profile.pc_low_util_hour_share": 0.6},
    )
    evals = run(lam)
    assert {e.move_id for e in evals} == {"M26", "M27"}
    m26 = by(evals, "M26", "ecs_fargate", "x86_64")[0]
    assert m26.status == "listed" and m26.saving is not None  # priced, not held by the template
    assert all(e.reason_key != "couldnt_check:scaling_settings" for e in evals)
    # M21 is a stay-and-tune move (Task 19): its detect holds on the same facts.
    assert detects("M21", lam.facts()) is True
    runner = ctx(
        "apprunner_svc",
        present=CouldntCheck("not_modelled", "not modelled"),
        coverage="template_too_old",
        front=(),
    )
    assert {e.move_id for e in run(runner)} == {"M31"}
    # An Auto Scaling group on the old template is held with the fix that clears it.
    asg = ctx(present=CouldntCheck("scaling_settings", "update"), coverage="template_too_old")
    held = by(run(asg), "M25")
    assert {e.reason_key for e in held} == {"couldnt_check:scaling_settings"}
    assert couldnt_check_text("couldnt_check:scaling_settings") == VETO_FIX["scaling"]


def test_replatform_never_safe_without_answers() -> None:
    for move_id in REPLATFORM_MOVES:
        assert MOVES.moves[move_id].safe_without_answers == "no", move_id
    unanswered = ctx(answers=Answers())
    evals = run(unanswered)
    assert evals and all(e.status in ("couldnt_check", "blocked") for e in evals)
    assert all(e.saving is None for e in evals)


def test_four_answers_required() -> None:
    for field in ("live", "downtime", "sensitivity", "busiest"):
        partial = ctx(answers=replace(ANSWERED, **{field: None}))
        for e in by(run(partial), "M24"):
            assert e.status == "couldnt_check", field
            assert e.reason_key == "couldnt_check:answer_four", field
            assert couldnt_check_text(e.reason_key) == VETO_FIX["answer_four"]


def test_m24_m25_blocked_until_q5_yes() -> None:
    for move in ("M24", "M25"):
        unanswered = by(run(ctx(answers=replace(ANSWERED, replaceable=None))), move)
        assert {e.reason_key for e in unanswered} == {"couldnt_check:answer_q5"}, move
        assert couldnt_check_text("couldnt_check:answer_q5") == VETO_FIX["answer_q5"]
        no = by(run(ctx(answers=replace(ANSWERED, replaceable="no"))), move)
        assert {(e.status, e.reason_key) for e in no} == {("blocked", "blocked:V-LOCAL-STATE")}
        yes = by(run(ctx()), move, variant="x86_64")
        assert all(e.status == "listed" for e in yes), move


def test_m25_needs_question_6() -> None:
    got = by(run(ctx(answers=replace(ANSWERED, first_request_delay=None))), "M25")
    assert {e.reason_key for e in got} == {"couldnt_check:answer_q6"}


def test_saving_measured_against_tuned_present() -> None:
    """The saving is against the T-present handed in, never ``ctx.present``."""
    c = ctx()
    s = shared(c)
    tuned = asg_config(floor_how=(3,) * 168, min_units=3)
    base = evaluate_replatform(c, c.present, PASS, s, today=TODAY)
    more = evaluate_replatform(c, tuned, PASS, s, today=TODAY)
    one = by(base, "M24", "ecs_fargate", "x86_64")[0]
    two = by(more, "M24", "ecs_fargate", "x86_64")[0]
    assert one.saving is not None and two.saving is not None
    # One more t3.large every hour of the 30 days: 720 h x the made-up 0.0832 an hour, with ε.
    extra = Decimal("0.0832") * 720
    diff = two.saving.p50 - one.saving.p50
    assert abs(diff - extra) / extra < Decimal("0.05")
    assert one.list_month_usd == two.list_month_usd  # the alternative is the same


def test_translation_capped_medium_until_a2_passes() -> None:
    """Review I11: no round-trip row caps M24 and M25 at medium, a passed row lifts the cap,
    a failed one is low (never recommended)."""
    best = {"history_days": 60}
    default = run(ctx(features=best))
    assert {e.confidence for e in by(default, "M24") if e.saving} == {"medium"}
    assert {e.confidence for e in by(default, "M25") if e.saving} <= {"medium", "low"}
    passed = run(ctx(features=best, caps={"asg_to_fargate": None, "asg_to_lambda": None}))
    assert "high" in {e.confidence for e in by(passed, "M24") if e.saving}
    # M25's own catalogue rule (cold starts, Lambda memory) keeps it at medium even then.
    assert {e.confidence for e in by(passed, "M25") if e.saving} <= {"medium", "low"}
    failed = run(ctx(features=best, caps={"asg_to_fargate": "low", "asg_to_lambda": "low"}))
    assert {e.confidence for e in failed if e.move_id in ("M24", "M25") and e.saving} == {"low"}
    got = recommend(failed, PASS, day_rate_set=False, review_on=False)
    assert all(e.status == "listed" for e in got if e.move_id in ("M24", "M25") and e.saving)


def test_roundtrip_pairs_match_move_catalogue() -> None:
    """Each translation's source is in its moves' detect and its target among their targets."""
    target = {"lambda": "lambda_event", "fargate": "ecs_fargate"}
    for pair, moves in ROUNDTRIP_PAIRS.items():
        source, _, to = pair.partition("_to_")
        for move_id in moves:
            move = MOVES.moves[move_id]
            assert move_id in REPLATFORM_MOVES
            expr = compile_expr(move.detect, SPECS)
            assert ("workload.kind", source) in expr.literals, (pair, move_id)
            assert target[to] in move.target_options, (pair, move_id)
    assert set(ROUNDTRIP_PAIRS) == {"asg_to_lambda", "asg_to_fargate"}
    assert ctx().roundtrip_caps == {"asg_to_lambda": "medium", "asg_to_fargate": "medium"}


# --- confidence, caveats, money ---------------------------------------------------------------


def test_confidence_never_above_the_caveat_cap() -> None:
    """X20a: the caveat cap is ``vetoes.confidence_cap`` of the option's own hits. A quota
    caveat alone gives medium; a quota caveat and any other caveat give low."""
    passed = {"asg_to_fargate": None, "asg_to_lambda": None}
    quota = run(ctx(features={"concurrency_p99": 1200.0}, caps=passed))
    (m25,) = by(quota, "M25", "lambda_event", "x86_64")
    assert any(h.quota for h in m25.vetoes)
    assert confidence_cap(m25.vetoes) == "medium" and m25.confidence == "medium"
    two = run(ctx(features={"concurrency_p99": 1200.0, "conn_lifetime_est_s": None}, caps=passed))
    (m25,) = by(two, "M25", "lambda_event", "x86_64")
    assert confidence_cap(m25.vetoes) == "low" and m25.confidence == "low"
    order = {"low": 0, "medium": 1, "high": 2}
    for e in quota + two:
        cap = confidence_cap(e.vetoes)
        if e.confidence is not None and cap is not None:
            assert order[e.confidence] <= order[cap]


def test_caveat_above_today_says_at_more_than() -> None:
    """#174 review round 2, 4: a caveat stretch that starts above today's traffic shows "at
    more than N times today's traffic" with its line. 350 concurrent at today's traffic: the
    near rule (over 500) starts between 1.35x and 1.57x on the grid, the quota (over 1,000)
    between 2.84x and 3.31x."""
    (m25,) = by(run(ctx()), "M25", "lambda_event", "x86_64")
    assert not any(h.outcome == "caveat" for h in m25.vetoes)  # nothing at today's traffic
    prefix = AT_MORE_TRAFFIC.split("{k}")[0]
    lines = [b for b in m25.before_you_move if b.startswith(prefix)]
    ks = [float(m.group(1)) for b in lines if (m := re.search(r"than ([\d.]+) times", b))]
    # The last clear grid point, rounded down: 1.35x and 2.85x on the grid.
    assert ks == [1.3, 2.8]
    assert all(b.split(": ", 1)[1] for b in lines)


def test_break_even_worked_out_inside_the_deadline() -> None:
    c = ctx()
    s = shared(c)
    got = evaluate_replatform(c, c.present, PASS, s, today=TODAY)
    priced = [e for e in got if e.status == "listed"]
    assert priced and all(e.break_even is not None for e in priced)
    assert any(e.break_even is not None and e.break_even.computed for e in priced)
    late = evaluate_replatform(c, c.present, PASS, s, today=TODAY, deadline=-1.0)
    assert all(e.break_even is not None and not e.break_even.computed for e in late if e.saving)


def test_payback_and_one_off_follow_the_day_rate() -> None:
    """X19: the one-off is effort plus the dual run; without a day rate only its cash part is
    shown and there is no payback."""
    c = ctx()
    (none,) = by(run(c), "M24", "ecs_fargate", "x86_64")
    assert none.payback is None and none.one_off is not None
    rated = replace(c, day_rate_usd=Decimal(800))
    (some,) = by(run(rated), "M24", "ecs_fargate", "x86_64")
    assert some.payback is not None and some.one_off is not None
    assert some.one_off.p50 > none.one_off.p50 > 0
    assert some.effort_days == (5.0, 10.0, 20.0)


def test_unpriced_variant_is_couldnt_price() -> None:
    (arm,) = by(run(ctx()), "M24", "ecs_fargate", "arm64")
    assert arm.status == "couldnt_price" and arm.reason_key is not None
    assert arm.reason_key.startswith("couldnt_price:")


def test_not_modelled_targets_say_so() -> None:
    fargate_svc = ctx(
        "ecs_service",
        present=asg_config(
            option_id="ecs_fargate",
            variant="x86_64",
            unit=UnitSize(4.0, 8.0, "task"),
            floor_how=(8,) * 168,
            min_units=8,
            ceiling=20,
            price_context=(),
        ),
        features={"busy_share": 0.7, "zero_hour_share": 0.0},
        extra={"workload.launch_type": "fargate", "workload.singleton_task": False},
    )
    (m28,) = by(run(fargate_svc), "M28")
    assert m28.status == "couldnt_check" and m28.reason_key == "couldnt_check:not_modelled"


def test_every_couldnt_check_reason_names_its_fix() -> None:
    contexts = [
        ctx(),
        ctx(answers=Answers()),
        ctx(answers=replace(ANSWERED, replaceable=None)),
        ctx(answers=replace(ANSWERED, first_request_delay=None)),
        ctx(present=CouldntCheck("scaling_settings", "update")),
        ctx(present=CouldntCheck("unit_size", "x")),
        ctx(static_over={"platform": None}),
        ctx("apprunner_svc", present=CouldntCheck("not_modelled", "x"), front=()),
        replace(ctx(), calib=None),
    ]
    seen = set()
    for c in contexts:
        for e in evaluate_replatform(c, c.present, PASS, shared(), today=TODAY):
            if e.status != "couldnt_check":
                continue
            assert e.reason_key is not None
            text = (
                REASON_TEXT[e.reason_key]
                if ":" not in e.reason_key
                else couldnt_check_text(e.reason_key, e.vetoes)
            )
            seen.add(e.reason_key)
            assert text and not any(w in text.lower() for w in BANNED), e.reason_key
    assert {
        "couldnt_check:answer_four",
        "couldnt_check:answer_q5",
        "couldnt_check:scaling_settings",
        "couldnt_check:not_modelled",
        "not_enough_history",
    } <= seen


def test_deterministic() -> None:
    c = ctx()
    s = shared(c)
    one = evaluate_replatform(c, c.present, PASS, s, today=TODAY, deadline=1e18)
    two = evaluate_replatform(c, c.present, PASS, s, today=TODAY, deadline=1e18)
    assert one == two


def test_no_aws_or_database_imports() -> None:
    import ast
    import inspect

    for module in (rp,):
        tree = ast.parse(inspect.getsource(module))
        names = {
            a.name.split(".")[0]
            for n in ast.walk(tree)
            if isinstance(n, ast.Import | ast.ImportFrom)
            for a in getattr(n, "names", [])
        }
        mods = {
            (n.module or "").split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)
        }
        assert not ({"boto3", "botocore", "sqlalchemy"} & (names | mods))


# --- roundtrip_caps (database) ----------------------------------------------------------------


async def test_roundtrip_caps_from_latest_judge_run(  # type: ignore[no-untyped-def]
    client, login, owner_sql, monkeypatch
) -> None:
    from test_profile_job import profiled_workspace

    from cloudoptics.costmap import deploy_jobs
    from cloudoptics.platform.db import get_sessionmaker, scope

    w = await profiled_workspace(client, login, owner_sql, monkeypatch)

    async def caps() -> Mapping[str, Any]:
        async with get_sessionmaker()() as db, db.begin():
            await scope(db, tenant_id=uuid.UUID(w.tenant))
            return await deploy_jobs.roundtrip_caps(db)

    assert await caps() == {"asg_to_lambda": "medium", "asg_to_fargate": "medium"}
    for days, results in (
        (3, '{"pair": "asg_to_fargate", "passed": false}'),
        (1, '{"pair": "asg_to_fargate", "passed": true}'),
        (2, '{"pair": "asg_to_lambda", "passed": false}'),
        (5, '{"pair": "asg_to_lambda", "passed": true}'),
    ):
        owner_sql(
            "INSERT INTO map_judge_run (id, tenant_id, connection_id, kind, run_at, results) "
            "VALUES (gen_random_uuid(), %s, %s, 'roundtrip', "
            "now() - make_interval(days => %s), %s::jsonb)",
            w.tenant,
            w.connection,
            days,
            results,
        )
    assert await caps() == {"asg_to_lambda": "low", "asg_to_fargate": None}  # the newest wins
    for malformed in ('{"pair": "asg_to_fargate", "passed": "yes"}', "[1]", '"x"'):
        owner_sql(
            "INSERT INTO map_judge_run (id, tenant_id, connection_id, kind, run_at, results) "
            "VALUES (gen_random_uuid(), %s, %s, 'roundtrip', now(), %s::jsonb)",
            w.tenant,
            w.connection,
            malformed,
        )
        got = await caps()
        assert got["asg_to_lambda"] == "low"  # never a 500
        assert got["asg_to_fargate"] in ("medium", None), malformed
        owner_sql("DELETE FROM map_judge_run WHERE run_at > now() - interval '1 minute'")


def test_shared_draws_used() -> None:
    """The gate's ε enters every simulated cost through the shared draws: a wider ε widens the
    saving range of the same option."""
    c = ctx()
    narrow = midnight_draws(c.workload.workload_id, diurnal(), calendar(), c.calib, 0.0, n=N)
    wide = midnight_draws(c.workload.workload_id, diurnal(), calendar(), c.calib, 0.2, n=N)
    a = by(
        evaluate_replatform(c, c.present, PASS, narrow, today=TODAY), "M24", "ecs_fargate", "x86_64"
    )[0]
    b = by(
        evaluate_replatform(c, c.present, PASS, wide, today=TODAY), "M24", "ecs_fargate", "x86_64"
    )[0]
    assert a.saving is not None and b.saving is not None
    assert (b.saving.p90 - b.saving.p10) > (a.saving.p90 - a.saving.p10)
    assert np.isfinite(float(b.saving.p50))
