"""The verdict on a 24-hour soak (ADR-026 §5): what k6's thresholds cannot compare.

    uv run python -m cloudoptics.perf.soak --k6 leg-1.json [--k6 leg-2.json ...]
        [--memory m.json] [--restarts r.json] [--summary $GITHUB_STEP_SUMMARY]

k6 checks each threshold on its own; a soak also has to show that nothing got worse over the
day (the k6 soak-testing guide: "response time degradation, memory or other resource leaks").
This compares the first hour after warm-up with the last hour:

- latency drift: the Overview's p95 in the last hour is at most ``DRIFT_MAX`` times the first
  hour's, and both are under the 2 s bar;
- the connection pool: ``/readyz`` (which checks out a connection from the API's own pool) was
  probed every 10 s; a pool that leaks or saturates makes it wait for the 30 s pool timeout;
- memory: the API's memory use from the DigitalOcean monitoring API (percentage of the
  instance), last hour against first hour, and never at the 85% alert;
- restarts: none during the run (an out-of-memory kill restarts the container);
- dropped iterations: k6 could start what the model asked for.

A fact we could not read (no DigitalOcean token, an empty series) is reported as "couldn't
check", never as a pass (PRD principle 4); the run then ends "incomplete" (exit code 3).

A GitHub-hosted runner stops a job after 6 hours, so the workflow runs a 24-hour soak as legs
one after another (.github/workflows/load-soak.yml). Give the legs' k6 summaries in order: the
first hour comes from the first leg, the last hour from the last, the probe's worst leg counts,
and iterations are added up.
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

DRIFT_MAX = 1.25
BAR_MS = 2_000.0
PROBE_P99_MS = 1_000.0
MEMORY_GROWTH_MAX = 10.0  # percentage points of the instance's memory
MEMORY_ALERT = 85.0  # infra/digitalocean/app.yaml MEM_UTILIZATION alert
DROPPED_MAX = 0.01
WINDOW_SECONDS = 3_600

FIRST = "overview_ms{window:first}"
LAST = "overview_ms{window:last}"
PROBE = "probe_ms"
PROBE_FAILED = "probe_failed"


@dataclass
class SoakVerdict:
    passed: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)
    unchecked: list[str] = field(default_factory=list)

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


def _metric(k6: dict[str, Any], name: str) -> dict[str, Any] | None:
    found = k6.get("metrics", {}).get(name)
    return found if isinstance(found, dict) else None


def _series(do: dict[str, Any] | None) -> list[tuple[float, float]]:
    """``[(unix seconds, value)]`` of every series in a DigitalOcean monitoring answer
    (``data.result[].values``: ``[timestamp, "value"]``)."""
    if not do:
        return []
    out: list[tuple[float, float]] = []
    for series in do.get("data", {}).get("result", []):
        for ts, value in series.get("values", []):
            out.append((float(ts), float(value)))
    return sorted(out)


def _window_mean(points: list[tuple[float, float]], start: float, end: float) -> float | None:
    vals = [v for t, v in points if start <= t < end]
    return sum(vals) / len(vals) if vals else None


def judge(
    legs: list[dict[str, Any]],
    memory: dict[str, Any] | None = None,
    restarts: dict[str, Any] | None = None,
    warmup_seconds: float = 600,
) -> SoakVerdict:
    """``legs``: the k6 summaries in the order they ran (one for a run shorter than 6 hours)."""
    v = SoakVerdict()
    first = _metric(legs[0], FIRST) if legs else None
    last = _metric(legs[-1], LAST) if legs else None
    if first is None or last is None or "p(95)" not in first or "p(95)" not in last:
        v.unchecked.append("latency drift: k6 recorded no first or last hour")
    else:
        f95, l95 = float(first["p(95)"]), float(last["p(95)"])
        text = f"Overview p95 first hour {f95:.0f} ms, last hour {l95:.0f} ms"
        if l95 > f95 * DRIFT_MAX:
            v.failed.append(f"latency drift: {text} (more than {DRIFT_MAX}x)")
        elif max(f95, l95) >= BAR_MS:
            v.failed.append(f"latency: {text} (bar {BAR_MS:.0f} ms)")
        else:
            v.passed.append(f"latency drift: {text}")

    probes = [p for p in (_metric(leg, PROBE) for leg in legs) if p and "p(99)" in p]
    if not probes or len(probes) < len(legs):
        v.unchecked.append("connection pool: no /readyz probe recorded in every leg")
    else:
        p99 = max(float(p["p(99)"]) for p in probes)
        fails = sum(int((_metric(leg, PROBE_FAILED) or {}).get("passes", 0)) for leg in legs)
        text = f"/readyz p99 {p99:.0f} ms, {fails} failed"
        if p99 >= PROBE_P99_MS or fails:
            v.failed.append(f"connection pool: {text}")
        else:
            v.passed.append(f"connection pool: {text}")

    points = _series(memory)
    if not points:
        v.unchecked.append("memory: no DigitalOcean memory series (token or app id missing)")
    else:
        start, end = points[0][0] + warmup_seconds, points[-1][0]
        early = _window_mean(points, start, start + WINDOW_SECONDS)
        late = _window_mean(points, end - WINDOW_SECONDS, end + 1)
        peak = max(p for _, p in points)
        if early is None or late is None or end - start < 2 * WINDOW_SECONDS:
            v.unchecked.append("memory: the series is shorter than two hours after warm-up")
        else:
            text = f"API memory {early:.1f}% first hour, {late:.1f}% last hour, peak {peak:.1f}%"
            if late - early > MEMORY_GROWTH_MAX or peak >= MEMORY_ALERT:
                v.failed.append(f"memory: {text}")
            else:
                v.passed.append(f"memory: {text}")

    restart_points = _series(restarts)
    if not restart_points:
        v.unchecked.append("restarts: no DigitalOcean restart series")
    else:
        grew = max(p for _, p in restart_points) - restart_points[0][1]
        (v.failed if grew > 0 else v.passed).append(f"restarts: {grew:.0f} during the run")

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
    return "\n".join(out) + "\n"


def _load(path: Path | None) -> dict[str, Any] | None:
    if path is None or not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m cloudoptics.perf.soak", description=__doc__)
    parser.add_argument(
        "--k6", type=Path, action="append", required=True, help="k6 --summary-export, per leg"
    )
    parser.add_argument("--memory", type=Path, help="DigitalOcean memory_percentage answer")
    parser.add_argument("--restarts", type=Path, help="DigitalOcean restart_count answer")
    parser.add_argument("--summary", type=Path, help="append the Markdown verdict here")
    args = parser.parse_args(argv)
    legs = [_load(path) for path in args.k6]
    if not legs or any(leg is None for leg in legs):
        print("a k6 summary is missing or unreadable", file=sys.stderr)
        return 3
    v = judge([leg for leg in legs if leg is not None], _load(args.memory), _load(args.restarts))
    text = markdown(v)
    print(text)
    if args.summary:
        with args.summary.open("a", encoding="utf-8") as fh:
            fh.write(text)
    return v.exit_code


if __name__ == "__main__":
    sys.exit(main())
