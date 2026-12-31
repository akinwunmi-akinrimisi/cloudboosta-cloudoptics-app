"""The database connection budget (ADR-029): the most connections every process can open,
added up, fit the database.

DigitalOcean's managed PostgreSQL gives a 1 GiB node 22 connections for clients ("Clusters provide
25 connections per 1 GiB of RAM", "3 connections per cluster are reserved for maintenance", and
the limits page lists 22; read 24 Dec 2026). The API (twice while a deploy replaces it), the
worker, the migrate job and one admin session share them, and 2 stay spare. These tests read
the code's defaults and infra/digitalocean/app.yaml as App Platform gets it, so a bigger pool, a
higher worker concurrency or another instance fails CI until the budget makes room for it.
"""

from __future__ import annotations

import ast
import asyncio
import importlib.util
import os
import re
import secrets
import subprocess
import sys
import time
from collections import deque
from pathlib import Path
from typing import Any

import psycopg
import pytest
import yaml
from pydantic import ValidationError
from sqlalchemy import event

from cloudoptics.platform import db, jobs
from cloudoptics.platform.settings import Settings

ROOT = Path(__file__).resolve().parents[3]
APP_SPEC = ROOT / "infra" / "digitalocean" / "app.yaml"
PRODUCTION_SPEC = ROOT / "infra" / "digitalocean" / "app.production.yaml"
PROVISION = ROOT / "infra" / "digitalocean" / "provision.py"
MIGRATIONS_ENV = ROOT / "apps" / "api" / "migrations" / "env.py"
SRC = ROOT / "apps" / "api" / "src" / "cloudoptics"

#: DigitalOcean's "Available Backend Connections" by node size (PostgreSQL limits page, last
#: verified 22 Dec 2026, read 24 Dec 2026). A size not listed here fails the test: read the
#: page and add it.
CLIENT_CONNECTIONS = {"db-s-1vcpu-1gb": 22, "db-s-1vcpu-2gb": 47}
#: One psql session by the owner (a runbook check, a restore test) at any time.
ADMIN_SESSIONS = 1
#: App Platform's docs do not say a deploy never runs the old and the new API instance at once
#: (ADR-029 §3), so a deploy counts every API instance twice.
DEPLOY_OVERLAP = 2
#: The worker's LISTEN connection, outside its pool (Procrastinate docs, "Mind the size of your
#: PostgreSQL pool").
LISTEN = 1
#: Connections kept spare (review of PR #203): a one-off console command, a slow disconnect.
HEADROOM = 2

POOL_FIELDS = (
    "db_pool_size",
    "db_max_overflow",
    "db_pool_timeout",
    "db_side_pool_size",
    "db_side_max_overflow",
    "db_side_pool_timeout",
    "jobs_pool_min_size",
    "jobs_pool_max_size",
    "jobs_pool_timeout",
    "readyz_timeout_s",
    "worker_concurrency",
)


def spec(path: Path = APP_SPEC) -> dict[str, Any]:
    loaded: dict[str, Any] = yaml.safe_load(path.read_text())
    return loaded


def component(kind: str, name: str, app: dict[str, Any] | None = None) -> dict[str, Any]:
    for comp in (app or spec()).get(kind, []):
        if comp["name"] == name:
            found: dict[str, Any] = comp
            return found
    raise AssertionError(f"no {kind} component {name!r} in app.yaml")


def settings_for(comp: dict[str, Any]) -> Settings:
    """The pool settings a component runs with: its app.yaml values, else the code's defaults
    (never the test process's environment)."""
    env = {e["key"]: str(e["value"]) for e in comp.get("envs", []) if "value" in e}
    values = {
        name: env.get(f"CLOUDOPTICS_{name.upper()}", Settings.model_fields[name].default)
        for name in POOL_FIELDS
    }
    return Settings(**values)


def most(pool: dict[str, Any]) -> int:
    """A SQLAlchemy pool's most connections (pool_size kept, max_overflow on top)."""
    return int(pool["pool_size"]) + int(pool["max_overflow"])


def api_connections(s: Settings) -> dict[str, int]:
    return {
        "requests (main pool)": most(db.pool_settings("main", s)),
        "short writes (side pool)": most(db.pool_settings("side", s)),
        "/readyz (probe)": most(db.pool_settings("probe", s)),
        "queueing jobs (job pool)": int(jobs.job_pool_kwargs(s)["max_size"]),
    }


def worker_connections(s: Settings) -> dict[str, int]:
    return {
        "job queue (pool)": int(jobs.worker_pool_kwargs(s)["max_size"]),
        "job queue (LISTEN)": LISTEN,
        "jobs' queries (main pool)": most(db.pool_settings("main", s)),
        # No job reaches the side engine (test_3a_3_no_worker_job_builds_the_side_pool).
        "short writes (side pool)": 0,
    }


def provision_module() -> Any:
    spec = importlib.util.spec_from_file_location("provision_budget", PROVISION)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def database_limit(environment: str = "staging") -> int:
    """The node size provision.py creates for ``environment`` (ADR-036: production's own)."""
    size = provision_module().ENVIRONMENTS[environment].db_size
    assert size in CLIENT_CONNECTIONS, f"read DigitalOcean's limits page for {size}"
    return int(CLIENT_CONNECTIONS[size])


def budget(app: dict[str, Any]) -> dict[str, int]:
    """Every process's most connections at the worst moment of a deploy (ADR-029 §2)."""
    api = component("services", "api", app)
    worker = component("workers", "worker", app)
    rows = {
        "api": DEPLOY_OVERLAP
        * int(api.get("instance_count", 1))
        * sum(api_connections(settings_for(api)).values()),
        "worker": int(worker.get("instance_count", 1))
        * sum(worker_connections(settings_for(worker)).values()),
        # alembic runs on one connection (NullPool, migrations/env.py)
        "jobs": len(app.get("jobs", [])),
        "admin": ADMIN_SESSIONS,
    }
    return rows


# --- (a) the budget ---------------------------------------------------------------------


def test_3a_3_every_pool_added_up_fits_the_database_even_while_a_deploy_overlaps() -> None:
    rows = budget(spec())
    total = sum(rows.values())
    room = database_limit() - HEADROOM
    assert total <= room, f"{total} connections > {room} ({database_limit()} less spare): {rows}"
    # The figures ADR-029's table states (a change to a pool must change the ADR too).
    api = component("services", "api")
    worker = component("workers", "worker")
    assert api_connections(settings_for(api)) == {
        "requests (main pool)": 3,
        "short writes (side pool)": 1,
        "/readyz (probe)": 1,
        "queueing jobs (job pool)": 1,
    }
    assert worker_connections(settings_for(worker)) == {
        "job queue (pool)": 2,
        "job queue (LISTEN)": 1,
        "jobs' queries (main pool)": 3,
        "short writes (side pool)": 0,
    }
    assert rows == {"api": 12, "worker": 6, "jobs": 1, "admin": 1}  # 20 of 22


def test_3a_3_an_old_worker_still_running_during_a_deploy_needs_the_2_gib_node() -> None:
    """App Platform gives a worker grace_period_seconds (default 120 s) to stop after SIGTERM,
    and checks workers with liveness only, so the old worker may run beside the new one for up
    to two minutes (ADR-029 §3). Counted, that is 26: more than the 1 GiB node's 22, within the
    2 GiB node's 47. Resizing costs money, so it waits for the deploy check (ADR-029 §10)."""
    rows = budget(spec())
    with_old_worker = sum(rows.values()) + rows["worker"]
    assert with_old_worker == 26
    assert with_old_worker > CLIENT_CONNECTIONS["db-s-1vcpu-1gb"]
    assert with_old_worker + HEADROOM <= CLIENT_CONNECTIONS["db-s-1vcpu-2gb"]


@pytest.mark.parametrize(
    ("kind", "name", "change"),
    [
        ("services", "api", {"instance_count": 2}),
        ("workers", "worker", {"instance_count": 2}),
        ("services", "api", {"env": ("CLOUDOPTICS_DB_POOL_SIZE", "4")}),
        ("services", "api", {"env": ("CLOUDOPTICS_DB_MAX_OVERFLOW", "1")}),
        ("services", "api", {"env": ("CLOUDOPTICS_DB_SIDE_MAX_OVERFLOW", "1")}),
        ("services", "api", {"env": ("CLOUDOPTICS_JOBS_POOL_MAX_SIZE", "2")}),
        ("workers", "worker", {"env": ("CLOUDOPTICS_WORKER_CONCURRENCY", "3")}),
        ("workers", "worker", {"env": ("CLOUDOPTICS_DB_POOL_SIZE", "4")}),
        ("jobs", "migrate", {"copy": True}),
    ],
)
def test_3a_3_one_more_connection_anywhere_breaks_the_budget(
    kind: str, name: str, change: dict[str, Any]
) -> None:
    app = spec()
    comp = component(kind, name, app)
    if "instance_count" in change:
        comp["instance_count"] = change["instance_count"]
    if "env" in change:
        key, value = change["env"]
        comp["envs"] = [e for e in comp.get("envs", []) if e.get("key") != key]
        comp["envs"].append({"key": key, "value": value})
    if change.get("copy"):
        app["jobs"].append({**comp, "name": "another"})
    assert sum(budget(app).values()) > database_limit() - HEADROOM


def test_3a_3_a_larger_database_raises_the_limit_from_digitaloceans_table() -> None:
    assert CLIENT_CONNECTIONS["db-s-1vcpu-1gb"] == 22  # 25 per GiB less 3 for maintenance
    assert CLIENT_CONNECTIONS["db-s-1vcpu-2gb"] == 47
    assert database_limit() == 22  # staging's node (provision.py)
    assert database_limit("production") == 47  # production's node (ADR-036)


def test_3a_3_production_fits_its_node_even_with_an_old_worker_beside_the_new_one() -> None:
    """ADR-036: production gets the 2 GiB node so the deploy overlap of ADR-029 §3 (old worker
    still running for up to two minutes) fits, with the spare connections kept."""
    rows = budget(spec(PRODUCTION_SPEC))
    assert rows == budget(spec())  # the same processes and pools as staging
    with_old_worker = sum(rows.values()) + rows["worker"]
    assert with_old_worker + HEADROOM <= database_limit("production")


def test_3a_3_the_migrate_job_holds_one_connection() -> None:
    source = MIGRATIONS_ENV.read_text()
    assert "poolclass=pool.NullPool" in source
    assert source.count("create_engine(") == 1
    assert [j["name"] for j in spec()["jobs"]] == ["migrate"]


#: What every connection of the app passes to psycopg with the default settings: JIT off
#: (ADR-028 §6.3, PR #201) and libpq's connect timeout (ADR-029 §4).
APP_CONNECT_ARGS = {"options": "-c jit=off", "connect_timeout": db.CONNECT_TIMEOUT_S}


def test_3a_3_the_connect_options_keep_jit_off_and_add_the_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert db._connect_args() == APP_CONNECT_ARGS
    monkeypatch.setattr(db, "get_settings", lambda: Settings(db_jit=True))
    assert db._connect_args() == {"connect_timeout": db.CONNECT_TIMEOUT_S}


def test_3a_3_the_worker_has_enough_connections_for_its_concurrency() -> None:
    """Each running job may hold a second connection (a progress write, a nested session), so
    with one connection more than its jobs the worker always has one free: no job waits for
    another to finish. Procrastinate's pool is the concurrency: its calls hold a connection
    for one statement and our jobs are long (Procrastinate docs: "the longer your job time,
    the smaller your pool may be")."""
    worker = settings_for(component("workers", "worker"))
    assert most(db.pool_settings("main", worker)) >= worker.worker_concurrency + 1
    assert jobs.worker_pool_kwargs(worker) == {
        "min_size": 1,
        "max_size": worker.worker_concurrency,
        "timeout": jobs.WORKER_POOL_TIMEOUT_S,
        "kwargs": APP_CONNECT_ARGS,
    }
    assert jobs.worker_pool_kwargs(Settings(worker_concurrency=5))["max_size"] == 5
    # Jobs may wait longer for a connection than a person's request does.
    assert worker.db_pool_timeout >= 30


def test_3a_3_the_code_defaults_are_the_apis_budget() -> None:
    """The defaults are what the API runs with (app.yaml sets none of them for it) and what the
    worker runs with until Staging setup applies the spec, so both must be safe."""
    defaults = Settings(**{name: Settings.model_fields[name].default for name in POOL_FIELDS})
    assert sum(api_connections(defaults).values()) == 6
    assert db.pool_settings("main", defaults) == {
        "pool_size": 3,
        "max_overflow": 0,
        "pool_timeout": 5.0,
    }
    assert db.pool_settings("side", defaults) == {
        "pool_size": 1,
        "max_overflow": 0,
        "pool_timeout": 2.0,
    }
    assert db.pool_settings("probe", defaults) == {
        "pool_size": 1,
        "max_overflow": 0,
        "pool_timeout": 1.5,
    }
    assert jobs.job_pool_kwargs(defaults) == {
        "min_size": 0,
        "max_size": 1,
        "timeout": 5.0,
        "kwargs": APP_CONNECT_ARGS,
    }
    api = component("services", "api")
    set_by_spec = {e["key"] for e in api.get("envs", [])}
    assert not {f"CLOUDOPTICS_{name.upper()}" for name in POOL_FIELDS} & set_by_spec


def test_3a_3_pool_settings_refuse_sizes_sqlalchemy_or_psycopg_read_differently() -> None:
    # SQLAlchemy: "a pool_size setting of 0 indicates no limit".
    with pytest.raises(ValidationError):
        Settings(db_pool_size=0)
    with pytest.raises(ValidationError):
        Settings(db_side_pool_size=0)
    with pytest.raises(ValidationError):
        Settings(db_max_overflow=-1)  # SQLAlchemy: -1 means no overflow limit
    with pytest.raises(ValidationError):
        Settings(jobs_pool_max_size=0)
    with pytest.raises(ValidationError):
        Settings(jobs_pool_min_size=2, jobs_pool_max_size=1)  # psycopg_pool refuses it
    assert Settings(jobs_pool_min_size=1, jobs_pool_max_size=1).jobs_pool_min_size == 1


def test_3a_3_every_engine_is_built_with_its_pool_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    built: list[dict[str, Any]] = []
    real = db.create_async_engine

    def record(url: str, **kwargs: Any) -> Any:
        built.append(kwargs)
        return real(url, **kwargs)  # connects only when used, which this test never does

    monkeypatch.setattr(db, "create_async_engine", record)
    for factory, pool in (
        (db.get_engine, "main"),
        (db.get_side_engine, "side"),
        (db.get_probe_engine, "probe"),
    ):
        engine = factory.__wrapped__()
        # Every checkout of every app pool is checked for a leftover context (3a-HOLD-2).
        assert event.contains(engine.sync_engine, "checkout", db._refuse_leftover_context)
        kwargs = built.pop()
        # Both sets of options: PR #201's JIT off and ADR-029's connect timeout.
        assert kwargs.pop("connect_args") == APP_CONNECT_ARGS
        assert db.CONNECT_TIMEOUT_S >= 2  # libpq's least
        assert db.pool_settings("main")["pool_timeout"] > db.CONNECT_TIMEOUT_S
        # No bound values in errors or logs (test_database_errors.py).
        assert kwargs == {"pool_pre_ping": True, "hide_parameters": True, **db.pool_settings(pool)}


def test_3a_3_only_the_api_opens_the_readyz_connection() -> None:
    """The probe pool is counted for the API only: /readyz is its one user, and the worker
    process never builds the API."""
    users = sorted(
        str(p.relative_to(SRC)).replace(os.sep, "/")
        for p in SRC.rglob("*.py")
        if "get_probe_engine" in p.read_text(encoding="utf-8")
    )
    assert users == ["main.py", "platform/db.py"]
    code = (
        "import sys, cloudoptics.worker; from cloudoptics.platform.jobs import get_job_app;"
        " get_job_app(); print('cloudoptics.main' in sys.modules)"
    )
    out = subprocess.run(  # noqa: S603 - fixed command, this interpreter
        [sys.executable, "-c", code], capture_output=True, text=True, check=True, timeout=600
    )
    assert out.stdout.strip() == "False"


def _module_name(path: Path) -> str:
    parts = ["cloudoptics", *path.relative_to(SRC).with_suffix("").parts]
    return ".".join(parts[:-1] if parts[-1] == "__init__" else parts)


def _reachable_from_jobs() -> set[tuple[str, str]]:
    """Every function of the package a worker job can call: from each task the job app
    registers, follow the calls (and functions passed along) that name a function of the
    package, directly, through a module alias (``ratelimit.hit``) or ``from x import f``."""
    trees = {_module_name(p): ast.parse(p.read_text(encoding="utf-8")) for p in SRC.rglob("*.py")}
    functions: dict[tuple[str, str], list[ast.AST]] = {}
    imports: dict[str, dict[str, tuple[str, Any]]] = {}
    for module, tree in trees.items():
        table: dict[str, tuple[str, Any]] = {}
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                functions.setdefault((module, node.name), []).append(node)
            elif isinstance(node, ast.ImportFrom) and (node.module or "").startswith("cloudoptics"):
                for alias in node.names:
                    full = f"{node.module}.{alias.name}"
                    found = (
                        ("module", full)
                        if full in trees
                        else ("function", (node.module, alias.name))
                    )
                    table[alias.asname or alias.name] = found
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name.startswith("cloudoptics") and alias.asname:
                        table[alias.asname] = ("module", alias.name)
        imports[module] = table

    def called(module: str, node: ast.AST) -> set[tuple[str, str]]:
        table, out = imports[module], set()
        for n in ast.walk(node):
            if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load):
                kind, target = table.get(n.id, ("", None))
                out.add(target if kind == "function" else (module, n.id))
            elif isinstance(n, ast.Attribute) and isinstance(n.value, ast.Name):
                kind, target = table.get(n.value.id, ("", None))
                if kind == "module":
                    out.add((target, n.attr))
                elif n.value.id in ("self", "cls"):
                    out.add((module, n.attr))
        return {f for f in out if f in functions}

    from cloudoptics.platform.jobs import get_job_app

    starts = {(t.func.__module__, t.func.__name__) for t in get_job_app().tasks.values()}
    outside = {s for s in starts if s not in functions}
    assert outside == {("procrastinate.builtin_tasks", "remove_old_jobs")}, outside
    seen, queue = set(starts), deque(starts)
    while queue:
        current = queue.popleft()
        for node in functions.get(current, []):
            for f in called(current[0], node) - seen:
                seen.add(f)
                queue.append(f)
    return seen


def test_3a_3_no_worker_job_builds_the_side_pool(app) -> None:  # type: ignore[no-untyped-def]
    """The side pool is the API's (rate limits, the support-access log): the worker's budget
    counts none, so no job may reach ``get_side_engine`` or the functions that use it. (``app``
    first: the job app it reads is cached, and must not be built before the test database.)"""
    users = sorted(
        str(p.relative_to(SRC)).replace(os.sep, "/")
        for p in SRC.rglob("*.py")
        if "get_side_engine(" in p.read_text(encoding="utf-8")
    )
    assert users == ["platform/db.py", "platform/ratelimit.py", "support/service.py"]
    reachable = _reachable_from_jobs()
    # Not vacuous: jobs reach the main pool through the session factory.
    assert ("cloudoptics.platform.db", "get_engine") in reachable
    assert ("cloudoptics.reporting.jobs", "weekly") in reachable
    for api_only in (
        ("cloudoptics.platform.db", "get_side_engine"),
        ("cloudoptics.platform.db", "get_probe_engine"),
        ("cloudoptics.platform.ratelimit", "hit"),
        ("cloudoptics.support.service", "record_request"),
    ):
        assert api_only not in reachable, f"a worker job reaches {'.'.join(api_only)}"


#: Where the repository opens database connections outside platform/db.py and
#: platform/jobs.py, and how each is counted (ADR-029 §2).
CONNECTION_OPENERS = {
    # the migrate job: one connection (NullPool), its own row in the budget
    "apps/api/migrations/env.py",
    # the E2E harness's server setup, run in CI and locally only, never deployed
    "apps/e2e/server/serve.py",
    # the CI performance gate (ADR-028 §4): CI's own database only
    "apps/api/src/cloudoptics/perf/gate.py",
    # the load-test seed (RB-24), run by the owner from a console: the admin row, one
    # connection while --jobs is left out on staging (its default away from this machine)
    "apps/api/src/cloudoptics/perf/seed.py",
    # the restore drill: its own restored cluster (RB-03); on the live one, the admin session
    "infra/digitalocean/restore_test.py",
}
#: The names, not only their calls, so an alias (``make = create_async_engine``) or a
#: ``from psycopg import connect`` is caught too.
OPENS_A_CONNECTION = re.compile(
    r"\b(?:create_async_engine|create_engine|engine_from_config|async_engine_from_config|"
    r"(?:Sync)?PsycopgConnector|(?:Async)?(?:Null)?ConnectionPool)\b|"
    r"\bpsycopg\.connect\b|Connection\.connect\b|from psycopg import [^\n]*\bconnect\b|"
    r"\basyncpg\b"
)


def test_3a_3_every_place_that_opens_a_database_connection_is_counted() -> None:
    """A new engine, pool or connection outside db.py and jobs.py would sit outside the
    budget: it fails here until it is counted (the list above, ADR-029)."""
    tracked = subprocess.run(
        ["git", "ls-files", "*.py"],  # noqa: S607 - git on PATH, as in CI
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
    ).stdout.split()
    openers = {
        path
        for path in tracked
        if not path.startswith("apps/api/tests/")
        and OPENS_A_CONNECTION.search((ROOT / path).read_text(encoding="utf-8"))
    }
    assert openers == {
        "apps/api/src/cloudoptics/platform/db.py",
        "apps/api/src/cloudoptics/platform/jobs.py",
        *CONNECTION_OPENERS,
    }


def _api_routes(routes: list[Any]) -> list[Any]:
    """Every route of the app, including those of included routers (FastAPI 0.168 keeps an
    included router's routes behind ``original_router``)."""
    from fastapi.routing import APIRoute

    found: list[Any] = []
    for route in routes:
        if isinstance(route, APIRoute):
            found.append(route)
        inner = getattr(route, "original_router", None)
        if inner is not None:
            found.extend(_api_routes(inner.routes))
    return found


def _solved_in_order(dependant: Any) -> list[Any]:
    """The dependencies FastAPI solves for a route, in order: each one's own dependencies
    first, then itself; one cached per request ("FastAPI will know to call that
    sub-dependency only once per request", FastAPI docs, sub-dependencies)."""
    order: list[Any] = []

    def walk(node: Any) -> None:
        for sub in node.dependencies:
            if sub.use_cache and sub.call in order:
                continue
            walk(sub)
            order.append(sub.call)

    walk(dependant)
    return order


def test_3a_3_every_route_counts_its_rate_limits_before_it_takes_a_connection(app) -> None:  # type: ignore[no-untyped-def]
    """A 429, and the limiter's own write on the side pool, must not hold one of the three
    request connections (ADR-029 §4): on every route the per-user and per-address limits
    are solved before the session that takes the connection."""
    from cloudoptics.identity import deps
    from cloudoptics.platform import ratelimit

    routes = _api_routes(app.routes)
    assert len(routes) > 100  # the walk reached the included routers
    checked = 0
    for route in routes:
        order = _solved_in_order(route.dependant)
        if db.session_dependency not in order:
            continue
        session_at = order.index(db.session_dependency)
        limits = [
            i
            for i, call in enumerate(order)
            if call is deps.rate_limited_claims
            or getattr(call, "__module__", "") == ratelimit.__name__
        ]
        if deps.current_user in order:
            assert deps.rate_limited_claims in order, route.path
        checked += bool(limits)
        assert all(i < session_at for i in limits), (sorted(route.methods), route.path)
    assert checked > 100


def test_3a_3_readyz_answers_before_app_platform_gives_up_on_it() -> None:
    """/readyz stops waiting for the database before App Platform's health check times out,
    so the check gets a 503 from the API, not a hang (app spec reference: timeout_seconds)."""
    check = component("services", "api")["health_check"]
    assert check["http_path"] == "/readyz"
    assert "liveness_health_check" not in component("services", "api")  # never a restart
    default = Settings.model_fields["readyz_timeout_s"].default
    assert default < check["timeout_seconds"]
    assert check["failure_threshold"] * check["period_seconds"] >= 60


# --- (b) the API under concurrent requests and queueing ----------------------------------


async def _api_connections(conninfo: str, name: str) -> int:
    async with await psycopg.AsyncConnection.connect(
        conninfo, autocommit=True, application_name="budget-watch"
    ) as conn:
        cur = await conn.execute(
            "SELECT count(*) FROM pg_stat_activity WHERE application_name = %s"
            " AND usename = 'cloudoptics_app'",
            (name,),
        )
        row = await cur.fetchone()
        assert row is not None
        return int(row[0])


async def _fresh_pools() -> None:
    for factory in (db.get_engine, db.get_side_engine, db.get_probe_engine):
        if factory.cache_info().currsize:
            await factory().dispose()
        factory.cache_clear()
    db.get_sessionmaker.cache_clear()


# A short wait that must not run out: closed connections must be gone within 5 s (CI-SPEED).
@pytest.mark.timing
async def test_3a_3_the_api_stays_inside_its_budget_while_it_serves_and_queues_at_once(
    app, client, login, owner_sql, database, monkeypatch
) -> None:  # type: ignore[no-untyped-def]
    """Requests, rate-limit writes, /readyz and queued jobs all at once: pg_stat_activity never
    shows the API with more connections than its budget, and the requests all succeed."""
    from test_connections import workspace

    from cloudoptics.platform.settings import get_settings

    settings = get_settings()
    tenant, headers = await workspace(client, login)
    ids = []
    for _ in range(6):
        r = await client.post(
            f"/v1/tenants/{tenant}/connections",
            json={"awsAccountId": f"{secrets.randbelow(10**12):012d}"},
            headers=headers,
        )
        ids.append(r.json()["connection"]["id"])

    # Only this test's connections carry this name (libpq reads PGAPPNAME when it connects).
    name = f"budget-{secrets.token_hex(4)}"
    await _fresh_pools()
    monkeypatch.setenv("PGAPPNAME", name)
    monkeypatch.setattr(settings, "jobs_mode", "queue")
    monkeypatch.setattr(settings, "rate_limit_enabled", True)  # the side pool too
    admin = database["owner"].replace("postgresql+psycopg://", "postgresql://", 1)
    peak = 0
    stop = asyncio.Event()

    async def watch() -> None:
        nonlocal peak
        while not stop.is_set():
            peak = max(peak, await _api_connections(admin, name))
            await asyncio.sleep(0.005)

    limit = sum(api_connections(settings).values())
    watcher = asyncio.create_task(watch())
    try:
        async with app.router.lifespan_context(app):
            calls = [
                client.post(f"/v1/tenants/{tenant}/connections/{cid}/validate", headers=headers)
                for cid in ids * 5
            ]
            calls += [
                client.get(f"/v1/tenants/{tenant}/connections", headers=headers) for _ in range(20)
            ]
            calls += [client.get("/v1/me", headers=headers) for _ in range(20)]
            calls += [client.get("/readyz") for _ in range(10)]
            started = time.monotonic()
            responses = await asyncio.gather(*calls)
            elapsed = time.monotonic() - started
            await asyncio.sleep(0.05)
            open_while_serving = await _api_connections(admin, name)
        # A closed connection's server process ends a moment later.
        deadline = time.monotonic() + 5
        while (after_shutdown := await _api_connections(admin, name)) and (
            time.monotonic() < deadline
        ):
            await asyncio.sleep(0.05)
        queued = owner_sql(
            "SELECT count(*) FROM procrastinate_jobs WHERE status = 'todo'"
            " AND task_name = 'connectors:connection.validate'"
            " AND args->>'connection_id' = ANY(%s)",
            ids,
        )
    finally:
        stop.set()
        await watcher
        await _fresh_pools()
        owner_sql("DELETE FROM procrastinate_jobs WHERE args->>'connection_id' = ANY(%s)", ids)

    assert sorted({r.status_code for r in responses}) == [200, 202], elapsed
    assert queued == [(len(ids),)]  # one validation queued per connection, none lost
    assert peak <= limit, f"{peak} connections > the API's {limit}"
    # Not vacuous: the requests filled the main pool, and the job pool, /readyz and the rate
    # limits each held one too.
    assert peak >= settings.db_pool_size + 2, peak
    # Shutdown closed the job queue's pool and every engine: the API holds none.
    assert open_while_serving > 0
    assert after_shutdown == 0
