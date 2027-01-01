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
from datetime import UTC, date, datetime, timedelta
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
from cloudoptics.costmap.profile.features import Known
from cloudoptics.costmap.profile.series import Series
from cloudoptics.costmap.report.copy import BACKTEST_REASON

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
#: Round 4 N4: the group's instances in any state, each hour's Maximum (and those in Standby).
GROUP = f"{ACCT}|{REGION}|AWS/AutoScaling|{{}}|AutoScalingGroupName=web|{{}}"
TOTAL = GROUP.format("GroupTotalInstances", "Maximum")
STANDBY = GROUP.format("GroupStandbyInstances", "Maximum")
WARM = GROUP.format("GroupAndWarmPoolTotalCapacity", "Maximum")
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
    units: list[float | None]

    def stored(self) -> dict[Any, Series]:
        return {
            (REQUESTS, 3600): Series(self.start, 3600, tuple(self.requests)),
            (CPU, 3600): Series(self.start, 3600, tuple(self.cpu)),
            (UNITS, 3600): Series(self.start, 3600, tuple(self.units)),
            (TOTAL, 3600): Series(self.start, 3600, tuple(self.units)),
            (STANDBY, 3600): Series(self.start, 3600, (0.0,) * len(self.units)),
            # Read for every hour, no point: no warm pool (follow-up C).
            (WARM, 3600): Series(self.start, 3600, (None,) * len(self.units)),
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
    units: list[float | None] = []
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


#: The group's three instances (``year`` seeds 3 in service): the nodes the snapshot maps the
#: bill to. The lines are all on the first; only their sum is priced.
INSTANCES = {INST: "ec2_instance", f"{INST}2": "ec2_instance", f"{INST}3": "ec2_instance"}


def inputs(
    y: Year,
    qty: Callable[[int], Decimal] = lambda m: D(4 * 744),
    lines: dict[int, list[PricedLine]] | None = None,
    mapped: dict[str, str] | None = None,
    unmapped: dict[int, frozenset[str]] | None = None,
    first: dict[str, date | None] | None = None,
    through: date | None = None,
    map_through: date | None = None,
    stored: dict[Any, Series] | None = None,
    weighted: bool | None = False,
    warm_pool: bool | None = False,
    counts_skipped: frozenset[date] = frozenset(),
    no_arn: frozenset[str] = frozenset(),
    unmapped_billed: dict[int, frozenset[str]] | None = None,
    known: Known | None = None,
) -> _BacktestInput:
    """``mapped``: the nodes the snapshot maps bill lines to, with their kinds. ``first``: an
    instance's first billed day of the year (default: the year's first day, so it was running
    before every month compared)."""
    got = lines if lines is not None else lines_of(y, qty)
    kinds = INSTANCES if mapped is None else mapped
    since = {n: y.start.date() for n, k in kinds.items() if k == "ec2_instance"}
    return _BacktestInput(
        context(),
        y.stored() if stored is None else stored,
        got,
        mapped=kinds,
        unmapped=unmapped or {},
        first_billed={**since, **(first or {})},
        complete_through=through or (NOW - timedelta(days=1)).date(),
        map_through=map_through or (NOW - timedelta(days=1)).date(),
        weighted=weighted,
        warm_pool=warm_pool,
        counts_skipped=counts_skipped,
        no_arn=no_arn,
        unmapped_billed=unmapped_billed or {},
        known=known or Known(),
    )


def compute(inp: _BacktestInput, y: Year) -> dict[str, Any]:
    return deploy_jobs._backtest_compute(inp, y.start, y.months)


# --- YEAR-DEMAND: the hours before the front door existed are unknown, never zero traffic ----

#: A second target group behind the same load balancer (#261 review N10). Its key sorts before
#: the older one's, so "the first part's first point" is not the older one's by luck (#274
#: review round 1 N2).
NEW_TG = REQUESTS.replace("targetgroup/web/1", "targetgroup/a-new/2")
#: The series that show the door exists, as the profile plan stores them (``plan._alb``): the
#: load balancer's ``ConsumedLCUs`` ("Always reported") and the target group's
#: ``HealthyHostCount`` ("Reported if there are registered targets"; ALB CloudWatch metrics,
#: read 1 Jan 2027).
LCUS = f"{ACCT}|{REGION}|AWS/ApplicationELB|ConsumedLCUs|LoadBalancer=app/web/1|Sum"
HEALTHY = (
    f"{ACCT}|{REGION}|AWS/ApplicationELB|HealthyHostCount|"
    "LoadBalancer=app/web/1;TargetGroup=targetgroup/web/1|Average"
)
LB_REQUESTS = f"{ACCT}|{REGION}|AWS/ApplicationELB|RequestCount|LoadBalancer=app/web/1|Sum"


#: The map shows the load balancer forwards every request to this one target group
#: (``plan.sole_groups``: its listeners' default actions and rules, read in full).
WEB_ONLY = Known(sole={"app/web/1": "targetgroup/web/1"})


def born_at(y: Year, hour: int, key: str = REQUESTS) -> dict[Any, Series]:
    """The year's stored series, with the front door ``key`` first reported at ``hour``.

    CloudWatch has no point for a load balancer before it existed, and the profile job stores
    what ``cw_reader.read_call`` returns: the read's whole grid from its start, ``None`` where
    there is no point. So the stored series still starts at the year's start (no collector
    stores a creation time, ``profile/plan.py``); it only has no point before ``hour``."""
    out = y.stored()
    values = tuple(None if h < hour else v for h, v in enumerate(y.requests))
    out[(key, 3600)] = Series(y.start, 3600, values)
    return out


def test_backtest_door_newer_than_the_year_is_not_enough_history() -> None:
    """A load balancer whose first CloudWatch point is 5 months into the back-test year, in
    front of instances with CPU all year (an ALB added or replaced by IaC: a new metric key).
    Its first 5 months are unknown, not zero traffic, so the back-test says "not enough
    history" instead of calibrating on traffic that never happened."""
    y = year()
    five = sum(y.months[:5])
    stored = born_at(y, five)
    assert deploy_jobs.year_demand(stored, y.start, sum(y.months)) is None
    got = compute(inputs(y, stored=stored), y)
    assert got == {"workload_id": got["workload_id"], "status": "not_enough_history"}
    # The same door with a point from the year's first hour is back-tested.
    assert compute(inputs(y), y)["status"] == "reported"
    # The words say why in this case too: not only "reading started later".
    text, fix = BACKTEST_REASON["not_enough_history"]
    assert "newer" in text and "load balancer" in text
    assert "12 whole months of its traffic" in fix


def test_backtest_door_must_reach_the_years_first_hour_on_a_real_point() -> None:
    """The boundary: a first point on the year's first hour is enough, one an hour later is
    not (the stored series reaching back is not: it starts at the read's start)."""
    y = year()
    hours = sum(y.months)
    got = deploy_jobs.year_demand(born_at(y, 0), y.start, hours)
    assert got is not None and got == y.requests
    assert deploy_jobs.year_demand(born_at(y, 1), y.start, hours) is None
    # A series from before the year whose first point is before the year's start: enough,
    # and the hours before the year are not in it.
    lead = 30 * DAY
    early = Series(
        y.start - timedelta(hours=lead),
        3600,
        (None,) * (lead - 10 * DAY) + (1.0,) * (10 * DAY) + tuple(y.requests),
    )
    got = deploy_jobs.year_demand({**y.stored(), (REQUESTS, 3600): early}, y.start, hours)
    assert got == y.requests


def test_backtest_keeps_genuine_zeros_inside_the_door_series() -> None:
    """An idle night after the door's first point is zero traffic (the load balancer reports
    nothing while no request flows), not unknown: those hours read 0."""
    y = year()
    quiet = range(100, 106)
    values = tuple(None if h in quiet else v for h, v in enumerate(y.requests))
    stored = {**y.stored(), (REQUESTS, 3600): Series(y.start, 3600, values)}
    got = deploy_jobs.year_demand(stored, y.start, sum(y.months))
    assert got is not None and [got[h] for h in quiet] == [0.0] * len(quiet)
    assert got[99] == y.requests[99] and got[106] == y.requests[106]


def test_backtest_older_and_newer_target_group_start_at_the_older() -> None:
    """#261 review N10's shape in the back-test: a target group read all year and one added in
    month 6. The demand reaches the year's start on the older one's points; the newer one adds
    nothing before it existed. The newer one alone would not reach back."""
    y = year()
    six = sum(y.months[:5])
    stored = born_at(y, six, key=NEW_TG)
    got = deploy_jobs.year_demand(stored, y.start, sum(y.months))
    assert got is not None
    assert got[:six] == y.requests[:six]
    assert got[six:] == [2 * v for v in y.requests[six:]]
    alone = {k: v for k, v in stored.items() if k[0] != REQUESTS}
    assert deploy_jobs.year_demand(alone, y.start, sum(y.months)) is None


def test_backtest_door_that_existed_but_was_quiet_at_the_years_start() -> None:
    """#274 review round 1 S2 (probe P3): an account first read on Saturday 31 Jan 2027 at
    14:00, so its hourly read starts Saturday 31 Jan 2026 14:00; a business application served
    on weekdays 09:00-17:00 only, back-tested on 1 Feb 2027 (the year starts Sunday 1 Feb 2026).
    Its first request is Monday 2 Feb 09:00. The series that show the door existed make the 33
    hours before it zero traffic, so the back-test runs; with nothing showing it, those hours
    are unknown and it is not enough history."""
    start, months = deploy_jobs.year_months(datetime(2027, 2, 1, 6, tzinfo=UTC))
    hours = sum(months)
    assert start == datetime(2026, 2, 1, tzinfo=UTC)
    s0 = datetime(2026, 1, 31, 14, tzinfo=UTC)
    n = int((start + timedelta(hours=hours) - s0).total_seconds() // 3600)
    at = [s0 + timedelta(hours=i) for i in range(n)]
    weekdays = tuple(50.0 if t.weekday() < 5 and 9 <= t.hour < 17 else None for t in at)
    lcus, healthy = Series(s0, 3600, (0.01,) * n), Series(s0, 3600, (2.0,) * n)
    tg_door = {(REQUESTS, 3600): Series(s0, 3600, weekdays)}
    assert deploy_jobs.year_demand(tg_door, start, hours) is None
    got = deploy_jobs.year_demand({**tg_door, (HEALTHY, 3600): healthy}, start, hours)
    assert got is not None and len(got) == hours
    assert got[:33] == [0.0] * 33 and got[33] == 50.0
    # The load balancer's LCUs show the load balancer, not this target group, which can be
    # newer than it (a target group replaced under an older load balancer). With nothing from
    # the map, the group's hours before its first point stay unknown, load balancer or not.
    lb_requests = Series(s0, 3600, weekdays)
    tg_lb = {**tg_door, (LCUS, 3600): lcus, (LB_REQUESTS, 3600): lb_requests}
    assert deploy_jobs.year_demand({**tg_door, (LCUS, 3600): lcus}, start, hours) is None
    assert deploy_jobs.year_demand(tg_lb, start, hours) is None
    # DEMAND-TG-SWAP: where the map shows the load balancer forwards only to this group, its
    # own requests are the group's before the group's first point, from where its LCUs show it.
    got = deploy_jobs.year_demand(tg_lb, start, hours, known=WEB_ONLY)
    assert got is not None and got[:33] == [0.0] * 33 and got[33] == 50.0
    # A door read at the load balancer: its own LCUs show it.
    lb_door = {(LB_REQUESTS, 3600): Series(s0, 3600, weekdays), (LCUS, 3600): lcus}
    got = deploy_jobs.year_demand(lb_door, start, hours)
    assert got is not None and got[:33] == [0.0] * 33 and got[33] == 50.0


def test_backtest_target_group_replaced_10_days_ago_under_a_year_old_load_balancer() -> None:
    """DEMAND-TG-SWAP: the group's first point is 10 days before the run, its load balancer's
    requests and LCUs go back the whole year. Where the map shows the load balancer serves
    only this group, the year reads from the load balancer before the group's first request
    and from the group after it; two groups under the load balancer, or a layout the map
    doesn't show in full, stay "not enough history".

    Review round 1 T2: the back-test's model is calibrated as of the end of month 9, and the
    calibration never reads the load balancer standing in (it can hold another app's requests,
    which makes the CPU per request too low). The group has none of its own hours then, so
    month 10 can't be priced for want of the line: its own reason, which clears once four
    weeks of the group's own traffic are stored before the months compared."""
    y = year()
    hours = sum(y.months)
    swap = hours - 10 * DAY
    stored = born_at(y, swap)
    stored[(LB_REQUESTS, 3600)] = Series(y.start, 3600, tuple(y.requests))
    stored[(LCUS, 3600)] = Series(y.start, 3600, (0.5,) * hours)
    got = deploy_jobs.year_demand(stored, y.start, hours, known=WEB_ONLY)
    assert got == y.requests
    tested = compute(inputs(y, stored=stored, known=WEB_ONLY), y)
    assert tested["status"] == "couldnt_price"
    assert (tested["month"], tested["reason_key"]) == (10, "calibration")
    # The same year with the group's own requests all year is back-tested.
    assert compute(inputs(y, known=WEB_ONLY), y)["status"] == "reported"
    # The layout not known (an old snapshot, or listeners and rules not read): unknown.
    assert deploy_jobs.year_demand(stored, y.start, hours) is None
    assert compute(inputs(y, stored=stored), y)["status"] == "not_enough_history"
    # Two target groups under the load balancer: its requests are not this group's.
    two = {**stored, (NEW_TG, 3600): stored[(REQUESTS, 3600)]}
    assert deploy_jobs.year_demand(two, y.start, hours, known=WEB_ONLY) is None


def test_backtest_target_groups_series_show_its_load_balancer() -> None:
    """The resource rule's direction (round 1 mutant R3): a target group's series carry its
    load balancer's dimension too, so they show the load balancer was there; a door read at
    the load balancer, quiet for the year's first 30 hours, reads those hours as zero when its
    target group's healthy hosts were read then. (The other way round, the load balancer's
    series never show a target group: see the test above.)"""
    y = year()
    hours = sum(y.months)
    quiet = tuple(None if h < 30 else v for h, v in enumerate(y.requests))
    stored = {k: v for k, v in y.stored().items() if k[0] != REQUESTS}
    stored[(LB_REQUESTS, 3600)] = Series(y.start, 3600, quiet)
    assert deploy_jobs.year_demand(stored, y.start, hours) is None
    stored[(HEALTHY, 3600)] = Series(y.start, 3600, (3.0,) * hours)
    got = deploy_jobs.year_demand(stored, y.start, hours)
    assert got is not None and got[:30] == [0.0] * 30 and got[30:] == y.requests[30:]


def test_backtest_quiet_door_is_reported_when_its_target_group_was_there() -> None:
    """The same, through the back-test: the door's first request 30 hours into the year, its
    target group's healthy hosts read from the year's first hour."""
    y = year()
    stored = born_at(y, 30)
    assert compute(inputs(y, stored=stored), y)["status"] == "not_enough_history"
    healthy = Series(y.start, 3600, (3.0,) * sum(y.months))
    got = compute(inputs(y, stored={**stored, (HEALTHY, 3600): healthy}), y)
    assert got["status"] == "reported"


def test_backtest_door_with_no_request_all_year() -> None:
    """#274 review round 1 N1 (probe P4): a door with no request in the whole year. Where its
    target group's healthy hosts show it was there, the year is a year of no requests (as on
    main); where nothing shows it, the year is unknown, and the words say so. A workload with
    no demand series at all has no year either (not an error)."""
    y = year()
    hours = sum(y.months)
    idle = {**y.stored(), (REQUESTS, 3600): Series(y.start, 3600, (None,) * hours)}
    assert deploy_jobs.year_demand(idle, y.start, hours) is None
    text, _ = BACKTEST_REASON["not_enough_history"]
    assert "no reading shows" in text
    there = {**idle, (HEALTHY, 3600): Series(y.start, 3600, (3.0,) * hours)}
    assert deploy_jobs.year_demand(there, y.start, hours) == [0.0] * hours
    no_door = {k: v for k, v in y.stored().items() if k[0] != REQUESTS}
    assert deploy_jobs.year_demand(no_door, y.start, hours) is None
    assert compute(inputs(y, stored=no_door), y)["status"] == "not_enough_history"


# --- I2: the billed side --------------------------------------------------------------------


def test_backtest_month_an_instance_arrived_in_is_not_comparable() -> None:
    """#180 re-review 2: replacement, not absence. The lines are mapped through today's
    snapshot; an instance first billed during or after a month was launched or replaced then,
    and the lines of the one before it are invisible: that month and those before it are not
    compared (never a bogus error)."""
    y = year()
    full = compute(inputs(y), y)
    assert full["status"] == "reported" and full["months_billed"] == 3
    # One instance first billed on the 20th of month 11: months 10 and 11 left out, 12 compared.
    bounds = deploy_jobs.month_bounds(y.start, y.months)
    arrived = (bounds[10] + timedelta(days=19)).date()
    got = compute(inputs(y, first={f"{INST}2": arrived}), y)
    assert got["status"] == "reported" and got["months_billed"] == 1
    assert got["months"] == {"10": "not_comparable", "11": "not_comparable", "12": "compared"}
    assert got["month_reasons"] == {"10": "instances_changed", "11": "instances_changed"}
    # Launched on the 1st of month 12: nothing compared.
    got = compute(inputs(y, first={INST: bounds[11].date()}), y)
    assert got["status"] == "not_comparable" and got["reason_key"] == "instances_changed"
    assert got["months_billed"] == 0 and got["present_error"] is None


def test_backtest_stop_start_schedule_stays_comparable() -> None:
    """An office-hours instance (stopped nights and weekends) is billed on only some days of
    each month, but it is the same instance: absence is not replacement, so every month is
    compared."""
    y = year()
    bounds = deploy_jobs.month_bounds(y.start, y.months)
    # The year starts on a Thursday; first billed the next Monday, running ever since.
    monday = (bounds[0] + timedelta(days=4)).date()
    assert monday.weekday() == 0
    got = compute(inputs(y, first={n: monday for n in INSTANCES}), y)
    assert got["months"] == dict.fromkeys(("10", "11", "12"), "compared")
    # #180 round 4 N1: a mapped instance has bill rows in the snapshot's period, so one with
    # no bill from the year's start on was first billed after it: a replacement, not a stop.
    got = compute(inputs(y, first={f"{INST}3": None}), y)
    assert got["months"] == dict.fromkeys(("10", "11", "12"), "not_comparable")
    assert set(got["month_reasons"].values()) == {"instances_changed"}


def test_backtest_scores_only_months_whose_bill_is_complete() -> None:
    """#180 re-review 3: the newest bill day is still filling (``costs.cost_period``). A month
    is compared only when its last day is on or before the last complete day; the others are
    not comparable (``bill_incomplete``) and the error is over the complete months only."""
    y = year()
    bounds = deploy_jobs.month_bounds(y.start, y.months)
    # On the 1st at 06:00 the bill reaches the 30th of month 12 at best.
    got = compute(inputs(y, through=(bounds[12] - timedelta(days=2)).date()), y)
    assert got["months"] == {"10": "compared", "11": "compared", "12": "not_comparable"}
    assert got["month_reasons"] == {"12": "bill_incomplete"}
    assert got["months_billed"] == 2
    # Complete through month 12's last day: all three.
    got = compute(inputs(y, through=(bounds[12] - timedelta(days=1)).date()), y)
    assert got["months_billed"] == 3
    # No complete day known: nothing compared.
    nothing = deploy_jobs._backtest_compute(
        replace(inputs(y), complete_through=None), y.start, y.months
    )
    assert nothing["status"] == "not_comparable"
    # Round 4 N9: no complete bill day at all has its own reason.
    assert nothing["reason_key"] == "no_complete_bill"


def test_backtest_skips_months_newer_than_the_map() -> None:
    """#180 round 4 N2: the lines are read through the report's snapshot, which may be old; a
    replacement after its cost period is invisible to it. A month is compared only when the
    snapshot's cost period ends on or after the month's last day (``map_older`` otherwise)."""
    y = year()
    bounds = deploy_jobs.month_bounds(y.start, y.months)
    got = compute(inputs(y, map_through=(bounds[10] - timedelta(days=1)).date()), y)
    assert got["months"] == {"10": "compared", "11": "not_comparable", "12": "not_comparable"}
    assert got["month_reasons"] == {"11": "map_older", "12": "map_older"}
    got = compute(inputs(y, map_through=(bounds[12] - timedelta(days=1)).date()), y)
    assert got["months_billed"] == 3


def test_backtest_only_compares_resources_whose_bill_ids_are_stable() -> None:
    """#180 re-review 1 (allow-list, ADR-024 §8): an ECS service is billed under task ARNs
    (costjoin rule 4) that change with every deployment and scale-out, and the snapshot maps
    only today's, so months 10-12 of its bill are mostly invisible. Its months are not
    comparable, with the reason, never "not billed" and never a large error."""
    y = year()
    svc = f"aws:{ACCT}:{REGION}:ecs:svc"
    got = compute(inputs(y, mapped={**INSTANCES, svc: "ecs_service"}), y)
    assert got["status"] == "not_comparable"
    assert got["months"] == dict.fromkeys(("10", "11", "12"), "not_comparable")
    assert got["month_reasons"] == dict.fromkeys(("10", "11", "12"), "ecs_tasks")
    assert got["reason_key"] == "ecs_tasks"
    assert got["present_error"] is None
    # A kind nobody has checked the bill's ids for (an RDS instance: blue/green swaps it).
    db = f"aws:{ACCT}:{REGION}:rds:db"
    got = compute(inputs(y, mapped={**INSTANCES, db: "rds_instance"}), y)
    assert (got["status"], got["reason_key"]) == ("not_comparable", "ids_not_checked")
    # EBS volume lines are never gated (gate.py): a volume doesn't stop the comparison.
    vol = f"aws:{ACCT}:{REGION}:vol-1"
    got = compute(inputs(y, mapped={**INSTANCES, vol: "ebs_volume"}), y)
    assert got["status"] == "reported" and got["months_billed"] == 3


def test_backtest_asg_needs_every_in_service_instance_mapped() -> None:
    """An Auto Scaling group's instances come and go; one that scaled in before the snapshot
    is not on it, yet its lines were billed. A month is compared only when the group's stored
    in-service count never passed the instances the snapshot maps."""
    y = year()
    two = {INST: "ec2_instance", f"{INST}2": "ec2_instance"}
    got = compute(inputs(y, mapped=two), y)
    assert got["status"] == "not_comparable"
    assert set(got["month_reasons"].values()) == {"instances_unseen"}
    # No stored in-service count for month 11: it can't be shown, so it isn't compared.
    hole = year()
    lo = sum(hole.months[:10])
    hole.units[lo + 5] = None
    got = compute(inputs(hole), hole)
    assert got["months"] == {"10": "compared", "11": "not_comparable", "12": "compared"}
    assert got["month_reasons"] == {"11": "instances_unseen"}


def test_backtest_asg_counts_instances_in_every_state() -> None:
    """#180 round 4 N4: GroupInServiceInstances leaves out pending, terminating and Standby
    instances, which are billed too. The group's instances are its hourly Maximum of
    GroupTotalInstances (in service, pending, terminating) plus GroupStandbyInstances, or of
    GroupAndWarmPoolTotalCapacity when it has a warm pool; without them the month can't be
    shown and is not compared."""
    y = year()
    bounds = deploy_jobs.month_bounds(y.start, y.months)
    lo = sum(y.months[:10])
    # A fourth instance pending for one hour of month 11 (in service stays at 3).
    stored = y.stored()
    total = list(y.units)
    total[lo + 7] = 4.0
    stored[(TOTAL, 3600)] = Series(y.start, 3600, tuple(total))
    got = compute(inputs(y, stored=stored), y)
    assert got["month_reasons"] == {"11": "instances_unseen"}
    # One in Standby for an hour of month 12.
    stored = y.stored()
    standby = [0.0] * len(y.units)
    standby[sum(y.months[:11]) + 3] = 1.0
    stored[(STANDBY, 3600)] = Series(y.start, 3600, tuple(standby))
    got = compute(inputs(y, stored=stored), y)
    assert got["month_reasons"] == {"12": "instances_unseen"}
    # The Maximum statistic, explicitly: an Average series doesn't stand in for it.
    stored = y.stored()
    del stored[(TOTAL, 3600)]
    stored[(GROUP.format("GroupTotalInstances", "Average"), 3600)] = y.stored()[(TOTAL, 3600)]
    got = compute(inputs(y, stored=stored), y)
    assert set(got["month_reasons"].values()) == {"instances_unseen"}
    # Group metrics not collected: not comparable.
    stored = {k: v for k, v in y.stored().items() if k[0] not in (TOTAL, STANDBY)}
    got = compute(inputs(y, stored=stored), y)
    assert got["status"] == "not_comparable" and got["reason_key"] == "instances_unseen"
    # A warm pool: its combined capacity is the count.
    stored = y.stored()
    stored[(WARM, 3600)] = Series(y.start, 3600, tuple(y.units))
    got = compute(inputs(y, stored=stored), y)
    assert got["months_billed"] == 3
    # Never read (no warm pool series at all): whether there was a pool is unknown.
    stored = {k: v for k, v in y.stored().items() if k[0] != WARM}
    got = compute(inputs(y, stored=stored), y)
    assert got["status"] == "not_comparable" and got["reason_key"] == "instances_unseen"
    assert bounds[12] == datetime(2027, 1, 1, tzinfo=UTC)


def test_backtest_workload_node_billed_but_not_mapped_is_not_comparable() -> None:
    """#180 round 4 N8: an instance of the workload the snapshot maps no bill line to, whose
    own id has lines that month, is billed outside the lines read, while the present model
    prices the whole group (its capacity, not its mapped lines): that month is not compared."""
    y = year()
    extra = f"{INST}4"
    got = compute(inputs(y, unmapped_billed={11: frozenset({extra})}), y)
    assert got["months"] == {"10": "compared", "11": "not_comparable", "12": "compared"}
    assert got["month_reasons"] == {"11": "lines_not_mapped"}


def test_backtest_lambda_without_an_arn_is_not_checked() -> None:
    """#180 round 4 N7: a mapped function the map has no ARN for can't be checked for lines
    under other ids of it: its months are not comparable (``ids_not_checked``), never
    silently compared."""
    y = year()
    fn = f"aws:{ACCT}:{REGION}:lambda:fn"
    got = compute(inputs(y, mapped={**INSTANCES, fn: "lambda"}, no_arn=frozenset({fn})), y)
    assert got["status"] == "not_comparable" and got["reason_key"] == "ids_not_checked"
    arn = f"arn:aws:lambda:{REGION}:{ACCT}:function:fn"
    nodes = {
        fn: MapNodeRecord(fn, "lambda", "fn", ACCT, REGION),
        "g": MapNodeRecord("g", "lambda", arn, ACCT, REGION),
        "h": MapNodeRecord("h", "lambda", "h", ACCT, REGION, arn=f"{arn}:7"),
    }
    functions, no_arn = deploy_jobs._functions(
        {fn: "lambda", "g": "lambda", "h": "lambda", INST: "ec2_instance"}, nodes
    )
    assert functions == {"g": arn, "h": arn} and no_arn == frozenset({fn})


def test_backtest_warm_pool_points_count_whatever_the_settings_say() -> None:
    """Follow-up C: the warm pool is read from the stored series, not today's settings. A pool
    that existed in month 11 and was removed since still counts there; months with no point
    (read, none published: no pool) count the group's instances in every state. Each hour
    takes the larger of the two."""
    y = year()
    lo, hi = sum(y.months[:10]), sum(y.months[:11])
    stored = y.stored()
    warm: list[float | None] = [None] * len(y.units)
    for h in range(lo, hi):
        warm[h] = 3.0  # the pool was empty but there (3 in the group)
    warm[lo + 9] = 5.0  # two instances in the pool for an hour
    stored[(WARM, 3600)] = Series(y.start, 3600, tuple(warm))
    got = compute(inputs(y, stored=stored), y)
    assert got["months"] == {"10": "compared", "11": "not_comparable", "12": "compared"}
    assert got["month_reasons"] == {"11": "instances_unseen"}
    # The larger of the two: the pool's capacity says 3, the group's counts 4.
    warm[lo + 9] = 3.0
    total = list(y.units)
    total[lo + 9] = 4.0
    stored[(WARM, 3600)] = Series(y.start, 3600, tuple(warm))
    stored[(TOTAL, 3600)] = Series(y.start, 3600, tuple(total))
    got = compute(inputs(y, stored=stored), y)
    assert got["month_reasons"] == {"11": "instances_unseen"}


def test_backtest_group_with_a_pool_now_needs_its_capacity_points() -> None:
    """A group whose settings show a pool now (or weren't read) and whose pool capacity has no
    point in a month: the metric may simply not be collected (metrics collection is enabled
    metric by metric), so the month is not compared."""
    y = year()
    for pool in (True, None):
        got = compute(inputs(y, warm_pool=pool), y)
        assert got["status"] == "not_comparable" and got["reason_key"] == "instances_unseen"
    stored = y.stored()
    stored[(WARM, 3600)] = Series(y.start, 3600, tuple(y.units))
    assert compute(inputs(y, stored=stored, warm_pool=True), y)["months_billed"] == 3


def test_backtest_counts_left_out_for_the_read_limit_say_so() -> None:
    """The group counts weren't read in a month because the plan needed more than
    the accepted read limit (the profile job marked that month): ``counts_over_limit``, whose
    fix is raising the limit, not turning on group metrics."""
    y = year()
    unread = {k: v for k, v in y.stored().items() if k[0] not in (TOTAL, STANDBY, WARM)}
    november = deploy_jobs.month_bounds(y.start, y.months)[10].date()
    got = compute(inputs(y, stored=unread, counts_skipped=frozenset({november})), y)
    assert got["month_reasons"] == {
        "10": "instances_unseen",
        "11": "counts_over_limit",
        "12": "instances_unseen",
    }


def test_backtest_counts_read_but_not_published_stay_instances_unseen() -> None:
    """Group metrics collection off: the counts were read for every hour (stored, no point),
    so even in a month the job also left them out once for the limit it is instances_unseen,
    and so is a month never read with no limit marker."""
    y = year()
    november = deploy_jobs.month_bounds(y.start, y.months)[10].date()
    blank = (None,) * len(y.units)
    stored = {**y.stored(), (TOTAL, 3600): Series(y.start, 3600, blank)}
    got = compute(inputs(y, stored=stored, counts_skipped=frozenset({november})), y)
    assert set(got["month_reasons"].values()) == {"instances_unseen"}
    unread = {k: v for k, v in y.stored().items() if k[0] not in (TOTAL, STANDBY)}
    got = compute(inputs(y, stored=unread), y)
    assert set(got["month_reasons"].values()) == {"instances_unseen"}


def test_backtest_hours_the_warm_pool_was_not_read_are_unseen() -> None:
    """Follow-up C, fail closed: an hour outside the stored warm pool series was never read, so
    whether a pool held billed instances then is unknown."""
    y = year()
    end = sum(y.months[:11]) + 10  # the series stops 10 hours into month 12
    stored = y.stored()
    stored[(WARM, 3600)] = Series(y.start, 3600, (None,) * end)
    got = compute(inputs(y, stored=stored), y)
    assert got["month_reasons"] == {"12": "instances_unseen"}


def test_backtest_weighted_group_with_warm_pool_capacity_is_unseen() -> None:
    """GroupAndWarmPoolTotalCapacity is in capacity units: a weighted mixed-instances group's
    month with a point of it is instances_unseen (units are not instances); so is one whose
    settings weren't read. Without a point, the group counts instances and is compared."""
    y = year()
    lo, hi = sum(y.months[:10]), sum(y.months[:11])
    stored = y.stored()
    warm: list[float | None] = [None] * len(y.units)
    for h in range(lo, hi):
        warm[h] = 3.0
    stored[(WARM, 3600)] = Series(y.start, 3600, tuple(warm))
    for weighted in (True, None):
        got = compute(inputs(y, stored=stored, weighted=weighted), y)
        assert got["month_reasons"] == {"11": "instances_unseen"}, weighted
    got = compute(inputs(y, weighted=True), y)
    assert got["months_billed"] == 3


def test_backtest_reads_pool_and_weights_from_the_groups_scaling_row() -> None:
    """Weights come from the group's own ``asg`` scaling row (DescribeAutoScalingGroups'
    ``MixedInstancesPolicy`` overrides); a weight of 1 everywhere is instances; no row read:
    unknown."""
    w = context().workload
    read = _Read(
        connection_id=uuid.uuid4(),
        snapshot_id=uuid.uuid4(),
        period=(NOW.date(), NOW.date()),
        workloads=[w],
        app_list=None,
        profiles={},
        nodes={},
        scaling=[],
        answer=None,
        held=(),
        lines={},
        series={},
        regions=[REGION],
    )

    def mixed(*weights: str | None) -> dict[str, Any]:
        overrides = [{"InstanceType": "t3.large", "WeightedCapacity": x} for x in weights]
        return {"MixedInstancesPolicy": {"LaunchTemplate": {"Overrides": overrides}}}

    def rows(*r: ScalingRow) -> _Read:
        return replace(read, scaling=list(r))

    assert deploy_jobs._weighted(rows(ScalingRow(ASG, "asg", mixed("1", "2"), "ok")), w) is True
    assert deploy_jobs._weighted(rows(ScalingRow(ASG, "asg", mixed("1", "1"), "ok")), w) is False
    assert deploy_jobs._weighted(rows(ScalingRow(ASG, "asg", mixed(None), "ok")), w) is False
    assert deploy_jobs._weighted(rows(ScalingRow(ASG, "asg", {"MinSize": 1}, "ok")), w) is False
    assert deploy_jobs._weighted(rows(ScalingRow(ASG, "asg", {}, "denied")), w) is None
    assert deploy_jobs._weighted(rows(ScalingRow("x", "asg", mixed("2"), "ok")), w) is None
    assert deploy_jobs._weighted(read, w) is None
    pool = {"WarmPoolConfiguration": {"MinSize": 1}}
    assert deploy_jobs._warm_pool(rows(ScalingRow(ASG, "asg", pool, "ok")), w) is True
    assert deploy_jobs._warm_pool(rows(ScalingRow(ASG, "asg", {"MinSize": 1}, "ok")), w) is False
    assert deploy_jobs._warm_pool(rows(ScalingRow("x", "asg", pool, "ok")), w) is None
    assert deploy_jobs._warm_pool(rows(ScalingRow(ASG, "asg", pool, "denied")), w) is None


def test_backtest_lambda_billed_under_an_unmapped_id_is_not_comparable() -> None:
    """A function billed in a month under an id the snapshot doesn't map (a version or alias
    ARN, costjoin rule 1) has lines the back-test can't read: that month isn't compared."""
    y = year()
    fn = f"aws:{ACCT}:{REGION}:lambda:fn"
    got = compute(inputs(y, mapped={**INSTANCES, fn: "lambda"}, unmapped={11: frozenset({fn})}), y)
    assert got["months"] == {"10": "compared", "11": "not_comparable", "12": "compared"}
    assert got["month_reasons"] == {"11": "function_ids_changed"}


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


# --- I5: the year through the job: month bounds, lines per month, the calibration cut-off -----


def test_backtest_job_fits_on_months_1_to_9_and_scores_10_to_12(monkeypatch: Any) -> None:
    """A step in month 10: traffic doubles and CPU per request doubles (b 0.2 -> 0.4). The
    calibration is fitted on the series up to the end of month 9 only, so it keeps b = 0.2;
    months 10-12 are each priced on their own hours of demand, against their own month's bill
    lines, and the error is over those three months only."""
    y = year(
        b_of=lambda m: 0.2 if m <= 9 else 0.4,
        r_of=lambda m, h: (34000.0 if h % 2 else 40000.0) * (2 if m >= 10 else 1),
    )
    calls: list[dict[str, Any]] = []
    real = deploy_jobs.judge_workload

    def spy(*args: Any, **kw: Any) -> Any:
        got = real(*args, **kw)
        lines, calib, demand = args[2], args[4], args[5]
        calls.append(
            {
                "qty": lines[0].usage_quantity if lines else None,
                "b": None if calib is None else calib.b,
                "hours": len(demand),
                "first": demand[0],
                "start_how": kw["start_how"],
                "gate": got,
            }
        )
        return got

    monkeypatch.setattr(deploy_jobs, "judge_workload", spy)
    # Each month's bill has its own quantity, so a line read from the wrong month shows.
    qty = {m: D(1000 + m) for m in range(7, 13)}
    inp = inputs(y, qty=lambda m: qty[m])
    calls.clear()  # work_out's own gate (building the context) is not the back-test's
    got = compute(inp, y)
    assert got["status"] == "reported" and got["months_billed"] == 3
    bounds = deploy_jobs.month_bounds(y.start, y.months)
    assert bounds[0] == datetime(2026, 1, 1, tzinfo=UTC) and bounds[12] == datetime(
        2027, 1, 1, tzinfo=UTC
    )
    by_month = {m: [c for c in calls if c["qty"] == qty[m]] for m in range(7, 13)}
    assert all(not by_month[m] for m in (7, 8, 9))  # no option yet: months 7-9 are not priced
    for m in (10, 11, 12):
        assert by_month[m], m
        for c in by_month[m]:
            assert c["hours"] == y.hours(m)
            assert c["first"] == 80000.0  # month m's own demand, after the step
            at = bounds[m - 1]
            assert c["start_how"] == at.weekday() * 24 + at.hour
    # The calibration ignores the step: every call prices with the months 1-9 fit.
    assert {round(c["b"], 9) for c in calls} == {0.2}
    # The error is the middle model of months 10-12 against their bills, and nothing else.
    sim = sum((by_month[m][0]["gate"].simulated_list_usd for m in (10, 11, 12)), D(0))
    billed = sum((qty[m] * RATE for m in (10, 11, 12)), D(0))
    assert D(got["present_error"]) == ((sim - billed) / billed).quantize(D("0.000001"))
