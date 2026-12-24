"""The database connection budget (ADR-029): the most connections every process can open,
added up, fit the database.

DigitalOcean's managed PostgreSQL gives a 1 GiB node 22 connections for clients ("Clusters provide
25 connections per 1 GiB of RAM", "3 connections per cluster are reserved for maintenance", and
the limits page lists 22; read 24 Dec 2026). The API (twice while a deploy replaces it), the
worker, the migrate job and one admin session share them. These tests read the code's defaults
and infra/digitalocean/app.yaml as App Platform gets it, so a bigger pool, a higher worker
concurrency or another instance fails CI until the budget makes room for it.
"""

from __future__ import annotations

import asyncio
import os
import re
import secrets
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import psycopg
import pytest
import yaml
from pydantic import ValidationError

from cloudoptics.platform import db, jobs
from cloudoptics.platform.settings import Settings

ROOT = Path(__file__).resolve().parents[3]
APP_SPEC = ROOT / "infra" / "digitalocean" / "app.yaml"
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


def spec() -> dict[str, Any]:
    loaded: dict[str, Any] = yaml.safe_load(APP_SPEC.read_text())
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
        "short writes (side pool)": most(db.pool_settings("side", s)),
    }


def database_limit() -> int:
    sizes = re.findall(r'"size":\s*"(db-[a-z0-9-]+)"', PROVISION.read_text())
    assert len(sizes) == 1, f"provision.py should create one database size, found {sizes}"
    assert sizes[0] in CLIENT_CONNECTIONS, f"read DigitalOcean's limits page for {sizes[0]}"
    return CLIENT_CONNECTIONS[sizes[0]]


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
    assert total <= database_limit(), f"{total} connections > {database_limit()}: {rows}"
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
        "job queue (pool)": 3,
        "job queue (LISTEN)": 1,
        "jobs' queries (main pool)": 3,
        "short writes (side pool)": 1,
    }
    assert rows == {"api": 12, "worker": 8, "jobs": 1, "admin": 1}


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
    assert sum(budget(app).values()) > database_limit()


def test_3a_3_a_larger_database_raises_the_limit_from_digitaloceans_table() -> None:
    assert CLIENT_CONNECTIONS["db-s-1vcpu-1gb"] == 22  # 25 per GiB less 3 for maintenance
    assert CLIENT_CONNECTIONS["db-s-1vcpu-2gb"] == 47
    assert database_limit() == 22  # staging's node (provision.py)


def test_3a_3_the_migrate_job_holds_one_connection() -> None:
    source = MIGRATIONS_ENV.read_text()
    assert "poolclass=pool.NullPool" in source
    assert source.count("create_engine(") == 1
    assert [j["name"] for j in spec()["jobs"]] == ["migrate"]


def test_3a_3_the_worker_has_enough_connections_for_its_concurrency() -> None:
    """Each running job may hold a second connection (a progress write, a nested session), so
    with one connection more than its jobs the worker always has one free: no job waits for
    another to finish. Procrastinate's pool is concurrency plus one (fetching and finishing)."""
    worker = settings_for(component("workers", "worker"))
    assert most(db.pool_settings("main", worker)) >= worker.worker_concurrency + 1
    assert jobs.worker_pool_kwargs(worker) == {
        "min_size": 1,
        "max_size": worker.worker_concurrency + 1,
        "timeout": jobs.WORKER_POOL_TIMEOUT_S,
    }
    assert jobs.worker_pool_kwargs(Settings(worker_concurrency=5))["max_size"] == 6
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
    assert jobs.job_pool_kwargs(defaults) == {"min_size": 0, "max_size": 1, "timeout": 5.0}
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

    def record(url: str, **kwargs: Any) -> object:
        built.append(kwargs)
        return object()

    monkeypatch.setattr(db, "create_async_engine", record)
    for factory, pool in (
        (db.get_engine, "main"),
        (db.get_side_engine, "side"),
        (db.get_probe_engine, "probe"),
    ):
        factory.__wrapped__()
        assert built.pop() == {"pool_pre_ping": True, **db.pool_settings(pool)}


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
        after_shutdown = await _api_connections(admin, name)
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
    # Shutdown closed the job queue's pool (the engines stay until the process ends).
    assert after_shutdown < open_while_serving
