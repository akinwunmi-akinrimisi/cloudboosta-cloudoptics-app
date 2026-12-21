"""A stored CloudWatch series and its key (pure, S40): shared by the reader and the features."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

#: (metric_key, period_s): tier H and tier F of one metric share a ``metric_key``.
SeriesKey = tuple[str, int]


@dataclass(frozen=True)
class Series:
    """Points on a fixed grid from ``start``, one per ``period_s``; ``None`` = no point."""

    start: datetime
    period_s: int
    values: tuple[float | None, ...]

    @property
    def end(self) -> datetime:
        """Exclusive: the start of the period after the last point."""
        return self.start + timedelta(seconds=self.period_s * len(self.values))


@dataclass(frozen=True)
class Key:
    account_id: str
    region: str
    namespace: str
    metric: str
    dimensions: dict[str, str]
    stat: str


def parse_key(metric_key: str) -> Key:
    """The parts of ``plan.series_key``: ``acct|region|namespace|metric|k=v;k=v|stat``."""
    account, region, namespace, metric, dims, stat = metric_key.split("|")
    pairs = (d.partition("=") for d in dims.split(";") if d)
    return Key(account, region, namespace, metric, {k: v for k, _, v in pairs}, stat)
