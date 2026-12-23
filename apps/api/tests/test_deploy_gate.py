"""The price check and the ±5% gate (plan Task 14, ADR-024 §4.3; S43, S49). List cost against
list cost (A1). Rates are fake Price List rows (``deploy_helpers``)."""

from __future__ import annotations

from dataclasses import replace
from decimal import Decimal

import pytest
from deploy_helpers import (
    EC2_T3_LARGE,
    FARGATE_ARM_GB,
    FARGATE_ARM_VCPU,
    FARGATE_GB,
    FARGATE_VCPU,
    card,
    ec2_rows,
    lambda_rows,
    row,
    static,
    workload,
)
from test_deploy_simulate import CALIB, asg_present

from cloudoptics.costmap.deploy.gate import (
    COVERAGE_MIN,
    EPS_MAX,
    MAPPING_TOLERANCE,
    GateResult,
    PricedLine,
    WorkloadGate,
    bare_usage_type,
    gate,
    judge_workload,
    price_check,
)
from cloudoptics.costmap.deploy.simulate import OptionConfig, ScalingRule, present_config
from cloudoptics.costmap.deploy.types import Answers, CouldntCheck, UnitSize
from cloudoptics.costmap.model import ScalingRow
from cloudoptics.costmap.options.catalogue import load_catalogue
from cloudoptics.costmap.profile.features import Features
from cloudoptics.costmap.report.copy import REASON_TEXT

CAT = load_catalogue()
EC2 = CAT.options["ec2_on_demand"]
LAMBDA = CAT.options["lambda_event"]
CTX = {"$instance_type": "t3.large", "$operating_system": "Linux"}
D = Decimal


def line(usage: str, qty: str, listed: str | None, node: str = "n1") -> PricedLine:
    return PricedLine(
        node, usage, D(qty), None if listed is None else D(listed), listed is not None
    )


def test_constants() -> None:
    assert (D("0.01"), D("0.05"), D("0.80")) == (MAPPING_TOLERANCE, EPS_MAX, COVERAGE_MIN)
    assert bare_usage_type("USE1-BoxUsage:t3.large") == "boxusage:t3.large"
    assert bare_usage_type("EUW2-EBS:VolumeUsage.gp3") == "ebs:volumeusage.gp3"
    assert bare_usage_type("DataTransfer-Regional-Bytes") == "datatransfer-regional-bytes"
    assert bare_usage_type("CW:GMD-Metrics") == "cw:gmd-metrics"


def test_price_check_within_one_percent() -> None:
    rates = card(*ec2_rows())
    lines = [
        line("USE1-BoxUsage:t3.large", "720", "59.904"),  # 720 x 0.0832
        line("USE1-EBS:VolumeUsage.gp3", "40", "3.2"),  # 40 x 0.08
        line("USE1-DataTransfer-Regional-Bytes", "10", "0.1"),  # no EC2 term: not the option's
    ]
    got = price_check(lines, EC2, "us-east-1", rates, variant="on_demand", context=CTX)
    assert got.ok is True and got.diff_share == D(0) and got.lines == 2
    assert got.billed_by_driver == {"instance_hours": D("59.904"), "ebs_gb_months": D("3.2")}
    # 0.9% off still passes.
    near = [line("BoxUsage:t3.large", "720", "60.44")]
    assert price_check(near, EC2, "us-east-1", rates, variant="on_demand", context=CTX).ok


def test_price_check_mismatch_stops_workload() -> None:
    rates = card(*ec2_rows())
    lines = [line("USE1-BoxUsage:t3.large", "720", "70")]
    got = price_check(lines, EC2, "us-east-1", rates, variant="on_demand", context=CTX)
    assert got.ok is False and got.reason == "price_mapping"
    present, demand = asg_present()
    wg = judge_workload("w-1", present, lines, EC2, CALIB, demand, "us-east-1", rates)
    assert wg.status == "price_mismatch" and wg.simulated_list_usd is None
    assert wg.detail == "our price mapping didn't match your bill"


def test_missing_list_cost_is_not_judged_not_mismatch() -> None:
    rates = card(*ec2_rows())
    # December rows loaded before PR 2: no list cost on some of the summed rows.
    lines = [
        line("USE1-BoxUsage:t3.large", "720", "59.904"),
        PricedLine("n1", "USE1-EBS:VolumeUsage.gp3", D(40), None, False),
    ]
    got = price_check(lines, EC2, "us-east-1", rates, variant="on_demand", context=CTX)
    assert (got.ok, got.reason) == (None, "list_cost_missing")
    present, demand = asg_present()
    wg = judge_workload("w-1", present, lines, EC2, CALIB, demand, "us-east-1", rates)
    assert (wg.status, wg.reason_key) == ("not_judged", "list_cost_missing")
    assert gate(None, [wg]) == GateResult("not_judged", None, D(0), "list_cost_missing")


def test_price_check_tiered_sku_uses_highest_tier_rate() -> None:
    free_then_paid = {"group": "AWS-Lambda-Requests", "usagetype": "Request"}
    rates = card(
        row("AWSLambda", "SKU-REQ", "0", free_then_paid, unit="Requests", end="1000000"),
        row("AWSLambda", "SKU-REQ", "0.0000002", free_then_paid, unit="Requests", begin="1000000"),
    )
    lines = [line("USE1-Request", "5000000", "1.0")]  # list: 5M x the paid (highest) tier
    got = price_check(lines, LAMBDA, "us-east-1", rates, variant="x86_64")
    assert got.ok is True  # never the free tier (that would read 0 against 1.0)
    # Tiers whose highest price and last tier differ: not judged until O5, never a mismatch.
    rates2 = card(*lambda_rows(tiered=True))
    gbs = [line("Lambda-GB-Second", "1000", "0.0166667")]
    got2 = price_check(gbs, LAMBDA, "us-east-1", rates2, variant="x86_64")
    assert (got2.ok, got2.reason) == (None, "tiered")


def test_gate_pass_and_fail_at_five_percent() -> None:
    def wg(sim: str) -> WorkloadGate:
        return WorkloadGate("w", D(sim), D(100), "modeled", None)

    passed = gate(D(100), [wg("104.99")])
    assert passed == GateResult("pass", D("0.049900"), D("1.000000"), None)
    assert gate(D(100), [wg("95.01")]).status == "pass"
    failed = gate(D(100), [wg("105.01")])
    assert (failed.status, failed.eps, failed.reason_key) == ("fail", D("0.050100"), "eps")
    assert gate(D(100), [wg("94.99")]).status == "fail"


def test_gate_not_judged_below_coverage() -> None:
    """X18 (#172 review I2): coverage is the gated drivers' billed list cost (what ε compares)
    over the application's billed list cost, not the modeled workloads' whole cost."""
    modeled = WorkloadGate("a", D(79), D(79), "modeled", None)
    other = WorkloadGate("b", None, None, "couldnt_check", "not_modelled")
    got = gate(D(100), [modeled, other])
    assert got == GateResult("not_judged", None, D("0.790000"), "coverage")
    assert (
        gate(
            D(100), [replace(modeled, simulated_list_usd=D(80), billed_list_usd=D(80)), other]
        ).status
        == "pass"
    )
    assert gate(D(100), []).reason_key == "nothing_modelled"


def test_gate_couldnt_check_without_scaling_settings() -> None:
    rows = [ScalingRow("aws:111122223333:us-east-1:asg:web", "asg", {}, "template_too_old")]
    present = present_config(
        workload(), rows, "template_too_old", static(), Features(), Answers(), CAT
    )
    assert present == CouldntCheck("scaling_settings", "update Cloudoptics access to 2.3.0")
    lines = [line("USE1-BoxUsage:t3.large", "720", "59.904")]
    wg = judge_workload("w-1", present, lines, EC2, CALIB, [0.0] * 24, "us-east-1", card())
    assert (wg.status, wg.reason_key) == ("couldnt_check", "scaling_settings")
    assert wg.detail == "update Cloudoptics access to 2.3.0"
    result = gate(D(100), [wg])
    assert result == GateResult("not_judged", None, D(0), "nothing_modelled")


def test_lambda_present_gate_excludes_gb_seconds() -> None:
    rates = card(*lambda_rows())
    fn = workload("lambda_fn", "aws:111122223333:us-east-1:lambda:fn")
    present = present_config(
        fn,
        [],
        "not_called",
        static(),
        Features(latency_avg_s=0.1),
        Answers(),
        CAT,
        lambda_mem_gb=0.5,
    )
    assert isinstance(present, OptionConfig)
    demand = [1000.0] * 720  # 720,000 requests
    lines = [
        line("USE1-Request", "720000", "0.144"),  # 720,000 x 0.0000002
        # GB-s billed far from Duration x memory: not gated (circular, §4.2).
        line("USE1-Lambda-GB-Second", "900000", "15.00003"),
    ]
    wg = judge_workload("w-fn", present, lines, LAMBDA, None, demand, "us-east-1", rates)
    assert wg.status == "modeled"
    assert (wg.simulated_list_usd, wg.billed_list_usd) == (D("0.144000"), D("0.144000"))
    assert gate(D("0.144"), [wg]).status == "pass"
    # X18 (#172 review I2): the application's bill is mostly GB-seconds, which the gate does
    # not compare, so a Lambda-only application is not judged on coverage, never a pass by
    # construction.
    lambda_only = gate(D("15.14403"), [wg])
    assert (lambda_only.status, lambda_only.reason_key) == ("not_judged", "coverage")
    assert lambda_only.coverage == D("0.009509")


def test_gate_uses_configured_not_observed_capacity() -> None:
    """The bill shows 4 instances all month (what was observed in service); the configured
    target tracking at 50% needs fewer, so ε is not 0 and the gate fails (S43)."""
    rates = card(*ec2_rows())
    present, _ = asg_present()
    demand = [7200.0] * 720  # need 360 + 0.2 x 7200 = 1800 vCPU-s: 1 unit an hour
    observed = D(4 * 720)
    lines = [line("USE1-BoxUsage:t3.large", str(observed), str(observed * D("0.0832")))]
    wg = judge_workload("w-1", present, lines, EC2, CALIB, demand, "us-east-1", rates)
    assert wg.status == "modeled"
    assert wg.simulated_list_usd == D("59.904000")  # 720 instance-hours at 0.0832
    assert wg.billed_list_usd == D("239.616000")
    result = gate(D("239.616"), [wg])
    assert result.status == "fail" and result.eps == D("-0.750000")
    # Fixed at 4 (the configured desired capacity) matches the bill: ε = 0.
    fixed = replace(present, rule=ScalingRule("fixed", None, 4), min_units=4, floor_how=(4,) * 168)
    same = judge_workload("w-1", fixed, lines, EC2, None, demand, "us-east-1", rates)
    assert gate(D("239.616"), [same]) == GateResult("pass", D(0), D("1.000000"), None)


def test_judge_needs_calibration_and_price() -> None:
    present, demand = asg_present()
    lines = [line("USE1-BoxUsage:t3.large", "720", "59.904")]
    rates = card(*ec2_rows())
    wg = judge_workload("w-1", present, lines, EC2, None, demand, "us-east-1", rates)
    assert (wg.status, wg.reason_key) == ("couldnt_check", "calibration")
    stale = card()  # no EC2 rows: nothing names the line
    nothing = judge_workload("w-1", present, lines, EC2, CALIB, demand, "us-east-1", stale)
    assert (nothing.status, nothing.reason_key) == ("not_judged", "no_priced_lines")
    none = judge_workload("w-1", present, lines, None, CALIB, demand, "us-east-1", rates)
    assert (none.status, none.reason_key) == ("couldnt_check", "not_modelled")
    windows = {**EC2_T3_LARGE, "operatingSystem": "Windows", "usagetype": "BoxUsage:t3.large"}
    both = card(*ec2_rows(), row("AmazonEC2", "SKU-WIN", "0.1108", windows))
    ambiguous = price_check(
        lines, EC2, "us-east-1", both, variant="on_demand", context={"$instance_type": "t3.large"}
    )
    assert (ambiguous.ok, ambiguous.reason) == (None, "many_skus")


FARGATE = CAT.options["ecs_fargate"]


def ecs_line(usage: str, qty: str, rate: str) -> PricedLine:
    return PricedLine("n1", usage, D(qty), D(qty) * D(rate), True, "AmazonECS")


def test_gate_not_judged_when_a_gated_driver_has_no_bill_lines() -> None:
    """#172 review I1: two Fargate tasks of 0.5 vCPU and 1 GB for 3 hours. The bill holds the
    vCPU-hours but no GB-hours line, so the memory the simulator prices has nothing to be
    compared with: not judged, never a false fail."""
    rates = card(
        row("AmazonECS", "SKU-FV", "0.04048", FARGATE_VCPU),
        row("AmazonECS", "SKU-FG", "0.004445", FARGATE_GB),
    )
    task = OptionConfig(
        option_id="ecs_fargate",
        variant="x86_64",
        unit=UnitSize(0.5, 1.0, "task"),
        floor_how=(1,) * 168,
        ceiling=4,
        rule=ScalingRule("fixed", None, 2),
        min_units=1,
        mem_gb=None,
        provisioned_concurrency=0,
        front_door="none",
    )
    vcpu = ecs_line("USE1-Fargate-vCPU-Hours:perCPU", "3", "0.04048")
    only_vcpu = judge_workload("w-1", task, [vcpu], FARGATE, None, [5.0] * 3, "us-east-1", rates)
    assert (only_vcpu.status, only_vcpu.reason_key) == ("not_judged", "unmapped_driver")
    gb = ecs_line("USE1-Fargate-GB-Hours", "6", "0.004445")
    both = judge_workload("w-1", task, [vcpu, gb], FARGATE, None, [5.0] * 3, "us-east-1", rates)
    assert both.status == "modeled" and both.simulated_list_usd == both.billed_list_usd


def test_price_check_matches_each_architectures_own_fargate_rows() -> None:
    """Review 22 Dec 2026: Arm Fargate rows carry cpuArchitecture "ARM" and an "-ARM-" usage
    type, x86 rows neither. With all four real rows cached, each architecture's bill lines name
    exactly one SKU (before the fix, neither did)."""
    rates = card(
        row("AmazonECS", "SKU-FV", "0.04048", FARGATE_VCPU),
        row("AmazonECS", "SKU-FG", "0.004445", FARGATE_GB),
        row("AmazonECS", "SKU-AV", "0.03238", FARGATE_ARM_VCPU),
        row("AmazonECS", "SKU-AG", "0.00356", FARGATE_ARM_GB),
    )
    x86 = [
        ecs_line("USE1-Fargate-vCPU-Hours:perCPU", "3", "0.04048"),
        ecs_line("USE1-Fargate-GB-Hours", "6", "0.004445"),
    ]
    arm = [
        ecs_line("USE1-Fargate-ARM-vCPU-Hours:perCPU", "3", "0.03238"),
        ecs_line("USE1-Fargate-ARM-GB-Hours", "6", "0.00356"),
    ]
    assert price_check(x86, FARGATE, "us-east-1", rates, variant="x86_64").ok is True
    assert price_check(arm, FARGATE, "us-east-1", rates, variant="arm64").ok is True
    # An Arm line is not an x86 term's line.
    wrong = price_check(arm, FARGATE, "us-east-1", rates, variant="x86_64")
    assert wrong.ok is not True


def test_bare_usage_type_strips_the_eu_west_1_prefix() -> None:
    """eu-west-1 usage types start "EU-" (no digit): the line still names its term."""
    eu = {**FARGATE_VCPU, "usagetype": "EU-Fargate-vCPU-Hours:perCPU", "regionCode": "eu-west-1"}
    rates = card(row("AmazonECS", "SKU-EU", "0.04048", eu, region="eu-west-1"))
    lines = [ecs_line("EU-Fargate-vCPU-Hours:perCPU", "3", "0.04048")]
    got = price_check(lines, FARGATE, "eu-west-1", rates, variant="x86_64")
    assert got.ok is True


def test_spot_lines_of_a_mixed_asg_are_not_judged() -> None:
    """#172 review I1: a mixed-instances group bills part of its hours as Spot. No term of the
    On-Demand present names ``SpotUsage``, so those hours would be left out of the bill while the
    simulator prices every hour On-Demand: not judged (``unmatched_lines``). Data transfer on the
    same service is not the option's and does not count."""
    present, demand = asg_present()
    rates = card(*ec2_rows())

    def ec2(usage: str, qty: str, listed: str) -> PricedLine:
        return PricedLine("n1", usage, D(qty), D(listed), True, "AmazonEC2")

    box = ec2("USE1-BoxUsage:t3.large", "88", str(88 * D("0.0832")))
    transfer = ec2("USE1-DataTransfer-Regional-Bytes", "100", "1")
    # #172 review round 2 I-1: a real group's root volumes are gp2, and gp3 bills IOPS and
    # throughput above the baseline; none of them is an instance-hour family, so none counts.
    gp2 = ec2("USE1-EBS:VolumeUsage.gp2", "20", "2")
    iops = ec2("USE1-EBS:VolumeP-IOPS.gp3", "1000", "5")
    throughput = ec2("USE1-EBS:VolumeP-Throughput.gp3", "100", "4")
    clean = judge_workload(
        "w-1",
        present,
        [box, transfer, gp2, iops, throughput],
        EC2,
        CALIB,
        demand,
        "us-east-1",
        rates,
    )
    assert clean.status == "modeled"
    spot = ec2("USE1-SpotUsage:t3.large", "40", str(40 * D("0.0832")))
    mixed = judge_workload("w-1", present, [box, spot], EC2, CALIB, demand, "us-east-1", rates)
    assert (mixed.status, mixed.reason_key) == ("not_judged", "unmatched_lines")


def test_unmatched_lines_stop_the_workload_just_over_one_percent() -> None:
    """#172 review round 2 I-1: unmatched lines of a gated driver's family at exactly 1% of the
    gated list cost leave the workload judged; a cent's millionth more does not."""
    present, demand = asg_present()
    rates = card(*ec2_rows())
    box = PricedLine("n1", "USE1-BoxUsage:t3.large", D(88), 88 * D("0.0832"), True, "AmazonEC2")
    at = box.list_cost_usd * D("0.01")  # type: ignore[operator]

    def with_spot(listed: Decimal) -> WorkloadGate:
        spot = PricedLine("n1", "USE1-SpotUsage:t3.large", D(1), listed, True, "AmazonEC2")
        # The root volume is no instance-hour family: it never adds to the 1%.
        gp2 = PricedLine("n1", "USE1-EBS:VolumeUsage.gp2", D(20), D(2), True, "AmazonEC2")
        lines = [box, spot, gp2]
        return judge_workload("w-1", present, lines, EC2, CALIB, demand, "us-east-1", rates)

    assert with_spot(at).status == "modeled"
    over = with_spot(at + D("0.000001"))
    assert (over.status, over.reason_key) == ("not_judged", "unmatched_lines")
    assert over.detail == REASON_TEXT["unmatched_lines"]  # S45: the copy module's words


def test_coverage_over_one_is_inconsistent_not_capped() -> None:
    """#172 review M1: gated lines billed above the application's whole bill mean the two
    sides were read differently; that is not judged, never capped to 100%."""
    over = gate(D(100), [WorkloadGate("a", D(120), D(120), "modeled", None)])
    assert over == GateResult("not_judged", None, D("1.200000"), "coverage_inconsistent")


def test_eps_sums_unrounded_money_then_rounds_once() -> None:
    """#172 review M2 (S44): each workload's money stays unrounded until ε, which is rounded
    once. Rounded first, two workloads of $0.0000006 simulated against $0.000001 billed would
    each read $0.000001 and give ε = 0; the true ε is -40%."""
    rates = card(*lambda_rows())
    fn = workload("lambda_fn", "aws:111122223333:us-east-1:lambda:fn")
    present = present_config(
        fn,
        [],
        "not_called",
        static(),
        Features(latency_avg_s=0.1),
        Answers(),
        CAT,
        lambda_mem_gb=0.5,
    )
    assert isinstance(present, OptionConfig)
    lines = [line("USE1-Request", "3", "0.0000006")]
    wg = judge_workload("w-fn", present, lines, LAMBDA, None, [3.0], "us-east-1", rates)
    assert wg.status == "modeled" and wg.simulated_list_usd == D("0.0000006")
    two = [replace(wg, workload_id=w, billed_list_usd=D("0.000001")) for w in ("a", "b")]
    got = gate(D("0.000002"), two)
    assert (got.status, got.eps) == ("fail", D("-0.400000"))


def test_windows_fargate_present_is_never_judged_at_linux_rates() -> None:
    """#181 review B1: a Windows Fargate present can't be priced (its own rows and OS licence
    aren't modelled): couldn't check, never a gate verdict from Linux rates."""
    rates = card(
        row("AmazonECS", "SKU-FV", "0.04048", FARGATE_VCPU),
        row("AmazonECS", "SKU-FG", "0.004445", FARGATE_GB),
    )
    task = OptionConfig(
        option_id="ecs_fargate",
        variant="x86_64",
        unit=UnitSize(0.5, 1.0, "task"),
        floor_how=(1,) * 168,
        ceiling=4,
        rule=ScalingRule("fixed", None, 2),
        min_units=1,
        mem_gb=None,
        provisioned_concurrency=0,
        front_door="none",
        platform="windows",
    )
    lines = [
        ecs_line("USE1-Fargate-vCPU-Hours:perCPU", "3", "0.04048"),
        ecs_line("USE1-Fargate-GB-Hours", "6", "0.004445"),
    ]
    got = judge_workload("w-1", task, lines, FARGATE, None, [5.0] * 3, "us-east-1", rates)
    assert (got.status, got.reason_key) == ("couldnt_check", "couldnt_price")
    linux = replace(task, platform="linux")
    ok = judge_workload("w-1", linux, lines, FARGATE, None, [5.0] * 3, "us-east-1", rates)
    assert ok.status == "modeled"


@pytest.mark.parametrize("variant", [None, "graviton"])
def test_price_check_fails_closed_without_a_known_variant(variant: str | None) -> None:
    """#181 review M1: a term with per-variant filters and no known variant names no product
    (as the rate card's ``concrete``): not judged, never a match on the common filters only."""
    rates = card(
        row("AmazonECS", "SKU-FV", "0.04048", FARGATE_VCPU),
        row("AmazonECS", "SKU-AV", "0.03238", FARGATE_ARM_VCPU),
    )
    lines = [ecs_line("USE1-Fargate-vCPU-Hours:perCPU", "3", "0.04048")]
    got = price_check(lines, FARGATE, "us-east-1", rates, variant=variant)
    assert (got.ok, got.reason) == (None, "no_sku")
