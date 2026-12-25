"""The soak verdict (ADR-028 §5): latency drift, readiness, memory, restarts and dropped
iterations, each with a case that passes, one that fails, and one we could not check (which is
never a pass). A 24-hour soak runs as several legs on GitHub-hosted runners (6-hour job limit):
the first hour comes from the first leg and the last hour from the last, and a leg that is
missing, or a run whose legs did not all succeed, is never judged as a whole day."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
import yaml

from cloudoptics.perf import soak, workload

# The performance tests (3a-2).
# CI runs this module's tests alone in the timing shard (docs/11f §1.7).
pytestmark = pytest.mark.timing

HOUR = 3600.0
ROOT = Path(__file__).resolve().parents[3]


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


def series(*runs: list[tuple[float, Any]]) -> dict[str, Any]:
    """A DigitalOcean monitoring answer (data.result[].values: [timestamp, "value"]), one
    series per instance (app_component_instance api-0, api-1, ...)."""
    return {
        "status": "success",
        "data": {
            "resultType": "matrix",
            "result": [
                {
                    "metric": {"app_component": "api", "app_component_instance": f"api-{i}"},
                    "values": [[ts, str(v)] for ts, v in values],
                }
                for i, values in enumerate(runs)
            ],
        },
    }


RUN = (0.0, 24 * HOUR)  # the run's start and end (the legs' started.txt and ended.txt)


def memory(early: float, late: float, peak: float | None = None, hours: int = 24) -> dict[str, Any]:
    points = [(t * 300.0, early) for t in range(0, 12 * 2)]
    points += [(t * 300.0, (early + late) / 2) for t in range(12 * 2, 12 * (hours - 1))]
    points += [(t * 300.0, late) for t in range(12 * (hours - 1), 12 * hours + 1)]
    if peak is not None:
        points.append((12 * 300.0 + 1, peak))
    return series(sorted(points))


def readings(*values: Any, start: float = 0.0, end: float = 24 * HOUR) -> list[tuple[float, Any]]:
    """Readings every 2 minutes from ``start`` to ``end``, ``values`` spread evenly over them
    (all "0" when none are given)."""
    vals = list(values) or [0]
    n = int((end - start) // 120) + 1
    return [(start + t * 120.0, vals[min(t * len(vals) // n, len(vals) - 1)]) for t in range(n)]


def restarts(*values: Any) -> dict[str, Any]:
    return series(readings(*values))


def judge(legs: list[dict[str, Any]], mem: Any, rst: Any, **kw: Any) -> soak.SoakVerdict:
    return soak.judge(legs, mem, rst, run=kw.pop("run", RUN), **kw)


def test_3a_2_a_steady_day_passes() -> None:
    v = judge([k6()], memory(40.0, 44.0), restarts())
    assert v.status == "passed", v
    assert v.exit_code == 0
    assert len(v.passed) == 5


def test_latency_drift_over_a_quarter_fails() -> None:
    assert judge([k6(first=800, last=1000)], memory(40, 40), restarts()).status == "passed"
    v = judge([k6(first=800, last=1001)], memory(40, 40), restarts())
    assert v.status == "failed" and "latency drift" in v.failed[0]


def test_3a_2_either_window_at_the_runner_bar_fails() -> None:
    """k6 runs on a GitHub-hosted runner, closer to London than Lagos is: the bar it checks
    is 2 s less the round trips a Lagos user has on top (workload.runner_bar_ms)."""
    bar = workload.runner_bar_ms()
    assert soak.BAR_MS == bar == 1_750
    v = judge([k6(first=bar - 1, last=bar)], memory(40, 40), restarts())
    assert v.status == "failed" and "bar" in v.failed[0]
    assert judge([k6(first=bar - 100, last=bar - 1)], memory(40, 40), restarts()).ok


def test_a_slow_or_failing_pool_probe_fails() -> None:
    assert not judge([k6(probe_p99=1000)], memory(40, 40), restarts()).ok
    assert judge([k6(probe_p99=999)], memory(40, 40), restarts()).ok
    v = judge([k6(probe_fails=1)], memory(40, 40), restarts())
    assert not v.ok and "1 failed" in v.failed[0]


def test_memory_growth_or_the_alert_level_fails() -> None:
    assert judge([k6()], memory(40, 50), restarts()).ok  # exactly 10 points
    v = judge([k6()], memory(40, 50.5), restarts())
    assert not v.ok and v.failed[0].startswith("memory")
    peak = judge([k6()], memory(40, 41, peak=85.0), restarts())
    assert not peak.ok and "peak 85.0%" in peak.failed[0]


def test_dropped_iterations_over_one_percent_fail() -> None:
    assert judge([k6(iterations=9900, dropped=100)], memory(40, 40), restarts()).ok
    v = judge([k6(iterations=9899, dropped=101)], memory(40, 40), restarts())
    assert not v.ok and "dropped" in v.failed[0]


def test_3a_2_what_we_could_not_read_is_never_a_pass() -> None:
    v = judge([k6(first=None)], None, None)
    assert v.status == "incomplete" and v.exit_code == 3
    assert not v.ok
    assert any(u.startswith("latency drift") for u in v.unchecked)
    assert any(u.startswith("memory") for u in v.unchecked)
    assert any(u.startswith("restarts") for u in v.unchecked)
    # An empty series is not "no growth".
    empty = judge([k6()], series(), series())
    assert empty.status == "incomplete"
    # A failure still wins over what we could not check.
    assert judge([k6(first=800, last=2500)], None, None).status == "failed"


def test_memory_shorter_than_two_hours_is_not_judged() -> None:
    v = judge([k6()], memory(40, 41, hours=1), series(readings(end=HOUR)), run=(0.0, HOUR))
    assert any("shorter than two hours" in u for u in v.unchecked)


# --- restarts: only a series of zeros passes (review S2) -------------------------------------


def test_3a_2_restarts_pass_only_when_every_reading_of_every_instance_is_zero() -> None:
    """Whether DigitalOcean's restart_count counts per interval or since the instance started
    is not documented (API reference, 24 Dec 2026), so a growth test (last minus first) can
    read a restart as 0: one in the first interval, or a new instance's own series. Until the
    meaning is checked against a known restart, only all zeros pass; anything else is
    "couldn't check", never a pass or a guess."""
    two = series(readings(), readings())
    assert judge([k6()], memory(40, 41), two).ok
    for name, answer in {
        "a restart in the first interval": restarts(1, 1, 1, 1),
        "a count that grew": restarts(3, 4),
        "a steady non-zero count": restarts(2, 2),
        "a restart mid-run, then zeros": restarts(0, 1, 0),
        "an instance that restarted early": series(readings(), readings(1, 0, 0)),
        "a second instance with its own series": series(readings(), readings(1)),
        "a new instance from mid-run": series(
            readings(end=12 * HOUR), readings(0, start=12 * HOUR)
        ),
    }.items():
        v = judge([k6()], memory(40, 41), answer)
        if name == "a new instance from mid-run":
            assert v.ok, (name, v)  # zeros only, and together they cover the run
            continue
        assert v.status == "incomplete", (name, v)
        assert any(u.startswith("restarts") for u in v.unchecked), name
        assert not any(p.startswith("restarts") for p in v.passed), name


@pytest.mark.parametrize("bad", ["NaN", "nan", "+Inf", "-Inf", "", "x", None])
def test_3a_2_a_value_that_is_not_a_number_is_unreadable(bad: Any) -> None:
    """NaN compares false with everything, so a NaN memory reading passed both limits and
    showed "nan%". A value that is not a finite number makes the series unreadable."""
    mem = memory(40, 41)
    mem["data"]["result"][0]["values"][50][1] = bad
    v = judge([k6()], mem, restarts())
    assert v.status == "incomplete", v
    assert any(u.startswith("memory") and "not a number" in u for u in v.unchecked)
    assert not any("nan" in p.lower() for p in v.passed + v.failed)
    rst = restarts()
    rst["data"]["result"][0]["values"][3][1] = bad
    r = judge([k6()], memory(40, 41), rst)
    assert r.status == "incomplete" and any(u.startswith("restarts") for u in r.unchecked)


@pytest.mark.parametrize(
    "answer",
    [
        {"status": "success"},
        {"data": {"result": "x"}},
        {"data": {"result": [{"values": [[1, "1", "2"]]}]}},
        {"data": {"result": [{"values": "x"}]}},
        {"data": {"result": [{"values": [["t", "1"]]}]}},
    ],
)
def test_a_series_not_in_the_documented_shape_is_unreadable(answer: dict[str, Any]) -> None:
    v = judge([k6()], answer, answer)
    assert v.status == "incomplete"
    assert any(u.startswith("memory") for u in v.unchecked)
    assert any(u.startswith("restarts") for u in v.unchecked)


def test_3a_2_a_series_that_does_not_cover_the_run_is_not_judged() -> None:
    """Memory and restarts are judged only when DigitalOcean's readings reach from the run's
    start to its end (within 10 minutes): a series that starts late or stops early could
    miss the growth, or the restart, that matters."""
    late = series([(t, v) for t, v in readings(40) if t >= 2 * HOUR])
    early = series([(t, v) for t, v in readings(40) if t <= 20 * HOUR])
    for answer in (late, early):
        v = judge([k6()], answer, restarts())
        assert v.status == "incomplete"
        assert any(u.startswith("memory") and "cover" in u for u in v.unchecked)
        r = judge([k6()], memory(40, 41), series([(t, 0) for t, _ in answer_points(answer)]))
        assert r.status == "incomplete"
        assert any(u.startswith("restarts") and "cover" in u for u in r.unchecked)
    # 10 minutes either side is close enough (DigitalOcean reads every 2 minutes or so).
    near = series(readings(40, start=600.0, end=24 * HOUR - 600.0))
    assert judge([k6()], near, restarts()).ok
    # Without the run's start and end, coverage cannot be checked.
    none = soak.judge([k6()], memory(40, 41), restarts(), run=None)
    assert none.status == "incomplete"
    assert any("start and end" in u for u in none.unchecked)


def answer_points(answer: dict[str, Any]) -> list[tuple[float, Any]]:
    return [(float(t), v) for t, v in answer["data"]["result"][0]["values"]]


# --- the legs and the run as a whole (review S1) --------------------------------------------


def test_3a_2_legs_first_hour_from_the_first_leg_last_hour_from_the_last() -> None:
    legs = [
        k6(first=700, last=None, iterations=4000),
        k6(first=None, last=None, probe_p99=300, iterations=4000),
        k6(first=None, last=860, probe_fails=0, iterations=4000, dropped=10),
    ]
    v = judge(legs, memory(40, 41), restarts())
    assert v.ok, v
    assert "first hour 700 ms, last hour 860 ms" in v.passed[0]
    assert "/readyz p99 300 ms" in v.passed[1]  # the worst leg
    assert "dropped iterations 10 of 12010" in v.passed[-1]
    drift = judge([k6(first=700, last=None), k6(first=None, last=900)], memory(40, 41), restarts())
    assert not drift.ok


@pytest.mark.parametrize("result", ["failure", "cancelled", "skipped", ""])
def test_3a_2_a_run_whose_legs_did_not_all_succeed_is_incomplete(result: str) -> None:
    """If leg 3 of 5 fails or is cancelled, fail-fast stops legs 4 and 5: judging the legs
    that ran would take "the last hour" from hour 15 and could say "passed"."""
    v = judge([k6()], memory(40, 41), restarts(), run_result=result)
    assert v.status == "incomplete" and not v.ok
    assert any(u.startswith("the run") for u in v.unchecked)
    assert judge([k6()], memory(40, 41), restarts(), run_result="success").ok


def write_legs(root: Path, present: dict[int, dict[str, Any]], times: bool = True) -> None:
    for n, summary in present.items():
        leg = root / f"load-staging-leg-{n}"
        leg.mkdir(parents=True)
        (leg / f"k6-leg-{n}.json").write_text(json.dumps(summary), encoding="utf-8")
        if times:
            (leg / "started.txt").write_text(f"{int((n - 1) * 5 * HOUR)}\n", encoding="utf-8")
            (leg / "ended.txt").write_text(f"{int(n * 5 * HOUR - 60)}\n", encoding="utf-8")


def test_3a_2_every_expected_leg_is_read_and_a_missing_one_is_incomplete(tmp_path: Path) -> None:
    """The workflow names every leg the plan made, not the ones that left a file."""
    legs = tmp_path / "legs"
    write_legs(legs, {1: k6(last=None), 2: k6(first=None, last=None), 4: k6(first=None)})
    out = tmp_path / "summary.md"
    code = soak.main(
        ["--legs-dir", str(legs), "--expected-legs", "[1, 2, 3, 4]", "--summary", str(out)]
    )
    assert code == 3
    text = out.read_text(encoding="utf-8")
    assert text.startswith("## Soak verdict: incomplete")
    assert "leg 3" in text
    assert "passed" not in text.splitlines()[0]


def test_main_reads_every_leg_and_the_run_times(tmp_path: Path) -> None:
    legs = tmp_path / "legs"
    write_legs(legs, {1: k6(last=None), 2: k6(first=None)})
    mem, rst = tmp_path / "m.json", tmp_path / "r.json"
    mem.write_text(json.dumps(memory(40, 41, hours=10)), encoding="utf-8")
    rst.write_text(json.dumps(series(readings(end=10 * HOUR))), encoding="utf-8")
    out = tmp_path / "summary.md"
    args = ["--legs-dir", str(legs), "--expected-legs", "[1,2]", "--memory", str(mem)]
    args += ["--restarts", str(rst), "--run-result", "success", "--summary", str(out)]
    assert soak.main(args) == 0, out.read_text(encoding="utf-8")
    assert out.read_text(encoding="utf-8").startswith("## Soak verdict: passed")
    # The same files after a run that did not succeed: incomplete.
    assert soak.main([*args[:-4], "--run-result", "failure"]) == 3
    # Without the legs' times, memory and restarts cannot be placed in the run.
    for leg in legs.iterdir():
        (leg / "started.txt").unlink()
    assert soak.main(args) == 3


def test_main_with_k6_files_and_missing_digitalocean_files(tmp_path: Path) -> None:
    a, b = tmp_path / "leg1.json", tmp_path / "leg2.json"
    a.write_text(json.dumps(k6(last=None)), encoding="utf-8")
    b.write_text(json.dumps(k6(first=None)), encoding="utf-8")
    # A missing DigitalOcean file is "couldn't check", exit 3.
    assert soak.main(["--k6", str(a), "--k6", str(b), "--memory", str(tmp_path / "no.json")]) == 3
    assert soak.main(["--k6", str(tmp_path / "missing.json")]) == 3


@pytest.mark.parametrize("bad", ["not json", "[1, 2]"])
def test_unreadable_files_are_not_judged(tmp_path: Path, bad: str) -> None:
    f = tmp_path / "k6.json"
    f.write_text(bad, encoding="utf-8")
    out = tmp_path / "summary.md"
    assert soak.main(["--k6", str(f), "--summary", str(out)]) == 3
    assert out.read_text(encoding="utf-8").startswith("## Soak verdict: incomplete")


def test_3a_2_the_workflow_hands_every_leg_and_the_run_result_to_the_verdict() -> None:
    """load-soak.yml's verdict passes the plan's leg list and the staging job's result to
    soak.py, which reads every leg itself; no shell test may drop a missing leg."""
    flow = yaml.safe_load((ROOT / ".github/workflows/load-soak.yml").read_text(encoding="utf-8"))
    job = flow["jobs"]["verdict"]
    step = next(s for s in job["steps"] if s.get("name") == "Verdict")
    script = step["run"]
    assert "cloudoptics.perf.soak" in script
    assert '--expected-legs "$LEGS"' in script and "--legs-dir legs" in script
    assert step["env"]["LEGS"] == "${{ needs.plan.outputs.legs }}"
    assert step["env"]["RUN_RESULT"] == "${{ needs.staging.result }}"
    assert '--run-result "$RUN_RESULT"' in script
    assert "--k6" not in script and "[ -f" not in script
    # The memory and restart answers are handed over whether or not they were fetched.
    assert "--memory memory_percentage.json" in script
    assert "--restarts restart_count.json" in script
    # The monitoring token is a read-only one from the staging environment (RB-24 step 5),
    # not the repository's DIGITALOCEAN_TOKEN that deploys staging.
    assert job["environment"] == "staging"
    fetch = next(s for s in job["steps"] if "monitoring API" in s.get("name", ""))
    assert fetch["env"]["TOKEN"] == "${{ secrets.DIGITALOCEAN_MONITORING_TOKEN }}"  # noqa: S105
    assert "DIGITALOCEAN_TOKEN }}" not in json.dumps(flow["jobs"])


def busy_leg(busy: int | None, wait_p95: float | None, **kw: Any) -> dict[str, Any]:
    leg = k6(**kw)
    if busy is not None:
        leg["metrics"][soak.BUSY] = {"count": busy, "rate": busy / 3600}
    if wait_p95 is not None:
        leg["metrics"][soak.DB_WAIT] = {"p(95)": wait_p95, "max": wait_p95 * 4}
    return leg


def test_3a_2d_the_soak_records_busy_answers_and_the_connection_wait_without_judging() -> None:
    """Since PR #203 a request that waits 5 s for a connection gets a 503 "busy" answer and
    every response says how long it waited (ADR-029 §4 and §9). load-3x fails on them; the soak
    records them for RB-24 step 11.4 (ADR-028 §5): added up over the legs, the worst leg's
    p95, and never part of passed, failed or couldn't check."""
    assert (soak.BUSY, soak.DB_WAIT) == ("busy_answers", "db_wait_ms")
    legs = [
        busy_leg(0, 3.5, last=None),
        busy_leg(2, 41.0, first=None, last=None),
        busy_leg(1, 12.0, first=None),
    ]
    v = judge(legs, memory(40, 41), restarts())
    assert v.status == "passed", v
    assert v.recorded == [
        "busy answers (503 `busy`, ADR-029 §4): 3 over 3 legs",
        "wait for a database connection (`db_wait_ms`): p95 41.0 ms in the worst leg",
    ]
    text = soak.markdown(v)
    assert "- recorded: busy answers (503 `busy`, ADR-029 §4): 3 over 3 legs" in text
    assert text.startswith("## Soak verdict: passed")
    # A leg without them (a summary from before 3a-2d) is said, and still judges nothing.
    old = judge(
        [busy_leg(None, None, last=None), busy_leg(0, 3.0, first=None)], memory(40, 41), restarts()
    )
    assert old.status == "passed"
    assert old.recorded == [
        "busy answers: not in every leg's k6 summary",
        "wait for a database connection: not in every leg's k6 summary",
    ]
    # A value that is not a number is said, not crashed on and not judged.
    bad = busy_leg(0, 3.0)
    bad["metrics"][soak.BUSY]["count"] = "NaN"
    bad["metrics"][soak.DB_WAIT]["p(95)"] = "x"
    assert judge([bad], memory(40, 41), restarts()).recorded == [
        "busy answers: a leg's count is not a number",
        "wait for a database connection: a leg's p95 is not a number",
    ]
