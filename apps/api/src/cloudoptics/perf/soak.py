"""The verdict on a 24-hour soak (ADR-028 §5): what k6's thresholds cannot compare.

    uv run python -m cloudoptics.perf.soak --legs-dir legs --expected-legs '[1,2,3,4,5]'
        [--memory m.json] [--restarts r.json] [--run-result success] [--summary FILE]
    uv run python -m cloudoptics.perf.soak --k6 k6-summary.json [...]     (one run, no legs)

k6 checks each threshold on its own; a soak also has to show that nothing got worse over the
day (the k6 soak-testing guide: "response time degradation, memory or other resource leaks").
This compares the first hour after warm-up with the last hour:

- latency drift: the Overview's p95 in the last hour is at most ``DRIFT_MAX`` times the first
  hour's, and both are under the bar k6 checks from a runner (``workload.runner_bar_ms``);
- readiness: ``/readyz`` was probed every 10 s. Since PR #203 it runs on its own connection
  (ADR-029 §5): it shows whether the API answers and the database takes a connection, not a full
  pool;
- memory: the API's memory use from the DigitalOcean monitoring API (percentage of the
  instance), last hour against first hour, and never at the 85% alert;
- restarts: every reading of DigitalOcean's ``restart_count`` is 0, for every instance;
- dropped iterations: k6 could start what the model asked for.

Recorded, not judged (ADR-028 §5; load-3x fails on them, the soak lists them for RB-24): busy
answers (503 ``busy``: a request waited 5 s for its database connection, ADR-029 §4) added up
over the legs, and the worst leg's p95 wait for a connection (``Server-Timing: db-wait``,
ADR-029 §9).

A fact we could not read is "couldn't check", never a pass (PRD principle 4), and the run then
ends "incomplete" (exit code 3). That covers: a leg the plan expected that left no summary, a
run whose staging legs did not all succeed (``--run-result``), no DigitalOcean token, a series
that is empty, not in the documented shape, holds a value that is not a finite number (NaN
compares false with everything, so it would pass both memory limits), or does not reach from
the run's start to its end. ``restart_count`` passes only as all zeros: whether DigitalOcean
counts restarts per interval or since the instance started is not documented, so a growth test
(last minus first) could read a restart as none. Until that is checked against a known restart,
any other value is "couldn't check".

A GitHub-hosted runner stops a job after 6 hours, so the workflow runs a 24-hour soak as legs
one after another (.github/workflows/load-soak.yml). The first hour comes from the first leg,
the last hour from the last, the probe's worst leg counts, and iterations are added up.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from cloudoptics.perf import workload
from cloudoptics.platform import logs

DRIFT_MAX = 1.25
BAR_MS = float(workload.runner_bar_ms())
PROBE_P99_MS = 1_000.0
MEMORY_GROWTH_MAX = 10.0  # percentage points of the instance's memory
MEMORY_ALERT = 85.0  # infra/digitalocean/app.yaml MEM_UTILIZATION alert
DROPPED_MAX = 0.01
WINDOW_SECONDS = 3_600
#: How far a DigitalOcean series may start after the run did, or end before it (it reads about
#: every 2 minutes: the API reference's example is 120 s apart).
COVERAGE_SLACK_SECONDS = 600

FIRST = "overview_ms{window:first}"
LAST = "overview_ms{window:last}"
PROBE = "probe_ms"
PROBE_FAILED = "probe_failed"
BUSY = "busy_answers"
DB_WAIT = "db_wait_ms"

Points = list[tuple[float, float]]


@dataclass
class SoakVerdict:
    passed: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)
    unchecked: list[str] = field(default_factory=list)
    #: Listed for the owner, never part of the status.
    recorded: list[str] = field(default_factory=list)

    @property
    def status(self) -> str:
        if self.failed:
            return "failed"
        return "incomplete" if self.unchecked else "passed"

    @property
    def ok(self) -> bool:
        return self.status == "passed"

    @property
    def exit_code(self) -> int:
        return {"passed": 0, "failed": 1, "incomplete": 3}[self.status]


class UnreadableError(ValueError):
    """A DigitalOcean answer that is not in the documented shape, or a value that is not a
    finite number."""


def _metric(k6: dict[str, Any], name: str) -> dict[str, Any] | None:
    found = k6.get("metrics", {}).get(name)
    return found if isinstance(found, dict) else None


def _number(value: Any) -> float:
    try:
        out = float(value)
    except (TypeError, ValueError) as exc:
        raise UnreadableError from exc
    if not math.isfinite(out):
        raise UnreadableError
    return out


def _series(do: dict[str, Any] | None) -> list[Points]:
    """Each series of a DigitalOcean monitoring answer (``data.result[].values``:
    ``[timestamp, "value"]``, one series per instance), sorted by time. Raises
    ``UnreadableError`` for any other shape and for a value that is not a finite number."""
    if not do:
        return []
    result = do.get("data", {}).get("result") if isinstance(do.get("data"), dict) else None
    if not isinstance(result, list):
        raise UnreadableError
    out: list[Points] = []
    for one in result:
        values = one.get("values") if isinstance(one, dict) else None
        if not isinstance(values, list):
            raise UnreadableError
        points: Points = []
        for pair in values:
            if not isinstance(pair, list | tuple) or len(pair) != 2:
                raise UnreadableError
            points.append((_number(pair[0]), _number(pair[1])))
        out.append(sorted(points))
    return out


def _read(name: str, do: dict[str, Any] | None, run: tuple[float, float] | None) -> Points | str:
    """Every point of every series, or why the series cannot be judged."""
    try:
        found = _series(do)
    except UnreadableError:
        return (
            f"{name}: DigitalOcean's answer is not in the documented shape or a value is not "
            "a number"
        )
    points = sorted(p for one in found for p in one)
    if not points:
        return f"{name}: no DigitalOcean series (token or app id missing)"
    if run is None:
        return f"{name}: the run's start and end were not recorded, so it cannot be placed"
    start, end = run
    slack = COVERAGE_SLACK_SECONDS
    if points[0][0] > start + slack or points[-1][0] < end - slack:
        return f"{name}: DigitalOcean's series does not cover the run from start to end"
    return points


def _window_mean(points: Points, start: float, end: float) -> float | None:
    vals = [v for t, v in points if start <= t < end]
    return sum(vals) / len(vals) if vals else None


def _recorded(legs: list[dict[str, Any]]) -> list[str]:
    """Busy answers added up over the legs and the worst leg's p95 wait for a connection
    (ADR-028 §5): listed for RB-24, never judged."""
    out = []
    try:
        busy = [_metric(leg, BUSY) or {} for leg in legs]
        if not legs or any("count" not in b for b in busy):
            out.append("busy answers: not in every leg's k6 summary")
        else:
            total = sum(int(_number(b["count"])) for b in busy)
            out.append(f"busy answers (503 `busy`, ADR-029 §4): {total} over {len(legs)} legs")
    except UnreadableError:
        out.append("busy answers: a leg's count is not a number")
    try:
        waits = [_metric(leg, DB_WAIT) or {} for leg in legs]
        if not legs or any("p(95)" not in x for x in waits):
            out.append("wait for a database connection: not in every leg's k6 summary")
        else:
            worst = max(_number(x["p(95)"]) for x in waits)
            wait = f"p95 {worst:.1f} ms in the worst leg"
            out.append(f"wait for a database connection (`db_wait_ms`): {wait}")
    except UnreadableError:
        out.append("wait for a database connection: a leg's p95 is not a number")
    return out


def judge(
    legs: list[dict[str, Any]],
    memory: dict[str, Any] | None = None,
    restarts: dict[str, Any] | None = None,
    warmup_seconds: float = 600,
    *,
    run: tuple[float, float] | None = None,
    run_result: str | None = None,
) -> SoakVerdict:
    """``legs``: the k6 summaries in the order they ran (one for a run shorter than 6 hours).
    ``run``: the first leg's start and the last leg's end (unix seconds). ``run_result``: the
    staging legs' result (``needs.staging.result``), when they ran as a matrix."""
    v = SoakVerdict()
    if run_result is not None and run_result != "success":
        v.unchecked.append(
            f"the run: the staging legs ended '{run_result or 'unknown'}', so the day was not "
            "run to the end"
        )
    first = _metric(legs[0], FIRST) if legs else None
    last = _metric(legs[-1], LAST) if legs else None
    if first is None or last is None or "p(95)" not in first or "p(95)" not in last:
        v.unchecked.append("latency drift: k6 recorded no first or last hour")
    else:
        f95, l95 = float(first["p(95)"]), float(last["p(95)"])
        text = f"Overview p95 first hour {f95:.0f} ms, last hour {l95:.0f} ms"
        if not (math.isfinite(f95) and math.isfinite(l95)):
            v.unchecked.append("latency drift: k6's p95 is not a number")
        elif l95 > f95 * DRIFT_MAX:
            v.failed.append(f"latency drift: {text} (more than {DRIFT_MAX}x)")
        elif max(f95, l95) >= BAR_MS:
            v.failed.append(f"latency: {text} (bar {BAR_MS:.0f} ms from a runner)")
        else:
            v.passed.append(f"latency drift: {text}")

    probes = [p for p in (_metric(leg, PROBE) for leg in legs) if p and "p(99)" in p]
    if not probes or len(probes) < len(legs):
        v.unchecked.append("readiness: no /readyz probe recorded in every leg")
    else:
        p99 = max(float(p["p(99)"]) for p in probes)
        fails = sum(int((_metric(leg, PROBE_FAILED) or {}).get("passes", 0)) for leg in legs)
        text = f"/readyz p99 {p99:.0f} ms, {fails} failed"
        if p99 >= PROBE_P99_MS or fails:
            v.failed.append(f"readiness: {text}")
        else:
            v.passed.append(f"readiness: {text}")

    v.recorded += _recorded(legs)

    points = _read("memory", memory, run)
    if isinstance(points, str):
        v.unchecked.append(points)
    else:
        assert run is not None  # _read needs the run to cover it
        start, end = run[0] + warmup_seconds, run[1]
        early = _window_mean(points, start, start + WINDOW_SECONDS)
        late = _window_mean(points, end - WINDOW_SECONDS, end + COVERAGE_SLACK_SECONDS)
        inside = [p for t, p in points if run[0] <= t <= end + COVERAGE_SLACK_SECONDS]
        if early is None or late is None or not inside or end - start < 2 * WINDOW_SECONDS:
            v.unchecked.append("memory: the series is shorter than two hours after warm-up")
        else:
            peak = max(inside)
            text = f"API memory {early:.1f}% first hour, {late:.1f}% last hour, peak {peak:.1f}%"
            if late - early > MEMORY_GROWTH_MAX or peak >= MEMORY_ALERT:
                v.failed.append(f"memory: {text}")
            else:
                v.passed.append(f"memory: {text}")

    restart_points = _read("restarts", restarts, run)
    if isinstance(restart_points, str):
        v.unchecked.append(restart_points)
    else:
        top = max(p for _, p in restart_points)
        instances = len(_series(restarts))
        if all(p == 0 for _, p in restart_points):
            v.passed.append(f"restarts: 0 in every reading ({instances} instance series)")
        else:
            v.unchecked.append(
                f"restarts: DigitalOcean reported up to {top:g}; whether restart_count counts "
                "per interval or since the instance started is not documented, so this is "
                "not judged (check the API's restarts in the app's Insights)"
            )

    started = sum(float((_metric(leg, "iterations") or {}).get("count", 0)) for leg in legs)
    lost = sum(float((_metric(leg, "dropped_iterations") or {}).get("count", 0)) for leg in legs)
    if started + lost == 0:
        v.unchecked.append("dropped iterations: k6 ran no iterations")
    else:
        share = lost / (started + lost)
        text = f"dropped iterations {lost:.0f} of {started + lost:.0f} ({share:.2%})"
        (v.failed if share > DROPPED_MAX else v.passed).append(text)
    return v


def markdown(v: SoakVerdict) -> str:
    out = [f"## Soak verdict: {v.status}", ""]
    out += [f"- passed: {p}" for p in v.passed]
    out += [f"- FAILED: {p}" for p in v.failed]
    out += [f"- couldn't check: {p}" for p in v.unchecked]
    out += [f"- recorded: {p}" for p in v.recorded]
    return "\n".join(out) + "\n"


def _load(path: Path | None) -> dict[str, Any] | None:
    if path is None or not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _seconds(paths: list[Path]) -> list[float]:
    out: list[float] = []
    for path in paths:
        try:
            out.append(_number(path.read_text(encoding="utf-8").strip()))
        except (OSError, UnreadableError):
            continue
    return out


def leg_files(legs_dir: Path, expected: str) -> tuple[list[Path], tuple[float, float] | None]:
    """Every k6 summary the plan expected (``[1, 2, ...]``, the plan job's output), as
    ``load-staging-leg-<n>/k6-leg-<n>.json`` under ``legs_dir`` (actions/download-artifact puts
    each artifact in its own folder), whether or not it is there; and the run's start (the
    earliest ``started.txt``) and end (the latest ``ended.txt``) when every leg recorded both."""
    numbers = json.loads(expected)
    if not isinstance(numbers, list) or not numbers or not all(isinstance(n, int) for n in numbers):
        raise ValueError("--expected-legs must be a JSON list of leg numbers")
    folders = [legs_dir / f"load-staging-leg-{n}" for n in numbers]
    files = [folder / f"k6-leg-{n}.json" for folder, n in zip(folders, numbers, strict=True)]
    starts = _seconds([f / "started.txt" for f in folders])
    ends = _seconds([f / "ended.txt" for f in folders])
    run = (min(starts), max(ends)) if len(starts) == len(ends) == len(folders) else None
    return files, run


def _write(text: str, summary: Path | None) -> None:
    print(text)
    if summary:
        with summary.open("a", encoding="utf-8") as fh:
            fh.write(text)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m cloudoptics.perf.soak", description=__doc__)
    parser.add_argument("--k6", type=Path, action="append", default=[], help="k6 summary, per leg")
    parser.add_argument("--legs-dir", type=Path, help="the downloaded leg artifacts")
    parser.add_argument("--expected-legs", help="the legs the plan made, as a JSON list")
    parser.add_argument("--memory", type=Path, help="DigitalOcean memory_percentage answer")
    parser.add_argument("--restarts", type=Path, help="DigitalOcean restart_count answer")
    parser.add_argument("--started", type=float, help="the run's start (unix seconds)")
    parser.add_argument("--ended", type=float, help="the run's end (unix seconds)")
    parser.add_argument("--run-result", help="the staging legs' result (needs.staging.result)")
    parser.add_argument("--summary", type=Path, help="append the Markdown verdict here")
    args = parser.parse_args(argv)
    paths: list[Path] = list(args.k6)
    run = (args.started, args.ended) if args.started is not None and args.ended else None
    if args.legs_dir is not None or args.expected_legs is not None:
        if args.legs_dir is None or args.expected_legs is None:
            parser.error("--legs-dir and --expected-legs go together")
        found, run = leg_files(args.legs_dir, args.expected_legs)
        paths += found
    if not paths:
        parser.error("give --k6 or --legs-dir with --expected-legs")
    legs = [_load(path) for path in paths]
    missing = [n for n, leg in enumerate(legs, start=1) if leg is None]
    if missing:
        v = SoakVerdict(
            unchecked=[
                f"leg {n}: no readable k6 summary, so the day is not judged" for n in missing
            ]
        )
        _write(markdown(v), args.summary)
        return v.exit_code
    v = judge(
        [leg for leg in legs if leg is not None],
        _load(args.memory),
        _load(args.restarts),
        run=run,
        run_result=args.run_result,
    )
    _write(markdown(v), args.summary)
    return v.exit_code


if __name__ == "__main__":
    logs.install()  # a console or CI log: ids and error types only (platform/logs.py)
    sys.exit(main())
