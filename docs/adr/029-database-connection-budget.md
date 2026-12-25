# ADR-029: Database connection budget: explicit pool sizes, the job queue opened once, /readyz on its own connection

**Status:** Proposed 24 Dec 2026 (PRD v2 stage 3a, items 3a-2 and 3a-3; founder approval of the package 24 Dec 2026), revised the same day after the review of PR #203 (fix round 1: the sign-in row lock, 2 connections spare, the MFA lookup bounded, the wait made visible; then the verify review: only a denying MFA answer stands in, rate limits before the connection). Revised 25 Dec 2026 by package 3a-HOLD: no outside call while a request holds a connection or a lock (§8, §9). The owner applies the spec and checks one deploy (§10).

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

`platform/settings.py` holds every size and wait; `platform/db.py pool_settings()` turns them into SQLAlchemy arguments and `_engine()` builds every engine (`pool_pre_ping` kept). `platform/jobs.py job_pool_kwargs()` and `worker_pool_kwargs()` do the same for Procrastinate's psycopg pool. Every connection gets `db._connect_args()`, one dict: PR #201's `options: -c jit=off` (ADR-028 §6.3) and libpq's `connect_timeout` of 3 s ("Maximum time to wait while connecting, in seconds … The minimum allowed timeout is 2 seconds", libpq docs), so a dead network fails a new connection before the pool's own wait runs out; psycopg_pool passes the same `kwargs` to its LISTEN connection. A test checks both options on a real connection of every engine and of the job queue.

| Setting (env `CLOUDOPTICS_…`) | Default (the API's) | Used by |
|---|---|---|
| `DB_POOL_SIZE`, `DB_MAX_OVERFLOW`, `DB_POOL_TIMEOUT` | 3, 0, 5 s | requests; the worker's jobs |
| `DB_SIDE_POOL_SIZE`, `DB_SIDE_MAX_OVERFLOW`, `DB_SIDE_POOL_TIMEOUT` | 1, 0, 2 s | rate-limit counters, the support-access log |
| `JOBS_POOL_MIN_SIZE`, `JOBS_POOL_MAX_SIZE`, `JOBS_POOL_TIMEOUT` | 0, 1, 5 s | queueing jobs from the API and scripts |
| `READYZ_TIMEOUT_S` | 1.5 s | `/readyz` (its pool is always 1 + 0) |
| `WORKER_CONCURRENCY` (existing) | 2 | the worker's Procrastinate pool: the concurrency |

The settings refuse a pool size of 0 and an overflow of -1 (SQLAlchemy reads them as "no limit") and a job pool whose minimum is above its maximum (psycopg_pool refuses it).

### 2. The budget

Most connections each process can hold, with staging's spec (infra/digitalocean/app.yaml). `apps/api/tests/test_connection_budget.py` computes this table from the settings' defaults, the spec's env, `instance_count`s and jobs, and the database size in provision.py; CI fails when the sum passes the database's limit less 2 spare (a one-off console command, a connection slow to close). A second test lists every place in the repository that opens a connection outside `db.py` and `jobs.py` (the migrate job, the E2E harness, the restore drill, PR #201's CI performance gate and its load-test seed), so a new one fails CI until it is counted.

| Process | Pool | Most |
|---|---|---|
| API | requests (main pool, 3 + 0) | 3 |
| API | short writes (side pool, 1 + 0) | 1 |
| API | `/readyz` (probe, 1 + 0) | 1 |
| API | queueing jobs (psycopg_pool, min 0, max 1) | 1 |
| **API instance** | | **6** |
| **API during a deploy** (old and new instance, §3) | 2 × 6 | **12** |
| Worker | Procrastinate's pool (concurrency 2) | 2 |
| Worker | Procrastinate's LISTEN connection (outside the pool) | 1 |
| Worker | jobs' queries (main pool, 3 + 0) | 3 |
| Worker | side pool: never built (no job reaches it, a test walks the jobs' calls) | 0 |
| **Worker** | | **6** |
| migrate job | `alembic upgrade head`, NullPool | 1 |
| One admin session | psql by the owner (a runbook check, a restore test) | 1 |
| **Sum** | | **20 of 22 (2 spare)** |

The sum counts everything at once. The worst real moment of a deploy is one lower: the `migrate` job is PRE_DEPLOY ("a job that runs before an app deployment", app spec reference) and ends before the new instances start (docs/11g, normal deploy), so it never meets the second API instance: 12 + 6 + 1 = 19.

**Why these sizes are enough (Little's law, L = λW).** ADR-028 §2.2 (PR #201) sets the load: at 3 times expected volume the busiest minute carries 171 requests (2.9 a second), and the spike is 60 Overviews a minute arriving in the web app's waves of up to 6 requests at once. A request holds a connection for its transaction; at 0.1 to 0.3 s each, the busiest minute keeps 2.9 × 0.3 ≈ 0.9 connections busy on average, so 3 leaves room for bursts. In the spike, a wave of 6 asks for 6 at the same instant: 3 start and 3 wait one request's time (0.1 to 0.3 s) against the Overview's 2-second bar. That holds only since migration 0081 (§2a): before it, one person's 6 requests ran one at a time on their sign-in row lock, so the wave took six request times while holding up to 3 connections, and other workspaces waited behind it (the first version of this ADR said "3 start and 3 wait one request's time", which was wrong then). The database has one vCPU; six statements at once would not finish sooner than three and three, and the PostgreSQL wiki puts a server's useful active connections near (cores × 2) + disks, about 3 here. Waiting in the app's queue costs nothing a seventh connection would save.

**The worker.** Procrastinate's docs: "Procrastinate will use one connection to listen to server-side NOTIFY calls … That connection is not counted in the pool which is only is used for sub-workers", "The shorter your average job execution time, the more your pool will need to contain as many connections as your concurrency (plus one)", and "the longer your job time, the smaller your pool may be". The pool is `worker_concurrency` (2), with `min_size` 1 because the worker uses it every few seconds. That is safe here: each of Procrastinate's calls (fetch a job, finish or retry one, the heartbeat every 10 s, abort polling, periodic defers, a job queueing another) holds a pool connection for one statement, and no job holds one while it runs (Procrastinate 3.12 `worker.py`; the jobs' own queries use SQLAlchemy's pool). Our jobs run for seconds to minutes (bill loads, scans, reports), so two fetches and a heartbeat meeting is a wait of milliseconds against the pool's 30 s; the plus one would buy nothing measurable for a connection the budget needs. The jobs' own queries go through SQLAlchemy's main pool, sized at least concurrency + 1 too: a job may hold a second connection (a progress write, the scan's reporter), and with one more connection than jobs one is always free, so no job waits on another (the test checks this lower bound). The worker opens its pool through `App.replace_connector` (Procrastinate's API for a different connector), so the cached job app and every task stay the same objects. The side pool (rate limits, the support-access log) is the API's: a test follows every call from each task the job app registers, through module aliases and imports, and fails if one reaches `get_side_engine`, `ratelimit.hit` or `support.record_request`, so the worker's row counts none.

### 2a. Sign-in takes no row lock for an unchanged user (migration 0081)

Every signed-in request calls `app_user_sign_in()` (identity/deps.py), which ran `INSERT … ON CONFLICT (auth_subject) DO UPDATE` each time. PostgreSQL locks the row even when the update writes the same values: "all rows will be locked when the ON CONFLICT DO UPDATE action is taken" (INSERT), an UPDATE takes `FOR NO KEY UPDATE` ("acquired by any UPDATE that does not acquire a FOR UPDATE lock") and "Row-level locks are released at transaction end" (explicit locking; both PostgreSQL 16 docs, read 24 Dec 2026). A request's transaction ends after its response, so one person's parallel requests ran one at a time, each holding a pooled connection while it waited. The reviewer measured another workspace's single request at 1.66 s with a pool of 3 against 0.53 s with 15; a bigger pool does not remove the queue, it only hides it.

Migration 0081 makes the function read the subject's row first and return it as it is when the email (exactly), the verified flag and the token's name (or none) already match: no write, no lock. Anything that changed takes 0041's path unchanged (the collision policy, the release, the upsert). SECURITY DEFINER, the fixed `search_path`, the table owner as owner and EXECUTE for the app role only are restated, and the downgrade restores 0041's function word for word (a test runs the round trip as a plain owner). A test repeats the reviewer's experiment: six requests from one person and another's 50 ms later; no request waits on a lock, the wave takes what six people's requests take, and an unchanged sign-in leaves no transaction ID in `pg_locks`.

The read takes no lock, so it can race a release: a person signing in while another identity takes their unverified email over (the collision policy above) can be answered `ok` from the row as it was, and then `email_in_use` on their next sign-in. That is what the same request would have got arriving a moment before the release, so no state appears that the old function could not produce.

### 3. Deploys: old and new API instances overlap

App Platform's docs do not say whether the old instance stops before the new one starts. What they say points the other way: a container chosen for termination first has its requests drained (`drain_seconds`, default 15 s), then gets SIGTERM and up to `grace_period_seconds` (default 120 s) before SIGKILL (termination page); a deployment whose health check fails "rolls back to the last healthy deployment" (support page). The budget therefore counts every API instance twice.

**Not counted: the worker overlapping.** Workers get `grace_period_seconds` (default 120 s) after SIGTERM and no drain, and App Platform checks them with liveness only; a deployment whose check fails "rolls back to the last healthy deployment" (support page), which means the old deployment is kept running while the new one starts. The docs read together imply the old worker can keep running beside the new one for up to two minutes; they do not say it outright, and it couldn't be checked from here. Counted, a deploy would ask for 20 + 6 = 26: more than the 1 GiB node's 22, well inside the 2 GiB node's 47 (a test states this sum). PGAPPNAME (below) makes it visible on the database; the owner checks one deploy (§10). If it shows old and new workers together, the 2 GiB node is the answer; it costs money, so it is a founder decision. The worker's LISTEN off (one fewer) or a lower concurrency would not close a gap of 4.

Each component now names its connections (`PGAPPNAME`, which libpq "behaves the same as the application_name connection parameter"): `cloudoptics-api`, `cloudoptics-worker`, `cloudoptics-migrate`. On the database:

```sql
SELECT application_name, count(*) FROM pg_stat_activity
WHERE usename = 'cloudoptics_app' GROUP BY 1 ORDER BY 1;
```

### 4. Waiting, and what a person sees

A burst waits in the app, never at the database: every pool has a cap, so the database never refuses a connection, and a request that finds the pool full waits for one.

| Pool | Wait | Then |
|---|---|---|
| API requests | 5 s (a new connection: 3 s, `connect_timeout`) | 503 problem (below) |
| API side pool | 2 s | rate limit not counted for that request (logged), as before; the support-access log refuses the request with 503 (no unrecorded access) |
| API job queue | 5 s | 503 problem (below) |
| `/readyz` | 1.5 s | 503 "Database unavailable" |
| worker (both pools) | 30 s | the job fails and its retry applies |

5 s is more than ten times the wait the spike above should cause: a request that waited that long is not behind a burst but behind something stuck, and an answer frees the person. The answer (main.py) is `503` with `Retry-After: 5` and `application/problem+json`: title "The service is busy. Try again in a few seconds.", `code` "busy". The log line has the exception's class and the route's template, nothing else. PostgreSQL refusing a connection because it has no slot left (SQLSTATE 53300, "too many connections") gets the same answer instead of a 500; psycopg reports no SQLSTATE for a refused connection (there is no result to read it from), so the server's messages for 53300 are matched as well, and any other database error stays a 500. The web app reads `Retry-After` on a 503 as on a 429: it retries a failed read once after that wait (at most 30 s, apps/web/src/api/retry.ts) and then shows the title; an action (a POST) shows the title at once. So a read that finds the pool busy now takes up to about 15 s before the person sees the message (5 s in the queue, 5 s of `Retry-After`, 5 s for the retry), against about 11 s before (the retry waited TanStack Query's 1 s instead of `Retry-After`); a read that succeeds on its retry is the case this buys. Before this change the same moment was a database refusal or a pool timeout: a 500 with no explanation.

The rate limits are counted before the request takes its connection, so a 429, and the limiter's own write (on the side pool, up to its 2 s), hold none of the three. The per-user limit is its own dependency, `rate_limited_claims` (identity/deps.py), declared before the session in `current_user`; per-address limits are route or router dependencies, which FastAPI solves before the endpoint's parameters. The FastAPI docs (sub-dependencies, read 24 Dec 2026) say a dependency's sub-dependency is solved first ("FastAPI will know that it has to solve `query_extractor` first") and that a dependency used twice is called "only once per request"; they say nothing about the order of sibling dependencies, so a test walks every route's dependencies in FastAPI's own order and fails if a session comes before a rate limit, and another holds every request connection and checks that an over-limit request still gets its 429 at once without taking one. The per-workspace limit stays after the membership query, which it needs (only members count against a workspace), so its 429 holds the connection for that one query.

### 5. /readyz

App Platform's health check is a readiness check: it "determine[s] when an application is ready to start handling traffic"; failing it stops traffic, while `liveness_health_check` restarts the instance ("Failing to respond will result in the component being restarted"). The spec has no liveness check, so a failing `/readyz` never restarts the API, but with one instance it takes all traffic away. A check that waited behind busy requests would turn load into an outage.

So `/readyz` runs `SELECT 1` as the app's runtime role on its own one-connection pool (`get_probe_engine`, `pool_pre_ping` on, so a connection the database dropped is replaced in the same check), inside `asyncio.timeout(readyz_timeout_s)`. It is green while every request connection is busy, and 503 within 1.5 s when the database is down or hangs. The spec now sets the check explicitly: `timeout_seconds: 2` (above the probe's 1.5 s, so the check gets the API's answer, not a hang; the spec's default is 1 s), `failure_threshold: 9` (the documented default, now stated), `period_seconds: 15`: traffic stops only after more than 2 minutes of failures. A test ties the probe's timeout to the spec's.

The side pool was the other candidate (the brief offered it). It is the rate limits' pool, hit on every signed-in request, so under load the check would queue behind those writes; one more connection buys a check that only the database's own state can fail.

`/api/readyz` is public, so a flood of calls could crowd out App Platform's own check on the one probe connection. One check runs at a time and its answer serves every call for 1 s (`READY_CACHE_S`): at most one query a second, whatever the traffic.

ADR-028 §5 says k6 probes `/readyz` because "it checks a connection out of the API's pool, so a leak or a saturated pool shows there first". After this change it does not, by design: a saturated pool shows in the requests' `db-wait` (§9) long before anyone gets a 503 "busy", which only comes after 5 s.

### 6. A connection pooler: not now

DigitalOcean's pooler is PgBouncer: "Transaction mode is the most common option and is selected for you by default", and pools draw on the same connections ("all remaining connections can be allocated to connection pools"); it multiplexes clients, it does not add backend connections. PgBouncer's features page lists, for transaction pooling, `SET/RESET`, `LISTEN`, `PREPARE/DEALLOCATE` and session-level advisory locks as "Never", and protocol-level prepared plans only with `max_prepared_statements` set non-zero. This app:

- the worker LISTENs (Procrastinate), so it needs a direct connection whatever happens;
- psycopg prepares a statement on the server after it runs 5 times on a connection (`prepare_threshold`, default 5); through PgBouncer that needs PgBouncer 1.22+ with `max_prepared_statements` above 0 and libpq 17+, or `prepare_threshold=None` (psycopg docs);
- PR #201 starts each connection with `-c jit=off` (libpq `options`, a startup parameter), which PgBouncer refuses ("By default, PgBouncer allows only parameters it can keep track of in startup packets … All other parameters will raise an error", PgBouncer configuration, `ignore_startup_parameters`; `connect_timeout` is libpq's own and never reaches the server); it would have to become `ALTER ROLE … SET jit = off` first (ADR-028 §6.3 and §7.2; a #201 test fails if staging's URLs point at a pool);
- the RLS scope (`set_config(..., true)`) and the audit chain's lock (`pg_advisory_xact_lock`) are transaction-scoped and would work.

With one API instance the app's own pools already do what the pooler would. It becomes worth it with a second API instance (2 × 2 × 6 = 24 for the API alone) or more workers, unless the node grows first: 2 GiB gives 47 connections (limits page), which fits a second API instance with these pools (24 + 6 + 2 = 32) and is the simpler step.

### 7. Job queueing from the API and scripts

The API opens the job app once, in a FastAPI lifespan (main.py `lifespan`, "the code before `yield` … at startup", after it "when the app shuts down", FastAPI docs), only when `jobs_mode` is "queue", and closes it at shutdown. Its pool keeps 0 connections (psycopg_pool allows `min_size` 0 when `max_size` is above 0: it refuses only both at 0, release 3.0.3; with 0, `open(wait=True)` has nothing to wait for, so the API starts even while the database is briefly unreachable, and an idle API holds no job connection after `max_idle`, 10 minutes) and at most 1: queueing is one statement. Every call site (`defer_once`, `defer_removal_check`, `start_validation`) goes through `platform/jobs.py defer_task`, which uses the open pool. A process that never opened the app (a script, a CLI, the test suite) gets one pool of the same size, opened for the first job queued at a given moment and closed after the last, shared by those queued meanwhile; the count of callers rises before the pool opens, so a caller never uses a pool another is about to close. A pool that stays full past `jobs_pool_timeout` raises `JobQueueBusyError` (Procrastinate wraps psycopg_pool's `PoolTimeout` in `ConnectorException`), which the API answers with the 503 above. Inline jobs (local, tests, demo) open nothing. At shutdown the lifespan also disposes every engine the process built, so a stopping instance gives its connections back at once rather than when the process ends. A pool closed under the app (not by Procrastinate, which drops its own) counts as not open and is replaced before the next job, since psycopg_pool cannot reopen a closed pool.

**Queueing on the request's own connection: not now.** Procrastinate 3.12 can run a job's INSERT on a connection the caller passes (`configure_task(connection=...)`: "the job INSERT will run on this connection instead of the connector's pool, allowing atomic deferral within a user-managed transaction"). On the request's connection inside a savepoint (so an `AlreadyEnqueued` does not abort the request), it would free the job pool (18 instead of 20) and make a job commit with the request or not at all. It is not done here: the request's session would have to reach 35 call sites in 18 modules, half of them in worker jobs that have no request transaction, and each site's behaviour changes (a job is visible only after the request commits), which every one of their tests would need to cover. A later package can take it; the job pool of 1 stays.

### 8. Work done while a connection is held

A request holds its connection for its whole transaction, so anything slow inside it holds a third of the API's pool. Known holders:

- **The MFA check for a workspace that requires it** (identity/deps.py, after the membership query): WorkOS's factor lookup had httpx's 10 s timeout, a 60 s cache and no limit on parallel lookups, so a slow WorkOS could make every workspace answer 503 "busy". Now (identity/auth.py) one lookup per user runs at a time (the others wait for its answer) and it gives up after 2 s. On failure or timeout only an answer that denies may stand in: a "no factor" answer from the past hour still answers 401 `mfa_required`, as a fresh check might. A "has a factor" answer is trusted for its 60 s and never after, because the person may have removed the factor since, and a fresh check would then deny; past 60 s a failure fails closed (503). No grace period: availability is not worth access a fresh check could refuse, and the 60 s cache is the promise "a removed factor is noticed quickly". WorkOS refusing our API key (401/403) is our configuration, not an outage to wait out: it fails closed at once whatever is cached, and is logged as an error (the status only, never the key). With no answer at all, the check fails closed as before (503, never access without the check).
- **The scan check's AWS calls and the two invite emails** (package 3a-HOLD, 25 Dec 2026). Each request now does its database work and commits (audit rows in the same transaction as the state they describe, as before), which gives the connection back to the pool and ends every lock it held; then it makes the outside call with a bounded total time; then it records the outcome in a short second transaction. `platform/db.py` has the two steps: `release` commits (SQLAlchemy: "After the commit, the Connection object associated with that transaction is closed, causing its underlying DBAPI connection to be released back to the connection pool"; a commit inside `session_dependency`'s old `async with session.begin()` block also released it, but SQLAlchemy then refuses the session until the block ends, so the dependency now begins and commits the transaction itself and commits whichever transaction is open at the end); `resume` takes a connection from the same request pool, no new engine. Between the two the session refuses work (a query there would run with no tenant context).
  - **Scan** (`POST …/connections/{id}/scan`, connectors/routes.py `scan_resources`). The first transaction loads the connection and the accounts to check. With no connection held, `_check_outside` then decrypts the External ID (KMS when configured; `service.open_external_id`, moved out of the transaction with it), assumes each account's resource role in turn and, for a payer, reads the member rollout, all within `CHECK_DEADLINE_S`, 12 s, in the threadpool (a call still running at the deadline is abandoned, its result dropped). Each AWS call is bounded by `aws.CHECK_CONFIG`: 2 s to connect, 4 s per read, two attempts in botocore's standard retry mode. Before, the AssumeRole client had no Config, so botocore's defaults applied (60 s to connect, 60 s per read, and the legacy mode's attempts unless the environment says otherwise), and the rollout read had `CLIENT_CONFIG`'s 8 adaptive attempts: minutes per account in the worst case, one account after another. A failure or the deadline is the account's existing answer, `access: false` with the error (`Timeout`, or the exception's type), never a 500; an account AWS did not answer keeps its stored access. The second transaction checks the connection is still usable (it may have been disconnected meanwhile: the same 409 or 404 as before), stores the KMS re-encryption if one was due, explains an unreadable rollout from the audit log, writes the access and queues the scan. The answer, `ScanStarted` with its `checked` list, is unchanged.
  - **Workspace invite** (`POST …/invites`, identity/invites.py). The replaced invite, the new one and the audit row commit, which releases the audit chain's lock; the answer's row is read before. Then the email. Whether it went out is only answered (`emailSent`), never stored, so there is no second transaction.
  - **Connect invite** (`POST …/connect-invites`, connectors/handoff.py `send_invite`). `pg_advisory_xact_lock` still covers the day's count, the replacement of the open request and the insert, with their audit rows, so the cap stays exact under parallel sends (a test sends six at once with a cap of two); the commit releases it ("held until the current transaction ends", PostgreSQL 16 advisory lock functions). Then the email, then `MARK_SENT` in the second transaction. If the process dies between the commit and that update, the row keeps `email_sent`'s default, false (migration 0051): the request gets no answer, and the invite then lists as open and not emailed, which is what a failed send leaves; sending again replaces it.
  - **Emails** go through `notifications/email.py send_now`: `SEND_TIMEOUT_S`, 8 s, for the whole send. httpx's 10 s was per step ("the maximum duration to wait for a chunk of data to be received", httpx timeouts), so it bounded no total. No retry: Postmark's API documentation gives no timeout or retry guidance, and a send that timed out on our side may have been accepted, so a retry could send twice. A failure or the deadline is `emailSent: false` (the web's copy-link and "could not be sent" states), logged with the exception's type and the ids, never its message (it can hold an address and Postmark's words) or a traceback.
  - **The request's whole time.** The outside part is at most 12 s (scan) or 8 s (email); with a full pool's 5 s wait before each transaction (§4) a request ends within about 22 s, inside App Platform's request window: "By default, App Platform allows your app 30 seconds to execute a request before timing out", which a PHP app can raise to 100 s (support page; it is the only App Platform page that states a request time, see "Where the documents disagree").
  - **Tenant context in the second transaction.** `scope` records the user and tenant it set on the session (`session.info`), and `resume` sets the same through `scope` (and the read-only mark for a support session), so the second transaction has exactly the first one's context; `set_config(…, true)` "will only apply during the current transaction" (PostgreSQL 16), so it was gone after the commit. Before that, `resume` reads the six settings the policies read (`app.user_id`, `app.tenant_id`, `app.scheduler`, `app.analytics_read`, `app.deploy_review`, `app.support_console`) on the connection it got; one still set (a session-level `set_config`, which no code makes) means the connection carries another request's context: it is dropped from the pool and the request fails, never runs under it. With no recorded scope, `resume` sets an empty one, which `app_current_tenant()` reads as no tenant: no rows (fail closed). Tests: two workspaces send at once on a pool of one connection, so each second transaction runs on the connection the other request had just used, and each sees only its own rows; a connection left carrying a tenant is refused; a test checks the six settings against every `current_setting('app.…')` in the migrations.
  - **Workspace deletion emails** (`POST` and `DELETE …/deletion`, privacy/routes.py), found by the sweep below: they went out after `audit.record` and the tenant row's update. Now the same steps: commit, the email (`privacy/service.py deliver`, the same 8 s), its line in the email log in the second transaction.
  - **Proof.** The tests fake each outside call with one that stops when it is made: at that moment the request pool lends no connection, the app role has no transaction open (so no row lock) and no advisory lock is held, the request's writes are already committed, and every request connection can be taken at once.
- **Still held, found by 3a-HOLD's sweep of the request routes (25 Dec 2026), each a follow-up package:** the connect invite's outcome emails in `handoff.settle` (`_notify`, after `audit.record` and the invite row's update; reached by listing invites, which settles each open one, and by the invite session's routes); the support grant's email to the workspace admins (`support/service.py notify_admins`, no lock); the monthly report's emails (`reporting/monthly.py`, one per recipient under the report row's `FOR UPDATE`); KMS on a data-key cache miss (`connectors/crypto.py`, every route that reads a connection's secret, including the stack callback under `connection_intent … FOR UPDATE`; it is also synchronous on the event loop); the Google Cloud service account's creation and deletion (`providers/gcp`, under the audit lock); the Azure sign-in and validation calls (`providers/azure`, up to minutes of polling); DigitalOcean's token checks and OAuth exchange (`providers/digitalocean`); the split cost data check (`costmap/split_data.py`, AssumeRole and GetExport). Paths that only run with inline jobs (development, tests) are not counted.

### 9. The wait for a connection is visible

`/readyz` no longer shows a full pool, and a "busy" 503 appears only after 5 s, so the wait is measured where it happens. `session_dependency` (platform/db.py) takes the request's connection before the handler runs and times it: the figure is the wait in the pool's queue plus the connection's check (`pool_pre_ping`, one round trip) and, when the pool opens a new connection, its setup (TCP, TLS, authentication, up to `connect_timeout`), so it is the time the request spent getting a usable connection, not only the time it queued. Every response of a request that took one carries `Server-Timing: db-wait;dur=<ms>` (W3C Server Timing; the CORS settings expose it to the web app); a request that takes a second connection after an outside call (§8) reports the sum of both waits in the same single header, since the person waited for both, and each wait over 250 ms is logged on its own; a wait over 250 ms is logged as a warning with the method and the route's template. The staging load test can then fail on the wait itself: a k6 Trend on `db-wait` (p95 below 250 ms) and no `code: busy` answer at all belong in apps/e2e/load/scenarios.js, which PR #201 added (merged after this section was written; the coordinator adds them there, and ADR-028 §5's text with them).

### 10. Owner actions

1. Apply the spec (Staging setup, or `provision.py app`; a plain deploy redeploys the spec already on App Platform, docs/11g). Until then the API and the worker run on the code's defaults, which fit the budget (the worker's Procrastinate pool already follows its concurrency); the worker's 30-second wait, PGAPPNAME and the explicit health-check values arrive with the spec.
2. During the next deploy, run the query in §3 a few times as `doadmin` and note whether old and new API instances, and old and new workers, show at once. Record the answer here. If old and new workers show together (26 with these sizes), the answer is the 2 GiB node: a founder decision, since it costs money.
3. Before a second API instance, a higher `CLOUDOPTICS_WORKER_CONCURRENCY` or a second worker: resize the database to 2 GiB (or decide the pooler, §6). CI fails until the budget fits.
4. A one-off console command (a seed, a backfill) counts against the admin row: run it with one connection (PR #201's seed, `cloudoptics.perf.seed`: leave `--jobs` out on staging, as RB-24 says, or run it after hours).

## Consequences

- The database never sees more than 20 connections from the app in normal running and in a deploy that overlaps API instances (19 at the worst real moment), leaving 2 spare. A burst waits in the app; a person sees "busy, try again" with Retry-After, not a 500, also when PostgreSQL itself is out of connections.
- One person's parallel requests no longer queue on their own sign-in row, so a wave from one browser no longer holds every connection.
- Queueing a job from the API costs one statement on an open connection, not four connections and four TLS handshakes; the leaked pool is gone.
- `/readyz` reports the database, not the pool; it can no longer take traffic away because requests are busy.
- A request that needs the database waits when three are already running. At the modelled load that is a fraction of a second in the spike; the owner's staging load test (ADR-028, RB-24) measures it.
- Two connections are spare and the rest is spoken for: any new pool or instance needs room first (CI says so). An old worker running beside the new one during a deploy (26) would not fit (§3).

## Alternatives considered

- **SQLAlchemy's defaults** (15 per process): one process could take two thirds of the database.
- **NullPool everywhere:** a TLS handshake per request and no cap on how many at once; the database would refuse connections under a burst.
- **One pool for requests, short writes and `/readyz`:** the side pool exists because a second checkout from the requests' pool deadlocks under load (PR #87); `/readyz` must not wait behind requests.
- **`/readyz` on the side pool:** it queues behind every request's rate-limit write (§5).
- **A liveness check on `/readyz`:** restarting the API does not fix the database, and a restart loop adds reconnects while it recovers.
- **PgBouncer now:** §6.
- **The worker's LISTEN off** (one connection fewer): new jobs would wait up to the 5-second poll, and it would not close the gap if workers overlap (§3).
- **A bigger API pool instead of 0081:** the queue on the sign-in row would stay; the reviewer's measurement shows the pool only hides it.
- **Procrastinate's pool at concurrency + 1:** one more connection for waits of milliseconds (§2).

## Where the documents disagree

- docs/11a (connection pooling row) planned "DO connection pool (PgBouncer, transaction mode) for API; direct connections for workers needing `LISTEN`". Not built; §6 says why not yet. 11a now points here.
- Procrastinate's "Limit the number of opened connections" page says "each worker using an `AiopgConnector` will open up to 10 parallel connections"; Procrastinate 3.12 uses psycopg_pool, whose defaults are `min_size` 4 and `max_size` equal to it (4). The code was right, the page is out of date.
- DigitalOcean's app spec reference gives `failure_threshold` "Default: 9 seconds" and `success_threshold` "Default: 1 second"; both are counts of checks. The spec now sets the threshold explicitly.
- The PostgreSQL limits page does not mention the 3 maintenance connections; the connection pools page does (25 per GiB less 3 = 22, matching the table).
- App Platform's request time: the limits page states none; the only App Platform page that does is the support page for PHP apps ("By default, App Platform allows your app 30 seconds to execute a request before timing out", up to 100 s through `max_execution_time`). Community answers speak of a 100 s limit for every app. §8 keeps every request inside the lower figure, 30 s.

## Sources (read 24 Dec 2026)

Read 25 Dec 2026 for §8's package 3a-HOLD:

- SQLAlchemy 2.1, session basics (autobegin; "After the commit, the Connection object associated with that transaction is closed, causing its underlying DBAPI connection to be released back to the connection pool"; "A new transaction then starts with a new connection checkout"; `close()` releases connection resources): https://docs.sqlalchemy.org/en/21/orm/session_basics.html (the installed version is 2.1.9; 2.0's page says the same)
- PostgreSQL 16, system administration functions (`set_config(…, is_local)`: "If is_local is true, the new value will only apply during the current transaction"; advisory locks "at transaction level … held until the current transaction ends; there is no provision for manual release"): https://www.postgresql.org/docs/16/functions-admin.html
- botocore, Config reference (`connect_timeout` and `read_timeout` default 60 s; `retries`: `total_max_attempts`, `standard` mode "the default mode" with 3 attempts, `legacy` "typically four retries"): https://docs.aws.amazon.com/botocore/latest/reference/config.html
- Postmark, API overview (status codes: 429 "reduce the rate", 500, 503 during maintenance; no timeout or retry guidance): https://postmarkapp.com/developer/api/overview
- HTTPX, timeouts (connect, read, write and pool timeouts, each per operation; no total): https://www.python-httpx.org/advanced/timeouts/
- DigitalOcean, "My PHP app is timing out and throwing 5xx errors" (30 s default request time, at most 100 s; last verified 17 Apr 2025): https://docs.digitalocean.com/support/my-php-app-is-timing-out-and-throwing-5xx-errors/
- DigitalOcean App Platform, limits (no request time stated; last verified 17 Nov 2026): https://docs.digitalocean.com/products/app-platform/details/limits/
- AnyIO, `to_thread.run_sync(…, abandon_on_cancel=True)` (installed package): a cancelled wait leaves the thread to finish on its own

- PostgreSQL 16, INSERT (ON CONFLICT DO UPDATE locks the rows): https://www.postgresql.org/docs/16/sql-insert.html
- PostgreSQL 16, explicit locking (row-level lock modes, held to transaction end): https://www.postgresql.org/docs/16/explicit-locking.html
- PostgreSQL 16, libpq connection parameters (`connect_timeout`): https://www.postgresql.org/docs/16/libpq-connect.html
- PostgreSQL 16, appendix A error codes (53300 too_many_connections): https://www.postgresql.org/docs/16/errcodes-appendix.html
- Procrastinate 3.12.0, `configure_task(connection=...)` (tasks.py, installed package) and the worker's calls (worker.py)
- W3C, Server Timing: https://www.w3.org/TR/server-timing/

- DigitalOcean, PostgreSQL limits (available backend connections: 22 at 1 GiB, 47 at 2 GiB; last verified 22 Dec 2026): https://docs.digitalocean.com/products/databases/postgresql/details/limits/
- DigitalOcean, manage connection pools (25 per GiB, 3 reserved, PgBouncer, transaction mode default; last verified 18 Nov 2026): https://docs.digitalocean.com/products/databases/postgresql/how-to/manage-connection-pools/
- DigitalOcean App Platform, health checks (readiness stops traffic, liveness restarts; last verified 6 May 2026): https://docs.digitalocean.com/products/app-platform/how-to/manage-health-checks/
- DigitalOcean App Platform, app spec reference (`health_check` defaults, `liveness_health_check`, `termination`, PRE_DEPLOY; updated 5 Nov 2026): https://docs.digitalocean.com/products/app-platform/reference/app-spec/
- DigitalOcean App Platform, termination settings (`drain_seconds` 15 s, `grace_period_seconds` 120 s; last verified 17 Apr 2025): https://docs.digitalocean.com/products/app-platform/how-to/configure-termination/
- DigitalOcean, "My app deployment failed because of a health check" (rolls back to the last healthy deployment; 2 Jul 2024): https://docs.digitalocean.com/support/my-app-deployment-failed-because-of-a-health-check/
- DigitalOcean App Platform, manage deployments and limits (no statement on overlap; 25 Mar and 17 Nov 2026): https://docs.digitalocean.com/products/app-platform/how-to/manage-deployments/ and https://docs.digitalocean.com/products/app-platform/details/limits/
- PgBouncer, features (pooling modes, SQL feature map): https://www.pgbouncer.org/features.html
- PgBouncer, configuration (`ignore_startup_parameters`: only tracked startup parameters are allowed): https://www.pgbouncer.org/config.html
- Procrastinate 3.12.0, discussions ("Mind the size of your PostgreSQL pool", "How polling works"): https://github.com/procrastinate-org/procrastinate/blob/3.12.0/docs/discussions.md and https://procrastinate.readthedocs.io/en/stable/discussions.html
- Procrastinate 3.12.0, limit the number of opened connections: https://procrastinate.readthedocs.io/en/stable/howto/production/connections.html
- Procrastinate 3.12.0 source, `PsycopgConnector.open_async`, `_get_standalone_connection`, `App.replace_connector` (installed package, uv.lock)
- psycopg_pool 3.3, API (`min_size` 4, `max_size`, `timeout` 30 s, `max_idle` 10 min, `open(wait=...)`, `PoolTimeout`): https://www.psycopg.org/psycopg3/docs/api/pool.html
- psycopg, connection pools (growing to `max_size`, shrinking after `max_idle`): https://www.psycopg.org/psycopg3/docs/advanced/pool.html
- psycopg_pool release notes (3.0.3: `ValueError` when `min_size` and `max_size` are both 0): https://www.psycopg.org/psycopg3/docs/news_pool.html
- psycopg, `prepare_threshold` (default 5) and prepared statements with PgBouncer: https://www.psycopg.org/psycopg3/docs/api/connections.html and https://www.psycopg.org/psycopg3/docs/advanced/prepare.html
- SQLAlchemy 2.1, engine options (`pool_size` 0 = no limit, `max_overflow`, `pool_timeout`, `pool_pre_ping`): https://docs.sqlalchemy.org/en/21/core/engines.html
- SQLAlchemy 2.1, connection pooling (QueuePool, overflow connections discarded on return, pessimistic pre-ping, AsyncAdaptedQueuePool): https://docs.sqlalchemy.org/en/21/core/pooling.html
- FastAPI, sub-dependencies (a sub-dependency is solved first; a dependency is called once per request; nothing on the order of siblings): https://fastapi.tiangolo.com/tutorial/dependencies/sub-dependencies/
- FastAPI, lifespan events and testing them with `TestClient`: https://fastapi.tiangolo.com/advanced/lifespan/ and https://fastapi.tiangolo.com/advanced/testing-lifespan/
- PostgreSQL 16, connection settings (`max_connections`, `superuser_reserved_connections`, `reserved_connections`): https://www.postgresql.org/docs/16/runtime-config-connection.html
- PostgreSQL 16, `pg_stat_activity`: https://www.postgresql.org/docs/16/monitoring-stats.html
- PostgreSQL 16, libpq environment variables (`PGAPPNAME`): https://www.postgresql.org/docs/16/libpq-envars.html
- PostgreSQL wiki, number of database connections ((core_count × 2) + effective_spindle_count): https://wiki.postgresql.org/wiki/Number_Of_Database_Connections
- J. D. C. Little, "A Proof for the Queuing Formula: L = λW", Operations Research 9(3), 1961 (Little's law)
- RFC 9457, Problem Details for HTTP APIs (the 503 body): https://www.rfc-editor.org/rfc/rfc9457
- RFC 9110 §10.2.3, Retry-After: https://www.rfc-editor.org/rfc/rfc9110#section-10.2.3
