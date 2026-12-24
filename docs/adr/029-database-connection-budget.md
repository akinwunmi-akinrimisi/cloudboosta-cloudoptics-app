# ADR-029: Database connection budget: explicit pool sizes, the job queue opened once, /readyz on its own connection

**Status:** Proposed 24 Dec 2026 (PRD v2 stage 3a, items 3a-2 and 3a-3; founder approval of the package 24 Dec 2026). The owner applies the spec and checks one deploy (§8).

## Context

Staging and production run DigitalOcean managed PostgreSQL on 1 GiB nodes (`db-s-1vcpu-1gb`, infra/digitalocean/provision.py). DigitalOcean's docs say "Clusters provide 25 connections per 1 GiB of RAM" and "3 connections per cluster are reserved for maintenance" (connection pools page), and the limits table lists **22 available backend connections** for 1 GiB (47 for 2 GiB). When they are gone, PostgreSQL refuses new connections to everyone but superusers (`superuser_reserved_connections`, PostgreSQL docs).

Before this change the code could ask for far more than 22:

| Where | What it did | Most connections |
|---|---|---|
| API requests, `platform/db.py get_engine()` | SQLAlchemy's defaults: `pool_size` 5 + `max_overflow` 10 | 15 |
| API side pool, `get_side_engine()` | 2 + 2 | 4 |
| API `/readyz` | a connection of the requests' pool | (in the 15) |
| API queueing a job: `defer_once`, `defer_removal_check` (platform/jobs.py, connectors/jobs.py) | on `AppNotOpen`, `async with app.open_async()` for every call | 4 per call, at once |
| API queueing a validation: `start_validation` (connectors/routes.py) | `async with app.open_async()` around every call | 4 per call, at once |
| Worker | Procrastinate's pool (psycopg_pool's default: 4) + LISTEN + SQLAlchemy 15 + 4 | 24 |
| Migrations | `alembic upgrade head` (NullPool) | 1 |

Each job the API queued opened a psycopg_pool `AsyncConnectionPool` whose `min_size` defaults to 4, and Procrastinate calls `open(wait=True)`, which waits for all 4 (4 TLS handshakes) before the one INSERT; ten requests queueing at once asked for 40. Two concurrent calls could also each create a pool and keep only one: `PsycopgConnector.open_async` checks for a pool before it awaits the new one, so the first pool was never closed (a leak). `start_validation` opened and closed the app around its call, so in the worker or with an app opened for the process it would have closed the shared pool under everyone else.

## Decision

### 1. Every pool is a setting, built in one place

`platform/settings.py` holds every size and wait; `platform/db.py pool_settings()` turns them into SQLAlchemy arguments and `_engine()` builds every engine (`pool_pre_ping` kept). `platform/jobs.py job_pool_kwargs()` and `worker_pool_kwargs()` do the same for Procrastinate's psycopg pool. PR #201 (JIT off for the app's connections) then adds its `connect_args` in `_engine()` only.

| Setting (env `CLOUDOPTICS_…`) | Default (the API's) | Used by |
|---|---|---|
| `DB_POOL_SIZE`, `DB_MAX_OVERFLOW`, `DB_POOL_TIMEOUT` | 3, 0, 5 s | requests; the worker's jobs |
| `DB_SIDE_POOL_SIZE`, `DB_SIDE_MAX_OVERFLOW`, `DB_SIDE_POOL_TIMEOUT` | 1, 0, 2 s | rate-limit counters, the support-access log |
| `JOBS_POOL_MIN_SIZE`, `JOBS_POOL_MAX_SIZE`, `JOBS_POOL_TIMEOUT` | 0, 1, 5 s | queueing jobs from the API and scripts |
| `READYZ_TIMEOUT_S` | 1.5 s | `/readyz` (its pool is always 1 + 0) |
| `WORKER_CONCURRENCY` (existing) | 2 | the worker's Procrastinate pool: concurrency + 1 |

The settings refuse a pool size of 0 and an overflow of -1 (SQLAlchemy reads them as "no limit") and a job pool whose minimum is above its maximum (psycopg_pool refuses it).

### 2. The budget

Most connections each process can hold, with staging's spec (infra/digitalocean/app.yaml). `apps/api/tests/test_connection_budget.py` computes this table from the settings' defaults, the spec's env, `instance_count`s and jobs, and the database size in provision.py; CI fails when the sum passes the database's limit.

| Process | Pool | Most |
|---|---|---|
| API | requests (main pool, 3 + 0) | 3 |
| API | short writes (side pool, 1 + 0) | 1 |
| API | `/readyz` (probe, 1 + 0) | 1 |
| API | queueing jobs (psycopg_pool, min 0, max 1) | 1 |
| **API instance** | | **6** |
| **API during a deploy** (old and new instance, §3) | 2 × 6 | **12** |
| Worker | Procrastinate's pool (concurrency 2 + 1) | 3 |
| Worker | Procrastinate's LISTEN connection (outside the pool) | 1 |
| Worker | jobs' queries (main pool, 3 + 0) | 3 |
| Worker | side pool (1 + 0; no worker code path uses it today, counted anyway) | 1 |
| **Worker** | | **8** |
| migrate job | `alembic upgrade head`, NullPool | 1 |
| One admin session | psql by the owner (a runbook check, a restore test) | 1 |
| **Sum** | | **22 of 22** |

The sum counts everything at once. The worst real moment of a deploy is one lower: the `migrate` job is PRE_DEPLOY ("a job that runs before an app deployment", app spec reference) and ends before the new instances start (docs/11g, normal deploy), so it never meets the second API instance: 12 + 8 + 1 = 21.

**Why these sizes are enough (Little's law, L = λW).** ADR-028 §2.2 (PR #201) sets the load: at 3 times expected volume the busiest minute carries 171 requests (2.9 a second), and the spike is 60 Overviews a minute arriving in the web app's waves of up to 6 requests at once. A request holds a connection for its transaction; at 0.1 to 0.3 s each, the busiest minute keeps 2.9 × 0.3 ≈ 0.9 connections busy on average, so 3 leaves room for bursts. In the spike, a wave of 6 asks for 6 at the same instant: 3 start and 3 wait one request's time (0.1 to 0.3 s) against the Overview's 2-second bar. The database has one vCPU; six statements at once would not finish sooner than three and three, and the PostgreSQL wiki puts a server's useful active connections near (cores × 2) + disks, about 3 here. Waiting in the app's queue costs nothing a seventh connection would save.

**The worker.** Procrastinate's docs: "Procrastinate will use one connection to listen to server-side NOTIFY calls … That connection is not counted in the pool which is only is used for sub-workers", and "The shorter your average job execution time, the more your pool will need to contain as many connections as your concurrency (plus one)". The pool is therefore `worker_concurrency + 1` (one per job slot, one to fetch the next job and record finished ones, heartbeats and periodic jobs), with `min_size` 1 because the worker uses it every few seconds. The jobs' own queries go through SQLAlchemy's main pool, sized at least concurrency + 1 too: a job may hold a second connection (a progress write, the scan's reporter), and with one more connection than jobs one is always free, so no job waits on another (the test checks this lower bound). The worker opens its pool through `App.replace_connector` (Procrastinate's API for a different connector), so the cached job app and every task stay the same objects.

### 3. Deploys: old and new API instances overlap

App Platform's docs do not say whether the old instance stops before the new one starts. What they say points the other way: a container chosen for termination first has its requests drained (`drain_seconds`, default 15 s), then gets SIGTERM and up to `grace_period_seconds` (default 120 s) before SIGKILL (termination page); a deployment whose health check fails "rolls back to the last healthy deployment" (support page). The budget therefore counts every API instance twice.

**Not counted: the worker overlapping.** Workers have `grace_period_seconds` but no drain. If App Platform also starts the new worker before the old one exits (the old one finishes its running jobs after SIGTERM), a deploy could ask for 12 + 2 × 8 + 1 = 29. The docs do not settle it; it couldn't be checked from here. PGAPPNAME (below) makes it visible on the database; the owner checks one deploy (§8). If they overlap, the options are a 2 GiB node (47 connections), the worker's LISTEN off (one fewer, jobs then wait up to the 5-second poll), or a pooler for the worker's SQLAlchemy queries (§6).

Each component now names its connections (`PGAPPNAME`, which libpq "behaves the same as the application_name connection parameter"): `cloudoptics-api`, `cloudoptics-worker`, `cloudoptics-migrate`. On the database:

```sql
SELECT application_name, count(*) FROM pg_stat_activity
WHERE usename = 'cloudoptics_app' GROUP BY 1 ORDER BY 1;
```

### 4. Waiting, and what a person sees

A burst waits in the app, never at the database: every pool has a cap, so the database never refuses a connection, and a request that finds the pool full waits for one.

| Pool | Wait | Then |
|---|---|---|
| API requests | 5 s | 503 problem (below) |
| API side pool | 2 s | rate limit not counted for that request (logged), as before; the support-access log refuses the request with 503 (no unrecorded access) |
| API job queue | 5 s | 503 problem (below) |
| `/readyz` | 1.5 s | 503 "Database unavailable" |
| worker (both pools) | 30 s | the job fails and its retry applies |

5 s is more than ten times the wait the spike above should cause: a request that waited that long is not behind a burst but behind something stuck, and an answer frees the person. The answer (main.py) is `503` with `Retry-After: 5` and `application/problem+json`: title "The service is busy. Try again in a few seconds.", `code` "busy". The log line has the exception's class and the route's template, nothing else. The web app retries a failed read once after a second (apps/web/src/api/retry.ts) and then shows the title; an action (a POST) shows the title at once. Before this change the same moment was a database refusal or a pool timeout: a 500 with no explanation.

### 5. /readyz

App Platform's health check is a readiness check: it "determine[s] when an application is ready to start handling traffic"; failing it stops traffic, while `liveness_health_check` restarts the instance ("Failing to respond will result in the component being restarted"). The spec has no liveness check, so a failing `/readyz` never restarts the API, but with one instance it takes all traffic away. A check that waited behind busy requests would turn load into an outage.

So `/readyz` runs `SELECT 1` as the app's runtime role on its own one-connection pool (`get_probe_engine`, `pool_pre_ping` on, so a connection the database dropped is replaced in the same check), inside `asyncio.timeout(readyz_timeout_s)`. It is green while every request connection is busy, and 503 within 1.5 s when the database is down or hangs. The spec now sets the check explicitly: `timeout_seconds: 2` (above the probe's 1.5 s, so the check gets the API's answer, not a hang; the spec's default is 1 s), `failure_threshold: 9` (the documented default, now stated), `period_seconds: 15`: traffic stops only after more than 2 minutes of failures. A test ties the probe's timeout to the spec's.

The side pool was the other candidate (the brief offered it). It is the rate limits' pool, hit on every signed-in request, so under load the check would queue behind those writes; one more connection buys a check that only the database's own state can fail.

ADR-028 §5 says k6 probes `/readyz` because "it checks a connection out of the API's pool, so a leak or a saturated pool shows there first". After this change a saturated pool shows as 503 "busy" answers (k6's error rate) and in the requests' latency; `/readyz` shows the database.

### 6. A connection pooler: not now

DigitalOcean's pooler is PgBouncer: "Transaction mode is the most common option and is selected for you by default", and pools draw on the same connections ("all remaining connections can be allocated to connection pools"); it multiplexes clients, it does not add backend connections. PgBouncer's features page lists, for transaction pooling, `SET/RESET`, `LISTEN`, `PREPARE/DEALLOCATE` and session-level advisory locks as "Never", and protocol-level prepared plans only with `max_prepared_statements` set non-zero. This app:

- the worker LISTENs (Procrastinate), so it needs a direct connection whatever happens;
- psycopg prepares a statement on the server after it runs 5 times on a connection (`prepare_threshold`, default 5); through PgBouncer that needs PgBouncer 1.22+ with `max_prepared_statements` above 0 and libpq 17+, or `prepare_threshold=None` (psycopg docs);
- PR #201 starts each connection with `-c jit=off` (a startup option), which a transaction pooler does not carry per client; it would have to become `ALTER ROLE … SET jit = off` (which #201 may move into migration 0080);
- the RLS scope (`set_config(..., true)`) and the audit chain's lock (`pg_advisory_xact_lock`) are transaction-scoped and would work.

With one API instance the app's own pools already do what the pooler would. It becomes worth it with a second API instance (2 × 2 × 6 = 24 for the API alone) or more workers, unless the node grows first: 2 GiB gives 47 connections (limits page), which fits a second API instance with these pools (24 + 8 + 2 = 34) and is the simpler step.

### 7. Job queueing from the API and scripts

The API opens the job app once, in a FastAPI lifespan (main.py `lifespan`, "the code before `yield` … at startup", after it "when the app shuts down", FastAPI docs), only when `jobs_mode` is "queue", and closes it at shutdown. Its pool keeps 0 connections (psycopg_pool allows `min_size` 0 when `max_size` is above 0: it refuses only both at 0, release 3.0.3; with 0, `open(wait=True)` has nothing to wait for, so the API starts even while the database is briefly unreachable, and an idle API holds no job connection after `max_idle`, 10 minutes) and at most 1: queueing is one statement. Every call site (`defer_once`, `defer_removal_check`, `start_validation`) goes through `platform/jobs.py defer_task`, which uses the open pool. A process that never opened the app (a script, a CLI, the test suite) gets one pool of the same size, opened for the first job queued at a given moment and closed after the last, shared by those queued meanwhile; the count of callers rises before the pool opens, so a caller never uses a pool another is about to close. A pool that stays full past `jobs_pool_timeout` raises `JobQueueBusyError` (Procrastinate wraps psycopg_pool's `PoolTimeout` in `ConnectorException`), which the API answers with the 503 above. Inline jobs (local, tests, demo) open nothing.

### 8. Owner actions

1. Apply the spec (Staging setup, or `provision.py app`; a plain deploy redeploys the spec already on App Platform, docs/11g). Until then the API and the worker run on the code's defaults, which fit the budget (the worker's Procrastinate pool already follows its concurrency); the worker's 30-second wait, PGAPPNAME and the explicit health-check values arrive with the spec.
2. During the next deploy, run the query in §3 a few times as `doadmin` and note whether old and new API instances, and old and new workers, show at once. Record the answer here; if workers overlap, choose an option from §3.
3. Before a second API instance, a higher `CLOUDOPTICS_WORKER_CONCURRENCY` or a second worker: resize the database to 2 GiB (or decide the pooler, §6). CI fails until the budget fits.
4. A one-off console command (a seed, a backfill) counts against the admin row: run it with one connection (PR #201's staging seed has `--jobs`: 1 on staging, or after hours).

## Consequences

- The database never sees more than 22 connections from the app in normal running and in a deploy that overlaps API instances (21 at the worst real moment). A burst waits in the app; a person sees "busy, try again" with Retry-After, not a 500.
- Queueing a job from the API costs one statement on an open connection, not four connections and four TLS handshakes; the leaked pool is gone.
- `/readyz` reports the database, not the pool; it can no longer take traffic away because requests are busy.
- A request that needs the database waits when three are already running. At the modelled load that is a fraction of a second in the spike; the owner's staging load test (ADR-028, RB-24) measures it.
- The budget is full: any new pool or instance needs room first (CI says so).

## Alternatives considered

- **SQLAlchemy's defaults** (15 per process): one process could take two thirds of the database.
- **NullPool everywhere:** a TLS handshake per request and no cap on how many at once; the database would refuse connections under a burst.
- **One pool for requests, short writes and `/readyz`:** the side pool exists because a second checkout from the requests' pool deadlocks under load (PR #87); `/readyz` must not wait behind requests.
- **`/readyz` on the side pool:** it queues behind every request's rate-limit write (§5).
- **A liveness check on `/readyz`:** restarting the API does not fix the database, and a restart loop adds reconnects while it recovers.
- **PgBouncer now:** §6.
- **The worker's LISTEN off** (one connection fewer): new jobs would wait up to the 5-second poll; kept as an option if workers overlap (§3).

## Where the documents disagree

- docs/11a (connection pooling row) planned "DO connection pool (PgBouncer, transaction mode) for API; direct connections for workers needing `LISTEN`". Not built; §6 says why not yet. 11a now points here.
- Procrastinate's "Limit the number of opened connections" page says "each worker using an `AiopgConnector` will open up to 10 parallel connections"; Procrastinate 3.12 uses psycopg_pool, whose defaults are `min_size` 4 and `max_size` equal to it (4). The code was right, the page is out of date.
- DigitalOcean's app spec reference gives `failure_threshold` "Default: 9 seconds" and `success_threshold` "Default: 1 second"; both are counts of checks. The spec now sets the threshold explicitly.
- The PostgreSQL limits page does not mention the 3 maintenance connections; the connection pools page does (25 per GiB less 3 = 22, matching the table).

## Sources (read 24 Dec 2026)

- DigitalOcean, PostgreSQL limits (available backend connections: 22 at 1 GiB, 47 at 2 GiB; last verified 22 Dec 2026): https://docs.digitalocean.com/products/databases/postgresql/details/limits/
- DigitalOcean, manage connection pools (25 per GiB, 3 reserved, PgBouncer, transaction mode default; last verified 18 Nov 2026): https://docs.digitalocean.com/products/databases/postgresql/how-to/manage-connection-pools/
- DigitalOcean App Platform, health checks (readiness stops traffic, liveness restarts; last verified 6 May 2026): https://docs.digitalocean.com/products/app-platform/how-to/manage-health-checks/
- DigitalOcean App Platform, app spec reference (`health_check` defaults, `liveness_health_check`, `termination`, PRE_DEPLOY; updated 5 Nov 2026): https://docs.digitalocean.com/products/app-platform/reference/app-spec/
- DigitalOcean App Platform, termination settings (`drain_seconds` 15 s, `grace_period_seconds` 120 s; last verified 17 Apr 2025): https://docs.digitalocean.com/products/app-platform/how-to/configure-termination/
- DigitalOcean, "My app deployment failed because of a health check" (rolls back to the last healthy deployment; 2 Jul 2024): https://docs.digitalocean.com/support/my-app-deployment-failed-because-of-a-health-check/
- DigitalOcean App Platform, manage deployments and limits (no statement on overlap; 25 Mar and 17 Nov 2026): https://docs.digitalocean.com/products/app-platform/how-to/manage-deployments/ and https://docs.digitalocean.com/products/app-platform/details/limits/
- PgBouncer, features (pooling modes, SQL feature map): https://www.pgbouncer.org/features.html
- Procrastinate 3.12.0, discussions ("Mind the size of your PostgreSQL pool", "How polling works"): https://github.com/procrastinate-org/procrastinate/blob/3.12.0/docs/discussions.md and https://procrastinate.readthedocs.io/en/stable/discussions.html
- Procrastinate 3.12.0, limit the number of opened connections: https://procrastinate.readthedocs.io/en/stable/howto/production/connections.html
- Procrastinate 3.12.0 source, `PsycopgConnector.open_async`, `_get_standalone_connection`, `App.replace_connector` (installed package, uv.lock)
- psycopg_pool 3.3, API (`min_size` 4, `max_size`, `timeout` 30 s, `max_idle` 10 min, `open(wait=...)`, `PoolTimeout`): https://www.psycopg.org/psycopg3/docs/api/pool.html
- psycopg, connection pools (growing to `max_size`, shrinking after `max_idle`): https://www.psycopg.org/psycopg3/docs/advanced/pool.html
- psycopg_pool release notes (3.0.3: `ValueError` when `min_size` and `max_size` are both 0): https://www.psycopg.org/psycopg3/docs/news_pool.html
- psycopg, `prepare_threshold` (default 5) and prepared statements with PgBouncer: https://www.psycopg.org/psycopg3/docs/api/connections.html and https://www.psycopg.org/psycopg3/docs/advanced/prepare.html
- SQLAlchemy 2.1, engine options (`pool_size` 0 = no limit, `max_overflow`, `pool_timeout`, `pool_pre_ping`): https://docs.sqlalchemy.org/en/21/core/engines.html
- SQLAlchemy 2.1, connection pooling (QueuePool, overflow connections discarded on return, pessimistic pre-ping, AsyncAdaptedQueuePool): https://docs.sqlalchemy.org/en/21/core/pooling.html
- FastAPI, lifespan events and testing them with `TestClient`: https://fastapi.tiangolo.com/advanced/lifespan/ and https://fastapi.tiangolo.com/advanced/testing-lifespan/
- PostgreSQL 16, connection settings (`max_connections`, `superuser_reserved_connections`, `reserved_connections`): https://www.postgresql.org/docs/16/runtime-config-connection.html
- PostgreSQL 16, `pg_stat_activity`: https://www.postgresql.org/docs/16/monitoring-stats.html
- PostgreSQL 16, libpq environment variables (`PGAPPNAME`): https://www.postgresql.org/docs/16/libpq-envars.html
- PostgreSQL wiki, number of database connections ((core_count × 2) + effective_spindle_count): https://wiki.postgresql.org/wiki/Number_Of_Database_Connections
- J. D. C. Little, "A Proof for the Queuing Formula: L = λW", Operations Research 9(3), 1961 (Little's law)
- RFC 9457, Problem Details for HTTP APIs (the 503 body): https://www.rfc-editor.org/rfc/rfc9457
- RFC 9110 §10.2.3, Retry-After: https://www.rfc-editor.org/rfc/rfc9110#section-10.2.3
