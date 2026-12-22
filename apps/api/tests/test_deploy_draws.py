"""Seeded Monte Carlo draws with common random numbers (plan Task 16, ADR-024 §4.7; S44, S49, S50).

Every rate here is made up for the test; none is an AWS price. ``golden_mc.json`` is a
regression pin only; ``test_analytic_percentiles`` is the correctness check."""

from __future__ import annotations

import json
import math
from collections.abc import Sequence
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from cloudoptics.costmap.deploy import draws as dr
from cloudoptics.costmap.deploy.draws import (
    N_DRAWS,
    PROFILE_OUTDATED_STOPPED,
    QUANTILE_METHOD,
    OptionDraws,
    ProfileOutdatedError,
    SharedDraws,
    option_draws,
    shared_draws,
    stable_u32,
    stable_u128,
    to_range,
)
from cloudoptics.costmap.deploy.simulate import (
    GB_S_PER_VCPU_S,
    OptionConfig,
    PriceVector,
    ScalingRule,
    UnitSize,
    cost_vec,
    simulate_vec,
)
from cloudoptics.costmap.deploy.types import Range
from cloudoptics.costmap.profile.calibrate import Z_90, Calibration, calibrate, kv_critical_90
from cloudoptics.costmap.report.copy import REASON_TEXT

FIXTURES = Path(__file__).parent / "fixtures" / "deploy"
WL = "wl:asg:web"
DAYS = 56


def midnight_draws(
    workload_id: str,
    demand: Sequence[float | None],
    weekday: Sequence[bool],
    c: Calibration | None,
    eps_abs: float,
    n: int = N_DRAWS,
) -> SharedDraws:
    """``shared_draws`` for a series that starts at local midnight, as these tests' series do
    (``local_hour`` has no default, #173 review round 3 M2)."""
    hours = [i % 24 for i in range(len(demand))]
    return shared_draws(workload_id, demand, weekday, c, eps_abs, n, local_hour=hours)


def test_local_hour_is_required() -> None:
    """Round 3 M2: a caller must say where local midnight falls."""
    import inspect

    param = inspect.signature(shared_draws).parameters["local_hour"]
    assert param.default is inspect.Parameter.empty
    with pytest.raises(TypeError):
        shared_draws(WL, diurnal(), calendar(), None, 0.0, n=5)  # type: ignore[call-arg]


def calendar(days: int = DAYS, first_weekday: int = 0) -> list[bool]:
    """Per hour: True on Monday-Friday; day 0 is ``first_weekday`` (0 = Monday)."""
    return [((first_weekday + h // 24) % 7) < 5 for h in range(days * 24)]


def diurnal(days: int = DAYS, scale: float = 1.0, weekend: float = 0.4) -> list[float]:
    week = calendar(days)
    return [
        scale
        * (1000.0 + 800.0 * math.sin(2 * math.pi * ((h % 24) - 6) / 24))
        * (1.0 if week[h] else weekend)
        for h in range(days * 24)
    ]


def calib(b: float = 0.2, se_hac: float | None = 0.02, se_ols: float = 0.005) -> Calibration:
    return Calibration(a=360.0, b=b, r2=0.9, se_b=se_ols, n=672, se_b_hac=se_hac)


def lam(**over: object) -> OptionConfig:
    base: dict[str, object] = {
        "option_id": "lambda_event",
        "variant": "x86_64",
        "unit": None,
        "floor_how": (0,) * 168,
        "ceiling": 0,
        "rule": ScalingRule("fixed", None, 0),
        "min_units": 0,
        "mem_gb": None,
        "provisioned_concurrency": 0,
        "front_door": "none",
        "latency_avg_s": 0.0,
    }
    base.update(over)
    return OptionConfig(**base)  # type: ignore[arg-type]


def asg(**over: object) -> OptionConfig:
    base: dict[str, object] = {
        "option_id": "ec2_on_demand",
        "variant": "on_demand",
        "unit": UnitSize(2.0, 8.0, "t3.large"),
        "floor_how": (2,) * 168,
        "ceiling": 40,
        "rule": ScalingRule("target_tracking", 0.5, None),
        "min_units": 2,
        "mem_gb": None,
        "provisioned_concurrency": 0,
        "front_door": "none",
    }
    base.update(over)
    return OptionConfig(**base)  # type: ignore[arg-type]


# Made-up test rates (USD per driver unit); not AWS prices.
PV_ASG = PriceVector((("instance_hours", 0.08),))
PV_LAMBDA = PriceVector((("gb_seconds", 0.0000166667), ("requests", 0.0000002)))


def saving(
    shared: SharedDraws, od: OptionDraws, present: OptionConfig, alt: OptionConfig, c: Calibration
) -> np.ndarray:
    cp = cost_vec(simulate_vec(present, shared.months, c, shared.b, 1.0, od), PV_ASG, shared.eps)
    ca = cost_vec(simulate_vec(alt, shared.months, c, shared.b, 1.0, od), PV_LAMBDA, shared.eps)
    out: np.ndarray = cp - ca
    return out


# --- seeds -------------------------------------------------------------------------------


def test_stable_ids_are_sha256_prefixes() -> None:
    import hashlib

    digest = hashlib.sha256(b"wl:asg:web").digest()
    assert stable_u128("wl:asg:web") == int.from_bytes(digest[:16], "big")
    assert stable_u32("wl:asg:web") == int.from_bytes(digest[:4], "big")
    assert stable_u128("a") != stable_u128("b")


def test_seed_independent_of_data() -> None:
    week = calendar()
    a = midnight_draws(WL, diurnal(), week, calib(), 0.03, n=200)
    b = midnight_draws(WL, diurnal(scale=3.0), week, calib(b=0.2), 0.03, n=200)
    # Same ids, different demand: the random stream is in the same state, so b and ε (drawn
    # after the traffic months) are identical, and the months differ only by the demand.
    assert np.array_equal(a.b, b.b)
    assert np.array_equal(a.eps, b.eps)
    assert np.allclose(a.months * 3.0, b.months)
    # A different workload id gives a different stream.
    c = midnight_draws("wl:asg:other", diurnal(), week, calib(), 0.03, n=200)
    assert not np.array_equal(a.eps, c.eps)
    # The option stream does not read data either.
    o1 = option_draws(WL, "lambda_event", (2.0, 4.0, 8.0), (1.0, 3.0), n=200)
    o2 = option_draws(WL, "lambda_event", (5.0, 9.0, 20.0), (2.0, 6.0), n=200)
    assert np.array_equal(o1.mem_gb, o2.mem_gb)
    assert np.array_equal(o1.cache_hit, o2.cache_hit)


def test_shared_draws_identical_across_options() -> None:
    week = calendar()
    a = midnight_draws(WL, diurnal(), week, calib(), 0.03)
    b = midnight_draws(WL, diurnal(), week, calib(), 0.03)
    assert a.months.shape == (N_DRAWS, 720)
    assert np.array_equal(a.months, b.months)
    assert np.array_equal(a.b, b.b)
    assert np.array_equal(a.eps, b.eps)


def test_option_draws_differ_by_option() -> None:
    a = option_draws(WL, "lambda_event", (2.0, 4.0, 8.0), (1.0, 3.0))
    b = option_draws(WL, "ecs_fargate", (2.0, 4.0, 8.0), (1.0, 3.0))
    again = option_draws(WL, "lambda_event", (2.0, 4.0, 8.0), (1.0, 3.0))
    assert not np.array_equal(a.cache_hit, b.cache_hit)
    assert np.array_equal(a.cache_hit, again.cache_hit)
    assert set(np.unique(a.mem_gb)) == {0.5, 1.0, 2.0}
    assert a.cache_hit.min() >= 0.5 and a.cache_hit.max() <= 0.95
    assert a.lmi_conc.min() >= 1.0 and a.lmi_conc.max() <= 4.0
    assert a.effort_days.min() >= 2.0 and a.effort_days.max() <= 8.0
    # Triangular with mode 4 on [2, 8]: mean (2 + 4 + 8) / 3.
    assert float(a.effort_days.mean()) == pytest.approx(14 / 3, rel=0.03)
    assert a.dual_run_days.min() >= 1.0 and a.dual_run_days.max() <= 3.0
    # A degenerate range is a constant, not an error.
    flat = option_draws(WL, "lambda_event", (3.0, 3.0, 3.0), (2.0, 2.0), n=10)
    assert np.all(flat.effort_days == 3.0) and np.all(flat.dual_run_days == 2.0)
    with pytest.raises(ValueError):
        option_draws(WL, "lambda_event", (4.0, 2.0, 8.0), (1.0, 3.0))


def test_bootstrap_keeps_weekday_and_weekend_apart() -> None:
    # Weekday hours carry 1, weekend hours 1000: any mixing shows at once.
    week = calendar(first_weekday=2)  # the series starts on a Wednesday
    demand = [1.0 if w else 1000.0 for w in week]
    got = midnight_draws(WL, demand, week, None, 0.0, n=300)
    month_week = np.array(week[-720:])
    assert np.all(got.months[:, month_week] == 1.0)
    assert np.all(got.months[:, ~month_week] == 1000.0)
    # The days are whole: each drawn day is one source day (24 hours in order).
    hours = np.arange(56 * 24, dtype=float)
    got = midnight_draws(WL, list(hours), week, None, 0.0, n=50)
    days = got.months.reshape(50, 30, 24)
    assert np.all(np.diff(days, axis=2) == 1.0)
    assert np.all(days[:, :, 0] % 24 == 0)
    # More than one source day is used per stratum (a bootstrap, not a copy).
    assert len(np.unique(days[:, :, 0])) > 30


def test_missing_hours_are_zero_and_partial_day_dropped() -> None:
    week = calendar(days=57)[5:]  # a partial first day of 19 hours
    demand: list[float | None] = [5.0] * len(week)
    demand[100] = None
    got = midnight_draws(WL, demand, week, None, 0.0, n=20)
    assert got.months.shape == (20, 720)
    assert set(np.unique(got.months)) <= {0.0, 5.0}


def test_days_start_at_local_midnight_and_partial_days_dropped() -> None:
    """#173 review M2: a source day runs from local midnight to the next. The series starts at
    18:00 local and ends at 09:00 local; one day has 23 hours (a clock change). Every local day
    has its own constant value, so a day cut anywhere but at midnight mixes two values. The
    partial first and last days and the 23-hour day are never drawn."""
    local_hour: list[int] = []
    demand: list[float | None] = []
    weekday: list[bool] = []
    day_value = 0.0
    hour, day = 18, 0
    while len(local_hour) < 58 * 24:
        if hour == 0:
            day += 1
        if day == 20 and hour == 2:  # the clock jumps from 01:59 to 03:00
            hour = 3
        local_hour.append(hour)
        day_value = 1000.0 if day == 20 else float(day)
        demand.append(day_value)
        weekday.append(day % 7 < 5)
        hour = (hour + 1) % 24
    # End at 09:00 local: the last day is partial.
    while local_hour[-1] != 9:
        local_hour.pop()
        demand.pop()
        weekday.pop()
    last_day = demand[-1]
    got = shared_draws(WL, demand, weekday, None, 0.0, n=200, local_hour=local_hour)
    days = got.months.reshape(200, 30, 24)
    assert np.all(days == days[:, :, :1])  # one source day per drawn day: aligned at midnight
    drawn = set(np.unique(days))
    assert 0.0 not in drawn  # the partial first day (from 18:00)
    assert last_day not in drawn  # the partial last day (to 09:00)
    assert 1000.0 not in drawn  # the 23-hour day


def test_b_truncated_at_zero() -> None:
    got = midnight_draws(WL, diurnal(), calendar(), calib(b=0.01, se_hac=0.05), 0.0)
    assert got.b.min() > 0.0  # truncated, not clipped: no mass piled at 0
    assert float((got.b == 0.0).mean()) == 0.0
    # The truncated normal's mean is above b̂ (mass moved up from below 0).
    assert float(got.b.mean()) > 0.01
    # Far from 0 it is the plain normal with the HAC standard error, not the OLS one.
    far = midnight_draws(WL, diurnal(), calendar(), calib(b=1.0, se_hac=0.05, se_ols=0.001), 0.0)
    assert float(far.b.mean()) == pytest.approx(1.0, abs=0.005)
    assert float(far.b.std()) == pytest.approx(0.05, rel=0.06)
    # No calibration (Lambda, data stores): b is not used and stays 0.
    none = midnight_draws(WL, diurnal(), calendar(), None, 0.0, n=10)
    assert np.all(none.b == 0.0)


def test_calibration_without_hac_error_is_refused() -> None:
    """Draws of b never fall back to the OLS se_b (PR 3 review note). A profile stored before
    the HAC error existed raises a typed error with a reason key the report shows (#173 review
    I4); the text says when it is refreshed."""
    with pytest.raises(ProfileOutdatedError, match="HAC") as raised:
        midnight_draws(WL, diurnal(), calendar(), calib(se_hac=None), 0.0, n=10)
    assert raised.value.reason_key == "profile_outdated"
    assert isinstance(raised.value, ValueError)
    assert "next daily usage check" in REASON_TEXT["profile_outdated"]
    # When the daily check is not running for the account, the text says what to do instead.
    stopped = REASON_TEXT[PROFILE_OUTDATED_STOPPED]
    assert "reconnect" in stopped and "turn" in stopped
    # Over the profiling limit it is never measured again: no refresh promised (round 3 I4).
    over = REASON_TEXT[dr.PROFILE_OUTDATED_OVER_LIMIT]
    assert "profiling limit" in over
    assert "refresh" not in over and "next daily" not in over


def test_eps_uniform_within_bound() -> None:
    got = midnight_draws(WL, diurnal(), calendar(), None, -0.04)
    assert got.eps.min() >= -0.04 and got.eps.max() <= 0.04
    assert float(got.eps.std()) == pytest.approx(0.08 / math.sqrt(12), rel=0.05)


# --- HAC standard error of the slope (PR 3 review note) ------------------------------------


def test_hac_standard_error_matches_known_ar1_slope_variance() -> None:
    """y = a + b x + u with x and u both AR(1), rho = 0.8: the OLS slope's true variance is
    var_u (1 + rho_x rho_u) / (n var_x (1 - rho_x rho_u)), about 4.6 times the OLS formula's.
    The HAC error must track the true spread; the OLS one is too narrow by about half."""
    rho, n, reps = 0.8, 672, 300
    rng = np.random.default_rng(20261222)

    def ar1(size: tuple[int, int]) -> np.ndarray:
        e = rng.standard_normal(size)
        out = np.empty(size)
        out[:, 0] = e[:, 0] / math.sqrt(1 - rho**2)
        for t in range(1, size[1]):
            out[:, t] = rho * out[:, t - 1] + e[:, t]
        return out

    x = 1000.0 + 50.0 * ar1((reps, n))
    u = 30.0 * ar1((reps, n))
    y = 360.0 + 0.2 * x + u
    var_x = 50.0**2 / (1 - rho**2)
    var_u = 30.0**2 / (1 - rho**2)
    true_sd = math.sqrt(var_u / (n * var_x) * (1 + rho * rho) / (1 - rho * rho))
    slopes, hac, ols = [], [], []
    for i in range(reps):
        # calibrate() reads vCPU-seconds = cpu / 100 x units x vcpu x 3600; units = vcpu = 1.
        cal = calibrate(list(y[i] / 36.0), [1.0] * n, 1.0, list(x[i]))
        assert cal is not None and cal.se_b_hac is not None
        slopes.append(cal.b)
        hac.append(cal.se_b_hac)
        ols.append(cal.se_b)
    # The analytic variance is right for this design (so the check below is against the truth).
    assert float(np.std(slopes)) == pytest.approx(true_sd, rel=0.12)
    assert float(np.mean(hac)) / true_sd == pytest.approx(1.0, abs=0.15)
    assert float(np.mean(ols)) / true_sd < 0.6


def _hourly_newey_west(x: np.ndarray, y: np.ndarray, a: float, b: float) -> float:
    """The estimator before #173 review I5: hourly scores of the kept hours treated as
    consecutive, Bartlett lag max(24, Andrews), no small-sample correction."""
    xc = x - x.mean()
    s = xc * (y - a - b * x)
    head, tail = s[:-1], s[1:]
    rho = min(max(float(head @ tail) / float(head @ head), -0.97), 0.97)
    alpha = 4 * rho * rho / ((1 - rho) ** 2 * (1 + rho) ** 2)
    lag = math.ceil(1.1447 * (alpha * len(s)) ** (1 / 3)) if alpha > 0 else 0
    lag = max(1, min(max(lag, 24), len(s) // 4))
    long_run = float(s @ s)
    for j in range(1, lag + 1):
        long_run += 2 * (1 - j / (lag + 1)) * float(s[j:] @ s[:-j])
    n = len(s)
    return math.sqrt(long_run / float(xc @ xc) ** 2 * n / (n - 2))


def _diurnal_ar(
    rng: np.random.Generator, *, phi: float = 0.3, rho: float = 0.5, from_day: int = 0
) -> tuple[list[float], list[float | None], np.ndarray, np.ndarray, np.ndarray]:
    """28 days of hourly demand x and vCPU-seconds y = 5 + 0.2 x + u. The error u has a diurnal
    component whose size follows an AR(1) from day to day (phi) plus an hourly AR(1) (rho);
    10% of hours are missing, and every hour before ``from_day`` (no capacity readings yet)."""
    days = 28
    hours = np.arange(days * 24)
    shape = np.sin(2 * np.pi * (hours % 24) / 24)
    x = 1000.0 * (1 + 0.6 * shape) + rng.normal(0.0, 50.0, hours.size)
    g = np.empty(days)
    g[0] = rng.normal(0.0, 1.0 / math.sqrt(1 - phi**2))
    for k in range(1, days):
        g[k] = phi * g[k - 1] + rng.normal(0.0, 1.0)
    e = np.empty(hours.size)
    e[0] = rng.normal(0.0, 20.0 / math.sqrt(1 - rho**2))
    for t in range(1, hours.size):
        e[t] = rho * e[t - 1] + rng.normal(0.0, 20.0)
    y = 5.0 + 0.2 * x + g[hours // 24] * 30.0 * shape + e
    missing = (rng.random(hours.size) < 0.1) | (hours < from_day * 24)
    r_h: list[float | None] = [None if m else float(v) for m, v in zip(missing, x, strict=True)]
    cpu = [float(v) / 36.0 for v in y]  # vCPU-seconds = cpu / 100 x 1 x 1 x 3600
    return cpu, r_h, x, y, missing


def _hac_runs(reps: int, seed: int, **kw: Any) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    rng = np.random.default_rng(seed)
    slopes, hac, old = [], [], []
    for _ in range(reps):
        cpu, r_h, x, y, missing = _diurnal_ar(rng, **kw)
        cal = calibrate(cpu, [1.0] * len(cpu), 1.0, r_h)
        assert cal is not None and cal.se_b_hac is not None
        slopes.append(cal.b)
        hac.append(cal.se_b_hac)
        keep = ~missing
        old.append(_hourly_newey_west(x[keep], y[keep], cal.a, cal.b))
    return np.array(slopes), np.array(hac), np.array(old)


def test_hac_tracks_day_to_day_diurnal_error_with_missing_hours() -> None:
    """#173 review I5. Scores on the full hourly grid (0 where an hour is missing), summed by
    day, Newey-West over days with a 7-day lag, widened by the Kiefer-Vogelsang fixed-b critical
    value: the mean HAC error is close to the true spread of b over 300 samples (round 3:
    centred well inside the band). The old hourly estimator (missing hours closed up, lag 24)
    is far below it."""
    slopes, hac, old = _hac_runs(300, 20261222)
    true_sd = float(np.std(slopes, ddof=1))
    assert 0.85 <= float(np.mean(hac)) / true_sd <= 1.3
    assert float(np.mean(old)) / true_sd < 0.75


def test_hac_days_trimmed_to_the_data() -> None:
    """Round 3 I5: readings only in the last 7 of the 28 days (group metrics turned on late).
    The days before the first reading are not days of the series: counting them as empty days
    pulled the error down to about a third of the truth."""
    slopes, hac, _ = _hac_runs(300, 7, from_day=21)
    true_sd = float(np.std(slopes, ddof=1))
    assert 0.85 <= float(np.mean(hac)) / true_sd <= 1.4


def test_hac_band_covers_nominal_80_percent() -> None:
    """Round 3 I5: the P10-P90 band b-hat +/- 1.2816 x se_b_hac (what the draws use) holds the
    true b in at least 75% of 600 seeded samples at 28 days (nominal 80%; with the
    Kiefer-Vogelsang critical values about 78%, with round 2's mean rescaling about 73%)."""
    slopes, hac, _ = _hac_runs(600, 11)
    covered = np.abs(slopes - 0.2) <= 1.2816 * hac
    assert float(covered.mean()) >= 0.75


def test_hac_keeps_missing_hours_on_the_grid() -> None:
    """#173 review I5: a missing hour is a 0 score at its own hour, so days stay whole days. The
    HAC error equals a direct computation from the full grid (scores by hour index, daily sums,
    Bartlett lag 7, raw error scaled by the Kiefer-Vogelsang 90% value at b = 8/28 over z_0.9),
    not one with the gaps closed up."""
    rng = np.random.default_rng(11)
    n_h = 28 * 24
    x = 1000.0 + 300.0 * np.sin(2 * np.pi * np.arange(n_h) / 24) + rng.normal(0, 40, n_h)
    y = 5.0 + 0.2 * x + rng.normal(0, 30, n_h)
    missing = rng.random(n_h) < 0.3
    missing[48:66] = True  # most of day 2
    r_h: list[float | None] = [None if m else float(v) for m, v in zip(missing, x, strict=True)]
    cal = calibrate([float(v) / 36.0 for v in y], [1.0] * n_h, 1.0, r_h)
    assert cal is not None and cal.se_b_hac is not None
    keep = ~missing
    xs, ys = x[keep], y[keep]
    xc = xs - xs.mean()
    scores = np.zeros(n_h)
    scores[keep] = xc * (ys - cal.a - cal.b * xs)
    d = scores.reshape(28, 24).sum(axis=1)
    lr = float(d @ d) + sum(2 * (1 - j / 8) * float(d[j:] @ d[:-j]) for j in range(1, 8))
    n = int(keep.sum())
    raw = math.sqrt(lr / float(xc @ xc) ** 2 * n / (n - 2))
    want = raw * kv_critical_90(8 / 28) / Z_90
    assert cal.se_b_hac == pytest.approx(want, rel=1e-6)


def test_hac_equals_ols_order_for_white_noise() -> None:
    rng = np.random.default_rng(7)
    n = 672
    x = 1000.0 + 50.0 * rng.standard_normal(n)
    y = 360.0 + 0.2 * x + 30.0 * rng.standard_normal(n)
    cal = calibrate(list(y / 36.0), [1.0] * n, 1.0, list(x))
    assert cal is not None and cal.se_b_hac is not None
    assert cal.se_b_hac / cal.se_b == pytest.approx(1.0, abs=0.3)


# --- percentiles -----------------------------------------------------------------------------


def test_analytic_percentiles() -> None:
    """Flat demand and a linear cost (cost = rate x b x GB_S_PER_VCPU_S x Σ r_h, no floors):
    with b ~ Normal(mu, sigma) far from 0 the percentiles are mu ± 1.2816 sigma (x rate x Σ r). Each
    Monte Carlo percentile is within 3 standard errors of the closed form."""
    mu, sigma, r, rate = 0.2, 0.01, 1000.0, 0.0000166667
    flat = [r] * (DAYS * 24)
    shared = midnight_draws(WL, flat, calendar(), calib(b=mu, se_hac=sigma), 0.0)
    od = option_draws(WL, "lambda_event", (1.0, 1.0, 1.0), (0.0, 0.0))
    pv = PriceVector((("gb_seconds", rate),))
    cost = cost_vec(simulate_vec(lam(), shared.months, None, shared.b, 1.0, od), pv, shared.eps)
    scale = rate * GB_S_PER_VCPU_S * r * 720
    z = 1.2815515655446004
    phi = math.exp(-z * z / 2) / math.sqrt(2 * math.pi)
    se_tail = math.sqrt(0.1 * 0.9 / N_DRAWS) / (phi / sigma) * scale
    se_mid = math.sqrt(0.25 / N_DRAWS) / (1 / (sigma * math.sqrt(2 * math.pi))) * scale
    got = to_range(cost)
    assert abs(float(got.p10) - (mu - z * sigma) * scale) < 3 * se_tail
    assert abs(float(got.p50) - mu * scale) < 3 * se_mid
    assert abs(float(got.p90) - (mu + z * sigma) * scale) < 3 * se_tail

    # ε alone: b fixed, cost x (1 + ε), ε ~ U[-0.05, 0.05] -> P10/P90 = cost x (1 -/+ 0.04).
    shared = midnight_draws(WL, flat, calendar(), calib(b=mu, se_hac=0.0), 0.05)
    cost = cost_vec(simulate_vec(lam(), shared.months, None, shared.b, 1.0, od), pv, shared.eps)
    base = mu * scale
    se_u = math.sqrt(0.1 * 0.9 / N_DRAWS) * 0.1 * base  # density of ε is 1 / 0.1
    got = to_range(cost)
    assert abs(float(got.p10) - base * 0.96) < 3 * se_u
    assert abs(float(got.p90) - base * 1.04) < 3 * se_u


def test_eps_cancels_in_saving_so_spread_comes_from_option_draws() -> None:
    """ε is shared, so it scales the saving by (1 + ε) and never widens it on its own; the
    saving's P10 moves with the option draws (mem_gb), not with |ε|."""
    present = asg()
    alt = lam(latency_avg_s=0.12)
    c = calib(se_hac=0.0)
    od = option_draws(WL, "lambda_event", (1.0, 2.0, 3.0), (1.0, 2.0))

    def p10_p50(eps_abs: float, mem: tuple[float, ...] = (0.5, 1.0, 2.0)) -> tuple[float, float]:
        shared = midnight_draws(WL, diurnal(), calendar(), c, eps_abs)
        o = option_draws(WL, "lambda_event", (1.0, 2.0, 3.0), (1.0, 2.0), mem_choices=mem)
        got = to_range(saving(shared, o, present, alt, c))
        return float(got.p10), float(got.p50)

    narrow_p10, p50 = p10_p50(0.01)
    wide_p10, _ = p10_p50(0.05)
    assert abs(wide_p10 - narrow_p10) < 0.05 * abs(p50)
    mem_p10, _ = p10_p50(0.01, mem=(0.5, 1.0, 2.0, 4.0, 8.0))
    assert abs(mem_p10 - narrow_p10) > abs(wide_p10 - narrow_p10)
    assert od.mem_gb.shape == (N_DRAWS,)


def test_range_ordered_after_quantising() -> None:
    rng = np.random.default_rng(3)
    for _ in range(200):
        values = rng.normal(0, 1e-7, size=rng.integers(1, 50))
        got = to_range(values)
        assert got.p10 <= got.p50 <= got.p90
        assert got.p50.as_tuple().exponent == -6
    same = to_range(np.full(10, 1.0000005))
    assert same == Range(Decimal("1.000000"), Decimal("1.000000"), Decimal("1.000000"))
    with pytest.raises(ValueError):
        to_range(np.array([1.0, float("nan")]))
    with pytest.raises(ValueError):
        to_range(np.array([]))


def test_range_forced_into_order(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(np, "quantile", lambda *a, **k: np.array([2.0, 1.0, 0.5]))
    got = to_range(np.array([1.0]))
    assert got.p10 <= got.p50 <= got.p90


def golden_inputs() -> tuple[SharedDraws, OptionDraws, OptionConfig, OptionConfig, Calibration]:
    c = calib(b=0.2, se_hac=0.02)
    shared = midnight_draws("golden:asg:web", diurnal(), calendar(), c, 0.03)
    od = option_draws("golden:asg:web", "lambda_event", (3.0, 5.0, 10.0), (2.0, 5.0))
    return shared, od, asg(), lam(latency_avg_s=0.12), c


def test_golden_percentiles_to_the_cent() -> None:
    """Regression pin (S49): proves the numbers don't move, not that they are right."""
    golden: dict[str, Any] = json.loads((FIXTURES / "golden_mc.json").read_text(encoding="utf-8"))
    assert np.__version__ == golden["numpy"], "numpy moved: regenerate golden_mc.json on purpose"
    assert golden["quantile_method"] == QUANTILE_METHOD and golden["n"] == N_DRAWS
    shared, od, present, alt, c = golden_inputs()
    got = to_range(saving(shared, od, present, alt, c))
    for key in ("p10", "p50", "p90"):
        assert abs(getattr(got, key) - Decimal(golden["saving"][key])) < Decimal("0.01"), key


def test_method_recorded() -> None:
    m = dr.method()
    assert m == {
        "n_draws": N_DRAWS,
        "quantile_method": "linear",
        "numpy": np.__version__,
        "bit_generator": "PCG64",
        "b_error": "newey_west",
    }


def test_shapes_and_frozen() -> None:
    shared = midnight_draws(WL, diurnal(), calendar(), calib(), 0.03, n=5)
    with pytest.raises(AttributeError):
        shared.b = np.zeros(5)  # type: ignore[misc]
    assert replace(shared, eps=np.zeros(5)).eps.sum() == 0
