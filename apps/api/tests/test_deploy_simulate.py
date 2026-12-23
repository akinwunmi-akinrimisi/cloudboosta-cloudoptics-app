"""The capacity simulator and the shared types (plan Task 13, ADR-024 §4.2; S40, S43, S49).

Rates are fake Price List rows (``deploy_helpers``); demand and the expected quantities of the
``asg_diurnal`` fixture are hand-computed (see its ``_about``)."""

from __future__ import annotations

import itertools
import json
import math
import random
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from deploy_helpers import (
    card,
    ec2_rows,
    lambda_rows,
    row,
    static,
    workload,
)

from cloudoptics.costmap.deploy import simulate as sim
from cloudoptics.costmap.deploy.simulate import (
    GB_S_PER_VCPU_S,
    OptionConfig,
    Sample,
    ScalingRule,
    UnitSize,
    cost_vec,
    drivers_for,
    floor_for,
    pick_unit,
    present_config,
    price,
    price_vector,
    provisioned_for,
    simulate,
    simulate_vec,
)
from cloudoptics.costmap.deploy.types import (
    K_GRID,
    Answers,
    CouldntCheck,
    DeployContext,
    Range,
    Stretch,
)
from cloudoptics.costmap.model import ScalingRow
from cloudoptics.costmap.moves.catalogue import load_moves
from cloudoptics.costmap.options.catalogue import load_catalogue
from cloudoptics.costmap.options.rates import CouldntPrice
from cloudoptics.costmap.profile.calibrate import Calibration
from cloudoptics.costmap.profile.features import Features
from cloudoptics.costmap.report.copy import REASON_TEXT

FIXTURES = Path(__file__).parent / "fixtures" / "deploy"
CAT = load_catalogue()
ONE = Sample(b=0.0, mem_gb=1.0, cache_hit=0.8, lmi_conc_per_vcpu=2.0, eps=0.0, k=1.0)
WEEK = (1,) * 168


def fixture(name: str) -> Any:
    return json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))


def cfg(option_id: str, **over: object) -> OptionConfig:
    base: dict[str, object] = {
        "option_id": option_id,
        "variant": "on_demand",
        "unit": UnitSize(2.0, 8.0, "t3.large"),
        "floor_how": WEEK,
        "ceiling": 50,
        "rule": ScalingRule("target_tracking", 0.5, None),
        "min_units": 1,
        "mem_gb": None,
        "provisioned_concurrency": 0,
        "front_door": "none",
    }
    base.update(over)
    return OptionConfig(**base)  # type: ignore[arg-type]


CALIB = Calibration(a=360.0, b=0.2, r2=0.95, se_b=0.01, n=672)


def asg_present() -> tuple[OptionConfig, list[float]]:
    fx = fixture("asg_diurnal")
    rows = [
        ScalingRow("aws:111122223333:us-east-1:asg:web", r["source"], r["config"], r["coverage"])
        for r in fx["scaling"]
    ]
    got = present_config(workload(), rows, "ok", static(**fx["static"]), Features(), Answers(), CAT)
    assert isinstance(got, OptionConfig)
    return got, fx["demand_h"]


def test_target_tracking_units_match_hand_calc() -> None:
    fx = fixture("asg_diurnal")
    present, demand = asg_present()
    assert present.rule == ScalingRule("target_tracking", 0.5, None)
    assert (present.min_units, present.ceiling, present.unit) == (
        1,
        10,
        UnitSize(2.0, 8.0, "t3.large"),
    )
    assert present.context == {"$instance_type": "t3.large", "$operating_system": "Linux"}
    fitted = Calibration(**fx["calibration"])
    sample = replace(ONE, b=fitted.b)  # the present: the fitted slope, no draw
    q = simulate(present, demand, fitted, sample)
    assert q == {"instance_hours": fx["expected"]["instance_hours"]}
    # Hour by hour on day 1: each hour simulated alone gives the fixture's units.
    for hour, units in enumerate(fx["expected"]["units_by_hour_day1"]):
        one = simulate(present, [demand[hour]], fitted, sample, start_how=hour)
        assert one["instance_hours"] == units, hour


def test_several_target_tracking_policies_take_the_most_capacity_each_hour() -> None:
    """#172 review M3: "It will scale out the Auto Scaling group if any of the target tracking
    policies are ready to scale out. It will scale in only if all of the target tracking
    policies ... are ready to scale in." (EC2 Auto Scaling, as-scaling-target-tracking.html,
    read 22 Dec 2026). With CPU at 50% and 100 requests per target a minute (6,000 an hour),
    each hour runs the larger of the two."""
    fx = fixture("asg_diurnal")
    policies = [
        *fx["scaling"][1]["config"]["items"],
        {
            "PolicyType": "TargetTrackingScaling",
            "Enabled": True,
            "TargetTrackingConfiguration": {
                "TargetValue": 100.0,
                "PredefinedMetricSpecification": {
                    "PredefinedMetricType": "ALBRequestCountPerTarget"
                },
            },
        },
    ]
    rows = [
        ScalingRow("aws:111122223333:us-east-1:asg:web", "asg", fx["scaling"][0]["config"], "ok"),
        ScalingRow("aws:111122223333:us-east-1:asg:web", "asg_policies", {"items": policies}, "ok"),
    ]
    got = present_config(workload(), rows, "ok", static(**fx["static"]), Features(), Answers(), CAT)
    assert isinstance(got, OptionConfig)
    fitted = Calibration(**fx["calibration"])
    sample = replace(ONE, b=fitted.b)
    demand = fx["demand_h"]
    for hour, cpu_units in enumerate(fx["expected"]["units_by_hour_day1"]):
        requests = math.ceil(demand[hour] / 6000.0)
        want = min(max(cpu_units, requests, 1), 10)
        one = simulate(got, [demand[hour]], fitted, sample, start_how=hour)
        assert one["instance_hours"] == want, hour
    # A policy on a metric we can't model may be the one that wins: couldn't check.
    odd = [
        *policies,
        {
            "PolicyType": "TargetTrackingScaling",
            "Enabled": True,
            "TargetTrackingConfiguration": {
                "TargetValue": 1e6,
                "PredefinedMetricSpecification": {"PredefinedMetricType": "ASGAverageNetworkIn"},
            },
        },
    ]
    rows[1] = replace(rows[1], config={"items": odd})
    no = present_config(workload(), rows, "ok", static(**fx["static"]), Features(), Answers(), CAT)
    assert isinstance(no, CouldntCheck) and no.reason_key == "scaling_metric"


def test_step_policy_emulated_at_capacity_weighted_cpu() -> None:
    rows = [
        ScalingRow(
            "aws:111122223333:us-east-1:asg:web",
            "asg",
            fixture("asg_diurnal")["scaling"][0]["config"],
            "ok",
        ),
        ScalingRow(
            "aws:111122223333:us-east-1:asg:web",
            "asg_policies",
            {"items": [{"PolicyType": "StepScaling", "Enabled": True}]},
            "ok",
        ),
    ]
    got = present_config(
        workload(),
        rows,
        "ok",
        static(vcpu=2.0, memory_gib=8.0),
        # #172 review I5: the capacity-weighted mean (58%), not the plain mean (40%).
        Features(cpu_avg=40.0, cpu_capacity_weighted=58.0),
        Answers(),
        CAT,
    )
    assert isinstance(got, OptionConfig)
    assert got.rule == ScalingRule("emulated_step", 0.58, None)
    no_cpu = present_config(
        workload(),
        rows,
        "ok",
        static(vcpu=2.0, memory_gib=8.0),
        Features(cpu_avg=40.0),
        Answers(),
        CAT,
    )
    # #172 review round 2 I-3: a profile from before the field (no weighted CPU, no reason)
    # was not read for this: not_profiled, never "no CPU readings".
    assert isinstance(no_cpu, CouldntCheck) and no_cpu.reason_key == "not_profiled"
    for missing in ("cpu", "capacity_history", "history"):
        got_missing = present_config(
            workload(),
            rows,
            "ok",
            static(vcpu=2.0, memory_gib=8.0),
            Features(cpu_avg=40.0, cpu_weighted_missing=missing),
            Answers(),
            CAT,
        )
        assert isinstance(got_missing, CouldntCheck)
        assert got_missing.reason_key == missing
        assert got_missing.detail == REASON_TEXT[missing]
    # The profile screen says the same, with where to turn it on (S45: one copy module).
    from cloudoptics.costmap.deploy_routes import COULDNT

    assert COULDNT["capacity_history"][1] == REASON_TEXT["capacity_history"]
    assert "Auto Scaling group metrics collection" in REASON_TEXT["capacity_history"]


def test_fixed_desired_is_fixed() -> None:
    group = dict(fixture("asg_diurnal")["scaling"][0]["config"])
    group["DesiredCapacity"] = 3
    rows = [ScalingRow("aws:111122223333:us-east-1:asg:web", "asg", group, "ok")]
    got = present_config(workload(), rows, "ok", static(), Features(), Answers(), CAT)
    assert isinstance(got, OptionConfig)
    assert got.rule == ScalingRule("fixed", None, 3)
    for demand in ([0.0] * 24, [1e9] * 24):
        assert simulate(got, demand, None, ONE) == {"instance_hours": 72.0}


def test_present_couldnt_check_without_scaling_settings() -> None:
    rows = [ScalingRow("aws:111122223333:us-east-1:asg:web", "asg", {}, "template_too_old")]
    for coverage in ("template_too_old", "denied", "not_called"):
        got = present_config(workload(), rows, coverage, static(), Features(), Answers(), CAT)
        assert got == CouldntCheck("scaling_settings", "update Cloudoptics access to 2.3.0")
    ecs = workload("ecs_service", "aws:111122223333:us-east-1:ecs_service:shop/web")
    got = present_config(
        ecs,
        [],
        "template_too_old",
        static(),
        Features(),
        Answers(),
        CAT,
        primary_attrs={"launchType": "FARGATE"},
    )
    assert isinstance(got, CouldntCheck) and got.reason_key == "scaling_settings"
    # A Lambda present needs no scaling reads.
    fn = workload("lambda_fn", "aws:111122223333:us-east-1:lambda:fn")
    lam = present_config(fn, [], "template_too_old", static(), Features(), Answers(), CAT)
    assert isinstance(lam, OptionConfig) and lam.option_id == "lambda_event"


def test_two_az_floor_for_live_low_tolerance() -> None:
    assert floor_for(Answers(live="live", downtime="minutes")) == 2
    assert floor_for(Answers(live="live", downtime="hours")) == 2
    assert floor_for(Answers(live="live", downtime="day")) == 1
    assert floor_for(Answers(live="internal", downtime="minutes")) == 1
    assert floor_for(Answers()) == 1
    two = cfg("ec2_on_demand", floor_how=(2,) * 168, rule=ScalingRule("fixed", None, 0))
    assert simulate(two, [0.0] * 10, None, ONE) == {"instance_hours": 20.0}


def test_alternative_unit_size_smallest_fitting_memory() -> None:
    present = UnitSize(4.0, 16.0, "m5.xlarge")
    sizes = [
        UnitSize(2.0, 4.0, "t3.medium"),
        UnitSize(2.0, 8.0, "t3.large"),
        UnitSize(1.0, 8.0, "r-small"),
        UnitSize(4.0, 16.0, "m5.xlarge"),
    ]
    assert pick_unit(sizes, present, 0.4) == UnitSize(1.0, 8.0, "r-small")  # 6.4 GiB needed
    assert pick_unit(sizes, present, 0.2) == UnitSize(2.0, 4.0, "t3.medium")  # 3.2 GiB
    assert pick_unit(sizes, present, None) == present  # couldn't check: present memory
    assert pick_unit(sizes, present, float("nan")) == present
    assert pick_unit(sizes[:2], present, 0.9) is None


def test_lmi_floor_three() -> None:
    lmi = cfg(
        "lambda_managed_instances",
        variant="cpu",
        floor_how=(0,) * 168,
        min_units=0,
        rule=ScalingRule("fixed", None, 0),
    )
    q = simulate(lmi, [0.0] * 10, None, ONE)
    assert q["instance_hours"] == 30.0 and q["fee_cpu_instance_hours"] == 30.0
    # Concurrency: 72,000 requests an hour at 2 s is 40 concurrent; 2 per vCPU on 2 vCPUs is 4 a
    # unit, so 10 units.
    busy = replace(lmi, latency_avg_s=2.0)
    assert simulate(busy, [72_000.0], None, ONE)["instance_hours"] == 10.0
    gpu = replace(lmi, variant="gpu_g")
    assert "fee_gpu_g_instance_hours" in simulate(gpu, [0.0], None, ONE)


def test_fargate_one_minute_minimum() -> None:
    assert sim.billed_task_seconds(10.0) == 60.0
    assert sim.billed_task_seconds(10.0, "windows") == 300.0
    assert sim.billed_task_seconds(3600.0) == 3600.0
    assert sim.billed_task_seconds(0.0) == 0.0
    task = cfg(
        "ecs_fargate",
        variant="x86_64",
        unit=UnitSize(0.5, 1.0, "task"),
        rule=ScalingRule("fixed", None, 2),
    )
    q = simulate(task, [5.0] * 3, None, ONE)
    assert q == {"mem_gb_seconds": 2 * 1.0 * 3600 * 3, "vcpu_seconds": 2 * 0.5 * 3600 * 3}


def test_one_vcpu_is_1769_mb_in_lambda_gb() -> None:
    """Lambda's GB is 1,024 MB (a 1,024 MB function bills 1 GB-s a second), so one vCPU's
    1,769 MB is 1,769 / 1,024 GB (#172 review I6)."""
    assert GB_S_PER_VCPU_S == 1769 / 1024 == 1.7275390625
    fn = cfg(
        "lambda_event",
        variant="x86_64",
        unit=None,
        rule=ScalingRule("fixed", None, 0),
        floor_how=(0,) * 168,
        min_units=0,
        latency_avg_s=0.0,
    )
    got = simulate(fn, [1000.0], None, replace(ONE, b=1.0, mem_gb=0.5))
    assert got["gb_seconds"] == pytest.approx(1000 * 1.7275390625)


def test_lambda_target_gb_seconds_formula() -> None:
    fn = cfg(
        "lambda_event",
        variant="x86_64",
        unit=None,
        rule=ScalingRule("fixed", None, 0),
        floor_how=(0,) * 168,
        min_units=0,
        latency_avg_s=0.1,
    )
    # CPU bound: b x 1769/1024 = 0.05 x 1.7275 = 0.0864 > 0.1 s x 0.5 GB = 0.05.
    cpu = simulate(fn, [1000.0, 2000.0], None, replace(ONE, b=0.05, mem_gb=0.5))
    assert cpu["requests"] == 3000.0
    assert cpu["gb_seconds"] == pytest.approx(3000 * 0.05 * GB_S_PER_VCPU_S)
    # Duration bound: 0.1 s x 2 GB = 0.2 > 0.01 x 1.7275.
    dur = simulate(fn, [1000.0, 2000.0], None, replace(ONE, b=0.01, mem_gb=2.0))
    assert dur["gb_seconds"] == pytest.approx(3000 * 0.2)


def test_provisioned_concurrency_added_when_first_request_no() -> None:
    assert provisioned_for(Answers(first_request_delay="no")) == 1
    assert provisioned_for(Answers(live="live")) == 1  # unanswered, live
    assert provisioned_for(Answers(live="internal")) == 0
    assert provisioned_for(Answers(live="live", first_request_delay="yes")) == 0
    fn = cfg(
        "lambda_event",
        variant="x86_64",
        unit=None,
        rule=ScalingRule("fixed", None, 0),
        floor_how=(0,) * 168,
        min_units=0,
        latency_avg_s=1.0,
        provisioned_concurrency=1,
    )
    # 2 GB held for 3 hours = 21,600 GB-s; each hour's 1,000 requests need 2,000 GB-s, served
    # under provisioned concurrency (7,200 GB-s an hour of room).
    q = simulate(fn, [1000.0] * 3, None, replace(ONE, mem_gb=2.0))
    assert q["provisioned_gb_seconds"] == 21_600.0
    assert q["provisioned_duration_gb_seconds"] == 6_000.0
    assert q["gb_seconds"] == 0.0


def test_k_scales_demand_not_floors() -> None:
    present, demand = asg_present()
    low = simulate(present, demand, CALIB, replace(ONE, b=CALIB.b, k=0.01))
    assert low["instance_hours"] == 48.0  # every hour at the floor of 1
    high = simulate(present, demand, CALIB, replace(ONE, b=CALIB.b, k=10.0))
    assert high["instance_hours"] > 88.0
    assert high["instance_hours"] <= 10 * 48  # never above the ceiling
    fixed = cfg("ec2_on_demand", rule=ScalingRule("fixed", None, 2), floor_how=(2,) * 168)
    assert simulate(fixed, demand, None, replace(ONE, k=20.0))["instance_hours"] == 96.0


def test_ddb_provisioned_from_minute_peak_over_0_7() -> None:
    table = cfg(
        "dynamodb_provisioned",
        variant="",
        unit=None,
        rule=ScalingRule("fixed", None, 0),
        peak_ratio=2.0,
        write_ratio=0.5,
    )
    # 36,000 reads an hour = 10 a second; minute peak 2x = 20; ceil(20 / 0.7) = 29 RCU.
    # Writes 10 a second at peak: ceil(10 / 0.7) = 15 WCU.
    q = simulate(table, [36_000.0, 36_000.0], None, ONE)
    assert q == {"rcu_hours": 58.0, "wcu_hours": 30.0}
    on_demand = replace(table, option_id="dynamodb_on_demand")
    assert simulate(on_demand, [100.0], None, ONE) == {
        "read_request_units": 100.0,
        "write_request_units": 50.0,
    }


def test_static_cache_hit_share_applied() -> None:
    site = cfg(
        "s3_cloudfront",
        variant="",
        unit=None,
        rule=ScalingRule("fixed", None, 0),
        bytes_per_request=1024.0**3 / 1000,
        fixed_monthly=(("s3_gb_months", 73.0),),
    )
    q = simulate(site, [1000.0, 1000.0], None, replace(ONE, cache_hit=0.75))
    assert q["cf_requests"] == 2000.0
    assert q["s3_get_requests"] == pytest.approx(500.0)
    assert q["cf_gb_out"] == pytest.approx(2.0)
    assert q["s3_gb_months"] == pytest.approx(73.0 * 2 / 730)
    with pytest.raises(ValueError, match="bytes per request"):
        simulate(replace(site, bytes_per_request=None), [1.0], None, ONE)


def test_price_any_unpriced_term_couldnt_price() -> None:
    lam = CAT.options["lambda_event"]
    rates = card(*lambda_rows(duration=False))
    q = {"requests": 1000.0, "gb_seconds": 10.0}
    got = price(q, lam, "x86_64", "us-east-1", rates)
    assert isinstance(got, CouldntPrice)
    # Without the unpriced driver the same rate card prices.
    assert price({"requests": 1000.0}, lam, "x86_64", "us-east-1", rates) == Decimal("0.0002000000")
    # An unpriced term (App Runner is bill-only) is never a number.
    runner = CAT.options["app_runner"]
    assert isinstance(price({"bill_cost": 1.0}, runner, "", "us-east-1", rates), CouldntPrice)
    # A NaN quantity is never priced.
    assert isinstance(
        price({"requests": float("nan")}, lam, "x86_64", "us-east-1", rates), CouldntPrice
    )
    # A missing Region is "couldn't price", never 0.
    assert isinstance(price({"requests": 1.0}, lam, "x86_64", "eu-west-2", rates), CouldntPrice)


def test_price_vector_any_unpriced_term_couldnt_price() -> None:
    lam = CAT.options["lambda_event"]
    rates = card(*lambda_rows(duration=False))
    got = price_vector(lam, "x86_64", "us-east-1", rates, drivers=("requests", "gb_seconds"))
    assert isinstance(got, CouldntPrice)
    ok = price_vector(lam, "x86_64", "us-east-1", rates, drivers=("requests",))
    assert not isinstance(ok, CouldntPrice) and ok.terms == (("requests", 2e-07),)


def test_tiered_sku_priced_at_highest_priced_tier() -> None:
    lam = CAT.options["lambda_event"]
    rates = card(*lambda_rows(tiered=True))
    got = price({"gb_seconds": 1000.0}, lam, "x86_64", "us-east-1", rates)
    assert got == Decimal("1000.0") * Decimal("0.0000166667")


def test_vector_matches_scalar() -> None:
    rng = random.Random(13)  # noqa: S311 - seeded test draws
    rates = card(*ec2_rows(), *lambda_rows())
    demand = fixture("asg_diurnal")["demand_h"]
    months = np.array([demand] * 20)
    for option, config in (
        ("ec2_on_demand", asg_present()[0]),
        (
            "lambda_event",
            cfg(
                "lambda_event",
                variant="x86_64",
                unit=None,
                rule=ScalingRule("fixed", None, 0),
                floor_how=(0,) * 168,
                min_units=0,
                latency_avg_s=0.12,
                provisioned_concurrency=1,
            ),
        ),
    ):
        b = np.array([rng.uniform(0.05, 0.4) for _ in range(20)])
        mem = np.array([rng.choice((0.5, 1.0, 2.0)) for _ in range(20)])
        eps = np.array([rng.uniform(-0.05, 0.05) for _ in range(20)])
        k = 1.7
        draws = sim._Draws(mem_gb=mem, cache_hit=np.full(20, 0.8), lmi_conc=np.full(20, 2.0))
        q = simulate_vec(config, months, CALIB, b, k, draws)
        pv = price_vector(
            CAT.options[option],
            config.variant,
            "us-east-1",
            rates,
            drivers=drivers_for(config),
            context=config.context,
        )
        assert not isinstance(pv, CouldntPrice)
        vec = cost_vec(q, pv, eps)
        for i in range(20):
            sample = Sample(b[i], mem[i], 0.8, 2.0, eps[i], k)
            one = simulate(config, demand, CALIB, sample)
            dec = price(
                one, CAT.options[option], config.variant, "us-east-1", rates, context=config.context
            )
            assert not isinstance(dec, CouldntPrice)
            assert vec[i] == pytest.approx(float(dec) * (1 + eps[i]), rel=1e-9), (option, i)


def test_simulate_is_pure_and_deterministic() -> None:
    present, demand = asg_present()
    base = replace(present, fixed_monthly=(("ebs_gb_months", 40.0), ("public_ipv4_hours", 730.0)))
    rates = card(
        *ec2_rows(), row("AmazonVPC", "SKU-IP", "0.005", {"usagetype": "PublicIPv4:InUseAddress"})
    )
    want = None
    rng = random.Random(49)  # noqa: S311 - seeded shuffles
    for _ in range(50):
        fixed = list(base.fixed_monthly)
        ctx = list(base.price_context)
        rng.shuffle(fixed)
        rng.shuffle(ctx)
        config = replace(base, fixed_monthly=tuple(fixed), price_context=tuple(ctx))
        q = simulate(config, demand, CALIB, replace(ONE, b=CALIB.b))
        items = list(q.items())
        rng.shuffle(items)
        cost = price(
            dict(items),
            CAT.options["ec2_on_demand"],
            "on_demand",
            "us-east-1",
            rates,
            context=config.context,
        )
        got = json.dumps([sorted(q.items()), str(cost)]).encode()
        want = want or got
        assert got == want


def test_present_config_kinds() -> None:
    ec2 = workload("ec2_set", "aws:i-1", nodes=("aws:i-1", "aws:i-2", "aws:i-1:vol-1"))
    got = present_config(
        ec2,
        [],
        "not_called",
        static(),
        Features(),
        Answers(),
        CAT,
        primary_attrs={"InstanceType": "t3.medium"},
    )
    assert isinstance(got, OptionConfig)
    assert got.rule == ScalingRule("fixed", None, 2)  # two instances, the volume is not one
    assert "operating system assumed Linux; the price check confirms it" in got.notes
    db = present_config(workload("db", "aws:db"), [], "ok", static(), Features(), Answers(), CAT)
    assert isinstance(db, CouldntCheck) and db.reason_key == "not_modelled"
    ecs = workload("ecs_service", "aws:svc")
    no_size = present_config(
        ecs, [], "ok", static(), Features(), Answers(), CAT, primary_attrs={"launchType": "FARGATE"}
    )
    assert isinstance(no_size, CouldntCheck) and no_size.reason_key == "task_size"
    fargate = present_config(
        ecs,
        [
            ScalingRow(
                "aws:svc", "aas_targets", {"items": [{"MinCapacity": 2, "MaxCapacity": 6}]}, "ok"
            )
        ],
        "ok",
        static(vcpu=0.5, memory_gib=1.0),
        Features(),
        Answers(),
        CAT,
        primary_attrs={"launchType": "FARGATE", "desiredCount": 3},
    )
    assert isinstance(fargate, OptionConfig)
    assert (fargate.option_id, fargate.rule, fargate.min_units) == (
        "ecs_fargate",
        ScalingRule("fixed", None, 3),
        2,
    )


def test_request_count_tracking() -> None:
    group = fixture("asg_diurnal")["scaling"][0]["config"]
    rows = [
        ScalingRow("aws:111122223333:us-east-1:asg:web", "asg", group, "ok"),
        ScalingRow(
            "aws:111122223333:us-east-1:asg:web",
            "asg_policies",
            {
                "items": [
                    {
                        "PolicyType": "TargetTrackingScaling",
                        "TargetTrackingConfiguration": {
                            "TargetValue": 100.0,
                            "PredefinedMetricSpecification": {
                                "PredefinedMetricType": "ALBRequestCountPerTarget"
                            },
                        },
                    }
                ]
            },
            "ok",
        ),
    ]
    got = present_config(workload(), rows, "ok", static(), Features(), Answers(), CAT)
    assert isinstance(got, OptionConfig) and got.rule.per_unit_rate == 6000.0
    assert simulate(got, [18_000.0], None, ONE) == {"instance_hours": 3.0}


def test_shared_types_frozen_for_later_tasks() -> None:
    assert len(K_GRID) == 41
    assert K_GRID[0] == pytest.approx(0.05) and K_GRID[-1] == pytest.approx(20.0)
    assert tuple(float(k) for k in np.geomspace(0.05, 20, 41)) == K_GRID
    assert all(a < b for a, b in itertools.pairwise(K_GRID))
    assert Stretch(0.5, 2.0, "V-PAYLOAD").veto_id == "V-PAYLOAD"
    with pytest.raises(ValueError, match="out of order"):
        Range(Decimal(2), Decimal(1), Decimal(3))
    with pytest.raises(ValueError, match="floor_how"):
        cfg("ec2_on_demand", floor_how=(1,) * 24)


def test_context_facts_scale_demand_by_k() -> None:
    present, _ = asg_present()
    ctx = DeployContext(
        workload=workload(),
        features=Features(
            req_month=1000.0, rate_max_m=10.0, cpu_avg=float("nan"), latency_avg_s=0.2
        ),
        static=static(vcpu=2.0),
        calib=CALIB,
        present=present,
        scaling_coverage="ok",
        answers=Answers(live="live"),
        rates=card(),
        catalogue=CAT,
        moves=load_moves(),
        held=(),
        region="us-east-1",
        day_rate_usd=None,
        demand_h=(),
        weekday_h=(),
        bill={"provisioned_gb_s": Decimal(0)},
    )
    one, ten = ctx.facts(), ctx.facts(10.0)
    assert one["profile.req_month"] == 1000.0 and ten["profile.req_month"] == 10_000.0
    assert ten["profile.rate_max_m"] == 100.0
    assert ten["profile.latency_avg_s"] == 0.2  # not demand-driven
    assert one["profile.cpu_avg"] is None  # NaN is unknown, never a value
    assert one["calib.b"] == 0.2 and one["node.vcpu"] == 2.0 and one["k"] == 1.0
    assert one["workload.kind"] == "asg" and one["answers.live"] == "live"
    assert one["answers.first_request_delay"] is None
    assert ctx.roundtrip_caps == {
        ("M24", "ecs_fargate"): "medium",
        ("M24", "ecs_express_mode"): "medium",
        ("M25", "lambda_event"): "medium",
    }


def test_http_api_metering_is_an_upper_bound_from_the_mean_size() -> None:
    """#172 review M5: HTTP API meters each request in 512 KB steps (DC18). The profile keeps
    only the mean size, and ceil(mean / 512 KB) per request under-counts when sizes vary (one
    1 MB request and one 0 KB request: mean 512 KB, metered 2 + 1 = 3, not 2). Each request
    meters at most 1 + size / 512 KB, so r x (1 + mean / 512 KB) is an upper bound."""
    api = cfg(
        "apigw_http",
        unit=None,
        rule=ScalingRule("fixed", None, 0),
        floor_how=(0,) * 168,
        min_units=0,
        bytes_per_request=512 * 1024.0,
    )
    got = simulate(api, [2.0], None, ONE)
    assert got["metered_requests"] == pytest.approx(4.0)  # 2 x (1 + 1): covers the true 3
    small = replace(api, bytes_per_request=10 * 1024.0)
    assert simulate(small, [1000.0], None, ONE)["metered_requests"] == pytest.approx(
        1000 * (1 + 10 / 512)
    )
