"""What an hour is, what usual is, and when a spike counts (ADR-039 §3-§5). Pure.

**Complete hours only.** An hour ``[h, h+1)`` is judged once ``DELAY`` has passed since it
ended: a metric can take "up to 2 minutes before you can retrieve statistics" for new data and
"up to 15 minutes ... to appear" in ListMetrics (CloudWatch User Guide, "Publish custom metrics",
and the ListMetrics API reference, read 1 Jan 2027). GetMetricData answers the hour in progress
with the points it has so far; that partial hour is never judged.

**Usual** (``baseline``) is the higher of two medians of the same line's estimates: the same
hour of the day over the 14 days before, and the same hour of the week over the 4 weeks before.
The first follows a working day's shape with 14 points; the second keeps a weekly batch (every
Sunday at 03:00) from looking like a spike each week. A median ignores one odd hour. An hour
with no point is counted as no use: AWS publishes Bedrock token counts, NAT gateway bytes and
AWS/Usage counts when there is something to count, and CloudWatch's own alarms treat such
metrics' missing data as ``notBreaching`` ("Configuring how CloudWatch alarms treat missing
data", read 1 Jan 2027). A missing *price* is never zero (``service``: "couldn't estimate").

**A spike** is an hour both ``ratio`` times usual *and* at least ``floor_usd`` above it (the
ratio alone would warn about cents; the floor alone about a busy workload's normal hours). An
episode ends after ``END_HOURS`` complete hours in a row that are not spikes.

**Quiet hours** are local wall-clock hours in the workspace's IANA zone (``tenant.time_zone``):
``now`` is converted with ``zoneinfo``, which applies the zone's offset for that instant, so a
daylight-saving change makes the quiet night an hour shorter or longer and never shifts its
local times. The daily cap counts by the local date.
"""

from __future__ import annotations

import statistics
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

HOUR = timedelta(hours=1)
DAY = timedelta(days=1)
WEEK = timedelta(days=7)
#: After an hour ends, how long its points may still be arriving (module doc).
DELAY = timedelta(minutes=20)
#: The same hour of the day over this many days before, and of the week over this many weeks.
DAYS = 14
WEEKS = 4
#: What one read asks for: every hour of the weeks the baseline needs, and the hours judged.
HISTORY = WEEKS * WEEK
#: At most this many complete hours are judged in one run (a worker that was down catches up).
CATCH_UP = 6
#: An episode ends after this many complete hours in a row that are not spikes.
END_HOURS = 3


@dataclass(frozen=True)
class Setting:
    """A workspace's settings (``spike_setting``); ``DEFAULTS`` are the migration's."""

    enabled: bool = False
    ratio: Decimal = Decimal("2.00")
    floor_usd: Decimal = Decimal("5.00")
    quiet_start: int = 22
    quiet_end: int = 7
    daily_cap: int = 3


DEFAULTS = Setting()


@dataclass(frozen=True)
class Thresholds:
    ratio: Decimal
    floor_usd: Decimal


def newest_complete_hour(now: datetime) -> datetime:
    """The start of the newest hour that ended at least ``DELAY`` before ``now`` (UTC)."""
    at = (now.astimezone(UTC) - DELAY).replace(minute=0, second=0, microsecond=0)
    return at - HOUR


def hours_to_judge(now: datetime, checked: datetime | None) -> list[datetime]:
    """The complete hours after ``checked`` (the newest judged), oldest first, at most
    ``CATCH_UP`` of them; only the newest on a first run (nothing older is news)."""
    newest = newest_complete_hour(now)
    if checked is None:
        return [newest]
    first = max(newest - (CATCH_UP - 1) * HOUR, checked.astimezone(UTC) + HOUR)
    out: list[datetime] = []
    at = first
    while at <= newest:
        out.append(at)
        at += HOUR
    return out


def median(values: list[Decimal]) -> Decimal:
    return Decimal(statistics.median(values)) if values else Decimal(0)


def baseline(series: Mapping[datetime, Decimal], hour: datetime) -> Decimal:
    """Usual for ``hour`` (module doc): a missing point is no use (zero)."""
    daily = [series.get(hour - d * DAY, Decimal(0)) for d in range(1, DAYS + 1)]
    weekly = [series.get(hour - w * WEEK, Decimal(0)) for w in range(1, WEEKS + 1)]
    return max(median(daily), median(weekly))


def is_spike(estimate: Decimal, usual: Decimal, t: Thresholds) -> bool:
    """Both ``ratio`` times usual and at least ``floor_usd`` above it."""
    return estimate >= t.ratio * usual and estimate - usual >= t.floor_usd


def in_quiet_hours(now: datetime, tz: ZoneInfo, start: int, end: int) -> bool:
    """Whether the local hour at ``now`` is in ``[start, end)`` (across midnight when start >
    end); start = end means no quiet hours."""
    if start == end:
        return False
    hour = now.astimezone(tz).hour
    if start < end:
        return start <= hour < end
    return hour >= start or hour < end


def local_day(now: datetime, tz: ZoneInfo) -> date:
    """The workspace's date at ``now``: the daily cap's day."""
    return now.astimezone(tz).date()
