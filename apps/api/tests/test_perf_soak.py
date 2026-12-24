"""The soak verdict (ADR-028 §5): latency drift, the connection pool, memory, restarts and dropped
iterations, each with a case that passes, one that fails, and one we could not check (which is
never a pass). A 24-hour soak runs as several legs on GitHub-hosted runners (6-hour job limit):
the first hour comes from the first leg and the last hour from the last."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from cloudoptics.perf import soak

HOUR = 3600.0


def k6(
    first: float | None = 800.0,
    last: float | None = 850.0,
    probe_p99: float | None = 40.0,
    probe_fails: int = 0,
    iterations: int = 5000,
    dropped: int = 0,
) -> dict[str, Any]:
    metrics: dict[str, Any] = {"iterations": {"count": iterations, "rate": 1.0}}
    if first is not None:
        metrics[soak.FIRST] = {"p(95)": first, "avg": first / 2}
    if last is not None:
        metrics[soak.LAST] = {"p(95)": last, "avg": last / 2}
    if probe_p99 is not None:
        metrics[soak.PROBE] = {"p(99)": probe_p99}
        metrics[soak.PROBE_FAILED] = {"passes": probe_fails, "fails": 8000, "value": 0.0}
    if dropped:
        metrics["dropped_iterations"] = {"count": dropped, "rate": 0.01}
    return {"metrics": metrics}


def series(values: list[tuple[float, float]]) -> dict[str, Any]:
    """A DigitalOcean monitoring answer (data.result[].values: [timestamp, "value"])."""
    return {
        "status": "success",
        "data": {
            "resultType": "matrix",
            "result": [
                {
                    "metric": {"app_component": "api", "app_component_instance": "api-0"},
                    "values": [[ts, str(v)] for ts, v in values],
                }
            ],
        },
    }


def memory(early: float, late: float, peak: float | None = None, hours: int = 24) -> dict[str, Any]:
    points = [(t * 300.0, early) for t in range(0, 12 * 2)]
    points += [(t * 300.0, (early + late) / 2) for t in range(12 * 2, 12 * (hours - 1))]
    points += [(t * 300.0, late) for t in range(12 * (hours - 1), 12 * hours + 1)]
    if peak is not None:
        points.append((12 * 300.0 + 1, peak))
    return series(points)


def restarts(start: float, end: float) -> dict[str, Any]:
    return series([(0.0, start), (HOUR, start), (20 * HOUR, end)])


def test_3a_2_a_steady_day_passes() -> None:
    v = soak.judge([k6()], memory(40.0, 44.0), restarts(2, 2))
    assert v.status == "passed", v
    assert v.exit_code == 0
    assert len(v.passed) == 5


def test_latency_drift_over_a_quarter_fails() -> None:
    assert soak.judge([k6(first=800, last=1000)], memory(40, 40), restarts(0, 0)).status == "passed"
    v = soak.judge([k6(first=800, last=1001)], memory(40, 40), restarts(0, 0))
    assert v.status == "failed" and "latency drift" in v.failed[0]


def test_3a_2_either_window_at_the_2_second_bar_fails() -> None:
    v = soak.judge([k6(first=1999, last=2000)], memory(40, 40), restarts(0, 0))
    assert v.status == "failed" and "bar" in v.failed[0]
    assert soak.judge([k6(first=1900, last=1999)], memory(40, 40), restarts(0, 0)).ok


def test_a_slow_or_failing_pool_probe_fails() -> None:
    assert not soak.judge([k6(probe_p99=1000)], memory(40, 40), restarts(0, 0)).ok
    assert soak.judge([k6(probe_p99=999)], memory(40, 40), restarts(0, 0)).ok
    v = soak.judge([k6(probe_fails=1)], memory(40, 40), restarts(0, 0))
    assert not v.ok and "1 failed" in v.failed[0]


def test_memory_growth_or_the_alert_level_fails() -> None:
    assert soak.judge([k6()], memory(40, 50), restarts(0, 0)).ok  # exactly 10 points
    v = soak.judge([k6()], memory(40, 50.5), restarts(0, 0))
    assert not v.ok and v.failed[0].startswith("memory")
    peak = soak.judge([k6()], memory(40, 41, peak=85.0), restarts(0, 0))
    assert not peak.ok and "peak 85.0%" in peak.failed[0]


def test_a_restart_during_the_run_fails() -> None:
    v = soak.judge([k6()], memory(40, 41), restarts(3, 4))
    assert not v.ok and "restarts: 1" in v.failed[0]


def test_dropped_iterations_over_one_percent_fail() -> None:
    assert soak.judge([k6(iterations=9900, dropped=100)], memory(40, 40), restarts(0, 0)).ok
    v = soak.judge([k6(iterations=9899, dropped=101)], memory(40, 40), restarts(0, 0))
    assert not v.ok and "dropped" in v.failed[0]


def test_3a_2_what_we_could_not_read_is_never_a_pass() -> None:
    v = soak.judge([k6(first=None)], None, None)
    assert v.status == "incomplete" and v.exit_code == 3
    assert not v.ok
    assert any(u.startswith("latency drift") for u in v.unchecked)
    assert any(u.startswith("memory") for u in v.unchecked)
    assert any(u.startswith("restarts") for u in v.unchecked)
    # An empty series is not "no growth".
    empty = soak.judge([k6()], series([]), series([]))
    assert empty.status == "incomplete"
    # A failure still wins over what we could not check.
    assert soak.judge([k6(first=800, last=2500)], None, None).status == "failed"


def test_memory_shorter_than_two_hours_is_not_judged() -> None:
    v = soak.judge([k6()], memory(40, 41, hours=1), restarts(0, 0))
    assert any("shorter than two hours" in u for u in v.unchecked)


def test_3a_2_legs_first_hour_from_the_first_leg_last_hour_from_the_last() -> None:
    legs = [
        k6(first=700, last=None, iterations=4000),
        k6(first=None, last=None, probe_p99=300, iterations=4000),
        k6(first=None, last=860, probe_fails=0, iterations=4000, dropped=10),
    ]
    v = soak.judge(legs, memory(40, 41), restarts(0, 0))
    assert v.ok, v
    assert "first hour 700 ms, last hour 860 ms" in v.passed[0]
    assert "/readyz p99 300 ms" in v.passed[1]  # the worst leg
    assert "dropped iterations 10 of 12010" in v.passed[-1]
    drift = soak.judge(
        [k6(first=700, last=None), k6(first=None, last=900)], memory(40, 41), restarts(0, 0)
    )
    assert not drift.ok


def test_main_reads_the_files_and_writes_the_summary(tmp_path: Path) -> None:
    a, b = tmp_path / "leg1.json", tmp_path / "leg2.json"
    a.write_text(json.dumps(k6(last=None)), encoding="utf-8")
    b.write_text(json.dumps(k6(first=None)), encoding="utf-8")
    mem, rst = tmp_path / "m.json", tmp_path / "r.json"
    mem.write_text(json.dumps(memory(40, 41)), encoding="utf-8")
    rst.write_text(json.dumps(restarts(0, 0)), encoding="utf-8")
    out = tmp_path / "summary.md"
    args = ["--k6", str(a), "--k6", str(b), "--memory", str(mem), "--restarts", str(rst)]
    assert soak.main([*args, "--summary", str(out)]) == 0
    assert out.read_text(encoding="utf-8").startswith("## Soak verdict: passed")
    # A missing DigitalOcean file is "couldn't check", exit 3.
    assert soak.main(["--k6", str(a), "--k6", str(b), "--memory", str(tmp_path / "no.json")]) == 3
    assert soak.main(["--k6", str(tmp_path / "missing.json")]) == 3


@pytest.mark.parametrize("bad", ["not json", "[1, 2]"])
def test_unreadable_files_are_not_judged(tmp_path: Path, bad: str) -> None:
    f = tmp_path / "k6.json"
    f.write_text(bad, encoding="utf-8")
    assert soak.main(["--k6", str(f)]) == 3
