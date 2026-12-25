# Load tests (k6)

## Stage 3a: 3x volume, 24-hour soak, the Overview bar (`scenarios.js`, ADR-028)

`scenarios.js` is the PRD v2 3a-2 load test. Its page views follow the workload model
(`apps/api/src/cloudoptics/perf/workload.py`, written to `workload.json`; a test keeps the two
equal), and its workspaces come from the seeder (`python -m cloudoptics.perf.seed`, 13 months
of bills; its `--manifest` file is the `WORKSPACES_FILE`).

| `SCENARIO` | Executor | Rate (page views a minute) | Default length |
|---|---|---|---|
| `load-3x` | ramping-arrival-rate: 2 min up, hold, 1 min down | 30 (3x the expected peak minute) | 10m |
| `soak-24h` | ramping-arrival-rate: 5 min up, hold | 4 (the expected peak hour) | 24h |
| `spike` | ramping-arrival-rate: 10 s up, hold, 10 s down; Overview only | 60 | 3m |
| `smoke` | constant-arrival-rate | 30 | 1m |
| `signin` | one iteration: every test user signs in (creates their user row) | | |

Beside the page views, every scenario but `spike` opens the XL workspace's Overview twice a
minute (`overview_ms{tier:xl}`), and probes `/readyz` every 10 s (`probe_ms`, `probe_failed`:
the API answers and the database takes a connection; since PR #203 `/readyz` has its own
connection, ADR-029 §5). Thresholds: the whole Overview (three waves) p95 < 1,750 ms
(`overview_ms`; PRD v2 §8's 2 s for a user in Lagos, less three waves' shorter round trip from
the GitHub-hosted runner: `runnerBarMs` in `workload.json`, ADR-028 §5), cost requests p95 < 2 s
and p99 < 4 s, other requests p95 < 500 ms, errors < 1%, checks > 99%, dropped iterations < 1%,
`/readyz` p99 < 1 s. `http_req_waiting{kind:setup}` min < 1 s is a sanity bound whose real use is
to put that line in the summary: staging sits behind App Platform's built-in Cloudflare CDN, so a
TCP connect only reaches the nearest edge, while the time to first byte of setup's unloaded
requests goes on to the app in London. Its min is the runner's round trip plus a little of the
app's own time (A12, RB-24 step 9).

Before any load starts, `setup()` loads the XL workspace's Overview twice
(`xl_setup_overview_ms{view:first}` and `{view:second}`): the first read of its data in the run,
then the same data warm. In `load-3x` the first view must stay under `xlFirstBarMs` (2,760 ms in
`workload.json`: the founder's accepted ~2.4 s of database time plus three waves of round trip
and app time; ADR-028 §7.3); elsewhere 60 s only puts both lines in the summary. RB-24 step 9
runs `load-3x` first after the seed, so that first view is as cold as staging allows, and reads
the cold first load from it, not from `overview_ms{tier:xl}`'s max under load.

Every response the API sends is read for two more things (`server-timing.js`, which node also
runs in the API's tests, ADR-028 §5): `db_wait_ms`, a Trend of the wait for a database connection
that the API reports as `Server-Timing: db-wait;dur=<ms>` (W3C Server Timing; ADR-029 §9), and
`busy_answers`, a Counter of 503 problems with `code: "busy"` (a request found no connection for
5 s, ADR-029 §4). `load-3x` fails on any busy answer and on a `db_wait_ms` p95 of 250 ms or more
(`dbWaitP95Ms` in `workload.json`, the API's own `DB_WAIT_WARN_MS`), and when 1% or more of the
2xx answers of requests that take a connection came without their `db-wait` (`db_wait_missing`,
so the p95 is never judged on no data; a busy 503 never got a connection and is not counted).
The other scenarios record them, and the soak verdict lists them under "recorded". Known
limitation (PR #218's review), narrowed by 3a-HOLD-2 (PR #221): a request-pool wait that
timed out now answers busy with that wait in `db-wait`, but a busy answer from the job queue
shows only the request connection's wait; read `db_wait_ms` with `busy_answers`.

Local run against a seeded database (no staging):

```sh
cd apps/api
uv run python -m cloudoptics.perf.seed --database-url postgresql://cloudoptics_app:<pw>@localhost:5432/perf \
  --scale 0.05 --manifest /abs/path/workspaces.json
CLOUDOPTICS_ENVIRONMENT=test CLOUDOPTICS_AUTH_MODE=dev CLOUDOPTICS_RATE_LIMIT_USER_PER_MINUTE=1000000 \
  CLOUDOPTICS_APP_DATABASE_URL=postgresql+psycopg://cloudoptics_app:<pw>@localhost:5432/perf \
  uv run uvicorn cloudoptics.main:app --port 8000 &
SCENARIO=smoke WORKSPACES_FILE=/abs/path/workspaces.json k6 run ../e2e/load/scenarios.js
```

(`WORKSPACES_FILE` takes an absolute path: k6 opens files relative to the script.) The
`load-soak` workflow does the same on a runner (`target: runner`), and runs against staging
only as an owner action (`target: staging`, docs/11g RB-24). The 24-hour soak runs in legs of
at most 5 hours (a GitHub-hosted job stops at 6 hours); `python -m cloudoptics.perf.soak` then
judges latency drift, the pool probe, the API's memory and restarts, and dropped iterations.

## The earlier smoke test (`api.js`)

`api.js` loads the main read endpoints and the bill (CUR) ingest path, with thresholds from the
PRD (docs/06 §5.1, docs/11f §1.5):

| Metric | Threshold | Source |
|---|---|---|
| Cost queries (`/costs/summary`, `daily`, `breakdown`, `forecast`, `changes`) | p95 < 2 s, p99 < 4 s, errors < 1% | NFR-PERF-01 |
| Other reads (`/me`, tenant, FX, recommendations, budgets, connections, anomalies) | p95 < 500 ms, errors < 1% | NFR-PERF-02 |
| Fixture bill loaded through `POST .../ingest` | p95 < 30 s | regression guard only; NFR-PERF-04 (5M rows in 30 min) needs the full-size harness below |
| All checks | > 99% pass | |
| Any request | aborts the run above 5% errors (after 1 minute) | safety |

Each read iteration is one person opening Overview, Cost Explorer and Recommendations: the
requests a page sends at once go out together (`batchPerHost`).

## Smoke run (CI and local)

Against the E2E stack (see ../README.md), with the per-user limit raised because one machine
sends every request:

```sh
CLOUDOPTICS_E2E=1 CLOUDOPTICS_RATE_LIMIT_USER_PER_MINUTE=1000000 uv run python apps/e2e/server/serve.py &
k6 run apps/e2e/load/api.js          # PROFILE=smoke: 3 workspaces, 3 users for 1 minute, 3 ingests
```

The `load-smoke` job in `.github/workflows/e2e.yml` does this and uploads `load-summary.json`.
Local result (Windows laptop, 19 Nov 2026): cost p95 217 ms, other p95 279 ms, 0 errors, fixture
ingest p95 3.2 s.

## Finding: more than 15 concurrent requests stall for 30 seconds

At 3 users sending 6 requests at once (18 in flight) every request took 30 s; at 2 users (12 in
flight) p95 was 286 ms:

```sh
INGEST=off VUS=3 BATCH=6 DURATION=40s k6 run apps/e2e/load/api.js   # p95 30.3 s
INGEST=off VUS=2 BATCH=6 DURATION=40s k6 run apps/e2e/load/api.js   # p95 286 ms
```

Cause: each request holds a pooled connection for its transaction, then the rate limiter
(`platform/ratelimit.py`, `hit`) checks out a second connection from the same pool (SQLAlchemy
default: 5 + 10 overflow, 30 s timeout, `platform/db.py`). With 15 requests in flight every
connection is held by a request waiting for one more; each waits 30 s, the limiter gives up
("rate limit not checked") and the request carries on. One browser tab sends up to 6 requests at
once, so three people loading a page together on one API instance can trigger it. The E2E suite
runs two workers for this reason.

This is outside this change (it is product code); options are a separate small pool for the
limiter, counting the hit before the request's session takes a connection, or a larger pool
sized to the instance. Until it is fixed the beta profile below will fail its thresholds.

## Staging run at beta load: plan (needs the owner's approval; not run)

Beta is 8 to 12 design partners (docs/06, Increment 2). `PROFILE=beta` uses 12 workspaces and
ramps to 36 concurrent users (3 per partner, about 3x the expected peak as docs/11f §1.5 asks),
holds for 6 minutes and ramps down: 10 minutes, roughly 4-8 requests per user per 5-10 s.

1. Approval: the owner agrees the time window, and that staging may be slow or unavailable
   during it. Nothing runs before that.
2. Fix the pool finding above first, and redeploy.
3. Test workspaces: 12 synthetic workspaces on staging, each with a test user in WorkOS (no real
   customer, no design partner data) and a bill loaded (the Cloudoptics test AWS account's CUR,
   or the fixture bill loaded by staff). Put `[{ "token": "...", "tenantId": "..." }]` in a
   local `staging-workspaces.json` (never committed). WorkOS access tokens are short-lived:
   mint them just before the run, or split it into runs shorter than the token lifetime; a
   longer run needs a token refresh step, which the script does not have yet.
4. Rate limits: staging allows 300 requests a minute per user. At 36 users over 12 tokens, each
   token sends about 3 x 8 requests per 5-10 s, near the limit; give each virtual user its own
   test user (36 entries) or expect some 429s, which count as errors.
5. Watch during the run: App Platform CPU and memory for the API, PostgreSQL connections and
   CPU, Sentry. Stop (Ctrl-C) if the API's error rate passes 5% for a minute (the script also
   aborts) or PostgreSQL CPU stays above 80%.
6. Run from a machine outside DigitalOcean, close to the users (Lagos or Nairobi if possible):

   ```sh
   BASE_URL=https://<staging host>/api PROFILE=beta WORKSPACES_FILE=staging-workspaces.json \
     INGEST=off k6 run --summary-export beta-summary.json apps/e2e/load/api.js
   ```

7. Ingestion at scale is measured on the worker, not through the API: in staging a reload is
   queued (202) and the worker loads it. NFR-PERF-04 needs a 5M-line synthetic bill
   (docs/11f §1.5 "Python harness with synthetic CUR"; tools/cur-fixture generates the shape,
   not yet that size) in the test account's bucket, one reload, and the `cur.reload` row in
   `sync_run` for the duration. That harness is not built here.
8. Afterwards: schedule the 12 workspaces for deletion, remove the WorkOS test users, and
   record the summary and the dashboards' peaks in the release notes.
