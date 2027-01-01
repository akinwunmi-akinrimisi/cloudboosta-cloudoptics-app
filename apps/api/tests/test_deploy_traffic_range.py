"""The 12-week traffic range of the break-even view (PRD 3d-4; ADR-024 §4.5.1, "The 12-week
traffic range"; ``deploy/traffic.py``).

The curves' k is a sustained level: k = 1 is today's traffic month. So the range is of weekly
levels, not single days: every 7 consecutive whole local days in the last 84, their demand over
today's demand for the same 7 kinds of day (a 7-day moving average of the seasonally adjusted
days, FPP3 §3.3). The range is the quietest and the busiest such week, over the weeks read
(fewer than 12 for an application or front door younger than that). A day without a full
reading is left out, never read as zero, and so is every week that holds it; the bill's newest
day, still being filled, and anything after it are never in the window; with fewer than 28
consecutive whole days (22 weeks of 7) the range is null and says why.
"""

from __future__ import annotations

import math
import random
import statistics
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from cloudoptics.costmap.deploy.joined import history_of
from cloudoptics.costmap.deploy.traffic import (
    BEHIND,
    BLOCK_DAYS,
    HISTORY,
    MIN_BLOCKS,
    MIN_DAYS,
    NO_TRAFFIC_TODAY,
    WINDOW_DAYS,
    today_levels,
    traffic_range,
    weeks_covered,
)
from cloudoptics.costmap.deploy.types import TrafficRange
from cloudoptics.costmap.profile import features
from cloudoptics.costmap.profile.series import Series
from cloudoptics.costmap.report.copy import RANGE12W_WHY

#: The end of the newest complete bill day (29 Nov 2026): the bill's 30 Nov is still filling.
END = datetime(2026, 11, 30, tzinfo=UTC)
LAST = date(2026, 11, 29)
FIRST = LAST - timedelta(days=WINDOW_DAYS - 1)  # 7 Sep 2026, the oldest day in the window
#: Today's traffic month is drawn from the 56 days ending on LAST: 5 Oct to 29 Nov.
MONTH = LAST - timedelta(days=55)
R = 36000.0  # requests an hour
WEEKS = WINDOW_DAYS - BLOCK_DAYS + 1  # 78 runs of 7 days in the window


def hourly(
    days: int,
    level: Callable[[date], float | None] = lambda _: 1.0,
    *,
    after: int = 0,
    end: datetime = END,
    tz: str = "UTC",
) -> Series:
    """``days`` whole UTC days of hourly demand ending at ``end``, plus ``after`` hours past it;
    each hour is R x ``level`` of its day in ``tz`` (``None``: no reading that hour)."""
    start = end - timedelta(days=days)
    where = ZoneInfo(tz)
    values: list[float | None] = []
    for h in range(days * 24 + after):
        at = start + timedelta(hours=h)
        x = level(at.astimezone(where).date())
        values.append(None if x is None else R * x)
    return Series(start, 3600, tuple(values))


def measure(series: Series, *, end: datetime = END, tz: str = "UTC") -> TrafficRange:
    """The range as the report job works it out: today's traffic month from the same series
    (``history_of``, the draws' 57 days ending at ``end``)."""
    return traffic_range(series, end, tz, history_of(series.values, series.start, end, tz))


def week_of(first: date) -> set[date]:
    return {first + timedelta(days=i) for i in range(7)}


def test_3d_4_constants() -> None:
    assert (WINDOW_DAYS, MIN_DAYS, BLOCK_DAYS, MIN_BLOCKS) == (84, 28, 7, 22)


def test_3d_4_steady_traffic_is_today_every_day() -> None:
    got = measure(hourly(120))
    assert (got.lo, got.hi, got.days, got.blocks, got.reason) == (1.0, 1.0, 84, WEEKS, None)
    assert (got.first_day, got.last_day, got.from_day) == (FIRST, LAST, FIRST)
    assert got.from_day is not None and weeks_covered(got.from_day, LAST) == 12


def test_3d_4_range_is_the_quietest_and_the_busiest_week() -> None:
    """A whole week at half and a whole week at twice today's traffic set the ends. Both are
    older than the traffic month's 56 source days, so today's level stays R a day."""
    quiet, busy = week_of(date(2026, 9, 8)), week_of(date(2026, 9, 22))
    got = measure(hourly(120, lambda d: 0.5 if d in quiet else 2.0 if d in busy else 1.0))
    assert (got.lo, got.hi, got.days) == (0.5, 2.0, 84)


def test_3d_4_one_odd_day_moves_its_week_by_its_share_of_the_week() -> None:
    """The curves' k is a month's level, so one outage or load test is not a level (review S1):
    a day moves its week by its share of the week's traffic (review N6). When every day is
    alike that is a seventh: a day at 3 times today's traffic and a day at none read as weeks at
    9/7 and 6/7. A business application's weekday is more of its week (weekends at 0.1: 1 of
    5.2), so a weekday outage reads 4.2/5.2, about a fifth off."""
    spike, outage = date(2026, 9, 10), date(2026, 9, 24)
    got = measure(hourly(120, lambda d: 3.0 if d == spike else 0.0 if d == outage else 1.0))
    assert (got.lo, got.hi) == (pytest.approx(6 / 7), pytest.approx(9 / 7))

    def business(d: date) -> float:
        return 0.0 if d == outage else 0.1 if d.weekday() >= 5 else 1.0

    got = measure(hourly(120, business))
    assert (got.lo, got.hi) == (pytest.approx(4.2 / 5.2), pytest.approx(1.0))


def test_3d_4_holidays_do_not_set_the_low_end() -> None:
    """Review S1 case (a): a business application (weekdays 1, weekends 0.1) over Thanksgiving,
    Christmas Day, 28 Dec and New Year's Day at the weekend level, steady otherwise. The
    quietest day is a holiday at about 0.1; the quietest week, the one holding Christmas and 28
    Dec, is about 0.7 (the reviewer's 7-day blocks: 0.699 to 1.069)."""
    end = datetime(2027, 1, 30, tzinfo=UTC)
    holidays = {date(2026, 11, 26), date(2026, 12, 25), date(2026, 12, 28), date(2027, 1, 1)}

    def b2b(d: date) -> float:
        return 0.1 if d in holidays or d.weekday() >= 5 else 1.0

    got = measure(hourly(150, b2b, end=end), end=end)
    assert (round(got.lo or 0, 3), round(got.hi or 0, 3)) == (0.699, 1.069)


def test_3d_4_day_to_day_noise_does_not_widen_the_range() -> None:
    """Review S1 case (b): a steady level with day-to-day noise (lognormal, sd 0.25), median
    over 20 seeds. Single days spread over about 0.5 to 1.8; weeks over 0.82 to 1.23."""
    los, his = [], []
    for seed in range(20):
        rng = random.Random(seed)  # noqa: S311 (test noise, not secrets)
        noise: dict[date, float] = {}

        def level(d: date, rng: random.Random = rng, noise: dict[date, float] = noise) -> float:
            if d not in noise:
                noise[d] = math.exp(rng.gauss(0, 0.25))
            return (0.4 if d.weekday() >= 5 else 1.0) * noise[d]

        got = measure(hourly(150, level))
        los.append(got.lo)
        his.append(got.hi)
    assert round(statistics.median(los), 2) == 0.82
    assert round(statistics.median(his), 2) == 1.23


def test_3d_4_a_friday_and_saturday_weekend_is_still_steady() -> None:
    """Review S1 case (d): the draws split weekday from weekend as Monday to Friday and
    Saturday and Sunday; a customer whose weekend is Friday and Saturday still reads steady
    traffic as 1, because every week holds each day of the week once."""
    got = measure(hourly(150, lambda d: 0.3 if d.weekday() in (4, 5) else 1.0))
    assert (got.lo, got.hi) == (pytest.approx(1.0), pytest.approx(1.0))


def test_3d_4_a_day_without_a_reading_is_left_out_never_zero() -> None:
    """A day without a full reading is unknown: it and every week holding it are left out."""
    gap = {date(2026, 9, 20) + timedelta(days=i) for i in range(10)}
    got = measure(hourly(120, lambda d: None if d in gap else 1.0))
    # Weeks starting 14 Sep to 29 Sep hold a gap day: 16 of the 78.
    assert (got.lo, got.hi, got.days, got.blocks) == (1.0, 1.0, 74, WEEKS - 16)
    # One hour without a reading makes the whole day unknown (a part of a day is not a day).
    holed = hourly(120)
    i = int((datetime(2026, 10, 2, 13, tzinfo=UTC) - holed.start).total_seconds() // 3600)
    values = list(holed.values)
    values[i] = None
    got = measure(Series(holed.start, 3600, tuple(values)))
    assert (got.lo, got.hi, got.days, got.blocks) == (1.0, 1.0, 83, WEEKS - 7)
    # History that starts 50 days back: the 34 older days have no reading, not zero traffic.
    got = measure(hourly(50))
    assert (got.lo, got.hi, got.days, got.blocks) == (1.0, 1.0, 50, 44)


def test_3d_4_a_front_door_newer_than_the_compute_is_not_zero_before_it_existed() -> None:
    """Review S2: a load balancer added (or replaced) 40 days ago in front of instances that
    have published CPU all year. CloudWatch has no point for it before it existed, and the
    demand series now starts at its own first point, so those hours are unknown, not zero
    traffic: the range is steady over the 40 days, and today's level (the curves' k = 1) is the
    true day. The weekends at half the weekday level, in a month of 40 days, also check that
    each week is set against today's day of the same kind."""
    now = END + timedelta(hours=6)
    start = now - timedelta(days=365)  # tier H's first read: no creation time is stored
    born = END - timedelta(days=40)
    alb = "123456789012|eu-west-2|AWS/ApplicationELB|RequestCount|LoadBalancer=app/web/new|Sum"
    cpu = "123456789012|eu-west-2|AWS/EC2|CPUUtilization|InstanceId=i-1|Average"
    n = int((now - start).total_seconds() // 3600)
    at = [start + timedelta(hours=h) for h in range(n)]
    requests = tuple(None if t < born else R * (0.5 if t.weekday() >= 5 else 1.0) for t in at)
    stored = {
        (alb, 3600): Series(start, 3600, requests),
        (cpu, 3600): Series(start, 3600, tuple(30.0 for _ in at)),
    }
    demand = features.demand(None, stored, now=now)
    assert demand is not None and demand.start == born
    history = history_of(demand.values, demand.start, END, "UTC")
    levels = today_levels(history)
    assert levels == {True: pytest.approx(24 * R), False: pytest.approx(12 * R)}
    got = traffic_range(demand, END, "UTC", history)
    assert (got.lo, got.hi, got.days, got.blocks) == (
        pytest.approx(1.0),
        pytest.approx(1.0),
        40,
        34,
    )


def door(born: datetime, level: Callable[[datetime], float], *, key: str = "app/web/new") -> Any:
    """What the report job reads for a front door first seen at ``born``, in front of instances
    with CPU all year: both stored from tier H's first read a year back, as the profile job
    stores them (no point before the door existed). ``level`` is R's multiple at each hour."""
    now = END + timedelta(hours=6)
    start = now - timedelta(days=365)
    n = int((now - start).total_seconds() // 3600)
    at = [start + timedelta(hours=h) for h in range(n)]
    alb = f"123456789012|eu-west-2|AWS/ApplicationELB|RequestCount|LoadBalancer={key}|Sum"
    cpu = "123456789012|eu-west-2|AWS/EC2|CPUUtilization|InstanceId=i-1|Average"
    return {
        (alb, 3600): Series(start, 3600, tuple(None if t < born else R * level(t) for t in at)),
        (cpu, 3600): Series(start, 3600, tuple(30.0 for _ in at)),
    }


def test_3d_4_a_door_with_5_weeks_of_readings_covers_5_weeks() -> None:
    """Review S4: a load balancer 35 days old, at twice its later traffic for its first 15
    days. The range is over its own 35 days (29 weeks of 7), 0.70 to 1.40, and covers 5 whole
    weeks, not 12: the page must say 5. The first whole day read is stored (``from_day``)."""
    born = END - timedelta(days=35)
    stored = door(born, lambda t: 2.0 if t < born + timedelta(days=15) else 1.0)
    demand = features.demand(None, stored, now=END + timedelta(hours=6))
    assert demand is not None and demand.start == born
    got = measure(demand)
    assert (round(got.lo or 0, 2), round(got.hi or 0, 2), got.days, got.blocks) == (
        0.7,
        1.4,
        35,
        29,
    )
    assert (got.from_day, got.first_day, got.last_day) == (born.date(), FIRST, LAST)
    assert got.from_day is not None and weeks_covered(got.from_day, got.last_day) == 5


def test_3d_4_weeks_covered_is_whole_weeks_up_to_12() -> None:
    days = (28, 34, 35, 83, 84, 100)  # 100: never more than the window's 12
    got = [weeks_covered(LAST - timedelta(days=n - 1), LAST) for n in days]
    assert got == [4, 4, 5, 11, 12, 12]


def test_3d_4_an_older_and_a_newer_target_group_start_at_the_older() -> None:
    """Review N10: two target groups behind the load balancer, one a year old and one added 40
    days ago. The demand series starts at the older one's first point (its days are read), and
    the new one's hours before it existed add nothing, not zero weeks."""
    now = END + timedelta(hours=6)
    start = now - timedelta(days=365)
    born = END - timedelta(days=40)
    lb = "LoadBalancer=app/web/1"
    old = door(start, lambda _: 0.5, key=f"{lb};TargetGroup=targetgroup/old/1")
    new = door(born, lambda _: 0.5, key=f"{lb};TargetGroup=targetgroup/new/2")
    demand = features.demand(None, {**old, **new}, now=now)
    assert demand is not None and demand.start == start
    got = measure(demand)
    # 84 days read; the weeks before the new group are at half the later level.
    assert (got.days, got.from_day) == (84, FIRST)
    assert got.lo is not None and got.hi is not None and got.hi / got.lo == pytest.approx(2.0)


def test_3d_4_the_bill_day_still_filling_is_never_today() -> None:
    """The window ends on the newest complete bill day, where today's traffic month ends. The
    days after it (the bill's 30 Nov, still filling, and CloudWatch's day in progress) never
    enter, however busy."""
    got = measure(hourly(120, lambda d: 4.0 if d > LAST else 1.0, after=2 * 24 + 5))
    assert (got.lo, got.hi, got.days, got.last_day) == (1.0, 1.0, 84, LAST)


def test_3d_4_the_window_is_84_days_ending_on_the_newest_complete_day() -> None:
    """The oldest day in (7 Sep) and the newest day out (6 Sep) each carry a mark, so a
    window one day longer or shorter reads a different range."""
    out, oldest = FIRST - timedelta(days=1), FIRST
    got = measure(hourly(120, lambda d: {out: 5.0, oldest: 0.3}.get(d, 1.0)))
    assert (got.lo, got.hi, got.days) == (pytest.approx(6.3 / 7), 1.0, 84)
    assert (got.first_day, got.last_day) == (FIRST, LAST)


def test_3d_4_fewer_than_28_days_of_readings_is_null_with_why() -> None:
    short = measure(hourly(MIN_DAYS - 1))
    assert (short.lo, short.hi, short.days, short.blocks, short.reason) == (
        None,
        None,
        27,
        21,
        HISTORY,
    )
    enough = measure(hourly(MIN_DAYS))
    assert (enough.lo, enough.hi, enough.days, enough.blocks, enough.reason) == (
        1.0,
        1.0,
        28,
        22,
        None,
    )
    # No series, or no traffic month to compare with: nothing to measure against.
    assert traffic_range(None, END, "UTC", None).reason == HISTORY
    # Review N7: what the page says is what the rule needs, days in a row (a clock change or a
    # gap costs the 7 weeks holding it, so 29 or more days can still be too few).
    assert RANGE12W_WHY[HISTORY].endswith(f"we need {MIN_DAYS // 7} weeks of readings in a row.")


def test_3d_4_readings_behind_the_bill_say_so() -> None:
    """Review N4: the stored series ends before the newest complete bill day (the profile job
    is behind), so today's traffic month can't be built. The range says so, and still counts
    the days it read."""
    behind = hourly(120, end=END - timedelta(hours=7))
    got = measure(behind)
    assert (got.lo, got.hi, got.reason) == (None, None, BEHIND)
    assert got.days == 83  # 7 Sep to 28 Nov; 29 Nov is 17 hours short


def test_3d_4_each_day_against_the_same_kind_of_day_today() -> None:
    """Today's traffic month is drawn weekday from weekday and weekend day from weekend day
    (ADR-024 §4.7), so a week is set against today's weekdays and weekend days: weekends at
    half the weekday level are still today's traffic. The weeks before the month at 0.8 of it
    read 0.8."""

    def level(d: date) -> float:
        kind = 0.5 if d.weekday() >= 5 else 1.0
        return kind * (0.8 if d < MONTH else 1.0)

    got = measure(hourly(120, level))
    assert (got.lo, got.hi, got.days) == (pytest.approx(0.8), pytest.approx(1.0), 84)


def test_3d_4_no_traffic_at_weekends_today_still_has_a_range() -> None:
    """Review S3.2: an internal tool idle at weekends. Every week holds five weekdays, so it
    still has a level against today's: no division by a weekend of nothing, and no null."""
    got = measure(hourly(120, lambda d: 0.0 if d.weekday() >= 5 else 1.0))
    assert (got.lo, got.hi, got.blocks, got.reason) == (1.0, 1.0, WEEKS, None)


def test_3d_4_local_days_in_the_applications_time_zone() -> None:
    """In New York the bill's last complete UTC day ends at 19:00 on 29 Nov, so 29 Nov is not
    a whole local day yet: the window ends on 28 Nov. 1 Nov 2026 has 25 hours (the clock goes
    back): not a whole day, so it and the 7 weeks holding it are left out. The draws leave it
    out of today's traffic month too, so the month has 15 weekend days to 40 weekdays, and
    today's level is still weighed by kind: weekends at half the weekday level read 1.0 (one
    mean over all 55 days would read 0.993)."""
    tz = "America/New_York"
    got = measure(hourly(120, lambda d: 0.5 if d.weekday() >= 5 else 1.0, tz=tz), tz=tz)
    assert got.last_day == date(2026, 11, 28)
    assert got.first_day == date(2026, 11, 28) - timedelta(days=WINDOW_DAYS - 1)
    assert (got.lo, got.hi, got.days, got.blocks) == (1.0, 1.0, 83, WEEKS - 7)


def test_3d_4_no_traffic_today_is_null_with_why() -> None:
    got = measure(hourly(120, lambda _: 0.0))
    assert (got.lo, got.hi, got.reason) == (None, None, NO_TRAFFIC_TODAY)


def test_3d_4_the_plan_stores_each_workloads_range() -> None:
    """``make_plan`` carries each context's range into its workload's plan, as the stored plan
    writes it (``canonical``: figures as strings, days as ISO dates), and the facts hash moves
    with it: a report whose range changed is a different report."""
    from dataclasses import replace

    from test_deploy_plan import plan_of, two_workloads

    from cloudoptics.costmap.deploy.plan import canonical, facts_hash

    ranged = measure(hourly(120, lambda d: 0.5 if d in week_of(FIRST) else 1.0))
    web, fn = two_workloads()
    contexts = [replace(web, traffic_range=ranged), replace(fn, traffic_range=measure(hourly(20)))]
    stored = {
        w["workload_id"]: w["traffic_range"] for w in canonical(plan_of(contexts))["workloads"]
    }
    assert stored[web.workload.workload_id] == {
        "lo": "0.5",
        "hi": "1",
        "days": 84,
        "blocks": WEEKS,
        "first_day": "2026-09-07",
        "last_day": "2026-11-29",
        "reason": None,
        "from_day": "2026-09-07",
    }
    assert stored[fn.workload.workload_id]["reason"] == HISTORY
    versions = {"options": "o1", "vetoes": "v1", "moves": "m1"}
    base = facts_hash(contexts, versions, {}, None, [])
    steadier = [replace(contexts[0], traffic_range=measure(hourly(120))), contexts[1]]
    assert facts_hash(steadier, versions, {}, None, []) != base
