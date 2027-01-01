"""The 12-week traffic range of the break-even view (PRD 3d-4; ADR-024 §4.5.1, "The 12-week
traffic range").

Where the application's traffic has been over the last 12 weeks, on the break-even axis: k, a
multiple of **today's traffic**, the traffic month the curves scale (the shared draws' month:
30 whole local days drawn from the last 56 complete ones, weekday from weekday and weekend day
from weekend day, ending with the newest complete bill day; ``draws.shared_draws``). k is a
sustained level (every hour of a month times k), so the range is of **weekly levels**, not of
single days (review S1).

- **Source.** The workload's hourly demand as the report reads it (``features.demand`` over the
  stored ``map_metric_series``, the profile job's tier-H/D series, kept 400 days): the same r_h
  the curves multiply by k. No AWS call. The series starts where the demand's resource is
  known to exist (its first point, or an earlier point of the load balancer's, target group's or
  queue's other series, ``features.first_hour``): before it (a load balancer or target group
  newer than the compute) there is no reading.
- **Days.** Whole local days in the application's time zone, as the draws take them: 24
  consecutive hours from local midnight. A day counts only when all 24 hours have a reading.
  Inside the series, an hour CloudWatch has no point for is no traffic (§2.2: "Elastic Load
  Balancing reports metrics to CloudWatch only when requests are flowing"), as the profile and
  the draws read it; an hour the series does not cover (before its first point, after the
  newest read) has no reading, and its day is left out: **never zero**. A day the clock change
  makes 23 or 25 hours long is not a whole day and is left out too.
- **Window.** The 84 local days ending with the newest whole local day before ``end``, the end
  of the newest complete bill day, where today's traffic month ends. The bill's newest day is
  still filling and is never "today"; nothing at or after ``end`` is counted.
- **Weeks.** Every run of 7 consecutive days in the window, each day counted: their demand over
  today's demand for the same 7 days, each day's today being the mean day of its kind (weekday
  or weekend) over the draws' own source days (``draws._days`` on the report's ``History``; a
  kind the month has no day of takes the mean of all its days, as the draws pick any day then).
  That is a 7-day moving average of the seasonally adjusted days (FPP3 §3.3: "a 7-MA can be used
  to estimate the trend-cycle of daily data with a weekly seasonality"): one holiday, outage or
  load test moves its week by its share of the week's traffic (a seventh when every day is
  alike, about a fifth for a business application's weekday), day-to-day noise mostly
  cancels, and since every week
  holds each day of the week once, a weekend on other days than the draws' Saturday and Sunday
  doesn't widen it. A week holding a day left out (no reading, or a clock change) is left out:
  in most zones at most one clock change falls in 84 days, so at most 7 of the 78 weeks.
- **Range.** The lowest and the highest weekly level (the page says "your traffic ran from …
  to …"), over the weeks read: an application or front door younger than 12 weeks has fewer,
  so the first whole day read is kept (``from_day``) and the page says how many whole weeks the
  range covers (``weeks_covered``, review S4). With fewer than ``MIN_BLOCKS`` weeks (28
  consecutive whole days) it is null with
  ``HISTORY``; with today's month not built because the readings stop before ``end``,
  ``BEHIND``; when today's month has no traffic at all, ``NO_TRAFFIC_TODAY``.

Pure (S40).
"""

from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime, timedelta
from typing import Final
from zoneinfo import ZoneInfo

from cloudoptics.costmap.deploy.draws import _days
from cloudoptics.costmap.deploy.types import History, TrafficRange
from cloudoptics.costmap.profile.series import Series

__all__ = [
    "BEHIND",
    "BLOCK_DAYS",
    "HISTORY",
    "MIN_BLOCKS",
    "MIN_DAYS",
    "NO_TRAFFIC_TODAY",
    "WINDOW_DAYS",
    "daily_demand",
    "today_levels",
    "traffic_range",
    "weekly_levels",
    "weeks_covered",
]

#: Twelve weeks.
WINDOW_DAYS: Final = 84
#: A week: the 7-day moving average (FPP3 §3.3).
BLOCK_DAYS: Final = 7
#: Consecutive whole days the range needs: four weeks, the profile's own history floor
#: (``features.MIN_HISTORY_DAYS``, the How it runs page's "we need 28 days").
MIN_DAYS: Final = 28
#: The weeks of 7 that 28 consecutive whole days hold.
MIN_BLOCKS: Final = MIN_DAYS - BLOCK_DAYS + 1
#: Fewer than ``MIN_BLOCKS`` weeks with every day read, or no readings at all.
HISTORY: Final = "history"
#: The readings stop before the newest complete bill day (the profile job is behind): today's
#: traffic month can't be built yet.
BEHIND: Final = "readings_behind"
#: Today's traffic month has no traffic: no week is a multiple of it.
NO_TRAFFIC_TODAY: Final = "no_traffic_today"
_HOUR = timedelta(hours=1)


def daily_demand(series: Series | None, tz: str, first: date, last: date) -> dict[date, float]:
    """Each whole local day from ``first`` to ``last`` with a reading in every hour: its demand
    (module docstring). Days without one are absent, never 0. ``traffic_range`` makes ``last``
    the newest local day that ends by ``end``, so nothing at or after ``end`` is counted."""
    if series is None or series.period_s != 3600 or not series.values:
        return {}
    where = ZoneInfo(tz)
    # From the UTC hour a day before ``first`` (no zone is a day off UTC).
    lo = datetime.combine(first, datetime.min.time(), where) - timedelta(days=1)
    skip = max(int((lo - series.start).total_seconds() // 3600), 0)
    hours: dict[date, list[float | None]] = defaultdict(list)
    for i in range(skip, len(series.values)):
        local = (series.start + i * _HOUR).astimezone(where)
        if first <= local.date() <= last:
            hours[local.date()].append(series.values[i])
    out: dict[date, float] = {}
    for day, got in hours.items():
        values = [v for v in got if v is not None]
        # A whole day: 24 hours from local midnight (a part of a day has fewer, a clock change
        # makes 23 or 25), every one of them read.
        if len(got) == 24 and len(values) == 24:
            out[day] = float(sum(values))
    return out


def today_levels(history: History | None) -> dict[bool, float] | None:
    """Today's mean day, by kind (``True``: weekday), over the draws' own source days; ``None``
    without one."""
    if history is None:
        return None
    values, flags = _days(history.demand_h, history.weekday_h, history.local_hour)
    if len(values) == 0:
        return None
    totals = values.sum(axis=1)
    every = float(totals.mean())
    levels: dict[bool, float] = {}
    for kind in (True, False):
        mine = totals[flags == kind]
        levels[kind] = float(mine.mean()) if len(mine) else every
    return levels


def weekly_levels(
    days: dict[date, float], levels: dict[bool, float], first: date, last: date
) -> list[float]:
    """Every run of ``BLOCK_DAYS`` consecutive days from ``first`` to ``last``, each day in
    ``days``: its demand over today's for the same days (module docstring). ``levels`` has a
    kind above zero, and every week holds both kinds, so no week divides by zero."""
    out: list[float] = []
    start = first
    while start + timedelta(days=BLOCK_DAYS - 1) <= last:
        week = [start + timedelta(days=i) for i in range(BLOCK_DAYS)]
        if all(d in days for d in week):
            today = sum(levels[d.weekday() < 5] for d in week)
            out.append(sum(days[d] for d in week) / today)
        start += timedelta(days=1)
    return out


def weeks_covered(from_day: date, last_day: date) -> int:
    """The whole weeks from the first whole day read to the window's last day, at most 12: what
    the page says the range is over ("Over the last {n} weeks", review S4)."""
    return min((last_day - from_day).days + 1, WINDOW_DAYS) // BLOCK_DAYS


def _behind(series: Series | None, end: datetime) -> bool:
    """The readings started before ``end`` but stop short of it."""
    if series is None or series.start >= end:
        return False
    return series.start + len(series.values) * timedelta(seconds=series.period_s) < end


def traffic_range(
    series: Series | None, end: datetime, tz: str, history: History | None
) -> TrafficRange:
    """The range over the 84 local days ending with the newest whole one before ``end``
    (module docstring). ``history`` is what the report's draws read (``joined.history_of``
    with the same ``end`` and ``tz``)."""
    last = end.astimezone(ZoneInfo(tz)).date() - timedelta(days=1)
    first = last - timedelta(days=WINDOW_DAYS - 1)
    days = daily_demand(series, tz, first, last)
    since = min(days) if days else None  # the first whole day read
    levels = today_levels(history)
    if levels is None:
        why = BEHIND if _behind(series, end) else HISTORY
        return TrafficRange(None, None, len(days), 0, first, last, why, since)
    if all(v <= 0 for v in levels.values()):
        return TrafficRange(None, None, len(days), 0, first, last, NO_TRAFFIC_TODAY, since)
    weeks = weekly_levels(days, levels, first, last)
    if len(weeks) < MIN_BLOCKS:
        return TrafficRange(None, None, len(days), len(weeks), first, last, HISTORY, since)
    return TrafficRange(min(weeks), max(weeks), len(days), len(weeks), first, last, None, since)
