"""Hypothesis strategies for judge (d) (plan Task 24): whole decision contexts for one workload.

They generate profiles (features including ``None``), graph attributes (platform, GPU, volumes,
load balancer scheme), answers including unanswered and "don't know", Regions, rate cards
(including ones that can't price an option), calibrations, gate results and every k on
``K_GRID``. Every rate is made up; none is an AWS price.

Shared draws are the expensive part of a context and do not depend on what the property checks,
so each (workload kind, calibration) gets one set, made once and reused (``N_JUDGE`` draws).
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from functools import lru_cache
from typing import Any

from deploy_helpers import TODAY, card, ec2_rows, lambda_rows, row, static, workload
from hypothesis import strategies as st
from test_deploy_draws import calendar, diurnal, midnight_draws

from cloudoptics.costmap.deploy.commitments import Day
from cloudoptics.costmap.deploy.draws import SharedDraws
from cloudoptics.costmap.deploy.gate import GateResult
from cloudoptics.costmap.deploy.types import (
    DEFAULT_ROUNDTRIP_CAPS,
    K_GRID,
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
from cloudoptics.costmap.options.rates import RateCard
from cloudoptics.costmap.profile.calibrate import Calibration
from cloudoptics.costmap.profile.features import Features

CAT = load_catalogue()
MOVES = load_moves()
N_JUDGE = 16
REGIONS = ("us-east-1", "eu-west-1")
#: "dynamodb" is a table (workload kind ``db``; the fact ``workload.kind`` is "dynamodb").
KINDS = ("asg", "ec2_set", "lambda_fn", "ecs_service", "apprunner_svc", "dynamodb")

_FARGATE_VCPU = {"cpuArchitecture": "x86_64", "usagetype": "USE1-Fargate-vCPU-Hours:perCPU"}
_FARGATE_GB = {"cpuArchitecture": "x86_64", "usagetype": "USE1-Fargate-GB-Hours"}
_FARGATE_VCPU_ARM = {**_FARGATE_VCPU, "cpuArchitecture": "arm64"}
_FARGATE_GB_ARM = {**_FARGATE_GB, "cpuArchitecture": "arm64"}
_ALB_HOURS = {"productFamily": "Load Balancer-Application", "usagetype": "USE1-LoadBalancerUsage"}
_ALB_LCU = {"productFamily": "Load Balancer-Application", "usagetype": "USE1-LCUUsage"}
_HTTP_API = {"usagetype": "USE1-ApiGatewayHttpRequest"}


def _rows(region: str, drop: frozenset[str]) -> list[Any]:
    """The made-up rate rows; ``drop`` names groups left out (so some options can't price)."""
    groups: dict[str, list[Any]] = {
        "ec2": ec2_rows(),
        "lambda": lambda_rows(),
        "fargate": [
            row("AmazonECS", "SKU-FV", "0.04048", _FARGATE_VCPU),
            row("AmazonECS", "SKU-FG", "0.004445", _FARGATE_GB),
        ],
        "fargate_arm": [
            row("AmazonECS", "SKU-FVA", "0.03238", _FARGATE_VCPU_ARM),
            row("AmazonECS", "SKU-FGA", "0.00356", _FARGATE_GB_ARM),
        ],
        "alb": [
            row("AWSELB", "SKU-ALB", "0.0225", _ALB_HOURS),
            row("AWSELB", "SKU-LCU", "0.008", _ALB_LCU),
        ],
        "apigw": [row("AmazonApiGateway", "SKU-API", "0.000001", _HTTP_API, unit="Requests")],
    }
    out: list[Any] = []
    for name, rows in groups.items():
        if name not in drop:
            out.extend(rows)
    if region != "us-east-1":
        # Another Region's cache has only what was fetched for it: the same rows, re-labelled.
        out = [replace(r, region=region) for r in out]
    return out


@lru_cache(maxsize=64)
def rate_card(region: str, drop: frozenset[str]) -> RateCard:
    return card(*_rows(region, drop))


@lru_cache(maxsize=64)
def draws(workload_id: str, b: float, r2: float) -> SharedDraws:
    calib = Calibration(a=360.0, b=b, r2=r2, se_b=0.01, n=672, se_b_hac=0.02)
    return midnight_draws(workload_id, diurnal(), calendar(), calib, 0.02, n=N_JUDGE)


#: A context that reaches a decision, by field; each example changes a few fields from here
#: (``PERTURB``), so most examples are near a threshold rather than far from every one.
GOOD_FEATURES: dict[str, Any] = {
    "req_month": 7.2e5,
    "rate_max_m": 600.0,
    "latency_avg_s": 0.1,
    "latency_max_s": 2.0,
    "concurrency_p99": 50.0,
    "bytes_per_req_avg": 2048.0,
    "conn_lifetime_est_s": 0.5,
    "cpu_p95": 20.0,
    "floor_util": 0.3,
    "history_days": 60,
    "coverage_share": 1.0,
}
SPIKY = {"zero_hour_share": 0.4, "quiet_hour_share": 0.5, "busy_share": 0.05}
STEADY = {"zero_hour_share": 0.0, "quiet_hour_share": 0.05, "busy_share": 0.7}
GOOD_STATIC: dict[str, Any] = {
    "platform": "linux",
    "arch": "x86_64",
    "gpu_family": "",
    "nonroot_volumes": 0,
    "single_instance": False,
    "idle_timeout_s": 60,
    "lb_scheme": "internet-facing",
    "nlb_present": False,
}
GOOD_ANSWERS: dict[str, Any] = {
    "live": "live",
    "downtime": "hours",
    "sensitivity": "public",
    "busiest": "business_hours",
    "replaceable": "yes",
    "first_request_delay": "yes",
}
GOOD_EXTRA: dict[str, Any] = {
    "node.http_front_door": True,
    "node.alb_sole_user": None,
    "workload.mem_per_request_mb": 256.0,
    "workload.invocation": "sync",
    "node.apigw_endpoint_type": "regional",
    "node.latency_recorded": True,
    "node.apigw_websocket_on_bill": False,
    "workload.singleton_task": False,
    "workload.ddb_mode": "on_demand",
    "profile.ddb_steady_hour_share": 0.95,
    "profile.ddb_throttled_hour_share": 0.0,
    "workload.provisioned_util_mean": 0.25,
    "workload.ddb_switched_recently": False,
    "workload.cluster_cpu_p95": 20.0,
    "workload.task_size_known": True,
    "bill.cloudfront_in_app": False,
}
#: Bills (``DeployContext.bill``) a perturbation adds: S3 egress or Amplify data served with no
#: CloudFront in the app (M32), or the present's own effective and list cost (#177 B1).
BILLS: dict[str, dict[str, Decimal]] = {
    "s3_egress": {"s3_internet_egress_cost": Decimal(50)},
    "amplify": {"amplify_data_served_cost": Decimal(40), "amplify_ssr_usage": Decimal(0)},
    "present": {"effective_cost_usd": Decimal(80), "list_cost_usd": Decimal(100)},
}
_ENDS = datetime(2027, 12, 31, tzinfo=UTC)
SHARE = Decimal("0.7")
#: Held commitments a perturbation adds, each with 30 days of figures (``commitments.Day``).
HELD: dict[str, Held] = {
    "carried": Held("sp-c", "compute_sp", Decimal(1), _ENDS, None, None),
    "not_carried": Held("sp-e", "ec2_instance_sp", Decimal(1), _ENDS, "t3", "us-east-1"),
    "ended": Held("sp-o", "compute_sp", Decimal(1), datetime(2026, 12, 1, tzinfo=UTC), None, None),
}


def _days(cid: str) -> tuple[Day, ...]:
    return tuple(
        Day(Decimal(1), Decimal(1), Decimal(0), cid, TODAY - timedelta(days=i))
        for i in range(1, 31)
    )


share = (0.0, 0.05, 0.1, 0.3, 0.5, 0.9)
#: The values a perturbed field takes (``None`` is "couldn't read" or unanswered).
PERTURB: dict[str, tuple[Any, ...]] = {
    "f.req_month": (None, 0.0, 5e7),
    "f.rate_max_m": (None, 0.0, 3e5, 7e5),
    "f.latency_avg_s": (None, 2.0, 120.0),
    "f.latency_max_s": (None, 29.5, 31.0, 1799.0, 1801.0, 6000.0),
    "f.concurrency_p99": (None, 350.0, 600.0, 1200.0, 30_000.0),
    "f.bytes_per_req_avg": (None, 4e6, 7e6),
    "f.conn_lifetime_est_s": (None, 30.0, 120.0),
    "f.cpu_p95": (None, 40.0, 60.0, 95.0),
    "f.floor_util": (None, 0.6, 0.9),
    "f.zero_hour_share": (None, *share),
    "f.quiet_hour_share": (None, *share),
    "f.busy_share": (None, *share),
    "f.history_days": (0, 10, 30),
    "s.platform": (None, "windows"),
    "s.arch": ("arm64",),
    "s.gpu_family": (None, "g4dn"),
    "s.nonroot_volumes": (None, 1, 2),
    "s.single_instance": (None, True),
    "s.idle_timeout_s": (None, 3600),
    "s.lb_scheme": (None, "internal"),
    "s.nlb_present": (True,),
    "a.live": (None, "pre_launch", "internal", "not_used"),
    "a.downtime": (None, "minutes", "day", "longer"),
    "a.sensitivity": (None, "personal", "payment_or_health"),
    "a.busiest": (None, "around_the_clock", "unknown"),
    "a.replaceable": (None, "no", "dont_know"),
    "a.first_request_delay": (None, "no", "dont_know"),
    "x.node.http_front_door": (None, False),
    "x.node.alb_sole_user": (True, False),
    "x.workload.mem_per_request_mb": (None, 20_000.0),
    "x.workload.invocation": (None, "async", "esm"),
    "x.node.apigw_endpoint_type": (None, "edge"),
    "x.node.latency_recorded": (False,),
    "x.node.apigw_websocket_on_bill": (None, True),
    "x.workload.singleton_task": (None, True),
    # #177 review I4: what M28, M29, M32, M35 and M36 detect on.
    "x.workload.ddb_mode": (None,),
    "x.profile.ddb_steady_hour_share": (None, 0.5),
    "x.profile.ddb_throttled_hour_share": (None, 0.1),
    "x.workload.provisioned_util_mean": (None, 0.2, 0.6),
    "x.workload.service_vcpu_mean": (None,),
    "x.workload.cluster_cpu_p95": (None, 50.0),
    "x.workload.task_size_known": (None, False),
    "bill": ("s3_egress", "amplify", "present"),
    "held": ("carried", "not_carried", "ended"),
    "calib.r2": (0.6, 0.3),
    "calib.b": (0.05, 0.6),
    "calib": (None,),
    "tuned": ("not_modelled", "scaling_settings"),
    "mem": (None, 0.5, 3.0),
    "drop": ("lambda", "fargate", "fargate_arm", "alb", "apigw", "ec2"),
    "coverage": ("template_too_old",),
    "caps": ("passed", "failed"),
    "day_rate": (Decimal(400), Decimal(1500)),
    "region": ("eu-west-1",),
    "alb": (True,),
}
#: Fields that only vetoes read (no re-platform ``detect`` does; #177 review I3). They are
#: perturbed on their own draw, so a veto fact going unknown or bad is not tied to a detect
#: fact changing and the move can still be detected.
VETO_KEYS: tuple[str, ...] = (
    "f.rate_max_m",
    "f.concurrency_p99",
    "f.bytes_per_req_avg",
    "f.conn_lifetime_est_s",
    "s.nonroot_volumes",
    "s.single_instance",
    "s.idle_timeout_s",
    "s.lb_scheme",
    "s.nlb_present",
    "a.live",
    "a.downtime",
    "a.replaceable",
    "a.first_request_delay",
    "x.node.http_front_door",
    "x.workload.mem_per_request_mb",
    "x.workload.invocation",
    "x.node.apigw_endpoint_type",
    "x.node.apigw_websocket_on_bill",
    "x.workload.singleton_task",
)
OTHER_KEYS: tuple[str, ...] = tuple(k for k in sorted(PERTURB) if k not in VETO_KEYS)

CAPS = {
    "default": dict(DEFAULT_ROUNDTRIP_CAPS),
    # A pass lifts what each round trip judges; Express Mode stays at medium (#179 review).
    "passed": {
        **DEFAULT_ROUNDTRIP_CAPS,
        ("M24", "ecs_fargate"): None,
        ("M25", "lambda_event"): None,
    },
    "failed": dict.fromkeys(DEFAULT_ROUNDTRIP_CAPS, "low"),
}


def gates() -> st.SearchStrategy[GateResult]:
    return st.sampled_from(
        (
            GateResult("pass", Decimal("0.02"), Decimal(1), None),
            GateResult("fail", Decimal("0.3"), Decimal(1), "eps"),
            GateResult("not_judged", None, Decimal(0), "no_bill_lines"),
        )
    )


def _present(kind: str, front: str, mem: float | None, floor: int) -> OptionConfig:
    if kind == "lambda_fn":
        return OptionConfig(
            "lambda_event",
            "x86_64",
            None,
            (0,) * 168,
            0,
            ScalingRule("fixed", None, 0),
            0,
            mem,
            0,
            "none",
            latency_avg_s=0.1,
        )
    if kind == "ecs_service":
        return OptionConfig(
            "ecs_fargate",
            "x86_64",
            UnitSize(1.0, 2.0, "task"),
            (floor,) * 168,
            20,
            ScalingRule("target_tracking", 0.5, None),
            floor,
            None,
            0,
            front,  # type: ignore[arg-type]
        )
    return OptionConfig(
        "ec2_on_demand",
        "on_demand",
        UnitSize(2.0, 8.0, "t3.large"),
        (floor,) * 168,
        10,
        ScalingRule("target_tracking", 0.5, None),
        floor,
        None,
        0,
        front,  # type: ignore[arg-type]
        price_context=(("$instance_type", "t3.large"), ("$operating_system", "Linux")),
    )


@dataclass(frozen=True)
class Case:
    """One generated workload: its context, T-present, gate and shared draws, and a k."""

    ctx: DeployContext
    tuned: OptionConfig | CouldntCheck
    gate: GateResult
    shared: SharedDraws
    k: float
    #: The choices drawn, so tests that see the same example can share its plan.
    key: tuple[Any, ...] = ()
    #: The held commitments' daily figures and the moved usage's observed discount.
    days: tuple[Day, ...] = ()
    observed_share: Decimal | None = None


@st.composite
def cases(draw: st.DrawFn) -> Case:
    kind = draw(st.sampled_from(KINDS))
    changed = [
        *draw(st.lists(st.sampled_from(OTHER_KEYS), max_size=3, unique=True)),
        *draw(st.lists(st.sampled_from(VETO_KEYS), max_size=3, unique=True)),
    ]
    got: dict[str, Any] = {}
    for key in changed:
        got[key] = draw(st.sampled_from(PERTURB[key]))

    # The kinds' own shapes are drawn for every example of the kind (#177 review I4), so the
    # ECS and DynamoDB moves are reached without stacking perturbations.
    if kind == "ecs_service":
        got["launch"] = draw(st.sampled_from(("fargate", "fargate", "ec2", "managed_instances")))
        got.setdefault("x.workload.service_vcpu_mean", draw(st.sampled_from((4.0, 20.0))))
    if kind == "dynamodb":
        got.setdefault("x.workload.ddb_mode", draw(st.sampled_from(("on_demand", "provisioned"))))

    def pick(key: str, default: Any) -> Any:
        return got.get(key, default)

    steady = draw(st.booleans())
    shape = STEADY if steady else SPIKY
    feats = {**GOOD_FEATURES, **shape}
    feats = {name: pick(f"f.{name}", value) for name, value in feats.items()}
    stat = {name: pick(f"s.{name}", value) for name, value in GOOD_STATIC.items()}
    ans = {name: pick(f"a.{name}", value) for name, value in GOOD_ANSWERS.items()}
    extra = {name: pick(f"x.{name}", value) for name, value in GOOD_EXTRA.items()}
    extra.update({k[2:]: v for k, v in got.items() if k.startswith("x.") and k[2:] not in extra})
    table = kind == "dynamodb"
    if table:
        extra["workload.kind"] = "dynamodb"
        kind = "db"
    region = pick("region", "us-east-1")
    has_alb = bool(pick("alb", kind in ("asg", "ecs_service"))) and kind != "lambda_fn"
    suffix = draw(st.integers(0, 3))
    primary = f"aws:111122223333:{region}:{kind}:w{suffix}"
    front = (f"aws:111122223333:{region}:alb:web",) if has_alb else ()
    w = workload(kind, primary, front=front)
    b, r2 = pick("calib.b", 0.2), pick("calib.r2", 0.95)
    calib = (
        None
        if "calib" in got
        else Calibration(a=360.0, b=b, r2=r2, se_b=0.01, n=672, se_b_hac=0.02)
    )
    tuned: OptionConfig | CouldntCheck
    if kind in ("apprunner_svc", "db") or "tuned" in got:
        tuned = CouldntCheck(pick("tuned", "not_modelled"), "x")
    else:
        floor = draw(st.integers(1, 3))
        got["floor"] = floor
        tuned = _present(kind, "alb" if has_alb else "none", pick("mem", 1.0), floor)
    if kind == "ecs_service":
        extra["workload.launch_type"] = pick("launch", "fargate")
        extra["workload.launch_settings_read"] = True
    held = (HELD[got["held"]],) if "held" in got else ()
    days = _days(held[0].commitment_id) if held else ()
    bill = {"lambda_compute_cost_share": Decimal("0.8"), **BILLS.get(got.get("bill", ""), {})}
    drop = frozenset({got["drop"]} if "drop" in got else set())
    ctx = DeployContext(
        workload=w,
        features=Features(**feats),
        static=static(vcpu=2.0, memory_gib=8.0, in_asg=kind == "asg", region=region, **stat),
        calib=calib,
        present=tuned,
        scaling_coverage=pick("coverage", "ok"),
        answers=Answers(**ans),
        rates=rate_card(region, drop),
        catalogue=CAT,
        moves=MOVES,
        held=held,
        region=region,
        day_rate_usd=pick("day_rate", None),
        demand_h=(),
        weekday_h=(),
        bill=bill,
        roundtrip_caps=CAPS[pick("caps", "default")],
        extra_facts=extra,
    )
    shared = draws(w.workload_id, b, r2)
    gate = draw(gates())
    k = draw(st.sampled_from(K_GRID))
    key = (
        kind,
        steady,
        suffix,
        gate.status,
        k,
        tuple(sorted((n, repr(v)) for n, v in got.items())),
    )
    return Case(ctx, tuned, gate, shared, k, key, days, SHARE if held else None)


__all__ = ["CAT", "MOVES", "TODAY", "Case", "cases"]
