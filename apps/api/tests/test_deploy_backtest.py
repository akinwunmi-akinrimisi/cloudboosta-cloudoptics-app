"""Judge (b), the back-test, through the job's own code (#180 review I2, I5, M4).

``harness`` builds a real decision context through ``work_out``: an Auto Scaling group of
t3.large behind an ALB, CPU target tracking at 50%. Its stored series cover the 12 whole months
before the run, and its bill lines are given per month, so ``deploy_jobs._backtest_compute``
runs exactly as in the job (the database reads are ``_backtest_read``'s, tested in
``test_deploy_judge_job``).
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from deploy_helpers import card, ec2_rows, workload

from cloudoptics.costmap import deploy_jobs
from cloudoptics.costmap.deploy.gate import PricedLine
from cloudoptics.costmap.deploy.types import DeployContext
from cloudoptics.costmap.deploy_jobs import _BacktestInput, _Read, work_out
from cloudoptics.costmap.model import MapNodeRecord, ScalingRow
from cloudoptics.costmap.moves.catalogue import load_moves
from cloudoptics.costmap.options.catalogue import load_catalogue
from cloudoptics.costmap.profile.series import Series

D = Decimal
ACCT, REGION = "111122223333", "us-east-1"
ASG = f"aws:{ACCT}:{REGION}:asg:web"
INST = f"aws:{ACCT}:{REGION}:i-1"
RATE = D("0.0832")  # t3.large in deploy_helpers.ec2_rows
BOX = "USE1-BoxUsage:t3.large"
NOW = datetime(2027, 1, 1, 6, tzinfo=UTC)
#: The keys the profile plan stores for the group (account|Region|namespace|metric|dims|stat).
REQUESTS = (
    f"{ACCT}|{REGION}|AWS/ApplicationELB|RequestCount|"
    "LoadBalancer=app/web/1;TargetGroup=targetgroup/web/1|Sum"
)
CPU = f"{ACCT}|{REGION}|AWS/EC2|CPUUtilization|AutoScalingGroupName=web|Average"
UNITS = f"{ACCT}|{REGION}|AWS/AutoScaling|GroupInServiceInstances|AutoScalingGroupName=web|Average"
A_S = 360.0  # vCPU-seconds an hour at no traffic
DAY = 24


def context() -> DeployContext:
    w = workload(primary=ASG, nodes=(ASG, INST))
    nodes = {
        INST: MapNodeRecord(
            INST, "ec2_instance", "i-1", ACCT, REGION, attrs={"InstanceType": "t3.large"}
        )
    }
    group = {
        "MinSize": 1,
        "MaxSize": 20,
        "DesiredCapacity": 2,
        "Instances": [{"InstanceId": "i-1", "InstanceType": "t3.large"}],
    }
    tracking = {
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
    begin = datetime(2026, 11, 1, tzinfo=UTC)
    qty = D(96)
    read = _Read(
        connection_id=uuid.uuid4(),
        snapshot_id=uuid.uuid4(),
        period=(begin.date(), (begin + timedelta(days=1)).date()),
        workloads=[w],
        app_list=qty * RATE,
        profiles={},
        nodes=nodes,
        scaling=[
            ScalingRow(ASG, "asg", group, "ok"),
            ScalingRow(ASG, "asg_policies", tracking, "ok"),
        ],
        answer=None,
        held=(),
        lines={w.workload_id: [PricedLine(INST, BOX, qty, qty * RATE, True, "AmazonEC2")]},
        series={w.workload_id: Series(begin, 3600, (36000.0,) * 48)},
        regions=[REGION],
    )
    [ctx] = work_out(read, card(*ec2_rows()), load_catalogue(), load_moves()).contexts
    assert deploy_jobs.needs_calibration(ctx.present)  # type: ignore[arg-type]
    return ctx


@dataclass
class Year:
    """A seeded year: hourly requests, CPU and units, and the cost of b per month."""

    start: datetime
    months: tuple[int, ...]
    requests: list[float]
    cpu: list[float]
    units: list[float]

    def stored(self) -> dict[Any, Series]:
        return {
            (REQUESTS, 3600): Series(self.start, 3600, tuple(self.requests)),
            (CPU, 3600): Series(self.start, 3600, tuple(self.cpu)),
            (UNITS, 3600): Series(self.start, 3600, tuple(self.units)),
        }

    def hours(self, m: int) -> int:
        return self.months[m - 1]

    def days(self, m: int) -> int:
        return self.months[m - 1] // 24


def year(
    b_of: Callable[[int], float] = lambda m: 0.2,
    r_of: Callable[[int, int], float] = lambda m, h: 34000.0 if h % 2 else 40000.0,
    noise: float = 0.0,
) -> Year:
    """CPU that follows ``a + b x requests`` exactly (plus a small alternating ``noise`` in
    percentage points, so the slope has a standard error)."""
    start, months = deploy_jobs.year_months(NOW)
    requests: list[float] = []
    cpu: list[float] = []
    units: list[float] = []
    for m, hours in enumerate(months, start=1):
        for h in range(hours):
            r, u = r_of(m, h), 3.0
            requests.append(r)
            units.append(u)
            # With the request swing, its sign flipping day by day: the slope stays b, and its
            # Newey-West standard error (over daily sums) is not zero.
            wobble = noise if (h % 2) == (h // DAY) % 2 else -noise
            cpu.append((A_S + b_of(m) * r) / (u * 2 * 3600) * 100 + wobble)
    return Year(start, months, requests, cpu, units)


def lines_of(y: Year, qty: Callable[[int], Decimal]) -> dict[int, list[PricedLine]]:
    return {
        m: [PricedLine(INST, BOX, qty(m), qty(m) * RATE, True, "AmazonEC2")] for m in range(7, 13)
    }


def inputs(
    y: Year,
    qty: Callable[[int], Decimal] = lambda m: D(4 * 744),
    days: Callable[[int], int] | None = None,
    lines: dict[int, list[PricedLine]] | None = None,
) -> _BacktestInput:
    """``days(m)``: the days of month ``m`` the instance was billed (default: all of them)."""
    got = lines if lines is not None else lines_of(y, qty)
    billed_days = {m: {INST: (days or y.days)(m)} for m in range(7, 13)}
    return _BacktestInput(context(), y.stored(), got, billed_days, (INST,))


def compute(inp: _BacktestInput, y: Year) -> dict[str, Any]:
    return deploy_jobs._backtest_compute(inp, y.start, y.months)


# --- I2: the billed side --------------------------------------------------------------------


def test_backtest_month_without_the_snapshots_resources_is_not_comparable() -> None:
    """The bill lines are mapped through today's snapshot. An instance billed on only part of a
    month was replaced or added that month: the snapshot can't account for that month's lines,
    so the month is not compared (never a bogus error), with its own reason."""
    y = year()
    full = compute(inputs(y), y)
    assert full["status"] == "reported" and full["months_billed"] == 3
    # The instance arrived on the 20th of month 11: month 11 is left out, 10 and 12 compared.
    got = compute(inputs(y, days=lambda m: 11 if m == 11 else y.days(m)), y)
    assert got["status"] == "reported"
    assert got["months_billed"] == 2
    assert got["months"] == {"10": "compared", "11": "not_comparable", "12": "compared"}
    # Replaced in month 12: nothing before it is comparable.
    got = compute(inputs(y, days=lambda m: 3 if m == 12 else 0), y)
    assert got["status"] == "not_comparable"
    assert got["months_billed"] == 0 and got["present_error"] is None
    assert set(got["months"].values()) == {"not_comparable"}


def test_backtest_not_billed_is_reachable() -> None:
    """No bill line for the gated drivers in months 10-12 (an instance never charged for
    compute): not billed, not "couldn't price"."""
    y = year()
    eb_only = {
        m: [PricedLine(INST, "USE1-EBS:VolumeUsage.gp3", D(100), D(8), True, "AmazonEC2")]
        for m in range(7, 13)
    }
    got = compute(inputs(y, lines=eb_only), y)
    assert got["status"] == "not_billed"
    assert got["months"] == {"10": "not_billed", "11": "not_billed", "12": "not_billed"}


def test_backtest_price_mismatch_is_couldnt_price() -> None:
    y = year()
    wrong = {
        m: [PricedLine(INST, BOX, D(100), D(100) * RATE * D(2), True, "AmazonEC2")]
        for m in range(7, 13)
    }
    got = compute(inputs(y, lines=wrong), y)
    # #180 review I4: the failing month and its reason are kept, for the fix text.
    assert (got["status"], got["month"], got["reason_key"]) == (
        "couldnt_price",
        10,
        "price_mapping",
    )


# --- M4: the P10-P90 band -------------------------------------------------------------------


def test_backtest_band_from_the_calibrations_standard_error() -> None:
    """With a calibration that has a standard error the band has width and coverage is reported;
    an exact fit (se 0) is a zero-width band: no coverage."""
    y = year(noise=2.0)
    got = compute(inputs(y), y)
    assert got["status"] == "reported" and got["band_coverage"] is not None
    assert got["months_banded"] == 3
    exact = year()
    got = compute(inputs(exact), exact)
    assert got["status"] == "reported"
    assert (got["band_coverage"], got["months_banded"], got["months_in_band"]) == (None, 0, 0)


def test_backtest_band_edge_that_fails_keeps_the_month(monkeypatch: Any) -> None:
    """Only the middle (P50) must price; a band edge that can't be modelled leaves the month
    without a band, counted in the error and not in the coverage."""
    y = year(noise=2.0)
    real = deploy_jobs.judge_workload
    mids: set[float] = set()

    def edges_fail(*args: Any, **kw: Any) -> Any:
        got = real(*args, **kw)
        calib = args[4]
        if calib is not None and mids and calib.b not in mids:
            return replace(got, status="couldnt_check", simulated_list_usd=None)
        return got

    real_for = deploy_jobs.calibration_for

    def remember(*args: Any, **kw: Any) -> Any:
        got = real_for(*args, **kw)
        mids.add(got.b)
        return got

    monkeypatch.setattr(deploy_jobs, "calibration_for", remember)
    monkeypatch.setattr(deploy_jobs, "judge_workload", edges_fail)
    got = compute(inputs(y), y)
    assert got["status"] == "reported" and got["months_billed"] == 3
    assert got["present_error"] is not None
    assert (got["band_coverage"], got["months_banded"]) == (None, 0)
