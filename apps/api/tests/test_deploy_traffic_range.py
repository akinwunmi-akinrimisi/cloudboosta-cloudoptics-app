"""The 12-week traffic range of the break-even view (PRD 3d-4; ADR-024 §4.5.1, "The 12-week
traffic range"; ``deploy/traffic.py``).

Each whole local day's demand over the last 84 days, as a multiple of the same kind of day
(weekday or weekend) in today's traffic month, the month the break-even curves scale by k. The
range is the quietest and the busiest of those days. A day without a full reading is left out,
never read as zero; the bill's newest day, still being filled, and anything after it are never
in the window; with fewer than 28 days of readings the range is null and says why.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta

import pytest

from cloudoptics.costmap.deploy.joined import history_of
from cloudoptics.costmap.deploy.traffic import (
    HISTORY,
    MIN_DAYS,
    NO_TRAFFIC_TODAY,
    WINDOW_DAYS,
    traffic_range,
)
from cloudoptics.costmap.deploy.types import TrafficRange
from cloudoptics.costmap.profile.series import Series

#: The end of the newest complete bill day (29 Nov 2026): the bill's 30 Nov is still filling.
END = datetime(2026, 11, 30, tzinfo=UTC)
LAST = date(2026, 11, 29)
FIRST = LAST - timedelta(days=WINDOW_DAYS - 1)  # 7 Sep 2026, the oldest day in the window
R = 36000.0  # requests an hour


def hourly(
    days: int,
    level: Callable[[date], float | None] = lambda _: 1.0,
    *,
    after: int = 0,
) -> Series:
    """``days`` whole UTC days of hourly demand ending at END, plus ``after`` hours past it;
    each hour is R x ``level`` of its day (``None``: no reading that hour)."""
    start = END - timedelta(days=days)
    values: list[float | None] = []
    for h in range(days * 24 + after):
        at = start + timedelta(hours=h)
        x = level(at.date())
        values.append(None if x is None else R * x)
    return Series(start, 3600, tuple(values))


def measure(series: Series, *, end: datetime = END, tz: str = "UTC") -> TrafficRange:
    """The range as the report job works it out: today's traffic month from the same series
    (``history_of``, the draws' 57 days ending at ``end``)."""
    return traffic_range(series, end, tz, history_of(series.values, series.start, end, tz))


def test_3d_4_constants() -> None:
    assert (WINDOW_DAYS, MIN_DAYS) == (84, 28)


def test_3d_4_steady_traffic_is_today_every_day() -> None:
    got = measure(hourly(120))
    assert (got.lo, got.hi, got.days, got.reason) == (1.0, 1.0, 84, None)
    assert (got.first_day, got.last_day) == (FIRST, LAST)


def test_3d_4_range_is_the_quietest_and_the_busiest_day() -> None:
    """The low and high of daily k, not a percentile band: one quiet day and one busy day set
    the ends (a P10-P90 band over these 84 days reads 1.0 to 1.0). Both days are older than
    the traffic month's 56 source days, so today's level stays R a day."""
    quiet, busy = date(2026, 9, 10), date(2026, 9, 11)
    got = measure(hourly(120, lambda d: {quiet: 0.25, busy: 3.0}.get(d, 1.0)))
    assert (got.lo, got.hi, got.days) == (0.25, 3.0, 84)


def test_3d_4_a_day_without_a_reading_is_left_out_never_zero() -> None:
    gap = {date(2026, 9, 20) + timedelta(days=i) for i in range(10)}
    got = measure(hourly(120, lambda d: None if d in gap else 1.0))
    assert (got.lo, got.hi, got.days) == (1.0, 1.0, 74)
    # One hour without a reading makes the whole day unknown (a part of a day is not a day).
    holed = hourly(120)
    i = int((datetime(2026, 10, 2, 13, tzinfo=UTC) - holed.start).total_seconds() // 3600)
    values = list(holed.values)
    values[i] = None
    got = measure(Series(holed.start, 3600, tuple(values)))
    assert (got.lo, got.hi, got.days) == (1.0, 1.0, 83)
    # History that starts 50 days back: the 34 older days have no reading, not zero traffic.
    got = measure(hourly(50))
    assert (got.lo, got.hi, got.days) == (1.0, 1.0, 50)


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
    got = measure(hourly(120, lambda d: {out: 5.0, oldest: 0.4}.get(d, 1.0)))
    assert (got.lo, got.hi, got.days) == (0.4, 1.0, 84)
    assert (got.first_day, got.last_day) == (FIRST, LAST)


def test_3d_4_fewer_than_28_days_of_readings_is_null_with_why() -> None:
    short = measure(hourly(MIN_DAYS - 1))
    assert (short.lo, short.hi, short.days, short.reason) == (None, None, 27, HISTORY)
    enough = measure(hourly(MIN_DAYS))
    assert (enough.lo, enough.hi, enough.days, enough.reason) == (1.0, 1.0, 28, None)
    # No series, or no traffic month to compare with: nothing to measure against.
    assert traffic_range(None, END, "UTC", None).reason == HISTORY
    assert traffic_range(hourly(120), END, "UTC", None).reason == HISTORY


def test_3d_4_each_day_against_the_same_kind_of_day_today() -> None:
    """Today's traffic month is drawn weekday from weekday and weekend day from weekend day
    (ADR-024 §4.7), so a Sunday is compared with today's Sundays: weekends at half the
    weekday level are still today's traffic. The weeks before the month at 0.8 of it read
    0.8; a whole-month average would put every weekend near 0.6."""
    month = END - timedelta(days=56)

    def level(d: date) -> float:
        kind = 0.5 if d.weekday() >= 5 else 1.0
        return kind * (0.8 if d < month.date() else 1.0)

    got = measure(hourly(120, level))
    assert (got.lo, got.hi, got.days) == (pytest.approx(0.8), pytest.approx(1.0), 84)


def test_3d_4_local_days_in_the_applications_time_zone() -> None:
    """In New York the bill's last complete UTC day ends at 19:00 on 29 Nov, so 29 Nov is not
    a whole local day yet: the window ends on 28 Nov. 1 Nov 2026 has 25 hours (the clock goes
    back): left out, as the traffic month leaves it out."""
    tz = "America/New_York"
    got = measure(hourly(120), tz=tz)
    assert got.last_day == date(2026, 11, 28)
    assert got.first_day == date(2026, 11, 28) - timedelta(days=WINDOW_DAYS - 1)
    assert (got.lo, got.hi, got.days) == (1.0, 1.0, 83)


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

    ranged = measure(hourly(120, lambda d: 0.5 if d == FIRST else 1.0))
    web, fn = two_workloads()
    contexts = [replace(web, traffic_range=ranged), replace(fn, traffic_range=measure(hourly(20)))]
    stored = {
        w["workload_id"]: w["traffic_range"] for w in canonical(plan_of(contexts))["workloads"]
    }
    assert stored[web.workload.workload_id] == {
        "lo": "0.5",
        "hi": "1",
        "days": 84,
        "first_day": "2026-09-07",
        "last_day": "2026-11-29",
        "reason": None,
    }
    assert stored[fn.workload.workload_id]["reason"] == HISTORY
    versions = {"options": "o1", "vetoes": "v1", "moves": "m1"}
    base = facts_hash(contexts, versions, {}, None, [])
    steadier = [replace(contexts[0], traffic_range=measure(hourly(120))), contexts[1]]
    assert facts_hash(steadier, versions, {}, None, []) != base
