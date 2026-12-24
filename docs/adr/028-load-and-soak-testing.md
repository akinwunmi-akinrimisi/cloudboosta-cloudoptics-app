# ADR-028: Load and soak testing: a written workload model, 13 months of seeded bills, a CI performance gate, owner-run staging tests

**Status:** Proposed 24 Dec 2026 (PRD v2 stage 3a, item 3a-2, and the §8 performance bar). The founder confirms or corrects the assumptions A1 to A11 in §2.3; the owner runs the staging tests (docs/11g RB-24).

## Context

PRD v2 (docs/15_prd_v2.md) asks for a "Load test at 3 times expected volume, plus a 24-hour soak" before the pilot (stage 3a, 3a-2), and sets the quality bar "Overview loads in under 2 seconds for 13 months of data at 3 times expected volume" (§8). Until now the repository had a k6 smoke test (`apps/e2e/load/api.js`) against a few workspaces with two months of fixture bills, and nothing said what "expected volume" is.

The staging database is one node of `db-s-1vcpu-1gb` with 10 GiB of disk and 22 backend connections (DigitalOcean limits page); the API is one `apps-s-1vcpu-1gb-fixed` instance (infra/digitalocean/app.yaml).

## Decision

### 1. What is built

| Part | Where | Runs |
|---|---|---|
| Workload model (§2) | `apps/api/src/cloudoptics/perf/workload.py` → `apps/e2e/load/workload.json` | a test keeps the JSON equal to the module |
| Seeder (§3) | `python -m cloudoptics.perf.seed` | locally, in CI (scaled), on staging by the owner (RB-24) |
| Performance gate (§4) | `python -m cloudoptics.perf.gate`, job `perf-gate` in `.github/workflows/ci.yml` | every pull request and push to main |
| k6 scenarios (§5) | `apps/e2e/load/scenarios.js` (`load-3x`, `soak-24h`, `spike`, `smoke`, `signin`) | `.github/workflows/load-soak.yml`, manual only |
| Soak verdict (§5) | `python -m cloudoptics.perf.soak` | the soak's last job |
| Overview fixes (§6) | `ingestion/queries.py` (`change_rows`, `_MONTHLY_CHARGES`), migration 0080 (statistics object `cost_daily_group_ndistinct`), the app's connections without JIT (`platform/db.py`, setting `db_jit`) | the API and the worker, every request |

Apart from the Overview fixes, none of it is imported by the API or the worker. The `perf` package ships in the API image so the owner can seed staging from the App Platform console without opening the database firewall.

### 2. The workload model

#### 2.1 Quoted inputs

| Input | Value | Source |
|---|---|---|
| Customer spend on AWS | $500 to $50,000 a month | PRD v2 §3 |
| Paying workspaces 6 months after launch | 50 | PRD v2 §2 (Growth) |
| Free plan | under about $2,500 a month of cloud spend | PRD v2 §7 |
| AWS accounts of a typical customer | up to 20 | PRD v1 AS3 (docs/06) |
| Data the Overview must handle | 13 months | PRD v2 §8 |
| Factor | 3 times expected volume | PRD v2 §8, 3a-2 |
| Bar | Overview under 2 seconds | PRD v2 §8 |
| Weekly review | sent Monday morning in the workspace's time zone | REV-AC1 |

#### 2.2 Arithmetic

1. **Tiers (A1).** Spend is spread evenly on a log scale over $500 to $50,000 (a factor of 100). Five tiers, each the log-middle of its fifth, rounded to $100: $800, $2,000, $5,000, $12,600, $31,500.
2. **Workspaces (E).** On that spread, the share above the Free plan's $2,500 is 1 − log(2,500/500)/log(100) = 1 − 0.3495 = 0.6505. 50 paying workspaces therefore sit among 50 / 0.6505 = 76.9 workspaces, rounded up to 16 per tier: **80 workspaces**. At 3x: **240**.
3. **Accounts.** 1 at $500 rising on the same log scale to 20 at $50,000: 1, 2, 4, 8 and 15 accounts per tier.
4. **Cost lines a day (A6)** (rows of `cost_daily`: account × service × region × usage type × charge category × tag set): about 30 at $500 and 20 × 80 = 1,600 at $50,000, a power of spend in between (exponent log(1,600/30)/log(100) = 0.8635): **45, 99, 219, 487 and 1,074** lines a day.
5. **Rows over 13 months** (396 days, the worst case 31 + 365): 16 × (45 + 99 + 219 + 487 + 1,074) × 396 = **12,190,464** at E and **36,571,392** at 3x.
6. **The XL workspace.** "3 times expected volume" is also read for one workspace: the largest customer ($50,000, 20 accounts) with three times its lines, **4,800 a day, 1,900,800 rows in 13 months**. The gate times this workspace; the seeder adds one to every dataset.
7. **People (A2, A3).** 4 people per workspace: 320 at E, 960 at 3x. A quarter of them open Cloudoptics in the busiest hour of the week (Monday morning, when the weekly review arrives): 80 (240 at 3x).
8. **Page views (A4, A5).** 2.5 pages a visit: **200 page views in the busiest hour** (600 at 3x), 3.3 a minute on average (10 at 3x). The busiest minute carries 3 times the average: **10 page views a minute at E, 30 at 3x**.
9. **Requests.** The pages send their requests in the web app's waves (`apps/web`: Overview `/v1/me`; then tenant, connections, FX, summary, recommendation summary, credits; then daily, breakdown, changes). With the page mix (A4: Overview 40%, Costs 25%, Recommendations 20%, Forecast 15%) a page view sends 0.4 × 10 + 0.25 × 4 + 0.2 × 2 + 0.15 × 2 = **5.7 requests**: 57 a minute at E's busiest minute, **171 a minute at 3x** (2.9 a second).

The rates k6 uses: `load3xPeakMinute` 30, `expectedPeakMinute` 10 and `expectedPeakHour` 4 page views a minute (200 / 60, rounded up).

#### 2.3 Assumptions for the founder to confirm

| Id | Assumption | Value | Check against |
|---|---|---|---|
| A1 | Spend is spread evenly on a log scale over the PRD range | 5 tiers | the first 20 sign-ups |
| A2 | People who use Cloudoptics per workspace | 4 | pilot workspaces |
| A3 | Share of them who open it in the busiest hour | 25% | product analytics after launch |
| A4 | Pages per visit; page mix | 2.5; 40/25/20/15 | product analytics |
| A5 | Busiest minute over the busiest hour's average | 3 | staging and production access logs |
| A6 | Cost lines a day at $500 and per account at $50,000 | 30; 80 | the first pilot bill (owner) |
| A7 | Open recommendations per AWS account | 8 | pilot |
| A8 | Workspaces with startup credits | 30% | pilot |
| A9 | Network round trip from Lagos to the London region, per wave; the app's own work per wave | 150 ms; 50 ms | RB-24 run from a machine in Lagos |
| A10 | A CI runner runs one Overview's SQL at least twice as fast as the staging database (1 vCPU) | 2 | the staging load test |
| A11 | The spike: twice the 3x busiest minute, Overview only, from nothing in 10 seconds | 60 a minute | Monday morning access logs |

### 3. The seeder

- **Through the real tables.** Each workspace gets a tenant, members, a disconnected AWS connection (no job ever calls AWS for it; `last_error` says `load_test_seed`), accounts, tag sets, and per month an `ingest_batch`, a `billing_file`, its `cost_daily` rows and a `cost_reconciliation`, plus open recommendations and, for some, a credit balance. The column lists equal `ingestion/service.py _store` (a test fails when the bill load gains a column the seeder does not write). Notifications are off for the seeded workspaces, so no email goes out.
- **Realistic.** About 28 AWS services with their CUR usage types; a few lines carry most of the cost (log-normal weights); weekend dips, ±10% daily noise, rare spikes, 2% monthly growth; monthly charges (support, hosted zones, tax) on the 1st; Savings Plan and credit lines where the tier has them. Amounts add up to the tier's spend within 1%.
- **Deterministic.** Every value comes from the seed: workspace and account ids are uuid5/hashes, and each day's noise is md5(seed, line, day) in SQL. Re-running skips what exists (per workspace, then per month), so an interrupted seed resumes; the same seed rewrites the same rows to the cent.
- **Safe.** It refuses any database not on this machine unless `--allow-host` names its exact host, refuses more than `--max-rows` (60 million), and `--purge` deletes only workspaces whose id and name it made. Users sign in as `dev|<email>` (local and CI) or are existing users added with `--member-email` (staging).
- **Fast enough.** Months are written on `--jobs` connections at once. The day's amount is worked out once per row (an `OFFSET 0` subquery: without it the planner copied the expression into every column that used it, three to five times slower).

### 4. The CI performance gate

#### 4.1 What it checks

The gate loads the Overview of the XL and a t5 workspace through the real routes (in process, dev sign-in, the query cache off) and records every SQL statement with its parameters and the row-level-security scope it ran under. It then runs each one as `EXPLAIN (ANALYZE, TIMING OFF, BUFFERS, FORMAT JSON)` in a rolled-back transaction under the same scope. `TIMING OFF` because reading the clock for every row of every node "can slow down the query significantly on some systems", while the statement's own run time is always measured (PostgreSQL docs, EXPLAIN). It fails when:

- a scan of `cost_daily` is a `Seq Scan`;
- an index scan of `cost_daily` does not hold `tenant_id` in its **Index Cond** (read from the plan's JSON expressions, split into top-level conditions, not searched for as text);
- a Bitmap Heap Scan of `cost_daily` has `tenant_id` in its Filter: under row-level security the workspace is `current_setting(...)::uuid`, and there it is worked out again for every row (an OR of two date ranges is planned that way: ten times slower, §6);
- `usage_date` is filtered but not in the Index Cond (for a bitmap scan: in the Bitmap Heap Scan's Filter and in none of its indexes' conditions);
- a sort or a hash table went to disk (a Sort's space is "Disk", a hashed aggregate wrote to disk or took more than one batch, a hash join's table took more than one batch): past `work_mem` (4 MB by default, per sort or hash, PostgreSQL docs) PostgreSQL writes temporary files, which is where the XL workspace's seconds went (§6);
- a request of the Overview ran no SQL (an empty capture must not pass);
- the Overview's database time is over budget.

#### 4.2 Budget

2,000 ms from the first request to the last answer, three waves each waiting for the one before: take off a round trip (150 ms, A9) and the app's own work (50 ms) per wave and **1,400 ms** is left for the database. The staging database has one vCPU, so a wave's requests are served one after another at worst: the gate adds up every statement's planning and execution time. A CI runner is faster and has the data in memory, so a warm run gets half (**700 ms**, A10, the median of 3 runs per statement); a cold run (PostgreSQL restarted and the runner's page cache dropped, one run of each statement) gets the full 1,400 ms and is judged on that alone. The XL workspace's cold run is reported, not blocking (`--advisory xl`, §7); its warm budget and its plan rules block like every other tier's. The replay uses the app's own session settings: JIT off, as the app's connections are (§6.3).

#### 4.3 The scaled dataset

CI seeds every tier once and the XL workspace (`--scale 0.02`, about 2.6 million rows, a few minutes). There the XL workspace is most of `cost_daily`, and reading the whole table would be the planner's right choice; at 3x volume it is about 5% of the table and is read by index. The gate therefore plans with `enable_seqscan = off` in CI (`--no-seqscan`): the plans are the 3x volume's plans, and a statement that cannot use an index at all still shows a Seq Scan. The full-volume local run (§6) uses the planner's defaults.

### 5. k6 scenarios and the staging runs

- **One iteration is one page view**: the page's requests in their waves (`http.batch`, 6 at once like a browser), tagged with the page, the request and its kind. `overview_ms` is the whole Overview, first request to last answer.
- **Arrival-rate executors** (open model): the rate does not drop when the system slows down, and iterations k6 could not start are counted (`dropped_iterations`, threshold 1%).
- **load-3x**: 2 minutes up to 30 page views a minute, 10 minutes at it, 1 minute down. **soak-24h**: 4 a minute for 24 hours. **spike**: 60 Overviews a minute within 10 seconds, for 3 minutes. Every scenario but the spike also opens the XL workspace's Overview twice a minute (`overview_ms{tier:xl}`: at the mix it would get a handful of views) and probes `/readyz` every 10 seconds (`probe_ms`: it checks a connection out of the API's pool, so a leak or a saturated pool shows there first).
- **Thresholds**: `overview_ms` p95 < 2,000 ms (and for the XL workspace), cost requests p95 < 2 s and p99 < 4 s (NFR-PERF-01), other requests p95 < 500 ms (NFR-PERF-02), errors < 1%, checks > 99%, `/readyz` p99 < 1 s; the run aborts above 5% errors after a minute.
- **The soak** cannot run as one GitHub-hosted job (6-hour limit), so `load-soak.yml` runs it as legs of at most 5 hours, one after another (a matrix with `max-parallel: 1`). The verdict (`cloudoptics.perf.soak`) compares the Overview's p95 in the first hour after warm-up (first leg) with the last hour (last leg): at most 1.25 times, both under 2 s; the worst `/readyz` p99 under 1 s with no failure; the API's memory from the DigitalOcean monitoring API, last hour against first hour, at most 10 points more and never at the 85% alert; no restart; dropped iterations under 1%. What could not be read is "couldn't check" and the verdict is then "incomplete", never "passed".
- **Signing in on staging**: k6 signs each test user in with WorkOS's password grant in `setup()` and refreshes the access token before it expires. Exchanges authenticated with the client secret do not rotate the refresh token by default, so all virtual users can share it. Nothing prints a token, a password, a workspace id or a response body: k6's own log (which has request URLs) and the API's log stay on the runner.

### 6. Measurements

**Where.** Locally: a Windows 11 laptop (8 logical CPUs), PostgreSQL 16 on this machine (shared_buffers 256 MB, `work_mem` at its 4 MB default), the full 3x dataset. Other programs kept the laptop's CPU at 100% throughout, so local times are noisy upper bounds; the verdicts are CI's (Linux runner, §6.3) and staging's (RB-24).

#### 6.1 Seeding the 3x dataset

241 workspaces (240 at 3x plus the XL one) and **37,800,279 cost rows** in 88 minutes with 8 jobs (7,160 rows a second; one job manages about 4,900). `cost_daily` then takes **12.9 GB** with its indexes (11.1 GB of table): **341 bytes a row**, the figure the seeder's `--dry-run` uses to size a run.

#### 6.2 The Overview's SQL at 3x volume (local, gate, warm median of 3 runs, the planner's defaults)

| Workspace | Rows seeded (1 Dec 2025 to 24 Dec 2026) | main's queries | after the fixes below |
|---|---|---|---|
| XL | 1,867,239 | 13,292 ms | **2,745 ms** |
| t5 (largest tier) | 417,825 | 2,055 ms | **582 ms** |
| t1 (smallest tier) | 17,531 | 107 ms | **80 ms** |

(main's column was measured with per-node timing on, the last with `TIMING OFF`; the fixes, not the timing, account for the difference: the statements below were also timed alone in psql.)

What the gate found, and the fixes:

1. **"What changed" read the workspace again on every row.** `change_rows` asked for `usage_date BETWEEN this period OR BETWEEN the last one`. Under row-level security PostgreSQL plans that as a BitmapOr whose heap scan keeps the workspace test as a Filter, `current_setting(...)::uuid` worked out per row (about 10 µs a row here, 3 s for the XL workspace's 230,000 rows). One date range per period puts the workspace in each scan's Index Cond. The gate now fails a plan with that Filter (§4.1).
2. **"What changed" then sorted 230,000 rows on disk** (external merge, 20 MB), because the planner multiplied each column's distinct values and expected 51,000 service/region/usage-type groups where there are 584. Grouping each period on its own and migration **0080**'s statistics object (`CREATE STATISTICS … (ndistinct) ON service_code, region_id, usage_type`, built by ANALYZE; PostgreSQL docs 14.2.2.2) bring the estimate to 294 a period: the planner hashes them in 285 kB. Alone in psql: **3,125 ms → 1,486 ms**.
3. **The month-end forecast's monthly charges grouped two whole months and counted distinct days**, two sorts on disk (14.6 MB and 8.7 MB). It now groups the 1st of last month (4,800 rows for the XL workspace), drops the groups billed on any later day (NOT EXISTS) and sums this month's bills for the few left (LATERAL). Alone in psql: **3,962 ms → 417 ms**. A test checks both rewritten reads give the answers main's forms gave (it passes against main's forms too, and fails when either rewrite loses a condition).
4. **What is left for the XL workspace is reading rows.** Every scan now uses the workspace-and-date index, with nothing filtered late and nothing on disk. One Overview still reads about a million rows: this month three times (totals, breakdown, changes), last month twice (its total, the monthly charges), the last 30 days twice (daily, credits) and the last 7 days. The next step, if the XL workspace must pass, is a daily total per workspace, service, region, usage type and charge type written at bill load (a summary table: 290 rows a day for the seeded XL workspace instead of 4,800; the accounts filter and the monthly charges would still read `cost_daily`); it changes the ingestion write path, so it is a decision for the founder, not part of this change (§7).

#### 6.3 In CI (Linux runner, `--scale 0.02`, sequential scans off)

The same Overview SQL on a GitHub-hosted runner (PostgreSQL 16 in Docker, `work_mem` 4 MB), six workspaces (the five tiers and the XL workspace, 2,615,844 cost rows in all, seeded in 27 to 39 s):

| Run | XL warm | t5 warm | XL cold | t5 cold |
|---|---|---|---|---|
| 51574622414 (fixes 1 to 3) | 828 ms (fails) | 577 ms | not run | not run |
| 51577949014 (and JIT off) | **418 ms** | **100 ms** | 2,055 ms | 446 ms |
| 51585908833 (same SQL, cold judged alone) | **306 ms** | **72 ms** | **1,057 ms** | **277 ms** |

The same statements on two runners: cold XL took 2,055 ms on one and 1,057 ms on the other, so a runner's disk moves the cold time by a factor of two.

5. **JIT compiling took most of CI's time.** PostgreSQL compiles a statement with JIT when its estimated cost passes `jit_above_cost`, and inlines and optimises it above two higher thresholds (PostgreSQL docs, "When to JIT?": "For short queries the added overhead of performing JIT compilation will often be higher than the time it can save"). On the runner the connections list (one block read) took 61 ms and the monthly charges 270 ms, most of it compiling (4 and 41 functions); with JIT off they take 0.06 ms and 73 ms (XL workspace, runs 51574622414 and 51577949014). Sequential scans off makes every estimate huge, so in CI it hit nearly every statement. Without that, at 3x volume (the local run in §6.2), 8 of the XL workspace's Overview statements are estimated above 100,000, the default `jit_above_cost`, and 5 above 500,000, where inlining and optimising start; the largest is the monthly charges at 1,290,113. The app's connections now open with JIT off (`-c jit=off`; `CLOUDOPTICS_DB_JIT=true` turns it back on), and the gate replays with the same setting. DigitalOcean's managed PostgreSQL has a `jit` switch in its advanced configuration; whether it is on for the staging cluster couldn't be checked from here, and the app's setting holds either way.
6. **Cold is reading from disk.** After the restart, the first two statements that read costs read this month and last month of the XL workspace from disk (11,742 blocks, about 92 MB, 1,688 ms); everything after them was in memory. The runner's disk is not staging's: the owner's staging run measures the real first loads (k6 `overview_ms`, RB-24). DigitalOcean's default `work_mem` for a 1 GB cluster is about 1.8 MB (1 MB plus 0.075% of RAM, DigitalOcean API reference), below the 4 MB used here. The largest sort measured (XL, t5 and t1) used 30 kB; the largest hash, the monthly charges' grouping for the XL workspace, peaked at 1,745 kB, and a hash may use `work_mem` times `hash_mem_multiplier` (2.0 by default), so about 3.6 MB there. Both stay in memory; the gate's "on disk" rule would show it if a future change did not.

#### 6.4 k6 smoke, locally

One minute at the 3x rate against the full 3x dataset, with the API, PostgreSQL and k6 on the same loaded laptop: 41 page views, 2,158 requests, **0 errors**, 222 of 222 checks, `/readyz` p99 184 ms, no dropped iterations, Overview p95 7.7 s (XL 11.9 s). The Overview and request-time thresholds failed and k6 exited 99, as it should on that machine: the script, dev sign-in for 964 users, the thresholds and the exit code work. Real numbers come from the runner target of `load-soak.yml` and from staging (RB-24).

### 7. Capacity findings (for the owner)

1. **Disk.** The full 3x dataset is 12.9 GB of `cost_daily`; staging's database has 10 GiB of disk. RB-24 therefore seeds about expected volume plus the XL workspace on staging (`--scale 0.33`: 81 workspaces, about 13.9 million rows, about 4.7 GB at 341 bytes a row). Production will need a larger disk before it holds about twice the expected volume (24 million rows, about 8 GB); how full staging's disk is today couldn't be checked from here.
2. **Connections.** The database allows 22 backend connections. The API process can open up to 19 (SQLAlchemy's default pool of 5 plus 10 overflow, plus the side pool's 2 plus 2), the worker as many again plus Procrastinate's, and a deploy's migration one more. At the 3x rate (2.9 requests a second) the API rarely needs more than a few at once, but a spike can ask for more than are left: requests would fail with connection errors and `/readyz` would fail too, which is why k6 probes it. If the staging runs show it, set the pool sizes explicitly or put DigitalOcean's connection pooler in front.
3. **The XL workspace, cold.** Warm, its Overview's SQL takes 306 to 418 ms in CI (budget 700 ms); right after a database restart it took 1,057 ms on one CI runner and 2,055 ms on another (budget 1,400 ms), most of it reading its two months from disk (§6.3). Every tier in the PRD's range (t1 to t5) is within both budgets. The gate reports the XL workspace's cold time without blocking. Options for the founder: accept a slow first load after a restart for a customer three times the largest expected one, or build the daily summary table (§6.2, 4), which would read about 16 times fewer rows.
4. **One API instance** (1 vCPU, 1 GB). The load-3x rate is 171 requests a minute; the CPU alert is at 80% for 10 minutes. The staging run measures the headroom; if the Overview's p95 passes 2 seconds there while the SQL is within budget, the next step is a second instance.

## Consequences

- Every pull request now proves the Overview's SQL still uses the workspace's index with the dates in it and fits the budget at 13 months; a slow query fails CI with the statement, its plan and its time in the job summary and the `perf-gate` artifact.
- The 2-second bar is now a number the gate checks (1,400 ms of database time) and a threshold k6 checks; the factor between CI and staging (A10) is an assumption until the owner's staging run measures it.
- The app's database connections run without JIT compilation (`db_jit`, default off). A long analytical statement that JIT would have sped up runs without it; none of the app's statements measured here is one.
- Migration 0080 runs one ANALYZE of `cost_daily` at deploy: it reads a random sample of a large table and "requires only a read lock on the target table, so it can run in parallel with other activity on the table" (PostgreSQL docs, ANALYZE). The statistics object is refreshed by autovacuum's ANALYZE from then on.
- The CI job adds about 5 to 8 minutes of runner time to each pull request (free on a public repository).
- The staging runs are owner actions (RB-24); 3a-2 stays "partial" in the PRD trace until they pass.

## Alternatives considered

- **Seeding through the bill loader (synthetic CUR files read by the real parser).** Truer to ingestion but far slower: 37.8 million rows would take hours of Parquet writing and parsing. The seeder writes the loader's tables and columns directly, and a test keeps the column lists equal.
- **Timing only (no plan-shape rules).** A query that lost its index can stay under budget on a small dataset; the shape rules catch it at any size.
- **Searching EXPLAIN's text for index names.** A plan can name the index while filtering the workspace or dates after the scan; the gate reads the Index Cond itself.
- **A self-hosted runner or a droplet for the 24-hour soak.** One job could run 24 hours (self-hosted jobs may run 5 days), but it costs money and needs looking after; legs on GitHub-hosted runners are free and the gaps (about a minute every 5 hours) do not hide a leak.
- **The full 3x dataset on staging.** It does not fit (§7); the owner seeds about expected volume there plus the XL workspace, and the full-volume numbers come from the local run (§6).

## Where the documents disagree

- docs/11f §1.5 gives "3× expected peak (e.g., 200 tenants, 50 concurrent users)". That example predates PRD v2; the model gives 240 workspaces at 3x and 30 page views in the busiest minute. 11f now points here.
- docs/06 NFR-SCA-01 sizes for 200 tenants, 1,000 AWS accounts and 500 million rows over 13 months, and NFR-PERF-01 for tenants up to $250,000 a month. PRD v2's customer is $500 to $50,000 a month; 3x of that is 37.8 million rows (§2.2, with the XL workspace). The older figures are a long-term scale target, not stage 3a's.
- docs/11f §1.5 says "24h staging run"; a GitHub-hosted job stops at 6 hours, hence the legs (§5).
- The WorkOS sessions page does not state a default access-token lifetime, so the k6 script refreshes from the token's own `exp`.

## Sources (read 24 Dec 2026)

- k6, scenarios: https://grafana.com/docs/k6/latest/using-k6/scenarios/
- k6, ramping-arrival-rate: https://grafana.com/docs/k6/latest/using-k6/scenarios/executors/ramping-arrival-rate/
- k6, constant-arrival-rate: https://grafana.com/docs/k6/latest/using-k6/scenarios/executors/constant-arrival-rate/
- k6, dropped iterations: https://grafana.com/docs/k6/latest/using-k6/scenarios/concepts/dropped-iterations/
- k6, thresholds: https://grafana.com/docs/k6/latest/using-k6/thresholds/
- k6, checks: https://grafana.com/docs/k6/latest/using-k6/checks/
- k6, soak testing: https://grafana.com/docs/k6/latest/testing-guides/test-types/soak-testing/
- Google SRE book, Handling Overload: https://sre.google/sre-book/handling-overload/
- PostgreSQL 16, EXPLAIN: https://www.postgresql.org/docs/16/sql-explain.html
- PostgreSQL 16, CREATE INDEX (CONCURRENTLY): https://www.postgresql.org/docs/16/sql-createindex.html
- PostgreSQL 16, extended statistics (14.2.2, multivariate n-distinct counts): https://www.postgresql.org/docs/16/planner-stats.html
- PostgreSQL 16, CREATE STATISTICS: https://www.postgresql.org/docs/16/sql-createstatistics.html
- PostgreSQL 16, ANALYZE: https://www.postgresql.org/docs/16/sql-analyze.html
- PostgreSQL 16, `work_mem` and `hash_mem_multiplier`: https://www.postgresql.org/docs/16/runtime-config-resource.html
- PostgreSQL 16, When to JIT?: https://www.postgresql.org/docs/16/jit-decision.html
- DigitalOcean API, database advanced configuration (`jit`, `work_mem`): https://docs.digitalocean.com/reference/pydo/reference/databases/patch_config/
- SQLAlchemy 2.0, engine pool defaults (`pool_size` 5, `max_overflow` 10): https://docs.sqlalchemy.org/en/20/core/engines.html
- DigitalOcean App Platform, pricing: https://docs.digitalocean.com/products/app-platform/details/pricing/
- DigitalOcean App Platform, limits: https://docs.digitalocean.com/products/app-platform/details/limits/
- DigitalOcean Managed PostgreSQL, limits (connections per size): https://docs.digitalocean.com/products/databases/postgresql/details/limits/
- DigitalOcean API, app memory and restart metrics: https://docs.digitalocean.com/reference/pydo/reference/monitoring/get_app_memory_percentage_metrics/ and https://docs.digitalocean.com/reference/pydo/reference/monitoring/llms.txt
- GitHub Actions, `workflow_dispatch`: https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#workflow_dispatch
- GitHub Actions, limits (6 hours per job on GitHub-hosted runners): https://docs.github.com/en/actions/reference/limits
- GitHub Actions, matrix `max-parallel`: https://docs.github.com/en/actions/how-tos/write-workflows/choose-what-workflows-do/run-job-variations
- actions/download-artifact (v8.0.2): https://github.com/actions/download-artifact
- WorkOS, authenticate with password and with a refresh token: https://workos.com/docs/reference/authkit/authentication/password and https://workos.com/docs/reference/authkit/authentication/refresh-token
- WorkOS, sessions: https://workos.com/docs/authkit/sessions
