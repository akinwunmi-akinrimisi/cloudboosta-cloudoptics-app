"""k6 reads the API's wait for a database connection and its "busy" answer (PRD v2 3a-2d;
ADR-028 §5, ADR-029 §4 and §9).

Since PR #203 every response of a request that took a database connection carries
``Server-Timing: db-wait;dur=<ms>`` (main.py ``ServerTiming``), and a request that waited too
long gets a 503 problem with ``code: "busy"``. The staging load test reads both with
``apps/e2e/load/server-timing.js``, which k6 imports. Node runs the same file here, on headers
and bodies the API really sends."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncConnection

from cloudoptics.perf import workload as w
from cloudoptics.platform import db

# The performance tests (3a-2d).
# CI runs this module's tests alone in the timing shard (docs/11f §1.7).
pytestmark = pytest.mark.timing

ROOT = Path(__file__).resolve().parents[3]
LOAD = ROOT / "apps/e2e/load"
PARSER = LOAD / "server-timing.js"
#: How test_health.py reads the API's header (PR #203).
DB_WAIT = re.compile(r"^db-wait;dur=(\d+\.\d)$")
BUSY_TITLE = "The service is busy. Try again in a few seconds."

#: Reads the cases from stdin and prints what server-timing.js makes of each.
DRIVER = """
import { readFileSync } from 'node:fs'
import { dbWaitMs, header, isBusy, lacksDbWait } from %s
const cases = JSON.parse(readFileSync(0, 'utf8'))
const answer = (c) => {
  if (c.kind === 'wait') return dbWaitMs(c.value)
  if (c.kind === 'header') return header(c.headers, c.name)
  if (c.kind === 'lacks') return lacksDbWait(c.status, c.value)
  return isBusy(c.status, c.body)
}
process.stdout.write(JSON.stringify(cases.map(answer)))
"""


def run_parser(cases: list[dict[str, Any]]) -> list[Any]:
    node = shutil.which("node")
    if node is None:
        if os.environ.get("CI"):
            pytest.fail("CI needs node to run apps/e2e/load/server-timing.js")
        pytest.skip("node is not installed")
    done = subprocess.run(  # noqa: S603 - this repository's file, fixed arguments
        [node, "--input-type=module", "-e", DRIVER % json.dumps(PARSER.as_uri())],
        input=json.dumps(cases),
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    answers: list[Any] = json.loads(done.stdout)
    return answers


def wait(value: str | None) -> dict[str, Any]:
    return {"kind": "wait", "value": value}


def busy(status: int, body: str) -> dict[str, Any]:
    return {"kind": "busy", "status": status, "body": body}


def problem(title: str, status: int = 503, **extra: Any) -> str:
    """An RFC 9457 problem as main.py's ``_problem`` writes it."""
    return json.dumps(
        {"type": "about:blank", "title": title, "status": status, "instance": "/v1/me", **extra}
    )


def test_3a_2d_server_timing_is_read_as_the_w3c_grammar_says() -> None:
    """W3C Server Timing §2: ``#server-timing-metric`` (a comma-separated list, so a CDN's own
    metrics may come first, and a quoted ``desc`` may hold a comma or a semicolon), optional
    whitespace around ``;`` and ``=``, a value that is a token or a quoted string, and of a
    repeated parameter "only the first instance is to be considered". The API sends
    ``db-wait``; a dur that is not a number is not recorded (the spec's user agent would
    read it as 0, which would flatter the p95)."""
    cases = {
        "db-wait;dur=12.3": 12.3,
        "db-wait;dur=0.0": 0,
        "db-wait;dur=1500": 1500,
        'cfL4;desc="?proto=TCP&rtt=1,2;x", db-wait;dur=4.5': 4.5,
        'db-wait;desc="a;b,c";dur=7.0': 7,
        "db-wait ; dur = 8.5": 8.5,
        'db-wait;dur="9.5"': 9.5,
        "db-wait;dur=1.0;dur=2.0": 1,
        "db-wait;dur=1.0, db-wait;dur=2.0": 1,
        "db-wait;dur=abc": None,
        "db-wait;dur=-1.0": None,
        "db-wait;dur=": None,
        "db-wait;dur=0x10": None,
        "db-wait": None,
        "db-wait;desc=x": None,
        "db-waiting;dur=3.0": None,
        "DB-WAIT;dur=3.0": None,
        "total;dur=3.0": None,
        "": None,
        None: None,
    }
    assert run_parser([wait(v) for v in cases]) == list(cases.values())


def test_3a_2d_a_busy_answer_is_a_503_problem_with_code_busy() -> None:
    """main.py answers a request that waited 5 s for a connection, a full job queue, or a
    database with no connection slot left with 503, ``code: "busy"`` and ``Retry-After: 5``
    (ADR-029 §4). ``/readyz``'s own 503 is "Database unavailable", not busy."""
    answered = problem(BUSY_TITLE, code="busy")
    cases = [
        (busy(503, answered), True),
        (busy(503, problem("Database unavailable")), False),
        (busy(503, problem(BUSY_TITLE)), False),
        (busy(503, problem(BUSY_TITLE, code="BUSY")), False),
        (busy(500, answered), False),
        (busy(429, answered), False),
        (busy(200, answered), False),
        (busy(503, "Service Unavailable"), False),
        (busy(503, "null"), False),
        (busy(503, ""), False),
        ({"kind": "busy", "status": 503, "body": None}, False),
    ]
    assert run_parser([c for c, _ in cases]) == [want for _, want in cases]


def lacks(status: int, value: str | None) -> dict[str, Any]:
    return {"kind": "lacks", "status": status, "value": value}


def test_3a_2d_a_successful_answer_without_its_db_wait_is_counted() -> None:
    """The #217 review: an empty ``db_wait_ms`` Trend passes its p95 threshold on no data, so
    k6 also counts the successful answers that came without a readable ``db-wait`` (a proxy, a
    CDN or a middleware change dropped it). A busy answer, or any other failure, may never have
    had a connection, so only 2xx answers count."""
    cases = [
        (lacks(200, "db-wait;dur=1.2"), False),
        (lacks(204, 'cfL4;desc="x", db-wait;dur=0.0'), False),
        (lacks(200, None), True),
        (lacks(200, ""), True),
        (lacks(200, "cfL4;desc=x"), True),
        (lacks(200, "db-wait;dur=abc"), True),
        (lacks(299, "total;dur=3.0"), True),
        (lacks(503, None), False),
        (lacks(304, None), False),
        (lacks(401, None), False),
        (lacks(199, None), False),
    ]
    assert run_parser([c for c, _ in cases]) == [want for _, want in cases]


def test_3a_2d_k6_finds_the_header_whatever_its_letter_case() -> None:
    """HTTP field names are case-insensitive; k6 canonicalises them (``Server-Timing``)."""
    cases = [
        ({"kind": "header", "headers": {"Server-Timing": "a"}, "name": "server-timing"}, "a"),
        ({"kind": "header", "headers": {"server-timing": "b"}, "name": "Server-Timing"}, "b"),
        ({"kind": "header", "headers": {"Content-Type": "c"}, "name": "Server-Timing"}, ""),
        ({"kind": "header", "headers": None, "name": "Server-Timing"}, ""),
    ]
    assert run_parser([c for c, _ in cases]) == [want for _, want in cases]


def test_3a_2d_every_answer_k6_checks_for_db_wait_takes_a_connection(app) -> None:  # type: ignore[no-untyped-def]
    """``db_wait_missing`` counts the 2xx answers k6 observes, except ``/v1/dev/token``'s: the
    page views and setup()'s ``/v1/me``. Each is served by a route that takes its connection
    through ``session_dependency``, so it always carries ``db-wait`` (main.py ServerTiming),
    and a missing one means the header was lost on the way. ``/v1/dev/token`` takes none."""
    from fastapi.routing import iter_route_contexts
    from test_route_membership import _calls

    tenant = "/v1/tenants/00000000-0000-0000-0000-000000000001"
    paths = {"/v1/me"} | {
        (path if path.startswith("/v1/") else tenant + path).split("?", 1)[0]
        for waves in w.PAGES.values()
        for wave in waves
        for _, path, _ in wave
    }
    routes = [r for r in iter_route_contexts(app.routes) if getattr(r, "dependant", None)]

    def served_by(method: str, path: str) -> Any:
        for route in routes:
            pattern = re.sub(r"\{[^/}]+\}", "[^/]+", route.path)
            if method in (route.methods or ()) and re.fullmatch(pattern, path):
                return route
        raise AssertionError(f"no {method} route serves {path}")

    assert len(paths) == 13, sorted(paths)
    for path in sorted(paths):
        assert db.session_dependency in _calls(served_by("GET", path).dependant), path
    assert db.session_dependency not in _calls(served_by("POST", "/v1/dev/token").dependant)


async def _hold(count: int) -> list[AsyncConnection]:
    return [await db.get_engine().connect() for _ in range(count)]


async def test_3a_2d_k6_reads_what_the_api_really_sends(app, login, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """The header of a real ``GET /v1/me``, and a real busy answer (every request connection
    held past ``db_pool_timeout``, as test_health.py does), read by server-timing.js agree
    with test_health.py's reading; ``/healthz`` takes no connection and sends no header."""
    from cloudoptics.platform.settings import get_settings

    settings = get_settings()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        headers = await login()
        ok = await c.get("/v1/me", headers=headers)
        healthz = await c.get("/healthz")
        monkeypatch.setattr(settings, "db_pool_timeout", 0.2)
        for cached in (db.get_engine, db.get_sessionmaker):
            cached.cache_clear()
        try:
            held = await _hold(settings.db_pool_size + settings.db_max_overflow)
            try:
                full = await c.get("/v1/me", headers=headers)
            finally:
                for conn in held:
                    await conn.close()
        finally:
            await db.get_engine().dispose()
            for cached in (db.get_engine, db.get_sessionmaker):
                cached.cache_clear()
    assert ok.status_code == 200 and full.status_code == 503, full.text
    sent = ok.headers["server-timing"]
    match = DB_WAIT.match(sent)
    assert match is not None, sent
    full_timing = full.headers.get("server-timing")
    full_match = DB_WAIT.match(full_timing) if full_timing else None
    assert "server-timing" not in healthz.headers
    cases = [
        wait(sent),
        wait(full_timing),
        {"kind": "header", "headers": dict(ok.headers), "name": "Server-Timing"},
        busy(full.status_code, full.text),
        busy(ok.status_code, ok.text),
        busy(healthz.status_code, healthz.text),
        lacks(ok.status_code, sent),
        lacks(full.status_code, full_timing),
        lacks(healthz.status_code, healthz.headers.get("server-timing")),
    ]
    assert run_parser(cases) == [
        float(match.group(1)),
        float(full_match.group(1)) if full_match else None,
        sent,
        True,
        False,
        False,
        False,
        False,
        True,  # a 200 with no connection: what a dropped header looks like
    ]
    assert full.json()["code"] == "busy" and full.json()["title"] == BUSY_TITLE


def test_3a_2d_k6_records_the_wait_and_busy_answers_and_load_3x_fails_on_them() -> None:
    """ADR-029 §9: the staging load test fails on the wait itself, a Trend on ``db-wait`` with
    p95 under 250 ms (the API's own warning, ``DB_WAIT_WARN_MS``) and no busy answer at all.
    Only load-3x judges them (ADR-028 §5); the soak and the spike record them. Every response
    from the API is read: the page views, setup()'s ``/v1/me`` and the dev sign-in."""
    assert w.DB_WAIT_P95_MS == db.DB_WAIT_WARN_MS == 250
    assert w.k6_workload()["dbWaitP95Ms"] == w.DB_WAIT_P95_MS
    script = (LOAD / "scenarios.js").read_text(encoding="utf-8")
    assert "import { dbWaitMs, header, isBusy, lacksDbWait } from './server-timing.js'" in script
    assert "import { Counter, Rate, Trend } from 'k6/metrics'" in script
    assert "const dbWait = new Trend('db_wait_ms', true)" in script
    assert "const busyAnswers = new Counter('busy_answers')" in script
    assert "const dbWaitMissing = new Rate('db_wait_missing')" in script
    assert "if (!MODEL.dbWaitP95Ms) throw new Error" in script
    observe = script.split("function observe(res, tags, connects = true) {", 1)[1]
    observe = observe.split("\n}\n", 1)[0]
    assert "dbWait.add(waited, tags)" in observe
    assert "busyAnswers.add(isBusy(res.status, res.body) ? 1 : 0, tags)" in observe
    assert "header(res.headers, 'Server-Timing')" in observe
    assert "if (connects) dbWaitMissing.add(lacksDbWait(res.status, timing), tags)" in observe
    load_page = script.split("function loadPage(headers, page, ws) {", 1)[1].split("\n}\n", 1)[0]
    assert "observe(res, " in load_page
    setup = script.split("export function setup() {", 1)[1].split("\n}\n", 1)[0]
    assert "observe(me, " in setup
    sign_in = script.split("function signIn(email) {", 1)[1].split("\n}\n", 1)[0]
    dev = sign_in.split("/v1/dev/token", 1)[1]
    # /v1/dev/token takes no database connection (identity/dev.py): not counted as missing.
    assert "observe(res, { kind: 'auth', name: 'dev-token' }, false)" in dev
    assert ", false)" not in load_page and ", false)" not in setup.split("observe(me, ", 1)[1][:40]
    assert "observe(" not in sign_in.split("/v1/dev/token", 1)[0]  # not WorkOS's answers
    load3x = script.split("if (SCENARIO === 'load-3x') {", 1)[1].split("\n}\n", 1)[0]
    assert "thresholds.busy_answers = ['count<1']" in load3x
    assert "thresholds.db_wait_ms = [`p(95)<${MODEL.dbWaitP95Ms}`]" in load3x
    assert "thresholds.db_wait_missing = ['rate<0.01']" in load3x
    assert script.count("thresholds.busy_answers") == 1
    assert script.count("thresholds.db_wait_ms") == 1
    assert script.count("thresholds.db_wait_missing") == 1
    stats = next(ln for ln in script.splitlines() if "summaryTrendStats" in ln)
    assert "'p(95)'" in stats
    parser = PARSER.read_text(encoding="utf-8")
    assert "import " not in parser  # no k6 module: node runs it too


def test_3a_2d_the_docs_say_what_a_busy_answer_means_and_rb_24_reports_it() -> None:
    """ADR-028 §5 says what a busy answer means (ADR-029 §4) and that RB-24 reports it; RB-24's
    connection figures are ADR-029's (6 per API instance, 12 during a deploy, 6 for the worker,
    20 of 22) and its steps read ``busy_answers`` and ``db_wait_ms``."""
    adr = (ROOT / "docs/adr/028-load-and-soak-testing.md").read_text(encoding="utf-8")
    s5 = adr.split("### 5. k6 scenarios and the staging runs", 1)[1].split("\n### 6.", 1)[0]
    for needle in ("`busy_answers`", "`db_wait_ms`", "ADR-029 §4", "ADR-029 §9", "RB-24"):
        assert needle in s5, needle
    # The guard against an empty Trend, and what it does not see (PR #218's review): a wait that
    # timed out answers busy without db-wait, so db_wait_ms leaves out the longest waits.
    for needle in ("`db_wait_missing`", "**Known limitation**", "3a-HOLD-2"):
        assert needle in s5, needle
    assert "checks a connection out of the API's pool" not in s5
    runbook = (ROOT / "docs/11g_runbooks_and_operational_readiness.md").read_text(encoding="utf-8")
    rb24 = runbook.split("### RB-24:", 1)[1].split("\n### RB-", 1)[0]
    staging = rb24.split("**What it does to staging.**", 1)[1].split("\n", 1)[0]
    for needle in ("6 per API instance", "12 during a deploy", "6 for the worker", "20 of 22"):
        assert needle in staging, needle
    assert "ADR-029" in staging and "19" not in staging and "24 (" not in staging
    step9 = rb24.split("\n9. **Load test, then spike.**", 1)[1].split("\n10. ", 1)[0]
    step10 = rb24.split("\n10. **Soak.**", 1)[1].split("\n11. ", 1)[0]
    record = rb24.split("\n    4. Record", 1)[1].split("\n", 1)[0]
    for part in (step9, step10, record):
        assert "`busy_answers`" in part and "`db_wait_ms`" in part
    assert "`db_wait_missing`" in step9 and "Known limitation" in step9 and "3a-HOLD-2" in step9
    fails = rb24.split("**If a threshold fails.**", 1)[1].split("\n", 1)[0]
    assert "`db_wait_missing` at 1% or more" in fails
