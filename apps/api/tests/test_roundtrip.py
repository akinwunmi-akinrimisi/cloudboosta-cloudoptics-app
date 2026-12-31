"""Judge (a2): the staging round trip comparison (ADR-024 §8, plan Task 39 PR 12b-2, X16, T25).

Deployment A (servers) is profiled; the simulator predicts B (Lambda) and C (Fargate) over the
same complete days; each prediction is compared with the deployment's billed **compute** list
cost (X16). A pair passes when |P50 - billed| / billed <= 15% and the billed figure lies inside
P10-P90. ``map_judge_run`` rows (kind ``roundtrip``) carry the verdict per (move, target option).
"""

from __future__ import annotations

import importlib.util
import json
import sys
import uuid
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import ModuleType
from typing import Any

import numpy as np
import pytest
import yaml
from test_cloudformation import CfnLoader
from test_deploy_report_job import _no_aws

from cloudoptics.costmap.deploy import roundtrip as rt
from cloudoptics.costmap.deploy.simulate import PriceVector, simulate_vec
from cloudoptics.costmap.deploy.types import Range
from cloudoptics.costmap.profile.calibrate import Calibration

__all__ = ["_no_aws"]  # the fixture, used by name

ROOT = Path(__file__).resolve().parents[3]
SCRIPT = ROOT / "apps" / "api" / "scripts" / "roundtrip_judge.py"
STACKS = ROOT / "infra" / "roundtrip"

RUN = {"user_cloudoptics_roundtrip": "t25"}
AT = datetime(2027, 1, 15, 9, 0, tzinfo=UTC)  # a judge run's ``run_at``


def tags(deployment: str | None, run: str | None = "t25") -> dict[str, str]:
    """Tags as CUR 2.0 ``resource_tags`` keys them (normalised: ``user_`` prefix, ':' -> '_')."""
    out: dict[str, str] = {}
    if run is not None:
        out["user_cloudoptics_roundtrip"] = run
    if deployment is not None:
        out["user_cloudoptics_deployment"] = deployment
    return out


def line(
    usage_type: str, cost: str | None, deployment: str | None = "lambda", **kw: Any
) -> rt.BillLine:
    return rt.BillLine(
        usage_type=usage_type,
        usage_quantity=Decimal(1),
        list_cost_usd=None if cost is None else Decimal(cost),
        tags=kw.pop("tag_map", tags(deployment)),
        service_code=kw.pop("service_code", ""),
    )


def script() -> ModuleType:
    spec = importlib.util.spec_from_file_location("roundtrip_judge", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["roundtrip_judge"] = module
    spec.loader.exec_module(module)
    return module


# --- compare: the acceptance rule ------------------------------------------------------------


def test_pass_within_fifteen_percent_and_band() -> None:
    got = rt.compare(Range(Decimal(90), Decimal(100), Decimal(120)), Decimal(105), "asg_to_lambda")
    assert got == rt.RoundTrip(
        pair="asg_to_lambda",
        predicted=Range(Decimal(90), Decimal(100), Decimal(120)),
        billed_list_usd=Decimal(105),
        error_share=Decimal("0.047619"),
        inside_band=True,
        passed=True,
    )
    # Exactly 15% off, and inside the band: passes (the rule is <=).
    edge = rt.compare(
        Range(Decimal(100), Decimal(115), Decimal(130)), Decimal(100), "asg_to_lambda"
    )
    assert edge.error_share == Decimal("0.15") and edge.passed
    # Just over 15% fails even inside the band.
    over = rt.compare(Range(Decimal(90), Decimal("115.01"), Decimal(130)), Decimal(100), "x")
    assert over.inside_band and not over.passed
    assert Decimal("0.15") == rt.ROUNDTRIP_TOLERANCE


def test_fail_outside_band_even_within_fifteen() -> None:
    got = rt.compare(Range(Decimal(95), Decimal(100), Decimal(105)), Decimal(110), "asg_to_fargate")
    assert got.error_share == Decimal("0.090909")  # within 15%
    assert got.inside_band is False
    assert got.passed is False
    below = rt.compare(Range(Decimal(95), Decimal(100), Decimal(105)), Decimal(94), "x")
    assert not below.inside_band and not below.passed
    with pytest.raises(rt.CantJudgeError):  # nothing billed: no verdict, never a pass
        rt.compare(Range(Decimal(0), Decimal(0), Decimal(0)), Decimal(0), "x")


# --- the row and the caps it gives -----------------------------------------------------------


def test_failing_pair_caps_translation() -> None:
    failed = rt.compare(
        Range(Decimal(95), Decimal(100), Decimal(105)), Decimal(130), "asg_to_fargate"
    )
    passed = rt.compare(
        Range(Decimal(90), Decimal(100), Decimal(110)), Decimal(101), "asg_to_lambda"
    )
    rows = [
        rt.results_json(failed, eps=Decimal("0.01"), window=(date(2027, 1, 5), date(2027, 1, 10))),
        rt.results_json(passed, eps=Decimal("0.01"), window=(date(2027, 1, 5), date(2027, 1, 10))),
    ]
    fargate = rows[0]
    assert fargate["pair"] == "asg_to_fargate" and fargate["passed"] is False
    assert (fargate["move"], fargate["option"], fargate["variant"]) == (
        "M24",
        "ecs_fargate",
        "arm64",
    )
    assert json.loads(json.dumps(fargate)) == fargate  # plain JSON (Decimals as strings)

    caps = rt.translation_caps([(AT, r) for r in rows])
    assert caps[("M24", "ecs_fargate")] == "low"  # a failed translation: never recommended
    assert caps[("M25", "lambda_event")] is None  # a passed one lifts its cap
    # Express Mode runs on Fargate: a failed Fargate run caps it too (#179 review I2).
    assert caps[("M24", "ecs_express_mode")] == "low"
    # No run yet: every translation is capped at medium (review I11).
    assert set(rt.translation_caps([]).values()) == {"medium"}
    # Malformed rows give no verdict (medium), never an error.
    for bad in ({"pair": "asg_to_fargate", "passed": "yes"}, [1], "x", {"passed": False}):
        assert rt.translation_caps([(AT, bad)])[("M24", "ecs_fargate")] == "medium"


# --- which bill lines count (X16) ------------------------------------------------------------


def test_script_reads_only_compute_usage_types() -> None:
    """X16: an ALB, LCU, public IPv4, data transfer or CloudWatch line with the right tags is
    ignored, with or without a Region prefix."""
    ignored = [
        "LoadBalancerUsage",
        "EUW2-LoadBalancerUsage",
        "EUW2-LCUUsage",
        "PublicIPv4:InUseAddress",
        "EUW2-PublicIPv4:InUseAddress",
        "DataTransfer-Regional-Bytes",
        "EUW2-DataTransfer-Out-Bytes",
        "USE1-EUW2-AWS-Out-Bytes",
        "CW:MetricMonitorUsage",
        "EUW2-CW:AlarmMonitorUsage",
        "EUW2-DataProcessing-Bytes",
        "EUW2-TimedStorage-ByteHrs",
    ]
    for deployment, counted in (
        ("lambda", ["EUW2-Request-ARM", "EUW2-Lambda-GB-Second-ARM"]),
        ("fargate", ["EUW2-Fargate-ARM-vCPU-Hours:perCPU", "EUW2-Fargate-ARM-GB-Hours"]),
        ("asg", ["EUW2-BoxUsage:t4g.small", "EUW2-CPUCredits:t4g", "EUW2-EBS:VolumeUsage.gp3"]),
        ("lambda", ["Request-ARM", "Lambda-GB-Second-ARM"]),  # us-east-1: no prefix
    ):
        lines = [line(u, "1000", deployment) for u in ignored]
        lines += [line(u, "1.5", deployment) for u in counted]
        assert rt.billed_compute(lines, deployment) == Decimal("1.5") * len(counted)
    # A compute usage type of another deployment's list is not compute for this one: it stops.
    with pytest.raises(rt.UnknownUsageTypeError):
        rt.billed_compute([line("Request-ARM", "3", "fargate")], "fargate")
    # Only excluded lines: the deployment has no compute line (not deployed), no verdict.
    assert rt.billed_compute([line("LoadBalancerUsage", "3", "fargate")], "fargate") is None


def test_unknown_usage_type_stops_the_comparison() -> None:
    lines = [
        line("EUW2-Request-ARM", "1"),
        line("EUW2-Lambda-Provisioned-GB-Second-ARM", "2"),  # neither compute nor excluded
    ]
    with pytest.raises(rt.UnknownUsageTypeError) as raised:
        rt.billed_compute(lines, "lambda")
    assert raised.value.found == (("lambda", "EUW2-Lambda-Provisioned-GB-Second-ARM"),)
    # Every deployment's lines are checked before any comparison, so a judged pair can't hide
    # an unknown line of another deployment.
    with pytest.raises(rt.UnknownUsageTypeError):
        rt.check_usage_types([line("EUW2-Request-ARM", "1"), line("EUW2-Mystery", "1", "asg")])
    # x86 instead of the stacks' ARM is unknown too: the stacks run arm64 only.
    with pytest.raises(rt.UnknownUsageTypeError):
        rt.billed_compute([line("Request", "1")], "lambda")
    # A missing list cost stops the comparison too (A1b: never read as 0).
    with pytest.raises(rt.CantJudgeError):
        rt.billed_compute([line("Request-ARM", None)], "lambda")


def test_tags_select_the_run_and_the_deployment() -> None:
    # CUR 2.0 normalises tag keys; the raw form and the bare key are read the same way.
    assert rt.deployment_of(tags("lambda")) == "lambda"
    assert (
        rt.deployment_of(
            {"user:cloudoptics:roundtrip": "t25", "user:cloudoptics:deployment": "asg"}
        )
        == "asg"
    )
    assert (
        rt.deployment_of({"cloudoptics:roundtrip": "t25", "cloudoptics:deployment": "fargate"})
        == "fargate"
    )
    assert rt.deployment_of(tags("lambda", run=None)) is None  # not the run
    assert rt.deployment_of(tags("lambda", run="t26")) is None  # another run
    assert rt.deployment_of(tags(None)) is None  # the run, but no deployment
    lines = [
        line("Request-ARM", "1"),
        line("Request-ARM", "5", tag_map={}),  # untagged
        line("Lambda-GB-Second-ARM", "7", "loadgen"),  # the load generator: never counted
        line("Lambda-GB-Second-ARM", "9", tag_map=tags("lambda", run="t26")),
        line("Lambda-GB-Second-ARM", "11", "base"),
    ]
    assert rt.billed_compute(lines, "lambda") == Decimal(1)


# --- the prediction (X16: compute only) ------------------------------------------------------

CALIB = Calibration(a=360.0, b=0.04, r2=0.9, se_b=0.002, n=500, se_b_hac=0.004)
HOURS = 144


def _demand() -> list[float]:
    return [float(10_000 + 15_000 * ((h % 24) / 23)) for h in range(HOURS)]


def _draws(n: int = 400) -> tuple[np.ndarray, np.ndarray]:
    rng = np.random.default_rng(7)
    return np.maximum(rng.normal(0.04, 0.004, n), 0.0), rng.uniform(-0.02, 0.02, n)


def test_prediction_is_compute_only() -> None:
    """X16: the prediction leaves out the front door (ALB hours, LCUs), public IPv4, data
    transfer and CloudWatch, as the bill side does."""
    b, eps = _draws()
    for pair in rt.PAIRS.values():
        cfg = rt.target_config(pair, latency_avg_s=0.045)
        assert (
            cfg.front_door == "none"
            and cfg.fixed_monthly == ()
            and cfg.provisioned_concurrency == 0
        )
        assert (cfg.option_id, cfg.variant) == (pair.option, pair.variant)
        months = np.tile(np.asarray(_demand()), (len(b), 1))
        q = simulate_vec(cfg, months, CALIB, b, 1.0, rt.fixed_draws(cfg, len(b)))
        assert set(q) == set(rt.COMPUTE_DRIVERS[pair.option])
        terms = tuple((d, 0.001) for d in rt.COMPUTE_DRIVERS[pair.option])
        plain = rt.predict(cfg, PriceVector(terms), _demand(), CALIB, b, eps)
        # Front-door or network terms in the price vector change nothing.
        extra = (("alb_hours", 5.0), ("lcu_hours", 5.0), ("public_ipv4_hours", 5.0))
        assert rt.predict(cfg, PriceVector(terms + extra), _demand(), CALIB, b, eps) == plain
        assert plain.p10 <= plain.p50 <= plain.p90 and plain.p50 > 0
        # Deterministic: the same inputs give the same range (S49).
        assert rt.predict(cfg, PriceVector(terms), _demand(), CALIB, b, eps) == plain


def test_target_configs_match_the_stacks() -> None:
    """The prediction prices what the PR 12b-1 stacks deploy (infra/roundtrip)."""
    lam = yaml.load((STACKS / "lambda-alb.yaml").read_text("utf-8"), Loader=CfnLoader)  # noqa: S506
    far = yaml.load((STACKS / "fargate-alb.yaml").read_text("utf-8"), Loader=CfnLoader)  # noqa: S506
    fn = next(r for r in lam["Resources"].values() if r["Type"] == "AWS::Lambda::Function")
    assert fn["Properties"]["Architectures"] == ["arm64"]
    assert lam["Parameters"]["MemorySize"]["Default"] / 1024 == rt.LAMBDA_MEMORY_GB
    task = next(r for r in far["Resources"].values() if r["Type"] == "AWS::ECS::TaskDefinition")
    props = task["Properties"]
    assert props["RuntimePlatform"]["CpuArchitecture"] == "ARM64"
    assert int(props["Cpu"]) / 1024 == rt.FARGATE_TASK.vcpu
    assert int(props["Memory"]) / 1024 == rt.FARGATE_TASK.memory_gib
    target = next(
        r
        for r in far["Resources"].values()
        if r["Type"] == "AWS::ApplicationAutoScaling::ScalableTarget"
    )
    assert (target["Properties"]["MinCapacity"], target["Properties"]["MaxCapacity"]) == (
        rt.FARGATE_MIN,
        rt.FARGATE_MAX,
    )
    policy = next(
        r
        for r in far["Resources"].values()
        if r["Type"] == "AWS::ApplicationAutoScaling::ScalingPolicy"
    )
    tracking = policy["Properties"]["TargetTrackingScalingPolicyConfiguration"]
    assert tracking["TargetValue"] / 100 == rt.FARGATE_TARGET
    assert (
        tracking["PredefinedMetricSpecification"]["PredefinedMetricType"]
        == "ECSServiceAverageCPUUtilization"
    )


def test_judged_days_are_the_whole_days_inside_the_run() -> None:
    """The deploy day and the teardown day are partial (and hold the warm-up): both sides
    compare the whole UTC days between them."""
    assert rt.judged_days(date(2027, 1, 4), date(2027, 1, 11)) == (
        date(2027, 1, 5),
        date(2027, 1, 10),
    )
    with pytest.raises(rt.CantJudgeError):
        rt.judged_days(date(2027, 1, 4), date(2027, 1, 5))


def test_judge_pair_end_to_end() -> None:
    b, eps = _draws()
    pair = rt.PAIRS["asg_to_lambda"]
    cfg = rt.target_config(pair, latency_avg_s=0.045)
    pv = PriceVector((("requests", 2e-7), ("gb_seconds", 1.33334e-5)))
    predicted = rt.predict(cfg, pv, _demand(), CALIB, b, eps)
    lines = [
        line("EUW2-Request-ARM", "0.5"),
        line("EUW2-Lambda-GB-Second-ARM", str(predicted.p50 - Decimal("0.5"))),
        line("EUW2-LoadBalancerUsage", "100"),
    ]
    got = rt.judge_pair(pair, predicted, lines)
    assert got.passed and got.billed_list_usd == predicted.p50
    assert rt.judge_pair(rt.PAIRS["asg_to_fargate"], predicted, lines) is None  # C not deployed


# --- the script (database) -------------------------------------------------------------------


def _bill_row(  # type: ignore[no-untyped-def]
    owner_sql,
    w,
    day: str,
    usage_type: str,
    cost: str,
    tag_map: dict[str, str] | None,
    *,
    sp: str | None = "0",
    ri: str | None = "0",
    qty: str = "1",
    service: str = "AWSLambda",
    region: str = "eu-west-2",
):
    digest = None
    if tag_map is not None:
        digest = uuid.uuid4().bytes
        owner_sql(
            "INSERT INTO tag_set (tenant_id, hash, tags) VALUES (%s, %s, %s::jsonb)",
            w.tenant,
            digest,
            json.dumps(tag_map),
        )
    owner_sql(
        "INSERT INTO cost_resource_daily (tenant_id, connection_id, provider, usage_date, "
        "billing_period, provider_account_id, service_code, region_id, usage_type, resource_id, "
        "tag_set_hash, effective_cost_usd, list_cost_usd, usage_quantity, sp_effective_usd, "
        "ri_effective_usd) VALUES (%s, %s, 'aws', %s, '2027-01-01', '202951752028', %s, %s, %s, "
        "'fn', %s, %s, %s, %s, %s, %s)",
        w.tenant,
        w.connection,
        day,
        service,
        region,
        usage_type,
        digest,
        cost,
        cost,
        qty,
        sp,
        ri,
    )


async def test_script_reads_only_tagged_lines(client, login, owner_sql, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    from test_profile_job import profiled_workspace

    from cloudoptics.platform.db import get_sessionmaker, scope

    judge = script()
    w = await profiled_workspace(client, login, owner_sql, monkeypatch)
    _bill_row(owner_sql, w, "2027-01-06", "EUW2-Request-ARM", "1", tags("lambda"))
    _bill_row(owner_sql, w, "2027-01-07", "EUW2-Lambda-GB-Second-ARM", "2", tags("lambda"))
    _bill_row(owner_sql, w, "2027-01-06", "EUW2-Request-ARM", "5", None)  # untagged
    _bill_row(owner_sql, w, "2027-01-06", "EUW2-Lambda-GB-Second-ARM", "7", tags("loadgen"))
    _bill_row(owner_sql, w, "2027-01-06", "EUW2-Request-ARM", "9", tags("lambda", run="t26"))
    _bill_row(owner_sql, w, "2027-01-04", "EUW2-Request-ARM", "11", tags("lambda"))  # deploy day
    _bill_row(owner_sql, w, "2027-01-11", "EUW2-Request-ARM", "13", tags("lambda"))  # teardown
    _bill_row(owner_sql, w, "2027-01-08", "EUW2-LoadBalancerUsage", "17", tags("lambda"))
    async with get_sessionmaker()() as db, db.begin():
        await scope(db, tenant_id=uuid.UUID(w.tenant))
        lines = await judge.read_bill_lines(
            db, uuid.UUID(w.connection), (date(2027, 1, 5), date(2027, 1, 10))
        )
    assert rt.billed_compute(lines, "lambda") == Decimal(3)
    assert {ln.usage_type for ln in lines} == {
        "EUW2-Request-ARM",
        "EUW2-Lambda-GB-Second-ARM",
        "EUW2-LoadBalancerUsage",
    }


async def test_script_writes_roundtrip_rows(client, login, owner_sql, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    from test_profile_job import profiled_workspace

    from cloudoptics.platform.db import get_sessionmaker, scope

    judge = script()
    w = await profiled_workspace(client, login, owner_sql, monkeypatch)
    failed = rt.compare(
        Range(Decimal(95), Decimal(100), Decimal(105)), Decimal(130), "asg_to_fargate"
    )
    results = rt.results_json(failed, eps=Decimal(0), window=(date(2027, 1, 5), date(2027, 1, 10)))
    async with get_sessionmaker()() as db, db.begin():
        await scope(db, tenant_id=uuid.UUID(w.tenant))
        await judge.write_run(db, uuid.UUID(w.tenant), uuid.UUID(w.connection), results, "o1")
    rows = owner_sql(
        "SELECT tenant_id::text, kind, options_version, results FROM map_judge_run "
        "WHERE connection_id = %s",
        w.connection,
    )
    assert len(rows) == 1
    tenant, kind, version, stored = rows[0]
    assert (tenant, kind, version) == (w.tenant, "roundtrip", "o1")
    assert stored == results
    assert rt.translation_caps([(AT, stored)])[("M24", "ecs_fargate")] == "low"


# --- #179 review B1: the bill covers every judged day ----------------------------------------

DAYS = (date(2027, 1, 5), date(2027, 1, 10))


def dline(usage_type: str, qty: float, day: date, deployment: str, cost: str = "1") -> rt.BillLine:
    return rt.BillLine(
        usage_type=usage_type,
        usage_quantity=Decimal(str(qty)),
        list_cost_usd=Decimal(cost),
        tags=tags(deployment),
        usage_date=day,
    )


def full_bill(skip: tuple[str, date] | None = None, **scale: float) -> list[rt.BillLine]:
    """A, B and C billed every judged day, at their floors x ``scale`` (default 2x)."""
    out = []
    for i in range(6):
        day = date(2027, 1, 5 + i)
        for dep, usage, qty in (
            ("asg", "EUW2-BoxUsage:t4g.small", 48.0),
            ("lambda", "EUW2-Request-ARM", 518_681.0),
            ("lambda", "EUW2-Lambda-GB-Second-ARM", 35_000.0),
            ("fargate", "EUW2-Fargate-ARM-vCPU-Hours:perCPU", 24.0),
            ("fargate", "EUW2-Fargate-ARM-GB-Hours", 48.0),
        ):
            if skip == (dep, day):
                continue
            out.append(dline(usage, qty * scale.get(dep, 1.0), day, dep))
    return out


def test_missing_day_stops_the_comparison() -> None:
    rt.check_coverage(full_bill(), DAYS)  # every day, every deployment: fine
    for dep in ("asg", "lambda", "fargate"):
        with pytest.raises(rt.CantJudgeError, match=rf"{dep}: .*no compute line on 2027-01-08"):
            rt.check_coverage(full_bill(skip=(dep, date(2027, 1, 8))), DAYS)
    # #179 verify N5: tag activation isn't retroactive, so the message says what fixes it.
    with pytest.raises(rt.CantJudgeError) as gap:
        rt.check_coverage(full_bill(skip=("lambda", date(2027, 1, 8))), DAYS)
    assert "backfill the cost allocation tags in the Billing console" in str(gap.value)
    assert "wait for the CUR refresh, then reload the month" in str(gap.value)
    assert "not active yet" not in str(gap.value)
    # C not deployed at all (no compute line any day) is not a gap: C is optional.
    no_c = [ln for ln in full_bill() if rt.deployment_of(ln.tags) != "fargate"]
    rt.check_coverage(no_c, DAYS)
    # A is never optional.
    no_a = [ln for ln in full_bill() if rt.deployment_of(ln.tags) != "asg"]
    with pytest.raises(rt.CantJudgeError, match="asg"):
        rt.check_coverage(no_a, DAYS)


def test_below_floor_day_stops_the_comparison() -> None:
    # A at 2 instances all day is 48 instance-hours (1% slack for an instance replaced).
    rt.check_coverage(full_bill(asg=0.995), DAYS)
    with pytest.raises(rt.CantJudgeError, match=r"asg: .*minimum"):
        rt.check_coverage(full_bill(asg=0.98), DAYS)
    # C at 2 tasks of 0.5 vCPU all day is 24 vCPU-hours.
    with pytest.raises(rt.CantJudgeError, match=r"fargate: .*minimum"):
        rt.check_coverage(full_bill(fargate=0.98), DAYS)
    # B: the load generator never sends fewer than 0.9 x BaseRps a second outside the ramp.
    low_b = [
        dline(ln.usage_type, 200_000, ln.usage_date or DAYS[0], "lambda")
        if rt.deployment_of(ln.tags) == "lambda" and "Request" in ln.usage_type
        else ln
        for ln in full_bill()
    ]
    with pytest.raises(rt.CantJudgeError, match=r"lambda: .*minimum"):
        rt.check_coverage(low_b, DAYS)


def test_lambda_floor_holds_for_the_load_generator_defaults() -> None:
    """The floor is below the requests the default load sends on any whole day."""
    spec = importlib.util.spec_from_file_location("rt_loadgen", STACKS / "loadgen" / "handler.py")
    assert spec is not None and spec.loader is not None
    handler = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(handler)
    params = yaml.load((STACKS / "loadgen" / "loadgen.yaml").read_text("utf-8"), Loader=CfnLoader)  # noqa: S506
    p = params["Parameters"]
    assert p["BaseRps"]["Default"] == rt.LOADGEN_BASE_RPS
    start = handler.to_minute("2027-01-04T12:00:00Z")
    for day in range(1, 7):
        first = (start // 1440 + day) * 1440
        sent = sum(
            handler.planned(
                m,
                p["Seed"]["Default"],
                p["BaseRps"]["Default"],
                p["PeakRps"]["Default"],
                p["SpikeX"]["Default"],
                start,
                p["RampMin"]["Default"],
            )
            for m in range(first, first + 1440)
        )
        assert sent >= rt.LAMBDA_REQUESTS_FLOOR_PER_DAY


# --- #179 review B2: B and C are price-checked and quantity-checked ---------------------------

# #179 verify N2: the prices are the real eu-west-2 Price List rows #181 copied verbatim
# (``fixtures/pricing/price_list_eu_west_2_compute.json``, fixtures README): Arm Lambda rows sit
# in the groups AWS-Lambda-Requests-ARM and AWS-Lambda-Duration-ARM with no cpuArchitecture,
# Arm GB-seconds are tiered, and Arm Fargate rows carry cpuArchitecture "ARM" and Fargate-ARM-
# usage types, next to the x86 and Windows decoys.
EUW2 = "eu-west-2"
PRICING = Path(__file__).parent / "fixtures" / "pricing"
REAL_REQ_ARM, REAL_GBS_ARM = "D4TPQYY66DKTZWX9", "VGMFG9KJ58Z2FK83"
REAL_VCPU_ARM, REAL_GB_ARM = "YEJBN6TMUWD8EV8P", "ZHQV69PSVX9PGWTQ"
VCPU_H_ARM, GB_H_ARM = Decimal("0.0372500000"), Decimal("0.0040900000")  # the rows' prices


def _real_rows(region: str = EUW2) -> list[Any]:
    """The fixture's rows as ``GetProducts`` returns them, read for ``region``."""
    from cloudoptics.costmap.options.rates import rows_from_price_list

    docs = json.loads((PRICING / "price_list_eu_west_2_compute.json").read_text("utf-8"))
    rows = []
    for service in sorted({d["serviceCode"] for d in docs}):
        strings = [json.dumps(d) for d in docs if d["serviceCode"] == service]
        rows += rows_from_price_list(service, region, strings, AT)
    return rows


def _real_card(*skus: str) -> Any:
    """A rate card of the real rows (only ``skus`` when given)."""
    from cloudoptics.costmap.options.rates import RateCard

    return RateCard([r for r in _real_rows() if not skus or r.sku in skus], [], AT.date())


def _b_lines(requests: float, gb_s: float, *, list_scale: str = "1") -> list[rt.BillLine]:
    """B's bill as CUR holds it in eu-west-2 (``EUW2-`` usage types, product code AWSLambda),
    listed at the first GB-second tier; ``list_scale`` scales the list cost."""
    k = Decimal(list_scale)
    return [
        rt.BillLine(
            "EUW2-Request-ARM",
            Decimal(str(requests)),
            Decimal(str(requests)) * Decimal("0.0000002") * k,
            tags("lambda"),
            service_code="AWSLambda",
        ),
        rt.BillLine(
            "EUW2-Lambda-GB-Second-ARM",
            Decimal(str(gb_s)),
            Decimal(str(gb_s)) * Decimal("0.0000133334") * k,
            tags("lambda"),
            service_code="AWSLambda",
        ),
    ]


def _euw2_b(requests: int, gb_s: int, gbs_rate: str) -> list[rt.BillLine]:
    """B's bill with the GB-seconds listed at ``gbs_rate``."""
    lines = _b_lines(requests, gb_s)
    gbs = lines[1]
    return [
        lines[0],
        rt.BillLine(
            gbs.usage_type,
            gbs.usage_quantity,
            gbs.usage_quantity * Decimal(gbs_rate),
            gbs.tags,
            service_code=gbs.service_code,
        ),
    ]


def _c_lines(vcpu_h: str, gb_h: str, *, vcpu_rate: Decimal = VCPU_H_ARM) -> list[rt.BillLine]:
    """C's bill as CUR holds it in eu-west-2 (product code AmazonECS)."""
    return [
        rt.BillLine(
            "EUW2-Fargate-ARM-vCPU-Hours:perCPU",
            Decimal(vcpu_h),
            Decimal(vcpu_h) * vcpu_rate,
            tags("fargate"),
            service_code="AmazonECS",
        ),
        rt.BillLine(
            "EUW2-Fargate-ARM-GB-Hours",
            Decimal(gb_h),
            Decimal(gb_h) * GB_H_ARM,
            tags("fargate"),
            service_code="AmazonECS",
        ),
    ]


def test_b_and_c_are_price_checked_against_the_real_price_list_rows() -> None:
    """B2 on the real rows (#179 verify N2): B's and C's billed quantities priced at our rates
    give their list cost within 1%; a bill priced otherwise, or a compute line no price of ours
    names, is no verdict."""
    from cloudoptics.costmap.options.catalogue import load_catalogue

    options = load_catalogue().options
    card = _real_card()
    lam, far = rt.PAIRS["asg_to_lambda"], rt.PAIRS["asg_to_fargate"]
    at0 = {"lambda-gb-second-arm": Decimal(0)}
    b = _b_lines(3_000_000, 200_000)
    rt.check_prices(lam, b, options["lambda_event"], EUW2, card, positions=at0)  # within 1%
    with pytest.raises(rt.CantJudgeError, match="off the billed"):  # not priced as we price it
        rt.check_prices(
            lam,
            _b_lines(3_000_000, 200_000, list_scale="1.02"),
            options["lambda_event"],
            EUW2,
            card,
            positions=at0,
        )
    # A compute line no term of the option prices is never left out of the check.
    requests_only = _real_card(REAL_REQ_ARM)
    with pytest.raises(rt.CantJudgeError, match="no price of ours"):
        rt.check_prices(lam, b, options["lambda_event"], EUW2, requests_only, positions=at0)
    # C on the Arm rows, never the x86 decoy (0.04656 a vCPU-hour).
    rt.check_prices(far, _c_lines("144", "288"), options["ecs_fargate"], EUW2, card)
    x86 = _c_lines("144", "288", vcpu_rate=Decimal("0.0465600000"))
    with pytest.raises(rt.CantJudgeError, match="off the billed"):
        rt.check_prices(far, x86, options["ecs_fargate"], EUW2, card)
    with pytest.raises(rt.CantJudgeError, match="no price of ours"):
        rt.check_prices(
            far, _c_lines("144", "288"), options["ecs_fargate"], EUW2, _real_card(REAL_VCPU_ARM)
        )


def test_lambda_gb_seconds_priced_at_the_accounts_tier_position() -> None:
    """#179 verify N1 (decided 22 Dec 2026): Arm GB-seconds are tiered (0.0000133334 up to 7.5
    billion a month, then 0.0000120001, then 0.0000106667), so the strict rule never judges them.
    The round trip prices them at the staging account's monthly tier position (``RateCard.tiered``)
    on both sides; the customer gate keeps its strict rule."""
    from cloudoptics.costmap.deploy.gate import price_check
    from cloudoptics.costmap.options.catalogue import load_catalogue

    option = load_catalogue().options["lambda_event"]
    pair = rt.PAIRS["asg_to_lambda"]
    card = _real_card()
    gbs = "lambda-gb-second-arm"
    first = _euw2_b(3_000_000, 200_000, "0.0000133334")
    rt.check_prices(pair, first, option, EUW2, card, positions={gbs: Decimal(0)})
    assert rt.tier_rates(pair, option, EUW2, card, {gbs: Decimal(0)}) == {
        "gb_seconds": Decimal("0.0000133334")
    }
    # 8 billion GB-seconds already used this month: the second tier, on both sides.
    second = _euw2_b(3_000_000, 200_000, "0.0000120001")
    rt.check_prices(pair, second, option, EUW2, card, positions={gbs: Decimal(8 * 10**9)})
    assert rt.tier_rates(pair, option, EUW2, card, {gbs: Decimal(8 * 10**9)}) == {
        "gb_seconds": Decimal("0.0000120001")
    }
    with pytest.raises(rt.CantJudgeError, match="off the billed"):
        rt.check_prices(pair, first, option, EUW2, card, positions={gbs: Decimal(8 * 10**9)})
    # The judged days cross a tier boundary: one rate can't price the prediction.
    with pytest.raises(rt.CantJudgeError, match="tier boundary"):
        rt.check_prices(pair, first, option, EUW2, card, positions={gbs: Decimal(7_499_900_000)})
    with pytest.raises(rt.CantJudgeError, match="tier position"):  # never assumed 0
        rt.check_prices(pair, first, option, EUW2, card, positions={})
    # The customer gate's strict rule is unchanged: the same lines are not judged there.
    strict = price_check(rt.priced_lines(first, "lambda"), option, EUW2, card, variant="arm64")
    assert (strict.ok, strict.reason) == (None, "tiered")


def test_request_count_off_by_more_than_two_percent_gives_no_verdict() -> None:
    demand = [10_000.0] * HOURS  # A's requests in the judged hours
    pair = rt.PAIRS["asg_to_lambda"]
    rt.check_quantities(pair, {"request-arm": Decimal(1_440_000 * 1.019)}, demand)
    for off in ("1.021", "0.979"):
        with pytest.raises(rt.CantJudgeError, match="requests"):
            rt.check_quantities(pair, {"request-arm": Decimal(1_440_000) * Decimal(off)}, demand)
    # C: vCPU-hours within what 2-4 tasks of 0.5 vCPU can bill over the hours (1% slack).
    far = rt.PAIRS["asg_to_fargate"]
    vcpu = "fargate-arm-vcpu-hours:percpu"
    rt.check_quantities(far, {vcpu: Decimal(HOURS)}, demand)  # 2 tasks
    rt.check_quantities(far, {vcpu: Decimal(2 * HOURS)}, demand)  # 4 tasks
    for bad in (Decimal(HOURS) * Decimal("0.98"), Decimal(2 * HOURS) * Decimal("1.02")):
        with pytest.raises(rt.CantJudgeError, match="vCPU-hours"):
            rt.check_quantities(far, {vcpu: bad}, demand)


def test_results_store_billed_quantities_and_band_width() -> None:
    got = rt.compare(Range(Decimal(90), Decimal(100), Decimal(120)), Decimal(105), "asg_to_lambda")
    row = rt.results_json(
        got,
        eps=Decimal(0),
        window=DAYS,
        billed_quantities={"request-arm": Decimal(3), "lambda-gb-second-arm": Decimal("2.5")},
    )
    assert row["billed_quantities"] == {"lambda-gb-second-arm": "2.5", "request-arm": "3"}
    assert row["band_width_usd"] == "30"
    assert row["band_width_share"] == "0.300000"
    assert rt.billed_quantities(_b_lines(3, 2.5), "lambda") == {
        "request-arm": Decimal(3),
        "lambda-gb-second-arm": Decimal("2.5"),
    }


# --- #179 review I1: a run line with an unrecognised deployment tag stops ---------------------


def test_unrecognised_deployment_tag_stops_the_comparison() -> None:
    """Exact, case-sensitive match against asg, lambda, fargate, loadgen and base: a typo or a
    capital letter would otherwise drop the line silently."""
    good = [line("Request-ARM", "1"), line("Lambda-GB-Second-ARM", "2", "loadgen")]
    assert rt.billed_compute([*good, line("LoadBalancerUsage", "1", "base")], "lambda") == 1
    for bad in ("Lambda", "lamda", "LAMBDA", " lambda", None):
        lines = [*good, line("Request-ARM", "5", tag_map=tags(bad))]
        with pytest.raises(rt.CantJudgeError, match="deployment tag"):
            rt.check_usage_types(lines)
        with pytest.raises(rt.CantJudgeError, match="deployment tag"):
            rt.billed_compute(lines, "lambda")
    # Lines of another run, or no run at all, are not this run's: never stop on them.
    rt.check_usage_types([*good, line("Request-ARM", "5", tag_map=tags("x", run="t26"))])
    rt.check_usage_types([*good, line("Request-ARM", "5", tag_map={"user_team": "x"})])


# --- #179 review I2 (decided): a failed Fargate run caps Express Mode too ---------------------


def _row(pair: str, passed: bool) -> dict[str, Any]:
    billed = Decimal(101) if passed else Decimal(130)
    got = rt.compare(Range(Decimal(90), Decimal(100), Decimal(110)), billed, pair)
    assert got.passed is passed
    return rt.results_json(got, eps=Decimal(0), window=DAYS)


def test_failed_fargate_run_caps_express_mode_and_a_pass_lifts_fargate_only() -> None:
    """Express Mode runs on Fargate, so a failed Fargate translation caps it at low (X14: the
    move is capped on failure); a pass lifts only the option the stack ran."""
    failed = rt.translation_caps([(AT, _row("asg_to_fargate", False))])
    assert failed[("M24", "ecs_fargate")] == "low"
    assert failed[("M24", "ecs_express_mode")] == "low"
    assert failed[("M25", "lambda_event")] == "medium"
    passed = rt.translation_caps([(AT, _row("asg_to_fargate", True))])
    assert passed[("M24", "ecs_fargate")] is None
    assert passed[("M24", "ecs_express_mode")] == "medium"
    # A failed Lambda run touches only Lambda.
    lam = rt.translation_caps([(AT, _row("asg_to_lambda", False))])
    assert lam[("M25", "lambda_event")] == "low"
    assert lam[("M24", "ecs_express_mode")] == "medium"


# --- #179 review I3: compute covered by a commitment can't be judged at list ------------------


def test_savings_plan_covered_compute_stops_the_comparison() -> None:
    def cl(**kw: Any) -> rt.BillLine:
        return rt.BillLine("Request-ARM", Decimal(1), Decimal(1), tags("lambda"), **kw)

    rt.check_commitments([cl(), cl(sp_usd=Decimal(0), ri_usd=Decimal(0))])
    with pytest.raises(rt.CantJudgeError, match="Savings Plan covered"):
        rt.check_commitments([cl(), cl(sp_usd=Decimal("0.01"))])
    with pytest.raises(rt.CantJudgeError, match="Reserved Instance covered"):
        rt.check_commitments([cl(ri_usd=Decimal("0.01"))])
    with pytest.raises(rt.CantJudgeError, match="couldn't check"):  # not loaded (A1b)
        rt.check_commitments([cl(sp_usd=None)])
    # Excluded lines and other deployments' non-compute lines don't count.
    rt.check_commitments(
        [rt.BillLine("LCUUsage", Decimal(1), Decimal(1), tags("lambda"), sp_usd=Decimal(5))]
    )
    # judge_pair stops too, whatever the pair (A's cover would bend A's own check).
    pred = Range(Decimal(1), Decimal(1), Decimal(1))
    with pytest.raises(rt.CantJudgeError, match="Savings Plan covered"):
        rt.judge_pair(
            rt.PAIRS["asg_to_lambda"],
            pred,
            [
                cl(),
                rt.BillLine(
                    "BoxUsage:t4g.small", Decimal(1), Decimal(1), tags("asg"), sp_usd=Decimal(1)
                ),
            ],
        )


async def test_script_reads_commitment_cover(client, login, owner_sql, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    from test_profile_job import profiled_workspace

    from cloudoptics.platform.db import get_sessionmaker, scope

    judge = script()
    w = await profiled_workspace(client, login, owner_sql, monkeypatch)
    _bill_row(owner_sql, w, "2027-01-06", "EUW2-Request-ARM", "1", tags("lambda"), sp="0.4")
    _bill_row(owner_sql, w, "2027-01-06", "EUW2-Lambda-GB-Second-ARM", "1", tags("lambda"), sp=None)
    async with get_sessionmaker()() as db, db.begin():
        await scope(db, tenant_id=uuid.UUID(w.tenant))
        lines = await judge.read_bill_lines(db, uuid.UUID(w.connection), DAYS)
    by_type = {ln.usage_type: ln for ln in lines}
    assert by_type["EUW2-Request-ARM"].sp_usd == Decimal("0.4")
    assert by_type["EUW2-Lambda-GB-Second-ARM"].sp_usd is None
    assert by_type["EUW2-Request-ARM"].ri_usd == 0


# --- #179 review I4: surviving mutants, public seams, run() end to end ------------------------


def test_newest_row_per_pair_wins() -> None:
    """An older pass and a newer fail of the same pair: low, whatever order the rows come in
    (M5: ``translation_caps`` sorts by ``run_at`` itself)."""
    older, newer = AT, AT + timedelta(days=1)
    fail, ok = _row("asg_to_fargate", False), _row("asg_to_fargate", True)
    assert rt.translation_caps([(newer, fail), (older, ok)])[("M24", "ecs_fargate")] == "low"
    assert rt.translation_caps([(older, ok), (newer, fail)])[("M24", "ecs_fargate")] == "low"
    assert rt.translation_caps([(older, fail), (newer, ok)])[("M24", "ecs_fargate")] is None


def test_equal_run_at_prefers_the_failed_row() -> None:
    """Two rows of one pair at the same ``run_at``: the failed one wins whatever the input order
    (#179 verify N6), and a malformed row there is no lift either."""
    fail, ok = _row("asg_to_fargate", False), _row("asg_to_fargate", True)
    assert rt.translation_caps([(AT, ok), (AT, fail)])[("M24", "ecs_fargate")] == "low"
    assert rt.translation_caps([(AT, fail), (AT, ok)])[("M24", "ecs_fargate")] == "low"
    odd = {**ok, "passed": "yes"}
    assert rt.translation_caps([(AT, ok), (AT, odd)])[("M24", "ecs_fargate")] == "medium"
    assert rt.translation_caps([(AT, odd), (AT, ok)])[("M24", "ecs_fargate")] == "medium"


def test_caps_read_only_rows_of_this_schema() -> None:
    """M5: a row of another ``schema`` (an older or newer writer) is no verdict."""
    old = {**_row("asg_to_fargate", False), "schema": "roundtrip-0"}
    assert rt.translation_caps([(AT, old)])[("M24", "ecs_fargate")] == "medium"
    bare = {k: v for k, v in _row("asg_to_fargate", False).items() if k != "schema"}
    assert rt.translation_caps([(AT, bare)])[("M24", "ecs_fargate")] == "medium"
    # A newer row of another schema doesn't hide an older verdict of this one.
    assert (
        rt.translation_caps([(AT + timedelta(days=1), old), (AT, _row("asg_to_fargate", True))])[
            ("M24", "ecs_fargate")
        ]
        is None
    )


def test_judge_pair_checks_every_deployments_lines() -> None:
    """An unknown line of A stops the Lambda pair too: no verdict on part of the run."""
    pred = Range(Decimal(1), Decimal(1), Decimal(1))
    with pytest.raises(rt.UnknownUsageTypeError):
        rt.judge_pair(
            rt.PAIRS["asg_to_lambda"],
            pred,
            [line("Request-ARM", "1"), line("EUW2-Mystery", "1", "asg")],
        )


def test_script_uses_public_deploy_jobs_seams() -> None:
    """The script reads deploy_jobs through public names, so a refactor there fails here."""
    from cloudoptics.costmap import deploy_jobs

    src = SCRIPT.read_text("utf-8")
    assert "deploy_jobs._" not in src
    assert callable(deploy_jobs.assemble) and callable(deploy_jobs.weekday_flags)
    assert deploy_jobs.weekday_flags(datetime(2027, 1, 9, tzinfo=UTC), 48, "UTC") == ((False,) * 48)


RUN_FROM, RUN_TO = date(2026, 12, 1), date(2026, 12, 8)  # judged 2-7 Dec 2026
R_H = 36_000.0
T4G = Decimal("0.0168")
REQ_RATE, GBS_RATE = Decimal("0.0000002"), Decimal("0.0000133334")
RUN_VERSION = "roundtrip-run-test"
TIER_POSITION = Decimal(1000)  # GB-seconds billed on the deploy day, before the judged days
TIER_1_END, GBS_RATE_2 = Decimal(7_500_000_000), Decimal("0.0000120001")  # the real Arm SKU


async def _seeded_run(  # type: ignore[no-untyped-def]
    client,
    login,
    owner_sql,
    monkeypatch,
    *,
    a_billed: Decimal,
    fargate: bool = True,
    c_vcpu_h: Decimal = Decimal(24),
    position: Decimal = TIER_POSITION,
    run_from: date = RUN_FROM,
):
    """A staging-like workspace: deployment A (2 x t4g.small, CPU tracking at 50%) profiled at
    36,000 requests an hour, B billed exactly A's requests, C (unless not ``fargate``) 2 tasks
    all day (``c_vcpu_h`` vCPU-hours a day); a t4g.small Price List row and the real Lambda and
    ECS rows (N2). ``a_billed`` scales A's billed instance-hours."""
    from costmap_bills import bill, three_tier_resources
    from test_costmap_cost_routes import workspace
    from test_deploy_report_e2e import ACCT, ALB, REGION, node
    from test_profile_job import DAY1, deploy_on

    from cloudoptics.costmap import build, profile_jobs
    from cloudoptics.costmap.deploy.workloads import Workload, workload_id
    from cloudoptics.platform.db import get_sessionmaker, scope

    w = await workspace(client, login, owner_sql, "three_tier", bill(three_tier_resources()))
    deploy_on(monkeypatch, w.tenant)
    snap = str(w.snapshot)
    [(group,)] = owner_sql(
        "SELECT id FROM map_group WHERE connection_id = %s ORDER BY id LIMIT 1", w.connection
    )
    owner_sql(
        "UPDATE map_group SET status = 'confirmed', confirmed_at = now() WHERE id = %s", group
    )
    owner_sql("DELETE FROM map_workload WHERE snapshot_id = %s", snap)
    asg = node("asg", "asg:cloudoptics-rt-asg", {"InstanceCount": 2})
    inst = node("ec2_instance", "i-0rt0000000000001", {"InstanceType": "t4g.small"})
    for n, node_tags in (
        (asg, {}),
        (inst, {"cloudoptics:roundtrip": "t25", "cloudoptics:deployment": "asg"}),
    ):
        owner_sql(
            "INSERT INTO map_node (tenant_id, snapshot_id, node_id, kind, arn, native_id, "
            "account_id, region, attrs, tags) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
            w.tenant,
            snap,
            n["node_id"],
            n["kind"],
            n["arn"],
            n["native"],
            ACCT,
            REGION,
            json.dumps(n["attrs"]),
            json.dumps(node_tags),
        )
    wa = Workload(
        workload_id=workload_id("asg", asg["node_id"]),
        group_id=uuid.UUID(str(group)),
        kind="asg",
        primary_node=asg["node_id"],
        node_ids=(asg["node_id"], inst["node_id"]),
        front_door_ids=(ALB,),
        data_store_ids=(),
        region=REGION,
        month_cost_usd=Decimal(0),
        month_list_usd=None,
    )
    owner_sql(
        "INSERT INTO map_workload (tenant_id, snapshot_id, workload_id, group_id, kind, "
        "primary_node, region, node_ids, front_door_ids, month_cost_usd, month_list_usd) "
        "VALUES (%s, %s, %s, %s, 'asg', %s, %s, %s, %s, 1, 1)",
        w.tenant,
        snap,
        wa.workload_id,
        group,
        wa.primary_node,
        REGION,
        list(wa.node_ids),
        list(wa.front_door_ids),
    )
    group_cfg = {
        "MinSize": 2,
        "MaxSize": 4,
        "DesiredCapacity": 2,
        "Instances": [{"InstanceId": "i-x", "InstanceType": "t4g.small"}],
    }
    policies = {
        "items": [
            {
                "PolicyType": "TargetTrackingScaling",
                "Enabled": True,
                "TargetTrackingConfiguration": {
                    "TargetValue": 50.0,
                    "PredefinedMetricSpecification": {
                        "PredefinedMetricType": "ASGAverageCPUUtilization"
                    },
                },
            }
        ]
    }
    for source, cfg in (("asg", group_cfg), ("asg_policies", policies)):
        owner_sql(
            "INSERT INTO map_scaling_config (tenant_id, snapshot_id, node_id, source, config, "
            "coverage, fetched_at) VALUES (%s, %s, %s, %s, %s, 'ok', now())",
            w.tenant,
            snap,
            asg["node_id"],
            source,
            json.dumps(cfg),
        )
    calib = {"a": 360.0, "b": 0.04, "r2": 0.95, "se_b": 0.002, "se_b_hac": 0.004, "n": 672}
    owner_sql(
        "INSERT INTO map_profile (id, tenant_id, connection_id, workload_id, snapshot_id, "
        "computed_at, window_h, features, calibration, coverage, metrics_requested, facts_hash) "
        "VALUES (gen_random_uuid(), %s, %s, %s, %s, %s, tstzrange(%s, %s), '{}', %s, '{}', 0, "
        "'\\x00')",
        w.tenant,
        w.connection,
        wa.workload_id,
        snap,
        DAY1,
        DAY1 - timedelta(days=365),
        DAY1,
        json.dumps(calib),
    )
    async with get_sessionmaker()() as db, db.begin():
        await scope(db, tenant_id=uuid.UUID(w.tenant))
        nodes = {
            n.node_id: n
            for n in (
                build._record(r)
                for r in await db.execute(build.SELECT_NODES, {"s": uuid.UUID(snap)})
            )
        }
    series_start = datetime(2026, 10, 1, tzinfo=UTC)
    n_hours = int((DAY1 - series_start).total_seconds() // 3600)
    keys = {
        q.metric_key
        for q in profile_jobs.plan_queries([wa], nodes, now=DAY1, tiers=frozenset({"H"}))
        if q.period_s == 3600 and "|RequestCount|" in q.metric_key and q.metric_key.endswith("|Sum")
    }
    assert keys
    for key in sorted(keys):
        owner_sql(
            "INSERT INTO map_metric_series (tenant_id, connection_id, metric_key, period_s, "
            "start_at, values, fetched_at) VALUES (%s, %s, %s, 3600, %s, %s, now())",
            w.tenant,
            w.connection,
            key,
            series_start,
            [R_H] * n_hours,
        )

    # This test's own version is the one the card reads: the newest published (review #239
    # S1: the card reads the latest publicationDate, not the latest write), so its rows carry
    # the insert time as their publication time, after every fixture's.
    def rate(service: str, sku: str, unit: str, usd: Decimal, attrs: dict[str, str]) -> None:
        owner_sql(
            "INSERT INTO aws_price_rate (service, region, sku, term, unit, usd, attrs, version, "
            "publication_date, effective_date, fetched_at) VALUES (%s, %s, %s, 'OnDemand/T/R/0', "
            "%s, %s, %s, %s, now(), '2026-12-01T00:00:00Z', now())",
            service,
            REGION,
            sku,
            unit,
            usd,
            json.dumps({**attrs, "begin_range": "0", "end_range": "Inf"}),
            RUN_VERSION,
        )

    rate(
        "AmazonEC2",
        "RT-T4GS",
        "Hrs",
        T4G,
        {
            "instanceType": "t4g.small",
            "operatingSystem": "Linux",
            "tenancy": "Shared",
            "preInstalledSw": "NA",
            "capacitystatus": "Used",
            "usagetype": "BoxUsage:t4g.small",
            "vcpu": "2",
            "memory": "2 GiB",
        },
    )
    # #179 verify N2: Lambda and ECS are the real rows (fixtures README), read as A's Region;
    # SKUs, attributes, tiers and prices verbatim, the version this test's own.
    for r in _real_rows(REGION):
        owner_sql(
            "INSERT INTO aws_price_rate (service, region, sku, term, unit, usd, attrs, version, "
            "publication_date, effective_date, fetched_at) VALUES (%s, %s, %s, %s, %s, %s, %s, "
            "%s, now(), '2026-12-01T00:00:00Z', now())",
            r.service,
            REGION,
            r.sku,
            r.term,
            r.unit,
            r.usd,
            json.dumps(dict(r.attrs)),
            RUN_VERSION,
        )
    # The deploy day's GB-seconds: the account's tier position for the judged days (N1). Past
    # the first 7.5 billion, the bill lists them at the second tier's rate.
    gbs_rate = GBS_RATE if position < TIER_1_END else GBS_RATE_2
    _bill_row(
        owner_sql,
        w,
        run_from.isoformat(),
        "Lambda-GB-Second-ARM",
        str(position * GBS_RATE),
        tags("lambda"),
        qty=str(position),
        service="AWSLambda",
        region=REGION,
    )

    requests = Decimal(int(R_H * 24))
    gb_s = requests * Decimal("0.04") * Decimal(1769) / Decimal(1024)
    box = Decimal(48) * a_billed
    for i in range(6):
        day = (run_from + timedelta(days=1 + i)).isoformat()
        for dep, usage, qty, unit_rate, service in (
            ("asg", "BoxUsage:t4g.small", box, T4G, "AmazonEC2"),
            ("lambda", "Request-ARM", requests, REQ_RATE, "AWSLambda"),
            ("lambda", "Lambda-GB-Second-ARM", gb_s, gbs_rate, "AWSLambda"),
            # C: 2 tasks of 0.5 vCPU and 1 GB all day, on the Arm rows' prices.
            *(
                (
                    ("fargate", "Fargate-ARM-vCPU-Hours:perCPU", c_vcpu_h, VCPU_H_ARM, "AmazonECS"),
                    ("fargate", "Fargate-ARM-GB-Hours", 2 * c_vcpu_h, GB_H_ARM, "AmazonECS"),
                )
                if fargate
                else ()
            ),
        ):
            _bill_row(
                owner_sql,
                w,
                day,
                usage,
                str(qty * unit_rate),
                tags(dep),
                qty=str(qty),
                service=service,
                region=REGION,
            )
    return w, DAY1


async def test_run_writes_a_row_when_a_passes_its_check(
    client, login, owner_sql, monkeypatch, _no_aws
) -> None:  # type: ignore[no-untyped-def]
    judge = script()
    w, now = await _seeded_run(client, login, owner_sql, monkeypatch, a_billed=Decimal(1))
    try:
        rows = (await judge.run(uuid.UUID(w.connection), RUN_FROM, RUN_TO, now=now)).rows
    finally:
        owner_sql("DELETE FROM aws_price_rate WHERE version = %s", RUN_VERSION)
    # Both pairs priced end to end on the real rows' shapes (#179 verify N2).
    assert [r["pair"] for r in rows] == ["asg_to_lambda", "asg_to_fargate"]
    stored = owner_sql(
        "SELECT kind, results FROM map_judge_run WHERE connection_id = %s ORDER BY "
        "results ->> 'pair' DESC",
        w.connection,
    )
    assert [(k, r["pair"]) for k, r in stored] == [
        ("roundtrip", "asg_to_lambda"),
        ("roundtrip", "asg_to_fargate"),
    ]
    got, c = stored[0][1], stored[1][1]
    assert got["window"] == {"from": "2026-12-02", "through": "2026-12-07"}
    assert got["eps"] == "0.000000"  # A's simulated present equals its bill
    assert Decimal(got["billed_quantities"]["request-arm"]) == Decimal(int(R_H * 24)) * 6
    assert isinstance(got["passed"], bool) and isinstance(c["passed"], bool)
    # N1: B's GB-seconds at the account's position (the deploy day's GB-seconds), in tier 1.
    assert {k: Decimal(v) for k, v in got["tier_positions"].items()} == {
        "lambda-gb-second-arm": TIER_POSITION
    }
    assert c["tier_positions"] == {}
    assert Decimal(c["billed_list_usd"]) == 6 * (24 * VCPU_H_ARM + 48 * GB_H_ARM)


async def test_run_prices_b_at_the_accounts_tier_on_both_sides(
    client, login, owner_sql, monkeypatch, _no_aws
) -> None:  # type: ignore[no-untyped-def]
    """N1 end to end: 8 billion GB-seconds billed earlier in the month put B in the second tier;
    the bill's GB-seconds are checked at that tier and the prediction is priced at it too."""
    judge = script()
    w, now = await _seeded_run(
        client, login, owner_sql, monkeypatch, a_billed=Decimal(1), position=Decimal(8 * 10**9)
    )
    try:
        got = await judge.run(uuid.UUID(w.connection), RUN_FROM, RUN_TO, now=now, write=False)
        rows = got.rows
    finally:
        owner_sql("DELETE FROM aws_price_rate WHERE version = %s", RUN_VERSION)
    b = next(r for r in rows if r["pair"] == "asg_to_lambda")
    assert Decimal(b["tier_positions"]["lambda-gb-second-arm"]) == 8 * 10**9
    assert b["predicted_rates"]["gb_seconds"] == repr(float(GBS_RATE_2))
    assert b["predicted_rates"]["requests"] == repr(float(REQ_RATE))


async def test_one_pairs_no_verdict_keeps_the_other_pairs_row(
    client, login, owner_sql, monkeypatch, _no_aws
) -> None:  # type: ignore[no-untyped-def]
    """#179 verify N3: C billing more vCPU-hours than 4 tasks can (50 a day) is no verdict for C
    alone; B's row is still written, and the run records why C has none."""
    judge = script()
    w, now = await _seeded_run(
        client, login, owner_sql, monkeypatch, a_billed=Decimal(1), c_vcpu_h=Decimal(50)
    )
    try:
        got = await judge.run(uuid.UUID(w.connection), RUN_FROM, RUN_TO, now=now)
    finally:
        owner_sql("DELETE FROM aws_price_rate WHERE version = %s", RUN_VERSION)
    assert [r["pair"] for r in got.rows] == ["asg_to_lambda"]
    assert set(got.no_verdict) == {"asg_to_fargate"}
    assert "vCPU-hours" in got.no_verdict["asg_to_fargate"]
    stored = owner_sql("SELECT results FROM map_judge_run WHERE connection_id = %s", w.connection)
    assert [r["pair"] for (r,) in stored] == ["asg_to_lambda"]
    assert set(stored[0][0]["no_verdict"]) == {"asg_to_fargate"}


async def test_run_stops_with_no_row_when_a_fails_its_check(
    client, login, owner_sql, monkeypatch, _no_aws
) -> None:  # type: ignore[no-untyped-def]
    judge = script()
    w, now = await _seeded_run(client, login, owner_sql, monkeypatch, a_billed=Decimal("1.1"))
    try:
        with pytest.raises(rt.CantJudgeError, match="A's own check"):
            await judge.run(uuid.UUID(w.connection), RUN_FROM, RUN_TO, now=now)
    finally:
        owner_sql("DELETE FROM aws_price_rate WHERE version = %s", RUN_VERSION)
    assert owner_sql("SELECT 1 FROM map_judge_run WHERE connection_id = %s", w.connection) == []


# --- #179 review minors -----------------------------------------------------------------------


def test_error_share_compared_unrounded() -> None:
    """M1: 0.1500004 is over 15% even though it rounds to 0.150000 for storage."""
    got = rt.compare(Range(Decimal(90), Decimal("115.00004"), Decimal(130)), Decimal(100), "x")
    assert got.error_share == Decimal("0.150000")  # what the row stores
    assert got.inside_band and not got.passed


def test_compute_lines_in_another_region_stop_the_comparison() -> None:
    """M2: every compute line of A, B and C is in A's Region (a stray stack elsewhere, or a
    Region prefix the price check reads wrongly, never slips in)."""

    def cl(region: str | None, dep: str = "lambda", usage: str = "Request-ARM") -> rt.BillLine:
        return rt.BillLine(usage, Decimal(1), Decimal(1), tags(dep), region=region)

    rt.check_region([cl("eu-west-2"), cl("us-east-1", usage="LCUUsage")], "eu-west-2")
    for bad in ("us-east-1", None):
        with pytest.raises(rt.CantJudgeError, match="Region"):
            rt.check_region([cl("eu-west-2"), cl(bad, "asg", "BoxUsage:t4g.small")], "eu-west-2")


async def test_script_reads_the_region(client, login, owner_sql, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    from test_profile_job import profiled_workspace

    from cloudoptics.platform.db import get_sessionmaker, scope

    judge = script()
    w = await profiled_workspace(client, login, owner_sql, monkeypatch)
    _bill_row(owner_sql, w, "2027-01-06", "EUW2-Request-ARM", "1", tags("lambda"))
    _bill_row(owner_sql, w, "2027-01-06", "Request-ARM", "1", tags("lambda"), region="us-east-1")
    async with get_sessionmaker()() as db, db.begin():
        await scope(db, tenant_id=uuid.UUID(w.tenant))
        lines = await judge.read_bill_lines(db, uuid.UUID(w.connection), DAYS)
    assert sorted((ln.usage_type, ln.region) for ln in lines) == [
        ("EUW2-Request-ARM", "eu-west-2"),
        ("Request-ARM", "us-east-1"),
    ]


def test_results_say_the_currency_is_assumed_usd() -> None:
    """M3: the bill's ``*_usd`` columns are read as USD; another billing currency isn't
    converted (a limitation the row states)."""
    got = rt.compare(Range(Decimal(90), Decimal(100), Decimal(120)), Decimal(105), "asg_to_lambda")
    row = rt.results_json(got, eps=Decimal(0), window=DAYS)
    assert row["currency"] == "USD"
    assert "assumed" in row["currency_note"]


def test_deployed_parameters_are_checked_and_recorded() -> None:
    """M4: A's instance type (read from the snapshot's scaling settings) and C's task shape
    (billed GB-hours over vCPU-hours) must match the template pins; Lambda's memory can't be
    read from the map or derived from the bill, so the pin is recorded as assumed."""
    asg = yaml.load((STACKS / "asg-alb.yaml").read_text("utf-8"), Loader=CfnLoader)  # noqa: S506
    group = next(
        r for r in asg["Resources"].values() if r["Type"] == "AWS::AutoScaling::AutoScalingGroup"
    )
    assert asg["Parameters"]["InstanceType"]["Default"] == rt.INSTANCE_TYPE
    assert int(group["Properties"]["MinSize"]) == rt.ASG_MIN
    rt.check_deployed("t4g.small", full_bill())
    with pytest.raises(rt.CantJudgeError, match=r"t4g\.medium"):
        rt.check_deployed("t4g.medium", full_bill())  # the stack was deployed another size
    with pytest.raises(rt.CantJudgeError, match="instance type"):
        rt.check_deployed(None, full_bill())
    other = [*full_bill(), dline("EUW2-BoxUsage:t4g.medium", 1, DAYS[0], "asg")]
    with pytest.raises(rt.CantJudgeError, match=r"t4g\.medium"):
        rt.check_deployed("t4g.small", other)  # a BoxUsage line of another size
    wide = [
        dline(ln.usage_type, float(ln.usage_quantity) * 1.05, ln.usage_date or DAYS[0], "fargate")
        if "GB-Hours" in ln.usage_type
        else ln
        for ln in full_bill()
    ]
    with pytest.raises(rt.CantJudgeError, match="task"):
        rt.check_deployed("t4g.small", wide)  # tasks of another memory per vCPU
    got = rt.compare(Range(Decimal(90), Decimal(100), Decimal(120)), Decimal(105), "asg_to_lambda")
    deployed = rt.results_json(got, eps=Decimal(0), window=DAYS)["deployed"]
    assert deployed == {
        "instance_type": "t4g.small",
        "asg_min": 2,
        "lambda_memory_mb": 1024,
        "lambda_memory_source": (
            "template pin, assumed (not in the map, not derivable from the bill)"
        ),
        "fargate_task_cpu_units": 512,
        "fargate_task_memory_mb": 1024,
        "fargate_tasks": [2, 4],
    }


def test_fargate_tolerances_are_their_own(monkeypatch: pytest.MonkeyPatch) -> None:
    """#179 verify N7: the task-shape (GB per vCPU) and task-count tolerances are named design
    parameters of their own, not the per-day floor slack: widening the floor slack changes
    neither."""
    assert Decimal("0.01") == rt.FARGATE_SHAPE_TOLERANCE == rt.TASK_COUNT_SLACK
    monkeypatch.setattr(rt, "FLOOR_SLACK", Decimal("0.5"))
    off_shape = [
        dline("EUW2-BoxUsage:t4g.small", 48, DAYS[0], "asg"),
        dline("EUW2-Fargate-ARM-vCPU-Hours:perCPU", 100, DAYS[0], "fargate"),
        dline("EUW2-Fargate-ARM-GB-Hours", 205, DAYS[0], "fargate"),  # 2.05 GB per vCPU
    ]
    with pytest.raises(rt.CantJudgeError, match="GB per vCPU"):
        rt.check_deployed(rt.INSTANCE_TYPE, off_shape)
    far = rt.PAIRS["asg_to_fargate"]
    demand = [1.0] * HOURS  # 2-4 tasks of 0.5 vCPU over 144 h: 144-288 vCPU-hours, 1% slack
    with pytest.raises(rt.CantJudgeError, match="vCPU-hours"):
        rt.check_quantities(far, {"fargate-arm-vcpu-hours:percpu": Decimal(295)}, demand)
    with pytest.raises(rt.CantJudgeError, match="vCPU-hours"):
        rt.check_quantities(far, {"fargate-arm-vcpu-hours:percpu": Decimal(140)}, demand)


# --- #179 follow-up F1: a pair's own bill check is that pair's no verdict only ----------------


def test_bill_checks_can_be_scoped_to_deployments() -> None:
    """Each bill check takes the deployments it checks, so the judge checks A once for the run
    and B's and C's lines inside each pair's own no verdict (F1)."""
    low_b = [
        dline(ln.usage_type, 1_000, ln.usage_date or DAYS[0], "lambda")
        if rt.deployment_of(ln.tags) == "lambda" and "Request" in ln.usage_type
        else ln
        for ln in full_bill()
    ]
    rt.check_coverage(low_b, DAYS, ("asg",))
    rt.check_coverage(low_b, DAYS, ("fargate",))
    with pytest.raises(rt.CantJudgeError, match=r"lambda: .*minimum"):
        rt.check_coverage(low_b, DAYS, ("lambda",))
    covered = [
        *full_bill(),
        rt.BillLine("Fargate-ARM-GB-Hours", Decimal(1), Decimal(1), tags("fargate"), sp_usd=None),
    ]
    rt.check_commitments(covered, ("asg", "lambda"))
    with pytest.raises(rt.CantJudgeError, match="fargate: couldn't check"):
        rt.check_commitments(covered, ("fargate",))
    elsewhere = [
        rt.BillLine("Request-ARM", Decimal(1), Decimal(1), tags("lambda"), region="us-east-1"),
        rt.BillLine("BoxUsage:t4g.small", Decimal(1), Decimal(1), tags("asg"), region="eu-west-2"),
    ]
    rt.check_region(elsewhere, "eu-west-2", ("asg", "fargate"))
    with pytest.raises(rt.CantJudgeError, match="Region"):
        rt.check_region(elsewhere, "eu-west-2", ("lambda",))
    wide = [
        dline(ln.usage_type, float(ln.usage_quantity) * 1.05, ln.usage_date or DAYS[0], "fargate")
        if "GB-Hours" in ln.usage_type
        else ln
        for ln in full_bill()
    ]
    rt.check_deployed("t4g.small", wide, ("asg",))
    with pytest.raises(rt.CantJudgeError, match="task"):
        rt.check_deployed(None, wide, ("fargate",))  # A's instance type isn't read for C
    with pytest.raises(rt.CantJudgeError, match="instance type"):
        rt.check_deployed(None, full_bill(), ("asg",))
    # Unscoped, every deployment is checked as before.
    with pytest.raises(rt.CantJudgeError, match="lambda"):
        rt.check_coverage(low_b, DAYS)


def test_pair_checks_judge_a_and_the_pair_only() -> None:
    """judge_pair checks A's lines and its own deployment's: C's commitment cover is C's no
    verdict, never B's (F1); A's still stops every pair."""
    pred = Range(Decimal(1), Decimal(1), Decimal(1))
    lines = [
        line("Request-ARM", "1"),
        rt.BillLine(
            "Fargate-ARM-GB-Hours", Decimal(1), Decimal(1), tags("fargate"), sp_usd=Decimal(1)
        ),
    ]
    assert rt.judge_pair(rt.PAIRS["asg_to_lambda"], pred, lines) is not None
    with pytest.raises(rt.CantJudgeError, match="Savings Plan"):
        rt.judge_pair(rt.PAIRS["asg_to_fargate"], pred, lines)


#: One fixed statement changes one seeded line of a deployment (F1 tests): quantity and list
#: cost scaled, list cost cleared, Region, Savings Plan cover or day replaced when given.
SPOIL = (
    "UPDATE cost_resource_daily r SET usage_quantity = r.usage_quantity * %s, "
    "list_cost_usd = CASE WHEN %s THEN NULL ELSE r.list_cost_usd * %s END, "
    "region_id = coalesce(%s, r.region_id), sp_effective_usd = coalesce(%s, r.sp_effective_usd), "
    "usage_date = coalesce(%s::date, r.usage_date) FROM tag_set t WHERE t.tenant_id = r.tenant_id "
    "AND t.hash = r.tag_set_hash AND r.connection_id = %s AND r.usage_type = %s "
    "AND r.usage_date = %s AND t.tags ->> 'user_cloudoptics_deployment' = %s"
)
SPOIL_DAY = date(2026, 12, 4)


@dataclass(frozen=True)
class Spoil:
    dep: str
    usage: str
    pair: str
    reason: str
    scale: Decimal = Decimal(1)
    no_list: bool = False
    region: str | None = None
    sp: Decimal | None = None
    day: date | None = None


SPOILS = {
    # B under its floor one day: 1/1000 of the requests the load generator sends.
    "b_under_floor": Spoil("lambda", "Request-ARM", "asg_to_lambda", "minimum", Decimal("0.001")),
    # B's compute line with no list cost: billed_compute was the "deployed?" test and raised.
    "b_no_list_cost": Spoil("lambda", "Request-ARM", "asg_to_lambda", "list cost", no_list=True),
    "b_other_region": Spoil("lambda", "Request-ARM", "asg_to_lambda", "Region", region="eu-west-2"),
    "c_savings_plan": Spoil(
        "fargate", "Fargate-ARM-GB-Hours", "asg_to_fargate", "Savings Plan", sp=Decimal("0.01")
    ),
    "c_missing_day": Spoil(
        "fargate",
        "Fargate-ARM-vCPU-Hours:perCPU",
        "asg_to_fargate",
        "fargate: 2026-12-04 bills 0",
        day=date(2026, 11, 30),
    ),
    "c_other_shape": Spoil(
        "fargate", "Fargate-ARM-GB-Hours", "asg_to_fargate", "GB per vCPU", Decimal(2)
    ),
}


@pytest.mark.parametrize("case", sorted(SPOILS))
async def test_one_pairs_bad_bill_keeps_the_other_pairs_row(
    case, client, login, owner_sql, monkeypatch, _no_aws
) -> None:  # type: ignore[no-untyped-def]
    """F1: a check of B's or C's own bill lines (coverage, list cost, Region, commitment cover,
    task shape) failing is that pair's no verdict; the other pair's row is still written."""
    sp = SPOILS[case]
    spoiled = sp.pair
    judge = script()
    w, now = await _seeded_run(client, login, owner_sql, monkeypatch, a_billed=Decimal(1))
    owner_sql(
        SPOIL,
        sp.scale,
        sp.no_list,
        sp.scale,
        sp.region,
        sp.sp,
        sp.day,
        w.connection,
        sp.usage,
        SPOIL_DAY,
        sp.dep,
    )
    try:
        got = await judge.run(uuid.UUID(w.connection), RUN_FROM, RUN_TO, now=now)
    finally:
        owner_sql("DELETE FROM aws_price_rate WHERE version = %s", RUN_VERSION)
    other = ({"asg_to_lambda", "asg_to_fargate"} - {spoiled}).pop()
    assert [r["pair"] for r in got.rows] == [other]
    assert set(got.no_verdict) == {spoiled}
    assert sp.reason in got.no_verdict[spoiled]
    stored = owner_sql("SELECT results FROM map_judge_run WHERE connection_id = %s", w.connection)
    assert [r["pair"] for (r,) in stored] == [other]
    assert set(stored[0][0]["no_verdict"]) == {spoiled}


# --- #179 follow-up F2: an unknown usage type of B or C is that pair's no verdict -------------

#: Lambda's free tier can bill under a ``Global-`` usage type, which has no Region prefix we
#: strip; a surprise B line is any other usage type of B.
FREE_TIER_B = "Global-Lambda-GB-Second-ARM"
SURPRISE_B = "EUW2-Lambda-Storage-GB-Second-ARM"


def test_unknown_usage_type_of_b_or_c_is_that_pairs_no_verdict() -> None:
    """F2: B's unknown line stops B, never C; A's stops every pair. The line is never dropped:
    a free-tier line left out would understate B's bill."""
    assert not rt.is_compute(FREE_TIER_B, "lambda")  # not read as B's GB-seconds
    for odd in (FREE_TIER_B, SURPRISE_B):
        lines = [*full_bill(), dline(odd, 1000, DAYS[0], "lambda", cost="0")]
        rt.check_usage_types(lines, ("asg", "fargate"))
        with pytest.raises(rt.UnknownUsageTypeError) as raised:
            rt.check_usage_types(lines, ("lambda",))
        assert raised.value.found == (("lambda", odd),)
        assert odd in str(raised.value)
        assert rt.billed_compute(lines, "fargate") is not None
        pred = Range(Decimal(1), Decimal(1), Decimal(1))
        assert rt.judge_pair(rt.PAIRS["asg_to_fargate"], pred, lines) is not None
        with pytest.raises(rt.UnknownUsageTypeError):
            rt.judge_pair(rt.PAIRS["asg_to_lambda"], pred, lines)
    a_odd = [*full_bill(), dline("EUW2-EBS:SnapshotUsage", 1, DAYS[0], "asg")]
    with pytest.raises(rt.UnknownUsageTypeError):
        rt.check_usage_types(a_odd, ("asg",))
    with pytest.raises(rt.UnknownUsageTypeError):
        rt.billed_compute(a_odd, "fargate")


@pytest.mark.parametrize("usage", [FREE_TIER_B, SURPRISE_B])
async def test_run_judges_c_when_b_bills_an_unknown_usage_type(
    usage, client, login, owner_sql, monkeypatch, _no_aws
) -> None:  # type: ignore[no-untyped-def]
    """F2 end to end: a B line X16 neither counts nor excludes is B's no verdict, naming the
    usage type; C's row is written."""
    judge = script()
    w, now = await _seeded_run(client, login, owner_sql, monkeypatch, a_billed=Decimal(1))
    _bill_row(owner_sql, w, "2026-12-04", usage, "0", tags("lambda"), qty="400000")
    try:
        got = await judge.run(uuid.UUID(w.connection), RUN_FROM, RUN_TO, now=now)
    finally:
        owner_sql("DELETE FROM aws_price_rate WHERE version = %s", RUN_VERSION)
    assert [r["pair"] for r in got.rows] == ["asg_to_fargate"]
    assert set(got.no_verdict) == {"asg_to_lambda"}
    assert usage in got.no_verdict["asg_to_lambda"]
    assert got.rows[0]["no_verdict"] == got.no_verdict


async def test_run_stops_when_a_bills_an_unknown_usage_type(
    client, login, owner_sql, monkeypatch, _no_aws
) -> None:  # type: ignore[no-untyped-def]
    """F2: an unknown usage type of A still stops the whole run (A's check tests every pair)."""
    judge = script()
    w, now = await _seeded_run(client, login, owner_sql, monkeypatch, a_billed=Decimal(1))
    _bill_row(
        owner_sql, w, "2026-12-04", "EBS:SnapshotUsage", "1", tags("asg"), service="AmazonEC2"
    )
    try:
        with pytest.raises(rt.UnknownUsageTypeError, match="EBS:SnapshotUsage"):
            await judge.run(uuid.UUID(w.connection), RUN_FROM, RUN_TO, now=now)
    finally:
        owner_sql("DELETE FROM aws_price_rate WHERE version = %s", RUN_VERSION)
    assert owner_sql("SELECT 1 FROM map_judge_run WHERE connection_id = %s", w.connection) == []


# --- #179 follow-up F3: the exit code says whether anything was judged -----------------------

ARGS = ["--connection", str(uuid.UUID(int=1)), "--from", "2027-01-04", "--to", "2027-01-11"]


@pytest.mark.parametrize(
    ("rows", "no_verdict", "code"),
    [
        ([{"pair": "asg_to_lambda"}], {}, 0),  # judged
        ([{"pair": "asg_to_lambda"}], {"asg_to_fargate": "why"}, 0),  # one pair judged
        ([], {"asg_to_lambda": "why"}, 2),  # every deployed pair had no verdict
        ([], {}, 2),  # no pair deployed: nothing judged is never success
    ],
)
def test_main_exits_zero_only_when_a_row_was_judged(
    rows: list[dict[str, Any]],
    no_verdict: dict[str, str],
    code: int,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    judge = script()

    async def fake_run(*_a: Any, **_k: Any) -> Any:
        return judge.Judged(rows, no_verdict)

    monkeypatch.setattr(judge, "run", fake_run)
    assert judge.main(ARGS) == code
    err = capsys.readouterr().err
    if not rows and not no_verdict:
        assert "nothing written" in err


def test_main_exits_two_when_the_whole_run_cant_be_judged(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    judge = script()

    async def fake_run(*_a: Any, **_k: Any) -> Any:
        raise rt.CantJudgeError("A's own check didn't pass")

    monkeypatch.setattr(judge, "run", fake_run)
    assert judge.main(ARGS) == 2
    assert "No verdict: A's own check" in capsys.readouterr().err


# --- #179 follow-up F4: one source for which (move, option) a pair caps ----------------------


def test_report_caps_come_from_the_round_trip_pairs() -> None:
    """F4: ``replatform.ROUNDTRIP_PAIRS`` is derived from ``PAIRS`` (its own move and option
    first, then ``also_failed``), and so is ``CAPPED``: a pair added or changed in one place
    can't be missed in the other."""
    from cloudoptics.costmap.deploy import replatform

    assert replatform.ROUNDTRIP_PAIRS is rt.CAPS_BY_PAIR
    assert rt.caps_by_pair(rt.PAIRS) == rt.CAPS_BY_PAIR
    assert rt.CAPS_BY_PAIR == {
        "asg_to_lambda": (("M25", "lambda_event"),),
        "asg_to_fargate": (("M24", "ecs_fargate"), ("M24", "ecs_express_mode")),
    }
    extra = rt.Pair("x", "fargate", "M99", "opt", "arm64", also_failed=(("M98", "other"),))
    assert rt.caps_by_pair({"x": extra}) == {"x": (("M99", "opt"), ("M98", "other"))}
    assert set(rt.CAPPED) == {k for keys in rt.CAPS_BY_PAIR.values() for k in keys}


# --- #179 follow-up F5: the tier position counts this month in A's Region only ---------------

#: Untagged Lambda Arm GB-seconds that must not move the account's tier position: enough to put
#: it in the second tier if counted (the bill lists the judged days at the first tier's rate).
NOT_THE_POSITION = {
    "previous_month": ("2026-11-30", "us-east-1"),
    "other_region": ("2026-12-01", "eu-west-2"),
}


@pytest.mark.parametrize("case", sorted(NOT_THE_POSITION))
async def test_tier_position_counts_this_month_in_as_region_only(
    case, client, login, owner_sql, monkeypatch, _no_aws
) -> None:  # type: ignore[no-untyped-def]
    """F5 (#179 verify N1): GB-seconds billed in the previous month, or in another Region, are
    not the account's position in this month's tiers for A's Region."""
    day, region = NOT_THE_POSITION[case]
    judge = script()
    w, now = await _seeded_run(client, login, owner_sql, monkeypatch, a_billed=Decimal(1))
    _bill_row(
        owner_sql,
        w,
        day,
        "Lambda-GB-Second-ARM",
        str(8 * 10**9 * GBS_RATE),
        None,
        qty=str(8 * 10**9),
        region=region,
    )
    try:
        got = await judge.run(uuid.UUID(w.connection), RUN_FROM, RUN_TO, now=now, write=False)
    finally:
        owner_sql("DELETE FROM aws_price_rate WHERE version = %s", RUN_VERSION)
    assert got.no_verdict == {}
    b = next(r for r in got.rows if r["pair"] == "asg_to_lambda")
    assert {k: Decimal(v) for k, v in b["tier_positions"].items()} == {
        "lambda-gb-second-arm": TIER_POSITION
    }
    assert b["predicted_rates"]["gb_seconds"] == repr(float(GBS_RATE))


async def test_judged_days_over_two_months_are_bs_no_verdict(
    client, login, owner_sql, monkeypatch, _no_aws
) -> None:  # type: ignore[no-untyped-def]
    """F5 (#179 verify N1): the tier position restarts on the 1st, so judged days 29 Nov to
    4 Dec can't be priced at one position: B (tiered GB-seconds) has no verdict, C (no tiered
    SKU) is judged."""
    judge = script()
    w, now = await _seeded_run(
        client, login, owner_sql, monkeypatch, a_billed=Decimal(1), run_from=date(2026, 11, 28)
    )
    try:
        got = await judge.run(
            uuid.UUID(w.connection), date(2026, 11, 28), date(2026, 12, 5), now=now, write=False
        )
    finally:
        owner_sql("DELETE FROM aws_price_rate WHERE version = %s", RUN_VERSION)
    assert [r["pair"] for r in got.rows] == ["asg_to_fargate"]
    assert set(got.no_verdict) == {"asg_to_lambda"}
    assert "span two months" in got.no_verdict["asg_to_lambda"]
