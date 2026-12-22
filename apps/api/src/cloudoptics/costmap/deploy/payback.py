"""Payback with "never" (ADR-024 §4.8; plan Task 18, review I12).

::

    one_off = effort_days x day rate + dual_run_days x alt_daily
    payback = one_off / monthly_saving   per draw, "never" when the saving is not positive

The dual run counts the alternative only: the present is paid anyway. A held commitment that a
move leaves unused is **not** part of the one-off (X19, #173 review I2): its monthly loss already
lowers the saving (``Effective.lost_month_usd``), so adding the stranded total as well would count
it twice. The stranded total is reported on its own (``Effective.stranded_usd``).

With no day rate set (Q11) ``one_off`` is ``None``: the report shows effort in days and the cash
part (``cash_one_off``).

**"Never" never enters ``np.quantile``** (review I12: +inf gives NaN or inf under linear
interpolation). All draws sorted with "never" last, the q-th of all draws is "never" when the
share of "never" draws is at least 1 - q, and otherwise the q / (1 - share)-th of the finite
draws. The comparison is made on counts, so 10% "never" out of 2,000 makes P90 "never" exactly.

Pure (S40): numpy and Decimal, no I/O.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_HALF_EVEN, Decimal

import numpy as np

from cloudoptics.costmap.deploy.draws import QUANTILE_METHOD, to_range
from cloudoptics.costmap.deploy.types import Range

__all__ = ["MAX_PAYBACK_MONTHS", "PaybackRange", "cash_one_off", "one_off", "payback"]

#: Design parameter: the longest payback a recommendation may have (ranking, Task 23).
MAX_PAYBACK_MONTHS = 12
_MICRO = Decimal("0.000001")
#: The percentiles, in tenths (exact count comparisons).
_TENTHS = {"p10": 1, "p50": 5, "p90": 9}


def _q(x: float) -> Decimal:
    return Decimal(repr(float(x))).quantize(_MICRO, rounding=ROUND_HALF_EVEN)


def _key(value: Decimal | None) -> tuple[int, Decimal]:
    return (1, Decimal(0)) if value is None else (0, value)


@dataclass(frozen=True)
class PaybackRange:
    """Payback months at P10, P50 and P90; ``None`` is "never" and sorts above every finite
    value (S44). ``share_never`` is the share of draws that never pay back."""

    p10: Decimal | None
    p50: Decimal | None
    p90: Decimal | None
    share_never: Decimal

    def __post_init__(self) -> None:
        if not _key(self.p10) <= _key(self.p50) <= _key(self.p90):
            raise ValueError(f"payback out of order: {self.p10} {self.p50} {self.p90}")

    def sort_key(self, name: str) -> tuple[int, Decimal]:
        """Sorts "never" after every finite number of months."""
        value: Decimal | None = getattr(self, name)
        return _key(value)


def one_off(
    effort_days: np.ndarray,
    day_rate_usd: Decimal | None,
    dual_run_days: np.ndarray,
    alt_daily_usd: np.ndarray,
) -> np.ndarray | None:
    """The one-off cost per draw, or ``None`` with no day rate (Q11)."""
    if day_rate_usd is None:
        return None
    effort = np.asarray(effort_days, dtype=np.float64) * float(day_rate_usd)
    out: np.ndarray = effort + _cash(dual_run_days, alt_daily_usd)
    return out


def _cash(dual_run_days: np.ndarray, alt_daily_usd: np.ndarray) -> np.ndarray:
    out: np.ndarray = np.asarray(dual_run_days, dtype=np.float64) * np.asarray(
        alt_daily_usd, dtype=np.float64
    )
    return out


def cash_one_off(dual_run_days: np.ndarray, alt_daily_usd: np.ndarray) -> Range:
    """The cash part of the one-off cost (the dual run) as a range."""
    return to_range(_cash(dual_run_days, alt_daily_usd))


def payback(one_off: np.ndarray, monthly_saving: np.ndarray) -> PaybackRange:
    """Payback months per draw as P10/P50/P90 with "never" (module docstring)."""
    cost = np.asarray(one_off, dtype=np.float64)
    saving = np.asarray(monthly_saving, dtype=np.float64)
    if cost.shape != saving.shape or cost.size == 0:
        raise ValueError("one_off and monthly_saving must be non-empty and aligned")
    if not (np.all(np.isfinite(cost)) and np.all(np.isfinite(saving))):
        raise ValueError("payback needs finite one-off costs and savings")
    n = cost.size
    never = saving <= 0
    n_never = int(never.sum())
    finite = cost[~never] / saving[~never]
    got: dict[str, Decimal | None] = {}
    for name, tenths in _TENTHS.items():
        if n_never * 10 >= (10 - tenths) * n:  # share_never >= 1 - q
            got[name] = None
        else:
            # q / (1 - share) of the finite draws, as the module docstring specifies. Under
            # linear interpolation this differs from the q-th of the full sorted array ("never"
            # last) by q x n_never / n_finite positions in the sorted finite draws (under one
            # position; a small relative difference, about 1e-4 in the reviewer's check); the
            # spec takes this form (#173 review round 3 M5).
            q_adj = tenths * n / (10 * (n - n_never))
            got[name] = _q(np.quantile(finite, min(q_adj, 1.0), method=QUANTILE_METHOD))
    p10, p50, p90 = got["p10"], got["p50"], got["p90"]
    if p50 is not None and p10 is not None:
        p10 = min(p10, p50)
    if p90 is not None and p50 is not None:
        p90 = max(p90, p50)
    return PaybackRange(p10, p50, p90, _q(n_never / n))
