"""The 12-week traffic range of the break-even view (PRD 3d-4; ADR-024 §4.5.1, "The 12-week
traffic range").

Where the application's traffic has been over the last 12 weeks, on the break-even axis: k, a
multiple of **today's traffic**, the traffic month the curves scale (the shared draws' month:
30 whole local days drawn from the last 56 complete ones, weekday from weekday and weekend day
from weekend day, ending with the newest complete bill day; ``draws.shared_draws``).

- **Source.** The workload's hourly demand as the report reads it (``features.demand`` over the
  stored ``map_metric_series``, the profile job's tier-H/D series, kept 400 days): the same r_h
  the curves multiply by k. No AWS call.
- **Days.** Whole local days in the application's time zone, as the draws take them: 24
  consecutive hours from local midnight (a day the clock change makes 23 or 25 hours long is
  left out). A day counts only when every hour has a reading. Inside the stored series, an hour
  CloudWatch has no point for is no traffic (§2.2: "Elastic Load Balancing reports metrics to
  CloudWatch only when requests are flowing"), as the profile and the draws read it; an hour
  the series does not cover (before the workload was first seen, after the newest read) has no
  reading, and its day is left out: **never zero**.
- **Window.** The 84 local days ending with the newest whole local day before ``end``, the end
  of the newest complete bill day, where today's traffic month ends. The bill's newest day is
  still filling and is never "today"; nothing at or after ``end`` is counted.
- **k of a day.** Its demand over today's mean day of the same kind (weekday or weekend), from
  the draws' own source days (``draws._days`` on the report's ``History``); a kind the month has
  no day of takes the mean of all its days, as the draws pick any day then. A uniform change of
  traffic reads as that multiple on every day; the weekly cycle the month already holds does
  not widen the range. A day whose kind has no traffic today has no finite k and is left out.
- **Range.** The lowest and the highest k (not a percentile band: the page says "your traffic
  ran from … to …", true only for the extremes). With fewer than ``MIN_DAYS`` days of k it is
  null with ``HISTORY``; when today's month has no traffic at all, ``NO_TRAFFIC_TODAY``.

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
    "HISTORY",
    "MIN_DAYS",
    "NO_TRAFFIC_TODAY",
    "WINDOW_DAYS",
    "daily_demand",
    "today_levels",
    "traffic_range",
]

#: Twelve weeks.
WINDOW_DAYS: Final = 84
#: Days with a reading the range needs: four whole weeks, the profile's own history floor
#: (``features.MIN_HISTORY_DAYS``, the How it runs page's "we need 28 days").
MIN_DAYS: Final = 28
#: Fewer than ``MIN_DAYS`` days with a reading, or no traffic month to compare them with.
HISTORY: Final = "history"
#: Today's traffic month has no traffic: no day is a multiple of it.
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


def traffic_range(
    series: Series | None, end: datetime, tz: str, history: History | None
) -> TrafficRange:
    """The range over the 84 local days ending with the newest whole one before ``end``
    (module docstring). ``history`` is what the report's draws read (``joined.history_of``
    with the same ``end`` and ``tz``)."""
    last = end.astimezone(ZoneInfo(tz)).date() - timedelta(days=1)
    first = last - timedelta(days=WINDOW_DAYS - 1)
    levels = today_levels(history)
    days = daily_demand(series, tz, first, last)
    if levels is None:
        return TrafficRange(None, None, 0, first, last, HISTORY)
    if all(v <= 0 for v in levels.values()):
        return TrafficRange(None, None, 0, first, last, NO_TRAFFIC_TODAY)
    ks = [
        total / levels[day.weekday() < 5]
        for day, total in days.items()
        if levels[day.weekday() < 5] > 0
    ]
    if len(ks) < MIN_DAYS:
        return TrafficRange(None, None, len(ks), first, last, HISTORY)
    return TrafficRange(min(ks), max(ks), len(ks), first, last)
