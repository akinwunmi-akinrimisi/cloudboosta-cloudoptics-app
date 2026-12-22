"""Payback with "never" (plan Task 18, ADR-024 §4.8; S44: "never" sorts above every finite value).

Every amount here is made up for the test."""

from __future__ import annotations

import ast
import inspect
from decimal import Decimal
from pathlib import Path

import numpy as np
import pytest

from cloudoptics.costmap.deploy.draws import QUANTILE_METHOD
from cloudoptics.costmap.deploy.payback import (
    MAX_PAYBACK_MONTHS,
    PaybackRange,
    cash_one_off,
    one_off,
    payback,
)
from cloudoptics.costmap.deploy.types import Range

D = Decimal


def test_payback_never_ordering() -> None:
    """60% of draws save nothing: P50 and P90 are "never", P10 finite; "never" sorts after
    11.9 months."""
    n = 1000
    saving = np.where(np.arange(n) < 600, -5.0, 100.0)
    cost = np.full(n, 1190.0)  # 11.9 months where it pays back
    got = payback(cost, saving)
    assert got.p50 is None and got.p90 is None
    assert got.p10 == D("11.900000")
    assert got.share_never == D("0.600000")
    assert got.sort_key("p10") < got.sort_key("p50") == got.sort_key("p90")
    assert MAX_PAYBACK_MONTHS == 12


def test_payback_with_over_ten_percent_never_has_no_nan() -> None:
    """15% non-positive draws: P90 is "never"; P10 and P50 are the 0.10/0.85 and 0.50/0.85
    quantiles of the finite draws; no NaN anywhere (review I12)."""
    rng = np.random.default_rng(5)
    n = 2000
    saving = rng.uniform(50, 150, n)
    never = rng.permutation(n)[:300]
    saving[never] = rng.uniform(-20, 0, 300)
    saving[never[:10]] = 0.0  # exactly zero saves nothing too
    cost = rng.uniform(500, 1500, n)
    got = payback(cost, saving)
    assert got.p90 is None
    finite = cost[saving > 0] / saving[saving > 0]
    for value, q in ((got.p10, 0.10), (got.p50, 0.50)):
        want = np.quantile(finite, q / 0.85, method=QUANTILE_METHOD)
        assert value is not None and not value.is_nan()
        assert float(value) == pytest.approx(float(want), abs=1e-6)
    assert got.share_never == D("0.150000")

    # 0% never: an ordinary range.
    ok = payback(cost[saving > 0], saving[saving > 0])
    assert ok.share_never == 0 and None not in (ok.p10, ok.p50, ok.p90)
    assert ok.p10 <= ok.p50 <= ok.p90  # type: ignore[operator]
    # 100% never: every percentile is "never".
    allnever = payback(cost, -np.abs(saving))
    assert (allnever.p10, allnever.p50, allnever.p90) == (None, None, None)
    assert allnever.share_never == D("1.000000")
    # Infinities or NaN in the inputs are refused, never passed to np.quantile.
    with pytest.raises(ValueError):
        payback(np.array([1.0, np.inf]), np.array([1.0, 1.0]))
    with pytest.raises(ValueError):
        payback(np.array([1.0, 1.0]), np.array([np.nan, 1.0]))


def test_payback_boundaries() -> None:
    # Exactly 10% never: P90 is "never" (>= 1 - q); exactly 50%: P50 is "never".
    saving = np.array([-1.0] + [10.0] * 9)
    got = payback(np.full(10, 10.0), saving)
    assert got.p90 is None and got.p50 is not None
    saving = np.array([-1.0] * 5 + [10.0] * 5)
    got = payback(np.full(10, 10.0), saving)
    assert got.p50 is None and got.p10 is not None


def test_dual_run_counts_alternative_only() -> None:
    """one_off = effort x day rate + dual-run days x the alternative's daily cost; the present is
    paid anyway and never enters."""
    effort = np.array([2.0, 4.0])
    dual = np.array([3.0, 5.0])
    alt_daily = np.array([10.0, 20.0])
    got = one_off(effort, D("500"), dual, alt_daily)
    assert got is not None
    assert np.allclose(got, [2 * 500 + 3 * 10, 4 * 500 + 5 * 20])
    cash = cash_one_off(dual, alt_daily)
    assert cash == Range(D("37.000000"), D("65.000000"), D("93.000000"))


def test_stranded_commitment_not_in_payback() -> None:
    """X19 (#173 review I2): the commitment lost after a move already lowers the monthly saving,
    so it is not a one-off as well. $100/month lost for 6 months ($600 stranded, reported on its
    own) and a $400/month net saving: payback = effort cost / 400, not (effort + 600) / 400."""
    n = 10
    effort_days = np.full(n, 2.0)
    got = one_off(effort_days, D("500"), np.zeros(n), np.full(n, 50.0))
    assert got is not None
    net_saving = np.full(n, 500.0 - 100.0)  # the $100/month lost is already in the saving
    months = payback(got, net_saving)
    assert months.p50 == D("2.500000")  # 1000 / 400
    assert months.p10 == months.p90 == D("2.500000")


COSTMAP = Path(__file__).parents[1] / "src" / "cloudoptics" / "costmap"
ONE_OFF_ASSEMBLERS = frozenset({"one_off", "cash_one_off", "payback"})


def test_stranded_total_never_reaches_the_one_off() -> None:
    """#173 review round 3 I2/X19 guard at the callers: ``one_off`` takes no commitment input,
    and no function in the cost map that assembles the one-off or the payback (calls
    ``one_off``, ``cash_one_off`` or ``payback``) reads ``stranded_usd``. The stranded total
    is reported on its own; its monthly loss is already in the saving."""
    assert list(inspect.signature(one_off).parameters) == [
        "effort_days",
        "day_rate_usd",
        "dual_run_days",
        "alt_daily_usd",
    ]
    offenders: list[str] = []
    for path in sorted(COSTMAP.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for fn in ast.walk(tree):
            if not isinstance(fn, ast.FunctionDef | ast.AsyncFunctionDef):
                continue
            called = {
                n.func.id if isinstance(n.func, ast.Name) else getattr(n.func, "attr", "")
                for n in ast.walk(fn)
                if isinstance(n, ast.Call)
            }
            if not called & ONE_OFF_ASSEMBLERS:
                continue
            reads = {n.attr for n in ast.walk(fn) if isinstance(n, ast.Attribute)} | {
                n.id for n in ast.walk(fn) if isinstance(n, ast.Name)
            }
            if "stranded_usd" in reads:
                offenders.append(f"{path.relative_to(COSTMAP)}:{fn.name}")
    assert offenders == []


def test_no_day_rate_gives_days_and_cash_only() -> None:
    effort = np.array([2.0, 4.0, 6.0])
    dual = np.array([1.0, 1.0, 1.0])
    alt_daily = np.array([10.0, 10.0, 10.0])
    assert one_off(effort, None, dual, alt_daily) is None
    cash = cash_one_off(dual, alt_daily)
    assert cash == Range(D("10.000000"), D("10.000000"), D("10.000000"))


def test_payback_range_type() -> None:
    got = PaybackRange(D("1"), None, None, D("0.5"))
    assert got.sort_key("p10") < got.sort_key("p50")
    with pytest.raises(ValueError):
        PaybackRange(None, D("1"), None, D("0.6"))  # "never" below a finite value is out of order
