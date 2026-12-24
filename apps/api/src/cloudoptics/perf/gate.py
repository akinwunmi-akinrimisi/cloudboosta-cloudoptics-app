"""The CI performance gate for PRD v2 §8: "Overview loads in under 2 seconds for 13 months of
data at 3 times expected volume" (ADR-028 §4).

    uv run python -m cloudoptics.perf.gate --database-url <app role URL> --manifest seed.json

1. Loads the Overview through the real routes (in process, dev sign-in, the query cache off) for
   each workspace it checks, and records every SQL statement the routes send, with its
   parameters and the row-level-security scope it ran under. The SQL is the app's own, so the
   gate cannot drift from the code.
2. Runs each statement again as ``EXPLAIN (ANALYZE, TIMING OFF, BUFFERS, FORMAT JSON)`` under
   the same scope, in a transaction it rolls back, ``runs`` times.
3. Fails when a scan of ``cost_daily`` does not use an index whose Index Cond holds the
   workspace (``tenant_id``), or holds the date when the scan filters on it, or re-checks the
   workspace on every row (a Bitmap Heap Scan's Filter: what an OR of date ranges does under
   row-level security), all read from the plan's Index Cond and Filter expressions rather than
   its text; or when the Overview's warm database time is over the budget below.

Budget (ADR-028 §4.2): the bar is 2,000 ms from the first request to the last answer. The
Overview sends three waves of requests, each waiting for the one before (``workload.PAGES``).
Take off a network round trip per wave (A9: 150 ms, Lagos to London) and the app's own work
per wave (50 ms: sign-in check, membership, rate limit, JSON), and 1,400 ms is left for the
database. The staging database has one vCPU, so the requests of a wave are served one after
another at worst: the gate adds up every statement's planning and execution time. A CI runner
is faster than that database and has the data in memory, so the gate allows half (700 ms) on a
warm run, and the full 1,400 ms on a cold run (caches dropped first, ``--cold``). The staging
load test (RB-24) measures the real p95 and is how the factor of 2 gets checked.

Cold time is reported, not failed. On a GitHub-hosted runner (a new virtual machine for each
job; GitHub's docs give no disk speed) it measures that machine's disk: the same SQL on the
same data took 1,019 to 4,700 ms cold for the XL workspace, and 3,324 ms when run again on the
4,700 ms machine (ADR-028 §6.3). A cold run over its budget, or over its tier's ceiling, is
listed in the summary and printed as a GitHub ``::warning::`` annotation, and the exit code
ignores it; the staging run on real hardware decides cold time (RB-24). A slower plan shows
as something that still fails on the first run: a plan finding, a spill, more blocks read or
a slower warm run.

Warm time over its budget with nothing else wrong is measured once more, in the same job on the
same database with fresh runs, and fails only if it is over both times; the summary shows both
(PR #219: one attempt's runner was about 1.9 times slower on every figure while the blocks held,
ADR-028 §4.2). Plans, spills, an empty capture and the cold block ceiling are never measured
again. Before each warm measurement a fixed CPU-only statement is timed (the runner's
calibration) and reported, never used to scale the budget.

The XL workspace (three times the largest customer): founder decision 24 Dec 2026, its first
Overview after a restart may take up to about 2.4 s, so its cold time is reported only above
3,000 ms (2.4 s plus about 25%), and its cold Overview is held to a ceiling on blocks read
(shared hit plus read, every statement). With the calendar pinned (``--today``: the seed and the
Overview's cost requests use one fixed day) blocks follow the plans and the data, not the
runner's disk. They spread by about 8% (52,642 to 57,367 cold in CI) while the seed's four jobs
wrote ``cost_daily`` at once; since 3a-2c one connection writes it in a fixed order and CI reads
the same figure every run. The ceiling is that measured figure (``XL_COLD_BLOCKS_MEASURED``) plus
the headroom first set on 25 Dec 2026, 52,000 over 48,985 (about +6.2%), rounded up to the next
1,000: one more full XL month read (about 5,200 blocks) fails (ADR-028 §4.2). The block ceiling
fails at once.

A warm run also replays each statement once as a generic plan (``plan_cache_mode`` =
``force_generic_plan``, through PREPARE and EXPLAIN EXECUTE): psycopg prepares a statement on a
connection after 5 executions, and PostgreSQL may then switch it to a generic plan, which is
planned without the parameters' values. The plan rules apply to that plan too.
"""

from __future__ import annotations

import argparse
import asyncio
import contextvars
import json
import os
import re
import statistics
import sys
import uuid
from collections.abc import Iterator
from dataclasses import asdict, dataclass, field, replace
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from cloudoptics.perf import workload

NETWORK_RTT_MS = workload.LAGOS_RTT_MS  # A9: one round trip, Lagos to the London region
APP_MS_PER_WAVE = workload.APP_MS_PER_WAVE
WAVES = len(workload.PAGES["overview"])
DB_BUDGET_MS = workload.OVERVIEW_BAR_MS - WAVES * (NETWORK_RTT_MS + APP_MS_PER_WAVE)
CI_SPEEDUP = 2
WARM_BUDGET_MS = DB_BUDGET_MS / CI_SPEEDUP
COLD_BUDGET_MS = DB_BUDGET_MS
XL_COLD_ACCEPTED_MS = workload.XL_COLD_ACCEPTED_MS  # founder decision 24 Dec 2026, ADR-028 §7.3
#: The cold time per tier above which it is reported, where that is not COLD_BUDGET_MS: the
#: accepted 2.4 s plus about 25%. Cold time never fails the gate: it measures the runner's disk
#: (ADR-028 §4.2, §6.3).
COLD_CEILING_MS: dict[str, float] = {"xl": 3_000.0}
#: The XL workspace's cold Overview blocks (shared hit plus read, every statement) in CI with one
#: seed writer (3a-2c): 49,364 cold (49,105 warm) on main f84f875, which added CUR's per-day
#: currency join (#195), in each of four runs, every statement the same (51709489055,
#: 51711051261, 51711680856, 51714180807; 25 Dec 2026). Before CUR five runs read 48,985 cold
#: (48,730 warm) every time (51690832236, 51693098141, 51693733643, 51694363921, 51705422900).
#: Main's four-writer seed read 52,219 to 55,572 warm. The runner's disk does not change them;
#: the row order does, which the one writer fixes (ADR-028 §3, §4.2). If a PostgreSQL minor
#: update, a planner change or new SQL moves them by more than REBASELINE_BLOCKS, re-measure on
#: 3 CI runs and change this, with the evidence, in its own PR (ADR-028 §4.2).
XL_COLD_BLOCKS_MEASURED = 49_364
#: How far the XL cold blocks may move from XL_COLD_BLOCKS_MEASURED, either way, before it is
#: re-measured (the #217 review; #200 adds about +52). The cold summary shows each run's move.
#: Upwards the headroom would shrink under 2,700 blocks; a fall of about 1,600 would let one
#: more full XL month read (about 5,200 blocks) pass under the ceiling, so 1,000 keeps it failing.
REBASELINE_BLOCKS = 1_000
#: The measured cold blocks the summary shows each tier's move against.
COLD_BLOCKS_MEASURED: dict[str, int] = {"xl": XL_COLD_BLOCKS_MEASURED}
#: The ceiling's headroom over the measured figure, as a fraction: 52,000 over 48,985 (about
#: +6.2%), first set on 25 Dec 2026 (controller's decision). It leaves room for ANALYZE's sample
#: and the catalog after a restart, and stays under one more full XL month read (about 5,200
#: blocks), which fails.
BLOCK_HEADROOM = (52_000, 48_985)


def ceiling_for(measured: int) -> int:
    """``measured`` times ``BLOCK_HEADROOM``, rounded up to the next 1,000 (integer arithmetic,
    so 48,985 gives exactly 52,000)."""
    over, base = BLOCK_HEADROOM
    return -(-measured * over // (base * 1_000)) * 1_000


#: Blocks one cold Overview may read, per tier (ADR-028 §4.2). XL: 49,364 x 52,000 / 48,985 =
#: 52,402, rounded up to 53,000; 3,636 over the measured figure, under one more XL month read.
COLD_BLOCK_CEILING: dict[str, int] = {"xl": ceiling_for(XL_COLD_BLOCKS_MEASURED)}
OVERVIEW_REQUESTS: tuple[str, ...] = tuple(name for name, _, _ in workload.OVERVIEW)

#: Tables whose scans must use the workspace's index (they grow with volume).
INDEXED_TABLES = frozenset({"cost_daily"})
#: Columns a cost_daily scan must hold in its Index Cond when it filters on them.
DATE_COLUMNS = frozenset({"usage_date"})
TENANT_COLUMN = "tenant_id"
INDEX_NODES = frozenset({"Index Scan", "Index Only Scan", "Bitmap Index Scan"})

# --- reading plans ----------------------------------------------------------------------------

_OPERATOR = r"(?:=|<>|!=|<=|>=|<|>|~~|!~~|IS)"
_LEFT_COLUMN = re.compile(r"^\(*\s*(?:[a-z_][a-z0-9_]*\.)?([a-z_][a-z0-9_]*)\s*" + _OPERATOR)


def conjuncts(expr: str | None) -> list[str]:
    """Split a plan expression such as ``((a = 1) AND (b >= 2))`` at its top-level ANDs."""
    if not expr:
        return []
    text = expr.strip()
    while text.startswith("(") and _closes_at_end(text):
        text = text[1:-1].strip()
    parts: list[str] = []
    depth, start, i = 0, 0, 0
    quoted = False
    while i < len(text):
        ch = text[i]
        if ch == "'":
            quoted = not quoted
        elif not quoted and ch == "(":
            depth += 1
        elif not quoted and ch == ")":
            depth -= 1
        elif not quoted and depth == 0 and text.startswith(" AND ", i):
            parts.append(text[start:i].strip())
            start = i + 5
            i += 5
            continue
        i += 1
    parts.append(text[start:].strip())
    return [p for p in parts if p]


def _closes_at_end(text: str) -> bool:
    """Whether the bracket opening ``text`` closes at its last character."""
    depth, quoted = 0, False
    for i, ch in enumerate(text):
        if ch == "'":
            quoted = not quoted
        elif not quoted and ch == "(":
            depth += 1
        elif not quoted and ch == ")":
            depth -= 1
            if depth == 0:
                return i == len(text) - 1
    return False


def columns(expr: str | None) -> set[str]:
    """Columns compared on the left of each top-level condition of ``expr``."""
    found: set[str] = set()
    for part in conjuncts(expr):
        m = _LEFT_COLUMN.match(part)
        if m:
            found.add(m.group(1))
    return found


def nodes(plan: dict[str, Any]) -> Iterator[dict[str, Any]]:
    yield plan
    for child in plan.get("Plans", []):
        yield from nodes(child)


def relation_of(node: dict[str, Any], index_tables: dict[str, str]) -> str | None:
    """The table a scan node reads; a Bitmap Index Scan names only its index."""
    if "Relation Name" in node:
        return str(node["Relation Name"])
    index = node.get("Index Name")
    return index_tables.get(str(index)) if index else None


@dataclass(frozen=True)
class Finding:
    request: str
    statement: int
    table: str
    node: str
    problem: str


def node_name(node: dict[str, Any]) -> str:
    """``Sort``, ``Hash`` or ``HashAggregate`` (EXPLAIN's text name for a hashed Aggregate)."""
    kind = str(node.get("Node Type"))
    return "HashAggregate" if kind == "Aggregate" and node.get("Strategy") == "Hashed" else kind


def spilled(node: dict[str, Any]) -> str | None:
    """Whether a sort or a hash table outgrew work_mem and was written to temporary files:
    EXPLAIN ANALYZE reports a sort's space as "Disk", a hashed aggregate's "Disk Usage" (its
    batches past the first are what it wrote), a hash join's table in more than one batch.
    Under a Gather (Merge) each parallel worker reports its own sort or hashed aggregate in
    ``Workers``; any one of them on disk counts, whatever the leader did."""
    kind = str(node.get("Node Type"))
    workers = [w for w in node.get("Workers", []) if isinstance(w, dict)]
    each = [node, *workers]
    if kind == "Sort" and any(part.get("Sort Space Type") == "Disk" for part in each):
        return "sorted on disk"
    if kind == "Aggregate" and any(int(part.get("Disk Usage", 0)) > 0 for part in each):
        return "hashed on disk"
    if kind == "Hash" and int(node.get("Hash Batches", 1)) > 1:
        return "hashed on disk"
    return None


def shape_findings(
    request: str, statement: int, plan: dict[str, Any], index_tables: dict[str, str]
) -> list[Finding]:
    """Plan-shape rules for one statement (``plan`` is the top "Plan" node)."""
    out: list[Finding] = []
    for node in nodes(plan):
        spill = spilled(node)
        if spill:
            read = (relation_of(n, index_tables) for n in nodes(node))
            out.append(
                Finding(
                    request, statement, next((t for t in read if t), ""), node_name(node), spill
                )
            )
        table = relation_of(node, index_tables)
        if table not in INDEXED_TABLES:
            continue
        kind = str(node.get("Node Type"))
        if kind == "Seq Scan":
            out.append(Finding(request, statement, table, kind, "reads the whole table"))
            continue
        if kind == "Bitmap Heap Scan" and TENANT_COLUMN in columns(node.get("Filter")):
            # Under row-level security the workspace is current_setting(...)::uuid; in a
            # Filter it is worked out again for every row the bitmap found.
            out.append(Finding(request, statement, table, kind, "workspace checked on every row"))
        if kind == "Bitmap Heap Scan":
            # What the bitmap's indexes could not apply is the heap scan's Filter.
            under: set[str] = set()
            for child in nodes(node):
                if child is not node:
                    under |= columns(child.get("Index Cond"))
            late = sorted((columns(node.get("Filter")) & DATE_COLUMNS) - under)
            if late:
                out.append(
                    Finding(request, statement, table, kind, f"{', '.join(late)} only in Filter")
                )
            continue
        if kind not in INDEX_NODES:
            continue
        held = columns(node.get("Index Cond"))
        if TENANT_COLUMN not in held:
            out.append(Finding(request, statement, table, kind, "workspace not in Index Cond"))
        filtered = columns(node.get("Filter"))
        missing = sorted((filtered & DATE_COLUMNS) - held)
        if missing:
            out.append(
                Finding(request, statement, table, kind, f"{', '.join(missing)} only in Filter")
            )
    return out


def timing_ms(explained: list[dict[str, Any]]) -> float:
    """Planning plus execution time of one ``EXPLAIN (ANALYZE, FORMAT JSON)`` result."""
    top = explained[0]
    return float(top.get("Planning Time", 0.0)) + float(top["Execution Time"])


def buffers(plan: dict[str, Any]) -> int:
    """Shared blocks the statement touched (hit or read), from its top node (cumulative)."""
    return int(plan.get("Shared Hit Blocks", 0)) + int(plan.get("Shared Read Blocks", 0))


# --- verdict ------------------------------------------------------------------------------------


@dataclass
class StatementResult:
    request: str
    index: int
    sql: str
    runs_ms: list[float]
    blocks: int
    plan: dict[str, Any]

    @property
    def median_ms(self) -> float:
        return float(statistics.median(self.runs_ms))


@dataclass
class WorkspaceResult:
    tenant_id: str
    tier: str
    statements: list[StatementResult] = field(default_factory=list)
    findings: list[Finding] = field(default_factory=list)
    generic: list[StatementResult] = field(default_factory=list)  # once each, generic plans

    def blocks(self) -> int:
        """Shared blocks every statement touched (the last run's)."""
        return sum(s.blocks for s in self.statements)

    def total_ms(self, run: int | None = None) -> float:
        """Database time of one Overview: every statement's median, or run ``run``'s time."""
        if run is None:
            return sum(s.median_ms for s in self.statements)
        return sum(s.runs_ms[run] for s in self.statements)

    def by_request(self, run: int | None = None) -> dict[str, float]:
        """Database time per request: medians, or run ``run``'s times."""
        out: dict[str, float] = {}
        for s in self.statements:
            ms = s.median_ms if run is None else s.runs_ms[run]
            out[s.request] = out.get(s.request, 0.0) + ms
        return out


@dataclass(frozen=True)
class Verdict:
    ok: bool  # no problem: the gate passed, whatever ``timing`` says
    problems: list[str]
    notes: list[str] = field(default_factory=list)  # cold over budget, within its ceiling
    timing: list[str] = field(default_factory=list)  # cold over budget or ceiling: reported only
    warm: dict[str, float] = field(default_factory=dict)  # each tier's warm database time
    slow: list[str] = field(default_factory=list)  # tiers whose warm time is over budget
    remeasure: list[str] = field(default_factory=list)  # a time-only failure measured again


def verdict(
    results: list[WorkspaceResult],
    *,
    warm_budget_ms: float = WARM_BUDGET_MS,
    cold_budget_ms: float = COLD_BUDGET_MS,
    cold: bool = False,
    expected_requests: tuple[str, ...] = OVERVIEW_REQUESTS,
    cold_ceilings: dict[str, float] | None = None,
) -> Verdict:
    """Fail on any plan-shape finding, on a warm Overview over budget, or when the routes ran
    no SQL for a request that should have (an empty capture would pass everything).

    A cold run (one run right after the restart) is held to the tier's ``COLD_BLOCK_CEILING``,
    which fails. Its time is reported and never fails (the runner's disk, ADR-028 §4.2): over
    the cold budget, or over the tier's ceiling in ``cold_ceilings`` (default
    ``COLD_CEILING_MS``: the XL workspace, a founder decision, ADR-028 §7.3), it goes to
    ``timing``; over the budget but within the ceiling, to ``notes``."""
    ceilings = COLD_CEILING_MS if cold_ceilings is None else cold_ceilings
    problems: list[str] = []
    notes: list[str] = []
    timing: list[str] = []
    warm_ms: dict[str, float] = {}
    slow: list[str] = []
    for r in results:
        for f in r.findings:
            problems.append(
                f"{r.tier}: {f.request} statement {f.statement}: {f.table} {f.node}: {f.problem}"
            )
        seen = {s.request for s in r.statements}
        for name in expected_requests:
            if name not in seen:
                problems.append(f"{r.tier}: no SQL captured for {name}")
        if not cold:
            warm = warm_ms[r.tier] = r.total_ms()
            if warm > warm_budget_ms:
                problems.append(f"{r.tier}: Overview SQL {warm:.0f} ms > {warm_budget_ms:.0f} ms")
                slow.append(r.tier)
        elif r.statements:
            first = r.total_ms(0)
            ceiling = ceilings.get(r.tier)
            most = COLD_BLOCK_CEILING.get(r.tier)
            if most is not None and r.blocks() > most:
                problems.append(
                    f"{r.tier}: cold Overview read {r.blocks()} blocks > its {most} block ceiling "
                    "(ADR-028 §4.2)"
                )
            if ceiling is not None and first > ceiling:
                timing.append(
                    f"{r.tier}: cold Overview SQL {first:.0f} ms > its {ceiling:.0f} ms ceiling "
                    f"(founder decision 24 Dec 2026: up to about {XL_COLD_ACCEPTED_MS:,} ms)"
                )
            elif ceiling is not None and first > cold_budget_ms:
                notes.append(
                    f"{r.tier}: cold Overview SQL {first:.0f} ms, over {cold_budget_ms:.0f} ms and "
                    f"within its {ceiling:.0f} ms ceiling (founder decision 24 Dec 2026: up to "
                    f"about {XL_COLD_ACCEPTED_MS:,} ms accepted)"
                )
            elif ceiling is None and first > cold_budget_ms:
                timing.append(
                    f"{r.tier}: cold Overview SQL {first:.0f} ms > {cold_budget_ms:.0f} ms"
                )
    return Verdict(
        ok=not problems, problems=problems, notes=notes, timing=timing, warm=warm_ms, slow=slow
    )


def time_only(v: Verdict) -> bool:
    """A warm verdict that failed on time alone: every problem is a warm Overview over budget.
    Plan findings (spills included), an empty capture and the cold block ceiling are never
    re-measured (ADR-028 §4.2)."""
    return not v.ok and bool(v.slow) and len(v.problems) == len(v.slow)


def remeasured(
    first: Verdict, second: Verdict, *, warm_budget_ms: float = WARM_BUDGET_MS
) -> Verdict:
    """The verdict after a time-only failure (``first``) was measured once more (``second``).
    A tier slow the first time fails only when it is over budget again. A tier over budget
    only on the re-measure fails too: it got slower while the runner recovered, the opposite of
    runner noise (the #217 review). Every other problem of the second measurement fails as
    usual. ``remeasure`` says what happened to each tier that was over budget either time."""
    budget = f"budget {warm_budget_ms:.0f} ms"
    over_again = {f"{t}: Overview SQL {second.warm[t]:.0f} ms > {warm_budget_ms:.0f} ms"
                  for t in second.slow}  # fmt: skip
    problems = [p for p in second.problems if p not in over_again]
    slow: list[str] = []
    lines: list[str] = []
    nan = float("nan")
    for tier in [*first.slow, *(t for t in second.slow if t not in first.slow)]:
        before, after = first.warm.get(tier, nan), second.warm.get(tier, nan)
        if tier not in second.slow:
            lines.append(
                f"{tier}: {before:.0f} ms, then {after:.0f} ms on the re-measure: time-only "
                f"failure re-measured; the runner was slow ({budget})"
            )
            continue
        slow.append(tier)
        problems.append(
            f"{tier}: Overview SQL {before:.0f} ms, then {after:.0f} ms re-measured > "
            f"{warm_budget_ms:.0f} ms"
        )
        lines.append(
            f"{tier}: {before:.0f} ms, then {after:.0f} ms on the re-measure: over the budget "
            f"both times ({budget})"
            if tier in first.slow
            else f"{tier}: {before:.0f} ms, then {after:.0f} ms on the re-measure: within the "
            f"budget first, over it once the runner had recovered, so not runner noise ({budget})"
        )
    return Verdict(
        ok=not problems,
        problems=problems,
        notes=second.notes,
        timing=second.timing,
        warm=second.warm,
        slow=slow,
        remeasure=lines,
    )


def exit_code(v: Verdict) -> int:
    """0 when the gate passed, 1 when it found a problem. Cold time (``timing``) is reported,
    never counted (ADR-028 §4.2)."""
    return 0 if v.ok else 1


#: Said after each cold time in its warning annotation.
ADVISORY = (
    "Cold time is advisory in CI (the runner's disk); the staging run decides it (ADR-028 §4.2)."
)


def escape_data(text: str) -> str:
    """A workflow command's message escaped as actions/toolkit's ``escapeData`` does: ``%``
    first, then carriage return and line feed, so the runner reads one line and decodes it."""
    return text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def warning_commands(v: Verdict) -> list[str]:
    """One GitHub ``::warning::`` workflow command per cold time over its budget or ceiling
    (GitHub docs, "Workflow commands for GitHub Actions": "Creates a warning message and prints
    the message to the log"), its message escaped (``escape_data``)."""
    return [
        f"::warning title=Performance gate (advisory)::{escape_data(f'{t}. {ADVISORY}')}"
        for t in v.timing
    ]


def _table(results: list[WorkspaceResult], cold: bool) -> list[str]:
    lines = [
        "| Workspace | Statements | "
        + ("Cold (first run)" if cold else "Warm (median)")
        + " ms | Blocks | Slowest request |",
        "|---|---|---|---|---|",
    ]
    for r in results:
        by_request = r.by_request(0) if cold else r.by_request()
        slow = max(by_request.items(), key=lambda kv: kv[1], default=("-", 0.0))
        total = r.total_ms(0) if cold and r.statements else r.total_ms()
        lines.append(
            f"| {r.tier} | {len(r.statements)} | {total:.1f} | "
            f"{_blocks(r, cold)} | {slow[0]} ({slow[1]:.1f} ms) |"
        )
    return lines


def _blocks(r: WorkspaceResult, cold: bool) -> str:
    """The blocks cell: a cold run's move from the measured figure, where there is one, so every
    PR shows what its SQL reads (ADR-028 §4.2). A warm run reads a different figure."""
    measured = COLD_BLOCKS_MEASURED.get(r.tier) if cold else None
    if measured is None:
        return str(r.blocks())
    moved = r.blocks() - measured
    flag = ": re-baseline" if abs(moved) > REBASELINE_BLOCKS else ""
    return f"{r.blocks()} ({moved:+d} on {measured}{flag})"


def summary_markdown(
    results: list[WorkspaceResult],
    v: Verdict,
    cold: bool,
    *,
    no_seqscan: bool = False,
    first: list[WorkspaceResult] | None = None,
    calibration: list[float] | None = None,
) -> str:
    """The job summary. ``first``: the measurement a time-only failure was re-measured from
    (``results`` is then the re-measure). ``calibration``: the runner's calibration before each
    measurement."""
    if exit_code(v):
        state = "FAILED"
    elif v.remeasure:
        state = "passed (time-only failure re-measured; the runner was slow)"
    elif v.timing:
        state = "passed, cold time over (advisory)"
    else:
        state = "passed"
    lines = [
        f"## Performance gate (Overview, 13 months): {state}",
        "",
        f"Budget: {WARM_BUDGET_MS:.0f} ms warm"
        + (f", {COLD_BUDGET_MS:.0f} ms cold" if cold else "")
        + f" of database time per Overview (ADR-028 §4.2, from the {workload.OVERVIEW_BAR_MS} ms"
        " bar)."
        + (" Planned with sequential scans off (scaled dataset, §4.3)." if no_seqscan else ""),
        "",
    ]
    if calibration:
        each = (
            f"{calibration[0]:.1f} ms"
            if len(calibration) == 1
            else f"{calibration[0]:.1f} ms before the first measurement, {calibration[1]:.1f} ms "
            "before the re-measure"
        )
        lines += [
            f"Runner calibration (CPU only, reads no table: a fixed generate_series aggregate, "
            f"median of {CALIBRATION_RUNS}): {each}. Reported to show a slow runner, not used to "
            "scale the budget.",
            "",
        ]
    if first is not None:
        lines += ["First measurement:", "", *_table(first, cold), "", "Re-measured (fresh runs, "
                  "same database):", ""]  # fmt: skip
    lines += _table(results, cold)
    if cold and any(r.tier in COLD_BLOCKS_MEASURED for r in results):
        lines += [
            "",
            f"XL blocks against XL_COLD_BLOCKS_MEASURED ({XL_COLD_BLOCKS_MEASURED}): a move of "
            f"more than {REBASELINE_BLOCKS} either way calls for re-baselining (3 CI runs, in its "
            "own PR; ADR-028 §4.2).",
        ]
    generic = [r for r in results if r.generic]
    if generic:
        each = ", ".join(f"{r.tier} {sum(s.runs_ms[0] for s in r.generic):.1f} ms" for r in generic)
        lines += ["", f"Generic plans (plan_cache_mode force_generic_plan, one run each): {each}."]
    if v.remeasure:
        lines += [
            "",
            "Warm time over budget with nothing else wrong, measured once more (ADR-028 §4.2):",
            "",
        ] + [f"- {line}" for line in v.remeasure]
    if v.problems:
        lines += ["", "Problems:", ""] + [f"- {p}" for p in v.problems]
    if v.timing:
        lines += [
            "",
            "Cold time over its budget or ceiling (advisory: on a CI runner it measures the"
            " runner's disk; the staging run decides it, ADR-028 §4.2):",
            "",
        ] + [f"- {t}" for t in v.timing]
    if v.notes:
        lines += ["", "Within an accepted ceiling (ADR-028 §7.3):", ""]
        lines += [f"- {n}" for n in v.notes]
    return "\n".join(lines) + "\n"


# --- running ------------------------------------------------------------------------------------

_request: contextvars.ContextVar[str | None] = contextvars.ContextVar("perf_request", default=None)
_SCOPE = re.compile(r"set_config\('app\.(user_id|tenant_id)'")
_SKIP = re.compile(r"^\s*(SELECT 1\b|SELECT set_config|BEGIN|COMMIT|ROLLBACK|SAVEPOINT|RELEASE)")


@dataclass
class Captured:
    request: str
    sql: str
    params: Any
    scope: dict[str, str]


_TYPES: dict[str, Any] = {
    "uuid": uuid.UUID,
    "date": date.fromisoformat,
    "datetime": datetime.fromisoformat,
    "decimal": Decimal,
    "bytes": bytes.fromhex,
}


def _encode(value: Any) -> Any:
    """JSON for a statement parameter, keeping the types psycopg sends differently."""
    if isinstance(value, uuid.UUID):
        return {"$": "uuid", "v": str(value)}
    if isinstance(value, datetime):
        return {"$": "datetime", "v": value.isoformat()}
    if isinstance(value, date):
        return {"$": "date", "v": value.isoformat()}
    if isinstance(value, Decimal):
        return {"$": "decimal", "v": str(value)}
    if isinstance(value, bytes):
        # bytea, e.g. the sign-in's keyed subject hash (0079).
        return {"$": "bytes", "v": value.hex()}
    if isinstance(value, dict):
        return {"$": "dict", "v": {k: _encode(v) for k, v in value.items()}}
    if isinstance(value, list | tuple):
        return [_encode(v) for v in value]
    if value is None or isinstance(value, str | int | float | bool):
        return value
    raise TypeError(f"cannot keep a {type(value).__name__} parameter")


def _decode(value: Any) -> Any:
    if isinstance(value, list):
        return [_decode(v) for v in value]
    if isinstance(value, dict):
        kind, inner = value["$"], value["v"]
        if kind == "dict":
            return {k: _decode(v) for k, v in inner.items()}
        return _TYPES[kind](inner)
    return value


def save_capture(path: Path, captured: dict[str, list[Captured]]) -> None:
    data = {
        tier: [{**asdict(c), "params": _encode(c.params)} for c in caps]
        for tier, caps in captured.items()
    }
    path.write_text(json.dumps(data), encoding="utf-8")


def load_capture(path: Path) -> dict[str, list[Captured]]:
    data = json.loads(path.read_text(encoding="utf-8"))
    return {
        tier: [Captured(c["request"], c["sql"], _decode(c["params"]), c["scope"]) for c in caps]
        for tier, caps in data.items()
    }


def _configure(database_url: str) -> None:
    os.environ["CLOUDOPTICS_APP_DATABASE_URL"] = database_url.replace(
        "postgresql://", "postgresql+psycopg://", 1
    )
    os.environ.setdefault("CLOUDOPTICS_ENVIRONMENT", "test")
    os.environ["CLOUDOPTICS_AUTH_MODE"] = "dev"
    os.environ["CLOUDOPTICS_QUERY_CACHE_ENTRIES"] = "0"  # every request runs its SQL
    os.environ["CLOUDOPTICS_RATE_LIMIT_ENABLED"] = "false"
    from cloudoptics.platform.settings import get_settings

    get_settings.cache_clear()


def overview_url(base: str, path: str, kind: str, today: date | None) -> str:
    """A request of ``workload.PAGES``: under the workspace's ``base`` unless absolute, and for
    a cost request with ``today`` pinned (the cost routes take it so tests can pin the month)."""
    url = path if path.startswith("/v1/") else base + path
    if today is None or kind != "cost":
        return url
    return f"{url}{'&' if '?' in url else '?'}today={today.isoformat()}"


async def capture(email: str, tenant_id: str, today: date | None = None) -> list[Captured]:
    """Load one Overview through the app and record the SQL each request sent; ``today`` pins
    the cost requests' calendar."""
    from httpx import ASGITransport, AsyncClient
    from sqlalchemy import event

    from cloudoptics.identity.auth import get_verifier
    from cloudoptics.main import create_app
    from cloudoptics.platform.db import get_engine, get_sessionmaker, get_side_engine

    for cached in (get_engine, get_side_engine, get_sessionmaker, get_verifier):
        cached.cache_clear()
    engine = get_engine()
    found: list[Captured] = []
    scopes: dict[int, dict[str, str]] = {}

    def before(conn: Any, cursor: Any, statement: str, params: Any, *_: Any) -> None:
        key = id(conn.connection.dbapi_connection)
        if _SCOPE.search(statement) and isinstance(params, dict):
            scopes[key] = {"u": str(params.get("u", "")), "t": str(params.get("t", ""))}
            return
        name = _request.get()
        if name is None or _SKIP.match(statement):
            return
        found.append(Captured(name, statement, params, dict(scopes.get(key, {}))))

    def ended(conn: Any) -> None:
        # set_config(..., true) lasts until the transaction ends.
        scopes.pop(id(conn.connection.dbapi_connection), None)

    event.listen(engine.sync_engine, "before_cursor_execute", before)
    event.listen(engine.sync_engine, "commit", ended)
    event.listen(engine.sync_engine, "rollback", ended)
    try:
        app = create_app()
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://localhost") as c:
            r = await c.post("/v1/dev/token", json={"email": email, "name": "Load Test"})
            r.raise_for_status()
            headers = {"Authorization": f"Bearer {r.json()['accessToken']}"}
            base = f"/v1/tenants/{tenant_id}"
            for wave in workload.PAGES["overview"]:
                for name, path, kind in wave:
                    url = overview_url(base, path, kind, today)
                    token = _request.set(name)
                    try:
                        resp = await c.get(url, headers=headers)
                    finally:
                        _request.reset(token)
                    if resp.status_code != 200:
                        raise GateError(f"{name} answered {resp.status_code}")
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", before)
        event.remove(engine.sync_engine, "commit", ended)
        event.remove(engine.sync_engine, "rollback", ended)
        await engine.dispose()
    return found


INDEX_TABLES_SQL = (
    "SELECT i.relname, t.relname FROM pg_index x JOIN pg_class i ON i.oid = x.indexrelid "
    "JOIN pg_class t ON t.oid = x.indrelid JOIN pg_namespace n ON n.oid = t.relnamespace "
    "WHERE n.nspname = 'public'"
)
# TIMING OFF: reading the clock for every row of every node "can slow down the query
# significantly on some systems" (PostgreSQL docs, EXPLAIN); the statement's own run time is
# always measured, and the row counts the shape rules need are still there.
EXPLAIN = "EXPLAIN (ANALYZE, TIMING OFF, BUFFERS, FORMAT JSON) "
SET_SCOPE = (
    "SELECT set_config('app.user_id', %(u)s, true), set_config('app.tenant_id', %(t)s, true)"
)
# A scaled-down dataset makes the XL workspace most of cost_daily, where reading the whole table
# is the planner's right choice; at 3x volume it is about 5% of the table and is read by index.
# With sequential scans off the plans are the 3x volume's plans, and a statement that cannot use
# an index at all still shows a Seq Scan (ADR-028 §4.3).
NO_SEQSCAN = "SET LOCAL enable_seqscan = off"
NO_JIT = "SET LOCAL jit = off"
# "This setting is considered when a cached plan is to be executed" (PostgreSQL docs,
# plan_cache_mode): the replay PREPAREs each statement and runs EXPLAIN EXECUTE on it.
GENERIC = "SET LOCAL plan_cache_mode = force_generic_plan"
PREPARED_NAME = "perf_gate_generic"
_PLACEHOLDER = re.compile(r"%\((\w+)\)s|%s|%%")


class GateError(RuntimeError):
    """A failure the gate words itself (no SQL, parameters or app output in it)."""


def replay_settings(*, jit: bool, no_seqscan: bool, generic: bool = False) -> list[str]:
    """What runs before each statement's EXPLAIN, after the scope: the app's JIT setting (its
    connections open with JIT off unless ``db_jit``), sequential scans off if asked, and for
    the generic replay a generic plan."""
    return (
        ([] if jit else [NO_JIT])
        + ([NO_SEQSCAN] if no_seqscan else [])
        + ([GENERIC] if generic else [])
    )


def to_positional(text: str, params: Any) -> tuple[str, list[Any]]:
    """The driver's statement (``%(name)s``, ``%s``, ``%%``) with PREPARE's ``$1, $2, ...``,
    and the values in that order: one number per named parameter however often it is used."""
    numbers: dict[str, int] = {}
    values: list[Any] = []
    positional = iter(params) if isinstance(params, list | tuple) else None

    def number(m: re.Match[str]) -> str:
        if m.group(0) == "%%":
            return "%"
        if m.group(1) is None:
            if positional is None:
                raise GateError("a positional parameter without positional values")
            values.append(next(positional))
            return f"${len(values)}"
        name = m.group(1)
        if name not in numbers:
            values.append(params[name])
            numbers[name] = len(values)
        return f"${numbers[name]}"

    return _PLACEHOLDER.sub(number, text), values


def explain(
    conn: Any, captured: list[Captured], runs: int, *, settings: list[str]
) -> list[StatementResult]:
    """Each statement ``runs`` times under its own scope and ``settings`` (replay_settings),
    rolled back every time."""
    out: list[StatementResult] = []
    for i, cap in enumerate(captured):
        times: list[float] = []
        last: list[dict[str, Any]] = []
        for _ in range(runs):
            with conn.transaction(force_rollback=True), conn.cursor() as cur:
                cur.execute(SET_SCOPE, {"u": cap.scope.get("u", ""), "t": cap.scope.get("t", "")})
                for setting in settings:
                    cur.execute(setting)
                cur.execute(EXPLAIN + cap.sql, cap.params)
                row = cur.fetchone()
                last = row[0] if isinstance(row[0], list) else json.loads(row[0])
                times.append(timing_ms(last))
        out.append(
            StatementResult(cap.request, i, cap.sql, times, buffers(last[0]["Plan"]), last[0])
        )
    return out


def explain_generic(
    conn: Any, captured: list[Captured], *, settings: list[str]
) -> list[StatementResult]:
    """Each statement once as a generic plan: PREPAREd with ``$n`` parameters under the
    statement's scope and ``settings`` (which end with GENERIC), then EXPLAIN EXECUTE with the
    captured values as literals, rolled back and deallocated."""
    from psycopg import sql

    out: list[StatementResult] = []
    for i, cap in enumerate(captured):
        text, values = to_positional(cap.sql, cap.params)
        args = sql.SQL(", ").join(sql.Literal(v) for v in values)
        execute = sql.SQL("EXECUTE {}").format(sql.Identifier(PREPARED_NAME))
        if values:
            execute = execute + sql.SQL("(") + args + sql.SQL(")")
        prepared = False
        try:
            with conn.transaction(force_rollback=True), conn.cursor() as cur:
                cur.execute(SET_SCOPE, {"u": cap.scope.get("u", ""), "t": cap.scope.get("t", "")})
                for setting in settings:
                    cur.execute(setting)
                prepare = sql.SQL("PREPARE {} AS ").format(sql.Identifier(PREPARED_NAME))
                cur.execute(prepare + sql.SQL(text))
                prepared = True
                cur.execute(sql.SQL(EXPLAIN) + execute)
                row = cur.fetchone()
                plan = row[0] if isinstance(row[0], list) else json.loads(row[0])
        except Exception as exc:
            raise GateError(
                f"{cap.request} statement {i}: the generic replay failed ({type(exc).__name__})"
            ) from exc
        finally:
            # A prepared statement belongs to the session, not the transaction it was made in.
            if prepared:
                with conn.transaction():
                    conn.execute(sql.SQL("DEALLOCATE {}").format(sql.Identifier(PREPARED_NAME)))
        out.append(
            StatementResult(cap.request, i, cap.sql, [timing_ms(plan)], buffers(plan[0]["Plan"]),
                            plan[0])
        )  # fmt: skip
    return out


#: A fixed, CPU-bound statement that reads no table, timed before each warm measurement so a
#: slow runner shows in the summary (median of CALIBRATION_RUNS). The set-returning function is
#: in the SELECT list, where PostgreSQL streams it (ProjectSet); in FROM it would be gathered
#: into a tuplestore first, which spills to disk past work_mem. Reported, never used to scale
#: the budget.
CALIBRATE = (
    "EXPLAIN (ANALYZE, TIMING OFF, FORMAT JSON) SELECT sum(sqrt(i)) "
    "FROM (SELECT generate_series(1, 1000000) AS i) AS s"
)
CALIBRATION_RUNS = 5


def calibration_runs(
    conn: Any, *, settings: list[str], runs: int = CALIBRATION_RUNS
) -> list[float]:
    """``CALIBRATE`` ``runs`` times under ``settings`` (the replay's JIT setting), each rolled
    back: planning plus execution time, as the gate times the Overview."""
    out: list[float] = []
    for _ in range(runs):
        with conn.transaction(force_rollback=True), conn.cursor() as cur:
            for setting in settings:
                cur.execute(setting)
            cur.execute(CALIBRATE)
            row = cur.fetchone()
            plan = row[0] if isinstance(row[0], list) else json.loads(row[0])
            out.append(timing_ms(plan))
    return out


def calibration_ms(database_url: str) -> float:
    """The median of ``calibration_runs`` on the gate's database."""
    import psycopg

    from cloudoptics.platform.settings import get_settings

    settings = replay_settings(jit=get_settings().db_jit, no_seqscan=False)
    url = database_url.replace("postgresql+psycopg://", "postgresql://", 1)
    with psycopg.connect(url, prepare_threshold=None) as conn:
        return float(statistics.median(calibration_runs(conn, settings=settings)))


def capture_workspace(email: str, tenant_id: str, today: date | None = None) -> list[Captured]:
    loop_factory = asyncio.SelectorEventLoop if sys.platform == "win32" else None
    return asyncio.run(capture(email, tenant_id, today), loop_factory=loop_factory)


def check_workspace(
    database_url: str,
    tenant_id: str,
    tier: str,
    captured: list[Captured],
    runs: int,
    *,
    no_seqscan: bool = False,
    generic: bool = False,
) -> WorkspaceResult:
    """Explain the captured statements ``runs`` times each and, with ``generic``, once more
    each as a generic plan; the plan rules apply to both."""
    import psycopg

    from cloudoptics.platform.settings import get_settings

    jit = get_settings().db_jit
    settings = replay_settings(jit=jit, no_seqscan=no_seqscan)
    url = database_url.replace("postgresql+psycopg://", "postgresql://", 1)
    # No prepared statements of psycopg's own (prepare_threshold): only the replay's.
    with psycopg.connect(url, prepare_threshold=None) as conn:
        index_tables: dict[str, str] = dict(conn.execute(INDEX_TABLES_SQL).fetchall())
        statements = explain(conn, captured, runs, settings=settings)
        generic_plans = (
            explain_generic(
                conn,
                captured,
                settings=replay_settings(jit=jit, no_seqscan=no_seqscan, generic=True),
            )
            if generic
            else []
        )
    result = WorkspaceResult(tenant_id, tier, statements, generic=generic_plans)
    result.findings += plan_findings(statements, generic_plans, index_tables)
    return result


def plan_findings(
    statements: list[StatementResult],
    generic: list[StatementResult],
    index_tables: dict[str, str],
) -> list[Finding]:
    """The plan rules over every replayed plan and every generic plan; a generic plan's
    findings say so."""
    found: list[Finding] = []
    for s in statements:
        found += shape_findings(s.request, s.index, s.plan["Plan"], index_tables)
    for s in generic:
        found += [
            replace(f, problem=f"{f.problem} (generic plan)")
            for f in shape_findings(s.request, s.index, s.plan["Plan"], index_tables)
        ]
    return found


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m cloudoptics.perf.gate", description=__doc__)
    parser.add_argument("--database-url", required=True, help="the app role's URL")
    parser.add_argument("--manifest", type=Path, required=True, help="from perf.seed")
    parser.add_argument("--tiers", default="xl,t5", help="tiers to check (first of each)")
    parser.add_argument("--runs", type=int, default=3)
    parser.add_argument("--cold", action="store_true", help="caches were dropped just before")
    parser.add_argument(
        "--today",
        type=date.fromisoformat,
        help="pin the cost requests' date when loading the Overviews (the seed's --today)",
    )
    parser.add_argument(
        "--capture-only",
        type=Path,
        help="load the Overviews, save their SQL here and stop (then drop the caches)",
    )
    parser.add_argument("--captured", type=Path, help="explain the SQL saved by --capture-only")
    parser.add_argument(
        "--no-seqscan",
        action="store_true",
        help="plan as at full volume on a scaled-down dataset (CI; ADR-028 §4.3)",
    )
    parser.add_argument("--report", type=Path, help="write the plans and timings (JSON)")
    parser.add_argument("--summary", type=Path, help="append the Markdown summary here")
    args = parser.parse_args(argv)

    _configure(args.database_url)
    entries = json.loads(args.manifest.read_text(encoding="utf-8"))
    chosen: dict[str, str] = {}
    for tier in args.tiers.split(","):
        entry = next((e for e in entries if e["tier"] == tier), None)
        if entry is None:
            print(f"no {tier} workspace in the manifest", file=sys.stderr)
            return 2
        uuid.UUID(entry["tenantId"])
        chosen[tier] = entry["tenantId"]
    if args.captured:
        captured = load_capture(args.captured)
    else:
        captured = {
            tier: capture_workspace(
                next(e for e in entries if e["tenantId"] == t)["emails"][0], t, args.today
            )
            for tier, t in chosen.items()
        }
    if args.capture_only:
        save_capture(args.capture_only, captured)
        print(f"saved the SQL of {len(captured)} Overviews")
        return 0
    calibration: list[float] = []

    def measure() -> list[WorkspaceResult]:
        # Not before a cold run: it would bring the catalog into memory before the cold read.
        if not args.cold:
            calibration.append(calibration_ms(args.database_url))
        return [
            check_workspace(
                args.database_url,
                t,
                tier,
                captured.get(tier, []),
                args.runs,
                no_seqscan=args.no_seqscan,
                generic=not args.cold,
            )
            for tier, t in chosen.items()
        ]

    results = measure()
    v = verdict(results, cold=args.cold)
    first: list[WorkspaceResult] | None = None
    first_v: Verdict | None = None
    if not args.cold and time_only(v):
        # The runner, not the SQL, is the likely cause (ADR-028 §4.2): once more, fresh runs.
        first, first_v = results, v
        results = measure()
        v = remeasured(first_v, verdict(results))
    text = summary_markdown(
        results, v, args.cold, no_seqscan=args.no_seqscan, first=first, calibration=calibration
    )
    print(text)
    for line in warning_commands(v):
        print(line)
    if args.summary:
        with args.summary.open("a", encoding="utf-8") as fh:
            fh.write(text)
    if args.report:
        args.report.write_text(
            json.dumps(
                {
                    "ok": v.ok,
                    "problems": v.problems,
                    "notes": v.notes,
                    "coldTime": v.timing,
                    "budgetMs": {"warm": WARM_BUDGET_MS, "cold": COLD_BUDGET_MS},
                    "calibrationMs": calibration,
                    "remeasured": v.remeasure,
                    "firstMeasurement": None if first is None or first_v is None else {
                        "problems": first_v.problems,
                        "workspaces": [{"tier": r.tier, "totalMs": r.total_ms(),
                                        "blocks": r.blocks()} for r in first],
                    },
                    "workspaces": [
                        {
                            "tier": r.tier,
                            "totalMs": r.total_ms(),
                            "coldMs": r.total_ms(0) if r.statements else None,
                            "blocks": r.blocks(),
                            "byRequest": r.by_request(),
                            "findings": [asdict(f) for f in r.findings],
                            "statements": [
                                {"request": s.request, "sql": s.sql, "runsMs": s.runs_ms,
                                 "blocks": s.blocks, "plan": s.plan}
                                for s in r.statements
                            ],
                            "generic": [
                                {"request": s.request, "ms": s.runs_ms[0], "plan": s.plan}
                                for s in r.generic
                            ],
                        }
                        for r in results
                    ],
                },
                indent=1,
                default=str,
            ),
            encoding="utf-8",
        )  # fmt: skip
    return exit_code(v)


def cli(argv: list[str] | None = None) -> int:
    """``main`` for a CI log, which is public: an unexpected error prints its type only (a
    psycopg error carries the SQL and its parameters); the gate's own errors are shown."""
    try:
        return main(argv)
    except SystemExit:
        raise
    except GateError as exc:
        print(f"the gate stopped: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:
        print(f"the gate stopped: {type(exc).__name__} (details withheld)", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(cli())
