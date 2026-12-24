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
   its text; or when the Overview's database time is over the budget below.

Budget (ADR-028 §4.2): the bar is 2,000 ms from the first request to the last answer. The
Overview sends three waves of requests, each waiting for the one before (``workload.PAGES``).
Take off a network round trip per wave (A9: 150 ms, Lagos to London) and the app's own work
per wave (50 ms: sign-in check, membership, rate limit, JSON), and 1,400 ms is left for the
database. The staging database has one vCPU, so the requests of a wave are served one after
another at worst: the gate adds up every statement's planning and execution time. A CI runner
is faster than that database and has the data in memory, so the gate allows half (700 ms) on a
warm run, and the full 1,400 ms on a cold run (caches dropped first, ``--cold``). The staging
load test (RB-24) measures the real p95 and is how the factor of 2 gets checked.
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
from dataclasses import asdict, dataclass, field
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from cloudoptics.perf import workload

NETWORK_RTT_MS = 150  # A9: one round trip, Lagos to the London region
APP_MS_PER_WAVE = 50
WAVES = len(workload.PAGES["overview"])
DB_BUDGET_MS = workload.OVERVIEW_BAR_MS - WAVES * (NETWORK_RTT_MS + APP_MS_PER_WAVE)
CI_SPEEDUP = 2
WARM_BUDGET_MS = DB_BUDGET_MS / CI_SPEEDUP
COLD_BUDGET_MS = DB_BUDGET_MS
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
    batches past the first are what it wrote), a hash join's table in more than one batch."""
    kind = str(node.get("Node Type"))
    if kind == "Sort" and node.get("Sort Space Type") == "Disk":
        return "sorted on disk"
    if kind == "Aggregate" and int(node.get("Disk Usage", 0)) > 0:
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
    ok: bool
    problems: list[str]
    notes: list[str] = field(default_factory=list)  # over budget in an advisory tier


def verdict(
    results: list[WorkspaceResult],
    *,
    warm_budget_ms: float = WARM_BUDGET_MS,
    cold_budget_ms: float = COLD_BUDGET_MS,
    cold: bool = False,
    expected_requests: tuple[str, ...] = OVERVIEW_REQUESTS,
    advisory: frozenset[str] = frozenset(),
) -> Verdict:
    """Fail on any plan-shape finding, on an Overview over budget, or when the routes ran no
    SQL for a request that should have (an empty capture would pass everything).

    A cold run (one run right after the restart) is judged by the cold budget only. For the
    tiers in ``advisory`` an Overview over budget is a note for the founder, not a failure
    (ADR-028 §7); their plan rules still fail."""
    problems: list[str] = []
    notes: list[str] = []
    for r in results:
        over = notes if r.tier in advisory else problems
        for f in r.findings:
            problems.append(
                f"{r.tier}: {f.request} statement {f.statement}: {f.table} {f.node}: {f.problem}"
            )
        seen = {s.request for s in r.statements}
        for name in expected_requests:
            if name not in seen:
                problems.append(f"{r.tier}: no SQL captured for {name}")
        if not cold:
            warm = r.total_ms()
            if warm > warm_budget_ms:
                over.append(f"{r.tier}: Overview SQL {warm:.0f} ms > {warm_budget_ms:.0f} ms")
        elif r.statements:
            first = r.total_ms(0)
            if first > cold_budget_ms:
                over.append(f"{r.tier}: cold Overview SQL {first:.0f} ms > {cold_budget_ms:.0f} ms")
    return Verdict(ok=not problems, problems=problems, notes=notes)


def advisory_tiers(text: str) -> frozenset[str]:
    """``--advisory xl,t5``: the tiers whose Overview over budget is a note, not a failure."""
    return frozenset(t.strip() for t in text.split(",") if t.strip())


def summary_markdown(
    results: list[WorkspaceResult], v: Verdict, cold: bool, *, no_seqscan: bool = False
) -> str:
    lines = [
        f"## Performance gate (Overview, 13 months): {'passed' if v.ok else 'FAILED'}",
        "",
        f"Budget: {WARM_BUDGET_MS:.0f} ms warm"
        + (f", {COLD_BUDGET_MS:.0f} ms cold" if cold else "")
        + f" of database time per Overview (ADR-028 §4.2, from the {workload.OVERVIEW_BAR_MS} ms"
        " bar)."
        + (" Planned with sequential scans off (scaled dataset, §4.3)." if no_seqscan else ""),
        "",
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
            f"{sum(s.blocks for s in r.statements)} | {slow[0]} ({slow[1]:.1f} ms) |"
        )
    if v.problems:
        lines += ["", "Problems:", ""] + [f"- {p}" for p in v.problems]
    if v.notes:
        lines += ["", "Over budget, not blocking (ADR-028 §7, for the founder to decide):", ""]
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


async def capture(email: str, tenant_id: str) -> list[Captured]:
    """Load one Overview through the app and record the SQL each request sent."""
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
                for name, path, _kind in wave:
                    url = path if path.startswith("/v1/") else base + path
                    token = _request.set(name)
                    try:
                        resp = await c.get(url, headers=headers)
                    finally:
                        _request.reset(token)
                    if resp.status_code != 200:
                        raise RuntimeError(f"{name} answered {resp.status_code}")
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


def replay_settings(*, jit: bool, no_seqscan: bool) -> list[str]:
    """What runs before each statement's EXPLAIN, after the scope: the app's JIT setting (its
    connections open with JIT off unless ``db_jit``), then sequential scans off if asked."""
    return ([] if jit else [NO_JIT]) + ([NO_SEQSCAN] if no_seqscan else [])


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


def capture_workspace(email: str, tenant_id: str) -> list[Captured]:
    loop_factory = asyncio.SelectorEventLoop if sys.platform == "win32" else None
    return asyncio.run(capture(email, tenant_id), loop_factory=loop_factory)


def check_workspace(
    database_url: str,
    tenant_id: str,
    tier: str,
    captured: list[Captured],
    runs: int,
    *,
    no_seqscan: bool = False,
) -> WorkspaceResult:
    import psycopg

    from cloudoptics.platform.settings import get_settings

    settings = replay_settings(jit=get_settings().db_jit, no_seqscan=no_seqscan)
    url = database_url.replace("postgresql+psycopg://", "postgresql://", 1)
    with psycopg.connect(url) as conn:
        index_tables: dict[str, str] = dict(conn.execute(INDEX_TABLES_SQL).fetchall())
        statements = explain(conn, captured, runs, settings=settings)
    result = WorkspaceResult(tenant_id, tier, statements)
    for s in statements:
        result.findings += shape_findings(s.request, s.index, s.plan["Plan"], index_tables)
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m cloudoptics.perf.gate", description=__doc__)
    parser.add_argument("--database-url", required=True, help="the app role's URL")
    parser.add_argument("--manifest", type=Path, required=True, help="from perf.seed")
    parser.add_argument("--tiers", default="xl,t5", help="tiers to check (first of each)")
    parser.add_argument("--runs", type=int, default=3)
    parser.add_argument("--cold", action="store_true", help="caches were dropped just before")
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
    parser.add_argument(
        "--advisory",
        default="",
        help="tiers whose Overview over budget is reported, not failed (ADR-028 §7)",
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
            tier: capture_workspace(next(e for e in entries if e["tenantId"] == t)["emails"][0], t)
            for tier, t in chosen.items()
        }
    if args.capture_only:
        save_capture(args.capture_only, captured)
        print(f"saved the SQL of {len(captured)} Overviews")
        return 0
    results = [
        check_workspace(
            args.database_url,
            t,
            tier,
            captured.get(tier, []),
            args.runs,
            no_seqscan=args.no_seqscan,
        )
        for tier, t in chosen.items()
    ]
    v = verdict(results, cold=args.cold, advisory=advisory_tiers(args.advisory))
    text = summary_markdown(results, v, args.cold, no_seqscan=args.no_seqscan)
    print(text)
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
                    "budgetMs": {"warm": WARM_BUDGET_MS, "cold": COLD_BUDGET_MS},
                    "workspaces": [
                        {
                            "tier": r.tier,
                            "totalMs": r.total_ms(),
                            "coldMs": r.total_ms(0) if r.statements else None,
                            "byRequest": r.by_request(),
                            "findings": [asdict(f) for f in r.findings],
                            "statements": [
                                {"request": s.request, "sql": s.sql, "runsMs": s.runs_ms,
                                 "blocks": s.blocks, "plan": s.plan}
                                for s in r.statements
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
    return 0 if v.ok else 1


if __name__ == "__main__":
    sys.exit(main())
