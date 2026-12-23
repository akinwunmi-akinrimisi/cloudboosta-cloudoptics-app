"""The veto engine at every traffic level (plan Task 21, ADR-024 §6.3; S40, S49).

Every veto of ``options/vetoes.yaml`` gets one true, one false and one unknown case. The
thresholds pinned here were read on the live AWS pages on 22 Dec 2026 (the module docstring of
``deploy/vetoes.py`` quotes them)."""

from __future__ import annotations

import random
import re
from collections.abc import Iterable, Mapping
from dataclasses import replace
from typing import Any, get_args

import pytest
from costmap_stub import load
from deploy_helpers import card, static, workload

from cloudoptics.costmap import deploy_jobs
from cloudoptics.costmap.collectors import network
from cloudoptics.costmap.deploy import vetoes as engine
from cloudoptics.costmap.deploy.types import (
    DEMAND_FACTS,
    K_GRID,
    Answers,
    CouldntCheck,
    DeployContext,
    Stretch,
)
from cloudoptics.costmap.deploy.vetoes import (
    VetoHit,
    blocks,
    caveat_stretches,
    caveats,
    caveats_at,
    confidence_cap,
    stretches,
    vetoed_at,
    vetoes_at,
)
from cloudoptics.costmap.model import MapNodeRecord
from cloudoptics.costmap.moves.catalogue import load_moves
from cloudoptics.costmap.options.catalogue import evaluate_veto, load_catalogue
from cloudoptics.costmap.options.expr import compile_expr, fact_specs
from cloudoptics.costmap.profile.calibrate import Calibration
from cloudoptics.costmap.profile.features import Features
from cloudoptics.costmap.report import copy
from cloudoptics.costmap.routes import CouldntSeeLink

CAT = load_catalogue()
MOVES = load_moves()
BANNED = ("finops", "topology", "allocation key", "showback", "monte carlo", "p50", "missing")

#: Facts under which every veto of every option is clear (a Linux web app behind a public ALB,
#: answers all given, small requests, short responses).
CLEAR: dict[str, object] = {
    "k": 1.0,
    "workload.kind": "asg",
    "profile.latency_max_s": 2.0,
    "profile.concurrency_p99": 10.0,
    "profile.rate_max_m": 600.0,
    "profile.bytes_per_req_avg": 2048.0,
    "profile.conn_lifetime_est_s": 1.0,
    "profile.history_days": 30,
    "node.nlb_present": False,
    "node.apigw_websocket_on_bill": False,
    "node.idle_timeout_s": 30,
    "node.gpu_family": "",
    "node.platform": "linux",
    "node.lb_scheme": "internet-facing",
    "node.nonroot_volumes": 0,
    "node.single_instance": False,
    "node.in_asg": True,
    "node.has_load_balancer": True,
    "node.apigw_endpoint_type": "regional",
    "node.http_front_door": True,
    "node.ami_owner": "amazon",
    "node.rds_proxy_attached": False,
    "node.global_cluster": False,
    "node.logical_replication": False,
    "node.binlog_replication": False,
    "node.zero_etl_integration": False,
    "node.babelfish": False,
    "node.provisioned_instance": False,
    "workload.invocation": "sync",
    "workload.unit_vcpu": 2.0,
    "workload.unit_memory_gib": 8.0,
    "workload.mem_per_request_mb": 512.0,
    "workload.provisioned_concurrency": False,
    "workload.singleton_task": False,
    "workload.thread_safe_known": True,
    "workload.thread_safe": True,
    "workload.db_connections_min_positive": False,
    "workload.ddb_switched_recently": False,
    "scaling.ondemand_base": 2,
    "scaling.two_az_floor": 2,
    "price.region_priced": True,
    "answers.live": "live",
    "answers.downtime": "day",
    "answers.sensitivity": "internal",
    "answers.busiest": "business_hours",
    "answers.replaceable": "yes",
    "answers.first_request_delay": "yes",
}

#: veto id -> (option, variant, facts that make it true, facts that make it unknown).
CASES: dict[str, tuple[str, str, dict[str, object], dict[str, object]]] = {
    "V-LAMBDA-TIMEOUT": (
        "lambda_event",
        "x86_64",
        {"profile.latency_max_s": 1800.5},
        {"profile.latency_max_s": None},
    ),
    "V-LAMBDA-TIMEOUT-LMI": (
        "lambda_managed_instances",
        "x86_64",
        {"profile.latency_max_s": 2000.0},
        {"workload.invocation": None, "profile.latency_max_s": 2000.0},
    ),
    "V-LAMBDA-CONCURRENCY": (
        "lambda_event",
        "x86_64",
        {"profile.concurrency_p99": 1001.0},
        {"profile.concurrency_p99": None},
    ),
    "V-APIGW-TIMEOUT": (
        "apigw_http",
        "x86_64",
        {"profile.latency_max_s": 30.5},
        {"profile.latency_max_s": None},
    ),
    "V-APIGW-REST-TIMEOUT": (
        "apigw_rest",
        "x86_64",
        {"profile.latency_max_s": 29.5},
        {"profile.latency_max_s": None},
    ),
    "V-PAYLOAD": (
        "lambda_event",
        "x86_64",
        {"profile.bytes_per_req_avg": 7 * 1024 * 1024.0},
        {"profile.bytes_per_req_avg": None},
    ),
    "V-LONG-CONN": (
        "lambda_event",
        "x86_64",
        {"node.nlb_present": True},
        {"profile.conn_lifetime_est_s": None},
    ),
    "V-GPU": ("ecs_fargate", "x86_64", {"node.gpu_family": "g5"}, {"node.gpu_family": None}),
    "V-WINDOWS": (
        "ecs_managed_instances",
        "x86_64",
        {"node.platform": "windows"},
        {"node.platform": None},
    ),
    "V-WINDOWS-ARM": (
        "ecs_fargate",
        "arm64",
        {"node.platform": "windows"},
        {"node.platform": None},
    ),
    "V-FARGATE-SIZE": (
        "ecs_fargate",
        "x86_64",
        {"workload.unit_memory_gib": 256.0},
        {"workload.unit_vcpu": None},
    ),
    "V-LAMBDA-MEM": (
        "lambda_event",
        "x86_64",
        {"workload.mem_per_request_mb": 10241.0},
        {"workload.mem_per_request_mb": None},
    ),
    "V-REGION": (
        "ecs_fargate",
        "x86_64",
        {"price.region_priced": False},
        {"price.region_priced": None},
    ),
    "V-PRIVATE": (
        "lambda_function_url",
        "x86_64",
        {"node.lb_scheme": "internal"},
        {"node.lb_scheme": None},
    ),
    "V-LOCAL-STATE": (
        "ecs_fargate",
        "x86_64",
        {"answers.replaceable": "no"},
        {"answers.replaceable": None},
    ),
    "V-COLD-START": (
        "lambda_event",
        "x86_64",
        {"answers.first_request_delay": "no"},
        {"answers.first_request_delay": None},
    ),
    "V-SPOT": (
        "ec2_on_demand",
        "spot",
        {"answers.downtime": "minutes", "scaling.ondemand_base": 0},
        {"answers.downtime": "minutes", "scaling.ondemand_base": None},
    ),
    "V-MI-14D": (
        "ecs_managed_instances",
        "x86_64",
        {
            "workload.singleton_task": True,
            "node.has_load_balancer": False,
            "answers.downtime": "minutes",
        },
        {
            "workload.singleton_task": None,
            "node.has_load_balancer": False,
            "answers.downtime": "minutes",
        },
    ),
    "V-CUSTOM-AMI": (
        "ecs_managed_instances",
        "x86_64",
        {"node.ami_owner": "self"},
        {"node.ami_owner": None},
    ),
    "V-NON-HTTP": (
        "ecs_express_mode",
        "x86_64",
        {"node.http_front_door": False},
        {"node.http_front_door": None},
    ),
    "V-THREAD-SAFETY": (
        "lambda_managed_instances",
        "x86_64",
        {"workload.thread_safe": False},
        {"workload.thread_safe_known": None, "workload.thread_safe": None},
    ),
    "V-AURORA-PAUSE": (
        "aurora_serverless",
        "standard",
        {"node.rds_proxy_attached": True},
        {"node.logical_replication": None},
    ),
    "V-DDB-SWITCH": (
        "dynamodb_on_demand",
        "standard",
        {"workload.ddb_switched_recently": True},
        {"workload.ddb_switched_recently": None},
    ),
}


def facts(**over: object) -> dict[str, object]:
    out = dict(CLEAR)
    out.update({k.replace("__", "."): v for k, v in over.items()})
    return out


def with_(base: Mapping[str, object], extra: Mapping[str, object]) -> dict[str, object]:
    out = dict(base)
    out.update(extra)
    return out


def hit(veto_id: str, hits: tuple[VetoHit, ...]) -> VetoHit | None:
    return next((h for h in hits if h.veto_id == veto_id), None)


def test_every_catalogue_veto_has_a_case() -> None:
    assert set(CASES) == set(CAT.vetoes)


@pytest.mark.parametrize("veto_id", sorted(CASES))
def test_veto_false_is_clear(veto_id: str) -> None:
    option, variant, _, _ = CASES[veto_id]
    hits = vetoes_at(option, variant, CLEAR, CAT)
    assert hits == ()  # clear hits are omitted


@pytest.mark.parametrize("veto_id", sorted(CASES))
def test_veto_true_blocks(veto_id: str) -> None:
    # X20: a veto resting on a quota AWS can raise is a caveat when true, never a block.
    option, variant, true, _ = CASES[veto_id]
    hits = vetoes_at(option, variant, with_(CLEAR, true), CAT)
    got = hit(veto_id, hits)
    adjustable = CAT.vetoes[veto_id].adjustable
    assert got is not None and got.outcome == ("caveat" if adjustable else "blocked")
    assert got.reason == CAT.vetoes[veto_id].reason
    assert blocks(hits) is not adjustable


@pytest.mark.parametrize("veto_id", sorted(CASES))
def test_veto_unknown_follows_on_unknown(veto_id: str) -> None:
    option, variant, _, unknown = CASES[veto_id]
    hits = vetoes_at(option, variant, with_(CLEAR, unknown), CAT)
    got = hit(veto_id, hits)
    assert got is not None
    if CAT.vetoes[veto_id].on_unknown == "block":
        assert got.outcome == "unknown_block" and blocks(hits)
        assert got.unknown and set(got.unknown) <= {k for k, v in unknown.items() if v is None}
        assert got.reason.startswith(copy.VETO_COULDNT_CHECK)
    else:
        # Round 2, finding 1: an unread fact is never stated as a fact; the caveat says what we
        # couldn't see and to check it before moving.
        veto = CAT.vetoes[veto_id]
        assert got.outcome == "caveat" and not blocks(hits) and got.unknown
        assert got.reason == veto.unknown_reason and got.reason.startswith("We couldn't see")
        assert got.before_you_move == veto.unknown_before_you_move
        assert got.before_you_move is not None and "before you move" in got.before_you_move
        assert got.reason != veto.reason


def test_v_lambda_timeout_true() -> None:
    hits = vetoes_at("lambda_event", "x86_64", facts(profile__latency_max_s=2400.0), CAT)
    assert [h.veto_id for h in hits if h.outcome == "blocked"] == ["V-LAMBDA-TIMEOUT"]


def test_lambda_timeout_is_1800_never_900() -> None:
    for seconds, blocked in ((901.0, False), (1800.0, False), (1800.001, True)):
        hits = vetoes_at("lambda_event", "x86_64", facts(profile__latency_max_s=seconds), CAT)
        assert (hit("V-LAMBDA-TIMEOUT", hits) is not None) is blocked, seconds


def test_lmi_async_5400() -> None:
    def lmi(invocation: str, seconds: float) -> bool:
        f = facts(workload__invocation=invocation, profile__latency_max_s=seconds)
        return (
            hit("V-LAMBDA-TIMEOUT-LMI", vetoes_at("lambda_managed_instances", "x86_64", f, CAT))
            is not None
        )

    assert not lmi("async", 5400.0) and lmi("async", 5400.5)
    assert not lmi("esm", 3600.0)
    assert not lmi("sync", 1800.0) and lmi("sync", 1800.5)


def test_apigw_rest_29_http_30() -> None:
    f = facts(profile__latency_max_s=29.5, node__apigw_endpoint_type="edge")
    assert hit("V-APIGW-TIMEOUT", vetoes_at("apigw_rest", "x86_64", f, CAT)) is not None
    assert hit("V-APIGW-TIMEOUT", vetoes_at("apigw_http", "x86_64", f, CAT)) is None
    over = vetoes_at("apigw_http", "x86_64", facts(profile__latency_max_s=30.5), CAT)
    assert (h := hit("V-APIGW-TIMEOUT", over)) is not None and h.outcome == "blocked"


# --- #174 review I1 (X20): an adjustable AWS quota is never a hard veto -----------------------

#: How a source quote shows that the quota it states can be raised (the quota tables' "Can be
#: increased" column and the REST timeout footnote, read 22 Dec 2026).
ADJUSTABLE_MARKERS = ("Tens of thousands", "You can raise", "| Yes")


def test_every_veto_citing_an_adjustable_quota_is_a_caveat() -> None:
    cited: set[str] = set()
    for v in CAT.vetoes.values():
        if any(m in s.quote for s in v.sources for m in ADJUSTABLE_MARKERS):
            cited.add(v.id)
            assert v.adjustable and v.on_unknown == "caveat" and v.before_you_move, v.id
        else:
            assert not v.adjustable, v.id
    assert cited == {"V-LAMBDA-CONCURRENCY", "V-APIGW-REST-TIMEOUT"}


def test_concurrency_over_the_quota_is_a_caveat_not_a_block() -> None:
    hits = vetoes_at("lambda_event", "x86_64", facts(profile__rate_max_m=60 * 10_001.0), CAT)
    got = hit("V-LAMBDA-CONCURRENCY", hits)
    assert got is not None and got.outcome == "caveat" and not blocks(hits)
    assert confidence_cap(hits) == "medium"
    line = got.before_you_move
    assert line is not None and line in caveats(hits)
    assert "raise" in line and "Lambda concurrency quota" in line and "new AWS accounts" in line
    # The option stays in at every traffic level.
    assert stretches("lambda_event", "x86_64", lambda_ctx(), CAT) == ()


@pytest.mark.parametrize("endpoint", ["regional", "private"])
def test_rest_regional_or_private_over_29_s_is_a_caveat(endpoint: str) -> None:
    f = facts(profile__latency_max_s=45.0, node__apigw_endpoint_type=endpoint)
    hits = vetoes_at("apigw_rest", "x86_64", f, CAT)
    assert hit("V-APIGW-TIMEOUT", hits) is None and not blocks(hits)
    got = hit("V-APIGW-REST-TIMEOUT", hits)
    assert got is not None and got.outcome == "caveat"
    assert got.before_you_move is not None and "request rate" in got.before_you_move


def test_rest_edge_over_29_s_stays_a_hard_veto() -> None:
    f = facts(profile__latency_max_s=29.5, node__apigw_endpoint_type="edge")
    hits = vetoes_at("apigw_rest", "x86_64", f, CAT)
    h = hit("V-APIGW-TIMEOUT", hits)
    assert h is not None and h.outcome == "blocked"
    assert hit("V-APIGW-REST-TIMEOUT", hits) is None
    # #174 review round 2, 7: the block says AWS lets you switch the API to Regional.
    line = h.before_you_move
    assert line is not None and "Regional" in line and "edge-optimized" in line
    # An HTTP API has no such switch: no line.
    http = vetoes_at("apigw_http", "x86_64", facts(profile__latency_max_s=31.0), CAT)
    g = hit("V-APIGW-TIMEOUT", http)
    assert g is not None and g.before_you_move is None


def test_rest_unread_endpoint_type_fails_closed_with_a_fix() -> None:
    f = facts(profile__latency_max_s=29.5, node__apigw_endpoint_type=None)
    got = hit("V-APIGW-TIMEOUT", vetoes_at("apigw_rest", "x86_64", f, CAT))
    assert got is not None and got.outcome == "unknown_block"
    assert copy.VETO_FIX["snapshot"] in got.reason


@pytest.mark.parametrize(
    "types,want",
    [
        ([["REGIONAL"]], "regional"),
        ([["PRIVATE"]], "private"),
        ([["EDGE"]], "edge"),
        ([["REGIONAL"], ["EDGE"]], "edge"),  # the strictest of the app's REST APIs
        ([[]], None),
        # One REST API unread: it may be edge-optimized, so the strictest stays unknown.
        ([["REGIONAL"], []], None),
        # No REST API yet (#174 review round 2, 6): the customer creates a Regional one.
        ([], "regional"),
    ],
)
def test_rest_endpoint_type_from_the_scanned_front_doors(
    types: list[list[str]], want: str | None
) -> None:
    nodes = {
        f"aws:111122223333:us-east-1:apigw_rest:api{n}": MapNodeRecord(
            node_id=f"aws:111122223333:us-east-1:apigw_rest:api{n}",
            kind="apigw_rest",
            native_id=f"api{n}",
            account_id="111122223333",
            attrs={"endpointConfiguration": {"types": t}},
        )
        for n, t in enumerate(types)
    }
    w = workload(
        kind="lambda_fn", primary="aws:111122223333:us-east-1:lambda_fn:f", front=tuple(nodes)
    )
    got = deploy_jobs.workload_facts(w, {}, nodes)
    assert got.get("node.apigw_endpoint_type") == want


def lambda_ctx(**feature_over: Any) -> DeployContext:
    base: dict[str, Any] = {
        "latency_max_s": 2.0,
        "concurrency_p99": 350.0,
        "rate_max_m": 600.0,
        "bytes_per_req_avg": 2048.0,
        "conn_lifetime_est_s": 1.0,
        "history_days": 30,
    }
    base.update(feature_over)
    return DeployContext(
        workload=workload(),
        features=Features(**base),
        static=static(platform="linux", gpu_family="", nonroot_volumes=0, single_instance=False),
        calib=Calibration(a=360.0, b=0.2, r2=0.95, se_b=0.01, n=672),
        present=CouldntCheck("not_profiled", "not read yet"),
        scaling_coverage="ok",
        answers=Answers(live="live", downtime="day", replaceable="yes", first_request_delay="yes"),
        rates=card(),
        catalogue=CAT,
        moves=MOVES,
        held=(),
        region="us-east-1",
        day_rate_usd=None,
        demand_h=(),
        weekday_h=(),
        bill={},
        extra_facts={
            "price.region_priced": True,
            "workload.mem_per_request_mb": 512.0,
            "workload.provisioned_concurrency": False,
            "workload.invocation": "sync",
        },
    )


#: The catalogue with V-LAMBDA-CONCURRENCY as a hard veto: X20 made the only demand veto a
#: caveat, so the stretch machinery is tested on this stand-in.
HARD = replace(
    CAT,
    vetoes={
        **CAT.vetoes,
        "V-LAMBDA-CONCURRENCY": CAT.vetoes["V-LAMBDA-CONCURRENCY"].model_copy(
            update={"adjustable": False, "on_unknown": "block"}
        ),
    },
)


def test_concurrency_veto_appears_at_higher_k_only() -> None:
    ctx = lambda_ctx()
    got = stretches("lambda_event", "x86_64", ctx, HARD)
    # 350 x k > 1000 from k > 2.857: the first grid point above is K_GRID[28] (about 3.3).
    assert K_GRID[27] * 350 < 1000 < K_GRID[28] * 350
    assert got == (Stretch(K_GRID[28], K_GRID[-1], "V-LAMBDA-CONCURRENCY"),)
    at = vetoed_at("lambda_event", "x86_64", ctx, HARD)
    assert at(1.0) == () and at(2.0) == ()  # k is applied once, never squared
    assert at(5.0) == ("V-LAMBDA-CONCURRENCY",)


def test_rate_limit_scales_with_k() -> None:
    # 1,200 requests a second at the peak minute: over 10 x 1,000 from k > 8.33.
    ctx = lambda_ctx(concurrency_p99=1.0, rate_max_m=1200.0 * 60)
    (s,) = stretches("lambda_event", "x86_64", ctx, HARD)
    assert s.veto_id == "V-LAMBDA-CONCURRENCY" and 8.33 < s.k_lo < 10 and s.k_hi == K_GRID[-1]


def test_stretches_merge_runs_per_veto() -> None:
    # Unknown response time blocks at every k; the concurrency veto only from about 3.3.
    ctx = lambda_ctx(latency_max_s=None)
    got = stretches("lambda_event", "x86_64", ctx, HARD)
    assert got == (
        Stretch(K_GRID[0], K_GRID[-1], "V-LAMBDA-TIMEOUT"),
        Stretch(K_GRID[28], K_GRID[-1], "V-LAMBDA-CONCURRENCY"),
    )


def test_stretch_with_a_gap_is_two_runs() -> None:
    class Bumpy:
        """A stand-in context whose concurrency is high only at the two ends of the grid."""

        def facts(self, k: float = 1.0) -> dict[str, object]:
            out = with_(CLEAR, {"k": k})
            out["profile.concurrency_p99"] = 2000.0 if k < 0.1 or k > 10 else 1.0
            return out

    got = stretches("lambda_event", "x86_64", Bumpy(), HARD)  # type: ignore[arg-type]
    assert [s.veto_id for s in got] == ["V-LAMBDA-CONCURRENCY"] * 2
    assert got[0].k_lo == K_GRID[0] and got[0].k_hi < 0.1
    assert got[1].k_lo > 10 and got[1].k_hi == K_GRID[-1]


def test_unknown_block_blocks_and_caveat_caps() -> None:
    unknown = vetoes_at("lambda_event", "x86_64", facts(profile__latency_max_s=None), CAT)
    (u,) = [h for h in unknown if h.veto_id == "V-LAMBDA-TIMEOUT"]
    assert u.outcome == "unknown_block" and blocks(unknown)
    assert u.unknown == ("profile.latency_max_s",)
    assert copy.VETO_FIX["traffic_none"] in u.reason

    cav = vetoes_at("lambda_event", "x86_64", facts(profile__bytes_per_req_avg=None), CAT)
    assert [h.outcome for h in cav] == ["caveat"] and not blocks(cav)
    assert caveats(cav) == (CAT.vetoes["V-PAYLOAD"].unknown_before_you_move,)
    assert confidence_cap(cav) == "medium"
    assert confidence_cap(()) is None and caveats(()) == ()


def test_caveats_keep_order_and_drop_repeats() -> None:
    a = VetoHit("V-A", "caveat", "r", "Check one.")
    b = VetoHit("V-B", "caveat", "r", "Check one.")
    c = VetoHit("V-C", "caveat", "r", None)
    d = VetoHit("V-D", "blocked", "r", "Not a caveat.")
    assert caveats((a, b, c, d)) == ("Check one.",)


def test_couldnt_check_before_traffic_is_read_says_turn_it_on() -> None:
    f = facts(profile__latency_max_s=None, profile__history_days=0)
    (u,) = [
        h for h in vetoes_at("lambda_event", "x86_64", f, CAT) if h.veto_id == "V-LAMBDA-TIMEOUT"
    ]
    assert copy.VETO_FIX["traffic_off"] in u.reason


@pytest.mark.parametrize(
    "move_id,option,variant",
    [
        ("M17", "ec2_on_demand", "spot"),
        ("M24", "ecs_fargate", "x86_64"),
        ("M25", "lambda_event", "x86_64"),
    ],
)
def test_local_state_unanswered_blocks_m17_m24_m25(move_id: str, option: str, variant: str) -> None:
    assert "V-LOCAL-STATE" in MOVES.moves[move_id].requires
    unanswered = vetoes_at(option, variant, facts(answers__replaceable=None), CAT)
    got = hit("V-LOCAL-STATE", unanswered)
    assert got is not None and got.outcome == "unknown_block" and blocks(unanswered)
    assert copy.VETO_FIX["answer_q5"] in got.reason
    for answer in ("no", "dont_know"):
        hits = vetoes_at(option, variant, facts(answers__replaceable=answer), CAT)
        assert (h := hit("V-LOCAL-STATE", hits)) is not None and h.outcome == "blocked"
    yes = vetoes_at(option, variant, facts(), CAT)
    assert hit("V-LOCAL-STATE", yes) is None


def test_local_state_does_not_hold_lambda_to_fargate() -> None:
    # M26 (Lambda to Fargate): a function has no disk of its own, so question 5 doesn't matter.
    lam = facts(workload__kind="lambda", answers__replaceable=None)
    hits = vetoes_at("ecs_fargate", "x86_64", lam, CAT)
    assert hit("V-LOCAL-STATE", hits) is None and not blocks(hits)


def test_move_requirements_name_known_vetoes() -> None:
    for move in MOVES.moves.values():
        for req in move.requires:
            if req.startswith("V-"):
                assert req in CAT.vetoes, (move.id, req)


def test_unknown_option_raises() -> None:
    with pytest.raises(KeyError):
        vetoes_at("no_such_option", "x86_64", CLEAR, CAT)


def test_vetoes_deterministic() -> None:
    worst = facts(
        profile__latency_max_s=None,
        profile__bytes_per_req_avg=None,
        node__nlb_present=True,
        answers__replaceable=None,
        profile__concurrency_p99=5000.0,
    )
    first = vetoes_at("lambda_event", "x86_64", worst, CAT)
    assert [h.veto_id for h in first] == sorted(h.veto_id for h in first)
    rng = random.Random(7)  # noqa: S311 (a seeded shuffle, not security)
    for _ in range(50):
        items = list(worst.items())
        rng.shuffle(items)
        assert vetoes_at("lambda_event", "x86_64", dict(items), CAT) == first
    ctx = lambda_ctx(latency_max_s=None)
    assert stretches("lambda_event", "x86_64", ctx, CAT) == stretches(
        "lambda_event", "x86_64", ctx, CAT
    )


def test_outcomes_match_evaluate_veto() -> None:
    """The engine's cached predicates give the same answer as ``evaluate_veto`` (Task 10)."""
    rng = random.Random(11)  # noqa: S311 (a seeded draw, not security)
    names = sorted(CLEAR)
    for _ in range(300):
        f = dict(CLEAR)
        for name in rng.sample(names, 4):
            f[name] = None
        f["profile.latency_max_s"] = rng.choice([None, 10.0, 29.5, 1801.0, 6000.0])
        f["profile.concurrency_p99"] = rng.choice([None, 10.0, 700.0, 2000.0])
        f["profile.bytes_per_req_avg"] = rng.choice([None, 2048.0, 700_000.0, 4e6, 8e6])
        for veto in CAT.vetoes.values():
            for option_id in veto.applies_to:
                variant = rng.choice(["x86_64", "arm64", "spot", "lambda_target"])
                want = evaluate_veto(veto, with_(f, {"variant": variant}), option_id)
                got = engine.outcome(veto, option_id, variant, f, CAT)
                assert got == want, (veto.id, option_id)


def catalogue_rules() -> list[str]:
    """Every predicate the deployment job evaluates on ``DeployContext.facts(k)``."""
    rules = [r for v in CAT.vetoes.values() for r in (v.when, *v.when_by_option.values())]
    rules += [lim.when for o in CAT.options.values() for lim in o.limits]
    rules += [c.when for o in CAT.options.values() for c in o.confidence_rules]
    rules += [m.detect for m in MOVES.moves.values()]
    rules += [r for v in CAT.vetoes.values() if v.near for r in v.near.rules()]
    rules += [c.when for m in MOVES.moves.values() for c in m.confidence_rules]
    return rules


def test_no_catalogue_rule_reads_k_beside_demand() -> None:
    """``DeployContext.facts(k)`` already scales demand facts by k: a rule that reads ``k`` as
    well scales them twice, whatever the form (``k *``, ``/ k``, ``1000 / k``; found while
    building Task 21, widened by the #174 review I2)."""
    specs = frozenset(fact_specs())
    for rule in catalogue_rules():
        names = compile_expr(rule, specs).names
        if names & DEMAND_FACTS:
            assert "k" not in names, rule


def test_rules_at_k_equal_rules_on_demand_scaled_by_k() -> None:
    """The invariant itself: every veto rule on ``ctx.facts(k)`` gives what it gives on the
    k = 1 facts with only the demand facts multiplied by k."""
    specs = frozenset(fact_specs())
    ctx = lambda_ctx(concurrency_p99=350.0, rate_max_m=1200.0 * 60)
    base = ctx.facts(1.0)
    for veto in CAT.vetoes.values():
        for option_id in veto.applies_to:
            expr = compile_expr(veto.rule_for(option_id), specs)
            for k in K_GRID:
                scaled = {
                    n: (v * k if n in DEMAND_FACTS and v is not None else v)  # type: ignore[operator]
                    for n, v in base.items()
                }
                for variant in CAT.options[option_id].variants or ["x86_64"]:
                    at_k = expr.eval({**ctx.facts(k), "variant": variant})
                    pre = expr.eval({**scaled, "k": 1.0, "variant": variant})
                    assert at_k == pre, (veto.id, option_id, k)


def test_every_block_fact_has_a_fix() -> None:
    """Each fact a blocking veto reads maps to a fix that clears it, or is listed as one we
    never read (and then the veto says so instead of pointing at a fix)."""
    specs = frozenset(fact_specs())
    for veto in CAT.vetoes.values():
        if veto.on_unknown != "block":
            continue
        for rule in (veto.when, *veto.when_by_option.values()):
            for name in compile_expr(rule, specs).names:
                if name in ("k", "variant"):
                    continue
                key = engine.fix_key(name, CLEAR)
                assert key in copy.VETO_FIX, (veto.id, name)
                assert (key == "not_read") is (name in engine.NOT_READ), (veto.id, name)


def test_fix_text_is_plain() -> None:
    texts = [copy.VETO_COULDNT_CHECK, *copy.VETO_FIX.values()]
    for text in texts:
        for word in BANNED:
            assert word not in text.lower(), (word, text)


def test_money_never_in_hits() -> None:
    hits = vetoes_at("lambda_event", "x86_64", facts(profile__latency_max_s=None), CAT)
    for h in hits:
        assert not re.search(r"\$\s?\d", h.reason)


# --- #174 review B1: V-LOCAL-STATE reads the disks the scan already saw ------------------------

ASG = "aws:111122223333:us-east-1:asg:web"


def scanned(n: int, *data_disks: str, root: bool = True) -> MapNodeRecord:
    """The recorded DescribeInstances instance (EC2 API Reference shape), kept by the
    collector's own allow-list, with extra disks attached."""
    inst = load("ec2_describe_instances")["Reservations"][0]["Instances"][0]
    inst["InstanceId"] = f"i-{n:017x}"
    for dev in data_disks:
        inst["BlockDeviceMappings"].append(
            {"DeviceName": dev, "Ebs": {"VolumeId": f"vol-{n:017x}", "Status": "attached"}}
        )
    if not root:
        inst.pop("RootDeviceName")
    return MapNodeRecord(
        node_id=f"aws:111122223333:us-east-1:ec2_instance:{inst['InstanceId']}",
        kind="ec2_instance",
        native_id=inst["InstanceId"],
        account_id="111122223333",
        region="us-east-1",
        attrs=network.instance_attrs(inst),
    )


def asg_ctx(*instances: MapNodeRecord) -> DeployContext:
    """An Auto Scaling group of the given scanned instances, its static facts built by the
    deployment job's own ``static_facts``."""
    nodes = {i.node_id: i for i in instances}
    w = workload(kind="asg", primary=ASG, nodes=(ASG, *nodes))
    st, _ = deploy_jobs.static_facts(w, nodes, card())
    return replace(lambda_ctx(), workload=w, static=st)


def test_collector_counts_disks_other_than_the_root_disk() -> None:
    assert scanned(1).attrs["NonRootVolumes"] == 0
    assert scanned(1, "/dev/sdf", "/dev/sdg").attrs["NonRootVolumes"] == 2
    # Without the root device name we can't tell the root disk apart: not counted, not 0.
    assert "NonRootVolumes" not in scanned(1, "/dev/sdf", root=False).attrs


def test_q5_yes_clears_local_state_on_a_scanned_asg() -> None:
    ctx = asg_ctx(scanned(1), scanned(2))
    facts_ = ctx.facts()
    assert facts_["node.nonroot_volumes"] == 0 and facts_["workload.kind"] == "asg"
    assert hit("V-LOCAL-STATE", vetoes_at("ecs_fargate", "x86_64", facts_, CAT)) is None


def test_a_data_disk_keeps_local_state_blocked_after_q5_yes() -> None:
    # The largest count over the group's instances: one instance with a data disk is enough.
    ctx = asg_ctx(scanned(1), scanned(2, "/dev/sdf"))
    assert ctx.facts()["node.nonroot_volumes"] == 1
    got = hit("V-LOCAL-STATE", vetoes_at("ecs_fargate", "x86_64", ctx.facts(), CAT))
    assert got is not None and got.outcome == "blocked"


@pytest.mark.parametrize("instances", [(), ("no_root",)])
def test_unread_disks_stay_unknown_with_a_fix_that_reads_them(instances: tuple[str, ...]) -> None:
    # No running instance at scan time, or an instance without a root device name.
    ctx = asg_ctx(*(scanned(1, root=False) for _ in instances))
    assert ctx.facts()["node.nonroot_volumes"] is None
    got = hit("V-LOCAL-STATE", vetoes_at("ecs_fargate", "x86_64", ctx.facts(), CAT))
    assert got is not None and got.outcome == "unknown_block"
    assert got.unknown == ("node.nonroot_volumes",)  # M1: "single instance" can't change it
    assert copy.VETO_FIX["volumes"] in got.reason


def test_local_state_disk_terms_only_for_servers() -> None:
    # An ECS service on EC2 has no instance of its own in the workload: unread disks and
    # "single instance" don't count, question 5 decides.
    ecs = facts(
        workload__kind="ecs_service",
        workload__launch_type="ec2",
        node__nonroot_volumes=None,
        node__single_instance=True,
        node__in_asg=False,
    )
    assert hit("V-LOCAL-STATE", vetoes_at("ecs_fargate", "x86_64", ecs, CAT)) is None
    ec2 = with_(ecs, {"workload.kind": "ec2"})
    got = hit("V-LOCAL-STATE", vetoes_at("ecs_fargate", "x86_64", ec2, CAT))
    assert got is not None and got.outcome == "blocked"


# --- #174 review I5: V-LOCAL-STATE applies to the option and fails closed ---------------------

#: Sources whose running copies may keep data on their own disk: (workload.kind, launch type).
#: ECS on EC2 or Managed Instances: Docker volumes and host bind mounts live on the instance
#: (docker-volumes.html, bind-mounts.html, read 22 Dec 2026).
STATEFUL = (
    ("asg", None),
    ("ec2", None),
    ("ecs_service", "ec2"),
    ("ecs_service", "managed_instances"),
)
#: Sources with no disk of their own to lose: Lambda, App Runner, ECS on Fargate.
STATELESS = (("lambda", None), ("apprunner_svc", None), ("ecs_service", "fargate"))


def source(kind: str, launch_type: str | None, **over: object) -> dict[str, object]:
    return facts(workload__kind=kind, workload__launch_type=launch_type, **over)


def first_variant(option_id: str) -> str:
    return CAT.options[option_id].variants[0]


def local_state_gaps(moves: Iterable[Any]) -> tuple[list[tuple[str, str]], set[str]]:
    """The (move, problem) pairs where a re-platform move whose detect can hold for an ASG, an
    EC2 set or ECS on EC2 or Managed Instances (every other fact unknown) is not held by
    V-LOCAL-STATE until question 5 is "yes", and the ids of the moves checked."""
    specs = frozenset(fact_specs())
    veto = CAT.vetoes["V-LOCAL-STATE"]
    gaps: list[tuple[str, str]] = []
    checked: set[str] = set()
    for move in moves:
        detect = compile_expr(move.detect, specs)
        # A move from servers names its source kind (M32, static content, names none).
        if move.kind != "replatform" or "workload.kind" not in detect.names:
            continue
        for kind, launch_type in STATEFUL:
            if detect.eval({"workload.kind": kind, "workload.launch_type": launch_type}) is False:
                continue
            checked.add(move.id)
            # The UI lists what to answer to see a move from requires (requirement_kinds).
            if "answers.replaceable" not in move.requires:
                gaps.append((move.id, "requires answers.replaceable"))
            for option in move.target_options:
                if option not in veto.applies_to:
                    gaps.append((move.id, f"{option} not in V-LOCAL-STATE"))
                    continue
                unanswered = source(kind, launch_type, answers__replaceable=None)
                got = hit(
                    "V-LOCAL-STATE", vetoes_at(option, first_variant(option), unanswered, CAT)
                )
                if got is None or got.outcome != "unknown_block":
                    gaps.append((move.id, f"{option} not held for {kind}"))
    return gaps, checked


def test_every_replatform_move_from_servers_is_subject_to_local_state() -> None:
    gaps, checked = local_state_gaps(MOVES.moves.values())
    assert gaps == []
    assert checked >= {"M24", "M25", "M29"}


@pytest.mark.parametrize("target", ["ecs_ec2", "eks_ec2_nodes", "ecs_managed_instances"])
def test_a_future_move_to_servers_of_your_own_would_be_caught(target: str) -> None:
    """#174 review round 2, 11: a move from servers to ECS on EC2, EKS EC2 nodes or ECS Managed
    Instances also lands on disks of the customer's own; the check fails closed on it."""
    future = MOVES.moves["M24"].model_copy(update={"id": "M-FUTURE", "target_options": [target]})
    gaps, checked = local_state_gaps([future])
    assert "M-FUTURE" in checked
    assert ("M-FUTURE", f"{target} not in V-LOCAL-STATE") in gaps


@pytest.mark.parametrize("kind,launch_type", STATELESS)
def test_stateless_sources_are_never_held_by_local_state(
    kind: str, launch_type: str | None
) -> None:
    # M26 (Lambda to Fargate), M31 (App Runner to Express Mode): nothing on a disk to lose.
    unanswered = source(kind, launch_type, answers__replaceable=None, node__nonroot_volumes=None)
    for option in CAT.vetoes["V-LOCAL-STATE"].applies_to:
        for variant in CAT.options[option].variants:
            assert hit("V-LOCAL-STATE", vetoes_at(option, variant, unanswered, CAT)) is None


def test_m29_ecs_on_ec2_to_fargate_answer_q5_clears_it() -> None:
    for launch_type in ("ec2", "managed_instances"):
        unanswered = hit(
            "V-LOCAL-STATE",
            vetoes_at(
                "ecs_fargate",
                "x86_64",
                source("ecs_service", launch_type, answers__replaceable=None),
                CAT,
            ),
        )
        assert unanswered is not None and unanswered.outcome == "unknown_block"
        assert copy.VETO_FIX["answer_q5"] in unanswered.reason
        no = hit(
            "V-LOCAL-STATE",
            vetoes_at(
                "ecs_fargate",
                "x86_64",
                source("ecs_service", launch_type, answers__replaceable="no"),
                CAT,
            ),
        )
        assert no is not None and no.outcome == "blocked"
        yes = vetoes_at("ecs_fargate", "x86_64", source("ecs_service", launch_type), CAT)
        assert hit("V-LOCAL-STATE", yes) is None


def test_ecs_with_an_unread_launch_type_fails_closed() -> None:
    # A capacity-provider service has no launchType: it may be on EC2, so it is held...
    unread = source("ecs_service", None, answers__replaceable=None)
    got = hit("V-LOCAL-STATE", vetoes_at("ecs_fargate", "x86_64", unread, CAT))
    assert got is not None and got.outcome == "unknown_block"
    assert copy.VETO_FIX["answer_q5"] in got.reason
    # ...and answering yes to question 5 clears it whatever the launch type.
    assert (
        hit("V-LOCAL-STATE", vetoes_at("ecs_fargate", "x86_64", source("ecs_service", None), CAT))
        is None
    )


def test_local_state_never_holds_the_on_demand_servers_you_run() -> None:
    unanswered = source("asg", None, answers__replaceable=None)
    assert hit("V-LOCAL-STATE", vetoes_at("ec2_on_demand", "on_demand", unanswered, CAT)) is None
    spot = hit("V-LOCAL-STATE", vetoes_at("ec2_on_demand", "spot", unanswered, CAT))
    assert spot is not None and spot.outcome == "unknown_block"  # M17 Spot replaces servers


# --- #174 review I3: a traffic fact's fix follows why it wasn't read ---------------------------


def timeout_hit(**over: object) -> VetoHit:
    f = facts(profile__latency_max_s=None, **over)
    got = hit("V-LAMBDA-TIMEOUT", vetoes_at("lambda_event", "x86_64", f, CAT))
    assert got is not None and got.outcome == "unknown_block"
    return got


def test_paused_reads_say_raise_the_read_limit_and_link_it() -> None:
    got = timeout_hit(profile__read_paused=True)
    assert copy.VETO_FIX["read_limit"] in got.reason
    assert "raise this month's CloudWatch read limit" in copy.VETO_FIX["read_limit"]
    assert copy.VETO_FIX["traffic_none"] not in got.reason
    assert got.links == ("cw_limit",)
    # Paused before the first read: raising the limit is still what clears it.
    assert (
        copy.VETO_FIX["read_limit"]
        in timeout_hit(profile__read_paused=True, profile__history_days=0).reason
    )


def test_no_front_door_says_response_times_are_never_recorded() -> None:
    got = timeout_hit(workload__kind="asg", node__latency_recorded=False)
    assert copy.VETO_FIX["no_front_door"] in got.reason
    assert copy.VETO_FIX["traffic_none"] not in got.reason
    assert got.links == ()
    # It is about response times only: a request count still waits for the daily read.
    other = facts(profile__concurrency_p99=None, node__latency_recorded=False)
    assert copy.VETO_FIX["no_front_door"] not in engine._couldnt_check(
        ("profile.concurrency_p99",), other
    )


def test_traffic_read_but_not_recorded_and_not_read_yet_keep_their_texts() -> None:
    assert copy.VETO_FIX["traffic_none"] in timeout_hit(profile__read_paused=False).reason
    off = timeout_hit(profile__read_paused=False, profile__history_days=0)
    assert copy.VETO_FIX["traffic_off"] in off.reason and off.links == ()


def test_fix_links_are_couldnt_see_links() -> None:
    allowed = set(get_args(CouldntSeeLink))
    assert set(engine.FIX_LINKS) <= set(copy.VETO_FIX)
    assert set(engine.FIX_LINKS.values()) <= allowed


# --- #174 review I4: every auto-pause blocker on AWS's page, and what to check meanwhile -----

#: aurora-serverless-v2-auto-pause.html (read 22 Dec 2026): logical replication (Aurora
#: PostgreSQL), binlog replication (Aurora MySQL), a zero-ETL integration to Redshift and
#: Babelfish's T-SQL connections keep an instance from pausing. We read none of them yet.
SETTINGS = (
    "node.logical_replication",
    "node.binlog_replication",
    "node.zero_etl_integration",
    "node.babelfish",
)


@pytest.mark.parametrize("name", SETTINGS)
def test_each_auto_pause_blocker_blocks(name: str) -> None:
    hits = vetoes_at("aurora_serverless", "standard", facts(**{name.replace(".", "__"): True}), CAT)
    assert (h := hit("V-AURORA-PAUSE", hits)) is not None and h.outcome == "blocked"


def test_unread_database_settings_say_what_to_check() -> None:
    unread = facts(**{n.replace(".", "__"): None for n in SETTINGS})
    got = hit("V-AURORA-PAUSE", vetoes_at("aurora_serverless", "standard", unread, CAT))
    assert got is not None and got.outcome == "unknown_block"
    text = copy.VETO_FIX["aurora_settings"]
    assert text in got.reason and copy.VETO_FIX["not_read"] not in got.reason
    # #174 review round 2, 8: we won't offer it, and say what to check if they plan it.
    assert text.startswith(
        "We won't offer this until we read these settings. If you plan it yourself, first check:"
    )
    assert "stays unchecked" not in text
    for needle in (
        "DB cluster parameter group",
        "rds.logical_replication",
        "binlog_format",
        "zero-ETL",
        "Babelfish",
    ):
        assert needle in text, needle
    for name in SETTINGS:
        assert engine.fix_key(name, CLEAR) == "aurora_settings"


# --- #174 review round 2, 2: an unread launch type never says "answer question 5" alone --------


@pytest.mark.parametrize("replaceable", ["no", "dont_know"])
def test_q5_answered_no_with_an_unread_launch_type_says_what_we_couldnt_read(
    replaceable: str,
) -> None:
    f = source(
        "ecs_service", None, answers__replaceable=replaceable, workload__launch_settings_read=True
    )
    got = hit("V-LOCAL-STATE", vetoes_at("ecs_fargate", "x86_64", f, CAT))
    assert got is not None and got.outcome == "unknown_block"
    assert got.unknown == ("workload.launch_type",)
    assert copy.VETO_FIX["launch_type"] in got.reason
    assert copy.VETO_FIX["answer_q5"] not in got.reason
    # The settings were read: a refresh would read nothing new, so none is offered.
    assert copy.VETO_FIX["snapshot"] not in got.reason and "map_role" not in got.links


def test_an_old_snapshot_without_launch_settings_says_refresh() -> None:
    f = source("ecs_service", None, answers__replaceable="no", workload__launch_settings_read=False)
    got = hit("V-LOCAL-STATE", vetoes_at("ecs_fargate", "x86_64", f, CAT))
    assert got is not None and got.outcome == "unknown_block"
    assert copy.VETO_FIX["snapshot"] in got.reason
    assert copy.VETO_FIX["answer_q5"] not in got.reason


# --- #174 review M1: only the unknowns that would change the outcome are listed --------------


def test_unknown_lists_only_facts_that_would_change_the_outcome() -> None:
    # An ASG: its launch type and "single instance" are unread, but neither can change
    # V-LOCAL-STATE; question 5 can.
    f = facts(
        answers__replaceable=None,
        workload__launch_type=None,
        node__single_instance=None,
    )
    got = hit("V-LOCAL-STATE", vetoes_at("ecs_fargate", "x86_64", f, CAT))
    assert got is not None and got.outcome == "unknown_block"
    assert got.unknown == ("answers.replaceable",)
    # An ECS service: its launch type does matter (Fargate is exempt).
    ecs = with_(f, {"workload.kind": "ecs_service"})
    got = hit("V-LOCAL-STATE", vetoes_at("ecs_fargate", "x86_64", ecs, CAT))
    assert got is not None and got.unknown == ("answers.replaceable", "workload.launch_type")


# --- #174 review M2: an average near a per-request or per-second limit caps confidence --------

MB = 1024 * 1024


def test_concurrency_within_twice_of_the_quota_caps_confidence() -> None:
    # concurrency_p99 is built from hourly averages; the quota counts every instant.
    near = vetoes_at("lambda_event", "x86_64", facts(profile__concurrency_p99=700.0), CAT)
    got = hit("V-LAMBDA-CONCURRENCY", near)
    assert got is not None and got.outcome == "caveat" and not blocks(near)
    assert confidence_cap(near) == "medium"
    assert got.reason == CAT.vetoes["V-LAMBDA-CONCURRENCY"].near.reason  # type: ignore[union-attr]
    assert "average" in got.reason and got.before_you_move in caveats(near)
    rate = vetoes_at("lambda_event", "x86_64", facts(profile__rate_max_m=60 * 6000.0), CAT)
    assert hit("V-LAMBDA-CONCURRENCY", rate) is not None  # a minute's average, 60 % of 10,000/s
    far = vetoes_at("lambda_event", "x86_64", facts(profile__concurrency_p99=400.0), CAT)
    assert hit("V-LAMBDA-CONCURRENCY", far) is None


@pytest.mark.parametrize(
    "option,variant,avg,near",
    [
        ("lambda_event", "x86_64", 4 * MB, True),
        ("lambda_event", "x86_64", 2 * MB, False),
        ("alb", "lambda_target", 600 * 1024, True),
        ("alb", "lambda_target", 400 * 1024, False),
        ("apigw_http", "x86_64", 6 * MB, True),
        ("apigw_rest", "x86_64", 4 * MB, False),
    ],
)
def test_payload_average_within_twice_of_the_limit_caps_confidence(
    option: str, variant: str, avg: float, near: bool
) -> None:
    hits = vetoes_at(option, variant, facts(profile__bytes_per_req_avg=float(avg)), CAT)
    got = hit("V-PAYLOAD", hits)
    if not near:
        assert got is None
        return
    assert got is not None and got.outcome == "caveat" and confidence_cap(hits) == "medium"
    assert got.reason == CAT.vetoes["V-PAYLOAD"].near.reason  # type: ignore[union-attr]


# --- #174 review round 2, finding 1: a caveat on unread facts says so ---------------------------


def test_unread_traffic_never_says_lambda_needs_more_than_1000() -> None:
    f = facts(profile__concurrency_p99=None, profile__rate_max_m=None)
    got = hit("V-LAMBDA-CONCURRENCY", vetoes_at("lambda_event", "x86_64", f, CAT))
    assert got is not None and got.outcome == "caveat"
    assert "it needs more than" not in got.reason and got.reason.startswith("We couldn't see")


def test_unread_latency_never_says_requests_take_longer_than_29_s() -> None:
    f = facts(profile__latency_max_s=None)
    got = hit("V-APIGW-REST-TIMEOUT", vetoes_at("apigw_rest", "x86_64", f, CAT))
    assert got is not None and got.outcome == "caveat"
    assert "take longer than" not in got.reason and got.reason.startswith("We couldn't see")


def test_every_caveat_veto_has_unknown_words() -> None:
    for veto in CAT.vetoes.values():
        if veto.on_unknown == "caveat":
            assert veto.unknown_reason and veto.unknown_before_you_move, veto.id


# --- #174 review round 2, 3 (X20a): adjustable-quota caveats count as one ---------------------


def quota(veto_id: str) -> VetoHit:
    return VetoHit(veto_id, "caveat", "r", "ask AWS", quota=True)


def other(veto_id: str) -> VetoHit:
    return VetoHit(veto_id, "caveat", "r", "check it")


def test_quota_caveats_alone_cap_at_medium_and_never_compound() -> None:
    three = (quota("V-LAMBDA-CONCURRENCY"), quota("V-APIGW-REST-TIMEOUT"), quota("V-Q3"))
    assert confidence_cap(three) == "medium"
    assert confidence_cap(three[:1]) == "medium"


def test_a_quota_caveat_and_another_caveat_give_low() -> None:
    assert confidence_cap((quota("V-LAMBDA-CONCURRENCY"), other("V-PAYLOAD"))) == "low"
    # Other caveats keep the ADR rule: one is medium, two are low.
    assert confidence_cap((other("V-PAYLOAD"),)) == "medium"
    assert confidence_cap((other("V-PAYLOAD"), other("V-LONG-CONN"))) == "low"
    # A block is not a caveat.
    assert confidence_cap((VetoHit("V-GPU", "blocked", "r", None),)) is None


def test_the_engine_marks_quota_caveats_on_the_real_catalogue() -> None:
    # Over the Lambda quota and the payload size unread: one quota caveat, one other.
    f = facts(profile__rate_max_m=60 * 10_001.0, profile__bytes_per_req_avg=None)
    hits = vetoes_at("lambda_event", "x86_64", f, CAT)
    by_id = {h.veto_id: h for h in hits}
    assert by_id["V-LAMBDA-CONCURRENCY"].quota and not by_id["V-PAYLOAD"].quota
    assert confidence_cap(hits) == "low"
    # Every caveat of an adjustable veto is a quota caveat, and no other is.
    for h in hits:
        assert h.quota is (h.outcome == "caveat" and CAT.vetoes[h.veto_id].adjustable)


# --- #174 review round 2, 4: caveat stretches carry the k-dependence ----------------------------


def test_lambda_concurrency_is_a_caveat_stretch_above_its_k_on_the_real_catalogue() -> None:
    ctx = lambda_ctx()  # concurrency 350: near (> 500) from k > 1.43, over 1,000 from k > 2.86
    # No demand-driven hard veto is left, so nothing blocks at any k...
    assert stretches("lambda_event", "x86_64", ctx, CAT) == ()
    # ...and the caveat stretches say where the quota matters.
    veto = CAT.vetoes["V-LAMBDA-CONCURRENCY"]
    assert veto.near is not None
    near_from = next(k for k in K_GRID if 350 * k > 500)
    every = caveat_stretches("lambda_event", "x86_64", ctx, CAT)
    got = [s for s in every if s.veto_id == "V-LAMBDA-CONCURRENCY"]
    assert got == [
        Stretch(near_from, K_GRID[27], "V-LAMBDA-CONCURRENCY", veto.near.before_you_move),
        Stretch(K_GRID[28], K_GRID[-1], "V-LAMBDA-CONCURRENCY", veto.before_you_move),
    ]
    at = caveats_at("lambda_event", "x86_64", ctx, CAT)
    assert "V-LAMBDA-CONCURRENCY" not in at(1.0) and "V-LAMBDA-CONCURRENCY" in at(5.0)


def test_caveat_stretches_leave_out_blocks_and_block_stretches_leave_out_caveats() -> None:
    ctx = lambda_ctx(latency_max_s=None)  # unknown response time blocks at every k
    assert all(
        s.veto_id != "V-LAMBDA-TIMEOUT"
        for s in caveat_stretches("lambda_event", "x86_64", ctx, CAT)
    )
    assert [s.veto_id for s in stretches("lambda_event", "x86_64", ctx, CAT)] == [
        "V-LAMBDA-TIMEOUT"
    ]


# --- node.platform and node.gpu_family from the scan (ADR-024 §5; instance_facts) --------------


def typed(n: int, itype: str, **platform: str) -> MapNodeRecord:
    """``scanned(n)`` with another instance type and the documented platform fields: the
    recorded instance says ``"PlatformDetails": "Linux/UNIX"``; ``Platform="windows"`` etc.
    replace it, ``PlatformDetails=""`` drops it (an instance that didn't return the field)."""
    inst = load("ec2_describe_instances")["Reservations"][0]["Instances"][0]
    inst["InstanceId"] = f"i-{n:017x}"
    inst["InstanceType"] = itype
    for key, value in platform.items():
        if value:
            inst[key] = value
        else:
            inst.pop(key, None)
    node = scanned(n)
    return replace(node, attrs=network.instance_attrs(inst))


def test_linux_x86_instances_give_linux_and_no_gpu() -> None:
    f = asg_ctx(typed(1, "t3.medium"), typed(2, "t3.medium")).facts()
    assert (f["node.platform"], f["node.gpu_family"], f["node.arch"]) == ("linux", "", "x86_64")
    assert hit("V-GPU", vetoes_at("ecs_fargate", "x86_64", f, CAT)) is None


def test_windows_instance_gives_windows() -> None:
    win = typed(1, "m5.large", Platform="windows", PlatformDetails="Windows")
    f = asg_ctx(win).facts()
    assert (f["node.platform"], f["node.gpu_family"]) == ("windows", "")
    got = hit("V-WINDOWS-ARM", vetoes_at("ecs_fargate", "arm64", f, CAT))
    assert got is not None and got.outcome == "blocked"
    assert hit("V-WINDOWS-ARM", vetoes_at("ecs_fargate", "x86_64", f, CAT)) is None


def test_gpu_instance_gives_its_family_and_blocks() -> None:
    f = asg_ctx(typed(1, "g5.xlarge")).facts()
    assert (f["node.platform"], f["node.gpu_family"]) == ("linux", "g5")
    got = hit("V-GPU", vetoes_at("ecs_fargate", "x86_64", f, CAT))
    assert got is not None and got.outcome == "blocked"


@pytest.mark.parametrize(
    ("instances", "platform", "gpu"),
    [
        ((), None, None),  # no instance scanned
        ((("t3.medium", ""),), None, ""),  # no PlatformDetails returned
        ((("zz9.large", "Linux/UNIX"),), "linux", None),  # a family in no documented table
        ((("t3.medium", "Linux/UNIX"), ("t3.medium", "")), None, ""),  # one instance unknown
        ((("t3.medium", "Linux/UNIX"), ("g5.xlarge", "Windows")), None, None),  # they differ
    ],
)
def test_missing_or_mixed_data_stays_unknown(
    instances: tuple[tuple[str, str], ...], platform: str | None, gpu: str | None
) -> None:
    ctx = asg_ctx(*(typed(n, t, PlatformDetails=d) for n, (t, d) in enumerate(instances, 1)))
    f = ctx.facts()
    assert (f["node.platform"], f["node.gpu_family"]) == (platform, gpu)
    # Unknown blocks: the GPU veto never reads a missing fact as "no GPU".
    if gpu is None:
        got = hit("V-GPU", vetoes_at("ecs_fargate", "x86_64", f, CAT))
        assert got is not None and got.outcome == "unknown_block"


@pytest.mark.parametrize(
    "details",
    ["Red Hat Enterprise Linux", "SUSE Linux", "Ubuntu Pro", "Red Hat BYOL Linux"],
)
def test_licensed_linux_is_not_plain_linux(details: str) -> None:
    """#186 review: a licence-included or BYOL Linux stays unknown, so M24, M25 and M28 don't
    fire (moving it drops the licence) and the present is not priced as plain Linux without
    saying so: it keeps the "operating system assumed Linux" note."""
    from cloudoptics.costmap.deploy.simulate import _os

    ctx = asg_ctx(typed(1, "t3.medium", PlatformDetails=details))
    f = {**ctx.facts(), "profile.cpu_p95": 10.0, "workload.units_mean": 2.0}
    assert f["node.platform"] is None
    specs = fact_specs()
    for move_id in ("M24", "M25", "M28"):
        assert compile_expr(MOVES.moves[move_id].detect, specs).eval(f) is not True, move_id
    os_name, notes = _os(ctx.static)
    assert os_name == "Linux" and notes and "assumed Linux" in notes[0]
    # The plain Linux instance next to it is priced as Linux with no note.
    plain = asg_ctx(typed(1, "t3.medium"))
    assert _os(plain.static) == ("Linux", ())
