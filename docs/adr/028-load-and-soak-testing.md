# ADR-028: Load and soak testing: a written workload model, 13 months of seeded bills, a CI performance gate, owner-run staging tests

**Status:** Proposed 24 Dec 2026 (PRD v2 stage 3a, item 3a-2, and the §8 performance bar). The founder confirms or corrects the assumptions A1 to A12 in §2.3. Three questions are decided (founder decisions 24 Dec 2026): XL cold first load up to ~2.4 s accepted (§7.3); staging runs at `--scale 0.33` with no disk resize (§7.1); the connection changes go to 3a-CONN, PR #203 (ADR-029) (§7.2). Engineering decision 24 Dec 2026, after CI run 51658275676: cold time is reported in CI, not failed, and the staging run decides it (§4.2). The owner runs the staging tests (docs/11g RB-24).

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
| Overview fixes (§6) | `ingestion/queries.py` (`change_rows`, `_MONTHLY_CHARGES`), migration 0080 (statistics object `cost_daily_group_ndistinct`), the app's connections without JIT (`platform/db.py`, setting `db_jit`; a startup parameter, so direct connections only, §6.3) | the API and the worker, every request |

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
| A12 | Network round trip from the GitHub-hosted runner that runs k6 to the app in the London region | 70 ms | the min of k6's `http_req_waiting{kind:setup}` in the staging run's summary: time to first byte of setup's unloaded requests, through the nearest Cloudflare edge to the app in London; a small over-estimate (RB-24 step 9, §5) |

The founder decided three questions on 24 Dec 2026: **XL cold first load up to ~2.4 s accepted** (§7.3); **staging runs at `--scale 0.33`, with no disk resize** (§7.1); **the connection changes go to 3a-CONN, PR #203 (ADR-029)** (§7.2).

### 3. The seeder

- **Through the real tables.** Each workspace gets a tenant, members, a disconnected AWS connection (no job ever calls AWS for it; `last_error` says `load_test_seed`), accounts, tag sets, and per month an `ingest_batch`, a `billing_file`, its `cost_daily` rows and a `cost_reconciliation`, plus open recommendations and, for some, a credit balance. The column lists equal `ingestion/service.py _store` (a test fails when the bill load gains a column the seeder does not write). Notifications are off for the seeded workspaces, so no email goes out.
- **Realistic.** About 28 AWS services with their CUR usage types; a few lines carry most of the cost (log-normal weights); weekend dips, ±10% daily noise, rare spikes, 2% monthly growth; monthly charges (support, hosted zones, tax) on the 1st; Savings Plan and credit lines where the tier has them. Amounts add up to the tier's spend within 1%.
- **Deterministic.** Every value comes from the seed: workspace and account ids are uuid5/hashes, and each day's noise is md5(seed, line, day) in SQL. Re-running skips what exists (per workspace, then per month), so an interrupted seed resumes; the same seed rewrites the same rows to the cent. It also lays `cost_daily` out the same way on disk (3a-2c): one connection writes it, month by month in a fixed order, the XL workspace first (§4.2, §7.3).
- **Safe.**
  - It refuses to run where `CLOUDOPTICS_ENVIRONMENT` is `production`, whatever the URL says.
  - It reads the database URL as libpq does (psycopg `conninfo_to_dict`) and checks every item of `host` and of `hostaddr` (both may be comma-separated lists, and libpq connects to `hostaddr` when it is set), with PGHOST and PGHOSTADDR where the URL leaves them out (libpq fills unset parameters from them, PostgreSQL docs 34.1 and 34.15). An empty host is this machine only when neither variable is set; a `service` (or PGSERVICE) is refused, since a service file can name any host. Anything not on this machine is refused unless `--allow-host` names its exact host.
  - After connecting it checks where libpq actually went (`conn.info`): a loopback address or a Unix-domain socket, or with `--allow-host` exactly that host. Every extra connection (`--jobs`) is checked the same way.
  - Away from this machine it needs an explicit `--scale` (the default plan is the full 3x dataset, about 12.9 GB) and makes one month at a time unless `--jobs` says otherwise (one connection always writes them). Any plan over 16 million rows (about 5.5 GB at 341 bytes a row, more than half of staging's disk) needs an explicit `--max-rows`.
  - Seeded AWS connections are always `disconnected`.
  - `--purge` deletes only workspaces whose id and name it made, as the app role too (RB-24's path; row-level security applies). It never deletes a user account: the DPA says accounts are not deleted automatically yet (R5), and the site's legal test fails if the API's code deletes from `app_user`. A purge prints how many of the seed's own dev sign-in users it kept (local and CI seeds; dropping that database removes them); staging's seed makes none (`--no-users`).
  - An unexpected error prints its type only: a psycopg error can carry SQL, parameters and host names, and the CI log is public.
  - Residual risk: the production refusal reads `CLOUDOPTICS_ENVIRONMENT` where the seeder runs. From a laptop (no such setting) with `--allow-host` naming the production cluster and a trusted-source exception letting the laptop in, it would seed production. Low today (no production database yet; the cluster's firewall admits only the app); the rule, in RB-24 step 7: never add a trusted-source exception for a laptop to the production cluster.

  Users sign in as `dev|<email>` (local and CI) or are existing users added with `--member-email` (staging).
- **Fast enough.** Months are made on `--jobs` connections at once (by default up to 4 on this machine, 1 elsewhere), each in a temporary table with `cost_daily`'s own column types, and copied (binary COPY) to the one connection that writes them all to `cost_daily`, in order; `COPY FROM` cannot write `cost_daily` itself, which has row-level security (PostgreSQL docs, COPY). Writing is most of the cost: for one XL month locally, making it took about 5.5 s, copying it in 1 to 2 s and inserting it about 20 s (two foreign keys, the native-currency trigger, four indexes and row-level security per row), so one writer made the seed (about 2.6 million rows) two to three times slower on the laptop (384 to 510 s against 165 to 186 s with four writers). In CI it costs much less: 51, 68 and 77 s in PR #217's three runs, against 41 to 54 s with four writers before, about 20 s more on average, in a job that stays near two minutes. The day's amount is worked out once per row (an `OFFSET 0` subquery: without it the planner copied the expression into every column that used it, three to five times slower).

### 4. The CI performance gate

#### 4.1 What it checks

The gate loads the Overview of the XL and a t5 workspace through the real routes (in process, dev sign-in, the query cache off) and records every SQL statement with its parameters and the row-level-security scope it ran under. It then runs each one as `EXPLAIN (ANALYZE, TIMING OFF, BUFFERS, FORMAT JSON)` in a rolled-back transaction under the same scope. `TIMING OFF` because reading the clock for every row of every node "can slow down the query significantly on some systems", while the statement's own run time is always measured (PostgreSQL docs, EXPLAIN). It fails when:

- a scan of `cost_daily` is a `Seq Scan`;
- an index scan of `cost_daily` does not hold `tenant_id` in its **Index Cond** (read from the plan's JSON expressions, split into top-level conditions, not searched for as text);
- a Bitmap Heap Scan of `cost_daily` has `tenant_id` in its Filter: under row-level security the workspace is `current_setting(...)::uuid`, and there it is worked out again for every row (an OR of two date ranges is planned that way: ten times slower, §6);
- `usage_date` is filtered but not in the Index Cond (for a bitmap scan: in the Bitmap Heap Scan's Filter and in none of its indexes' conditions);
- a sort or a hash table went to disk (a Sort's space is "Disk", a hashed aggregate wrote to disk or took more than one batch, a hash join's table took more than one batch): past `work_mem` (4 MB by default, per sort or hash, PostgreSQL docs) PostgreSQL writes temporary files, which is where the XL workspace's seconds went (§6). A parallel plan reports each worker's sort and hash under the node's `Workers` list in EXPLAIN's JSON, and the leader's figures alone can say "Memory" while a worker spilled, so the gate reads every worker's entry too;
- a request of the Overview ran no SQL (an empty capture must not pass);
- the XL workspace's cold Overview reads more than 62,000 blocks (§4.2);
- a warm Overview's database time is over budget (a cold run's time is reported and annotated, never failed, §4.2).

**Generic plans.** psycopg prepares a statement on a connection once it has run 5 times there (`prepare_threshold`, psycopg docs), and PostgreSQL may then use a generic plan built without the parameters' values (`plan_cache_mode` `auto`, PostgreSQL docs 20.7 and PREPARE). A generic plan can choose a different index or scan than the custom plan EXPLAIN shows. The warm gate therefore replays every statement once more as `PREPARE` with numbered parameters and `EXPLAIN EXECUTE` under `SET LOCAL plan_cache_mode = force_generic_plan`, on a connection that prepares nothing itself (`prepare_threshold=None`), and applies the same plan rules; a finding there is marked "(generic plan)". Its time is reported, not budgeted (one run, and a generic plan is not what most requests run). Locally (a t3 workspace of a scaled seed), all 57 statements of an Overview prepared and explained as generic plans with no finding; the database test of the gate checks that the replayed `cost_daily` plans carry `$n` parameters.

#### 4.2 Budget

2,000 ms from the first request to the last answer, three waves each waiting for the one before: take off a round trip (150 ms, A9) and the app's own work (50 ms) per wave and **1,400 ms** is left for the database. The staging database has one vCPU, so a wave's requests are served one after another at worst: the gate adds up every statement's planning and execution time. A CI runner is faster and has the data in memory, so a warm run gets half (**700 ms**, A10, the median of 3 runs per statement); a cold run (PostgreSQL restarted and the runner's page cache dropped, one run of each statement) gets the full 1,400 ms, judged on that alone, and in CI its time is reported, not failed (below). The replay uses the app's own session settings: JIT off, as the app's connections are (§6.3).

**Cold time is advisory in CI; the XL workspace's cold blocks are not.** Founder decision 24 Dec 2026: XL cold first load up to ~2.4 s accepted (§7.3). CI measured 1,019 to 4,700 ms of database time for it on different runners (§6.3): the same SQL on the same data, 4.6 times slower on one runner's disk than on another's. A time limit would either let a regression through or turn pull requests red on a slow runner with no code change, so the gate fails the XL workspace's cold Overview on the blocks it reads and reports its time.

- **Blocks read: at most 62,000**, failing on the first run. The blocks a statement touches (EXPLAIN's shared hit plus shared read blocks, added up over every statement of the Overview) follow from the plans and the data, not from the runner: in the first five cold CI runs of the same Overview SQL on 24 Dec 2026 they were 53,620 to 56,062 while the time went from 1,057 to 2,748 ms, and 62,000 was set about 11% over the most measured. Over twelve cold runs that day they were 52,642 to 56,943 while the time went from 1,019 to 4,700 ms (§6.3): a spread of about 8%, and 62,000 is about 9% over the most measured (57,367 by a 13th run). **The spread came from the seed** (measured locally, 3a-2c, CI's seed and capture on PostgreSQL 16.14). Its four jobs wrote `cost_daily` at once, and PostgreSQL places concurrent inserts by timing: a backend that extends the table while others wait adds pages for them through the free space map, and a vacuum records free space that later inserts fill (PostgreSQL 16 source, `access/heap/hio.c` and `storage/freespace/README`). So the same rows sat on different pages on every seed: five seeds read 52,575 to 54,261 blocks warm for the XL Overview (a cold run reads a few hundred more: the catalog after a restart), one Bitmap Heap Scan over the same 115,203 rows touched 4,247 pages on one seed and 4,573 on another, and autovacuum ran on `cost_daily` three times during one seed. ANALYZE's random sample (PostgreSQL docs, ANALYZE: the statistics "will change slightly each time ANALYZE is run") was not the cause: three ANALYZE runs on one seed moved no `cost_daily` statement. CLUSTER was not used: rows with equal index keys keep no fixed order, and it would rebuild the indexes more compactly than the bill loads build them. Since 3a-2c the jobs only make the months and one connection writes all of `cost_daily` in a fixed order, and CI turns autovacuum off for `cost_daily` until the seed's VACUUM ANALYZE (storage parameter `autovacuum_enabled`, PostgreSQL docs, CREATE TABLE). Five seeds then laid `cost_daily` out identically (the same rows in the same places, compared block by block) and the XL Overview read 49,171 to 49,191 blocks warm over 15 runs: the 20 blocks are one catalog statement (`/v1/me`), and no `cost_daily` statement moved. In CI (PR #217, runs 51690832236, 51693098141 and 51693733643) it read 48,730 warm and 48,985 cold every time, t5 11,079 and 11,341 every time, while the XL cold time went from 920 to 1,935 ms; CI's PostgreSQL 16 image and settings plan a little differently from the laptop's, so each environment has its own figure. 62,000 stays for now (it was set with the founder's decisions of 24 Dec 2026). About 52,000, some 6% over CI's new figure, would still allow for ANALYZE and a PostgreSQL minor update, and would fail one more full read of an XL month (about 5,200 heap pages), which 62,000 lets through twice: proposed once a few more CI runs confirm the figure. A change that reads more (a lost index condition, a wider window, one more read of a month) fails CI on any runner.
- **The calendar is pinned, or the blocks would move with the date.** What the Overview reads grows with the day of the month: most of its statements read this month, or the same days of last month. Seeded and loaded for 31 Dec instead of 24 Dec, the same XL Overview read 14% more blocks locally (59,917 against 52,525; t5 21% more), so an unpinned ceiling would fail at every month's end. CI therefore seeds with `--today 2026-12-24` and captures the Overview with `--today 2026-12-24`, which the gate sends as `today=` with each of the Overview's cost requests (the cost routes take `today` so tests and demos can pin the month; the credits route now does too). 24 Dec 2026 is the day the founder's figure and the ceilings were measured, so CI checks the Overview they were measured on. A month's end reads more. The staging run (RB-24) measures that only when it runs in a month's last days, so RB-24 step 9 records the day of the month with the XL Overview's slowest load and asks for at least one load-3x run in a month's last 3 days before the pilot.
- **Time: reported, never failed, in CI** (engineering decision 24 Dec 2026). Cold time on a GitHub-hosted runner measures that runner's disk: each runner is "a new virtual machine (VM) hosted by GitHub", Linux ones "on virtual machines in Azure", and GitHub's docs give the CPU, memory and SSD size of a standard runner (4, 16 GB, 14 GB) but no disk speed. The gate used to fail a cold run over 3,000 ms (XL) or 1,400 ms (every other tier) after one cold retry. In run 51658275676 (PR #202, a change to one CI test file) the XL workspace's cold Overview took 4,700 ms and the retry on the same runner 3,324 ms, both over 3,000 ms, so the gate failed a pull request that changed no SQL, while the same run's blocks (56,943) and warm time (496 ms) were normal. A retry on the same machine reads the same disk. A slower cold path in the code shows elsewhere first: more blocks read, a different plan (a finding) or a slower warm run, and all of those still fail on the first run. So a cold time over its budget or ceiling is now listed in the job summary under "Cold time over its budget or ceiling" and printed as a GitHub `::warning::` workflow command, which "creates a warning message and prints the message to the log" (GitHub docs, workflow commands), and the exit code ignores it. The retry (exit code 4, the CI step's second run, `--retry` and `perf-gate-cold-retry.json`) is removed. The cold-time verdict moves to the staging run on the real database (RB-24 step 11.5), where the founder's ~2.4 s applies; the staging run does not use this gate, so the gate keeps no mode that fails on cold time.

Between 1,400 and 3,000 ms the job summary lists the XL time under "Within an accepted ceiling"; above 3,000 ms, or another tier above 1,400 ms, it is a warning. The XL warm budget (700 ms) and every tier's plan rules fail as before; the 2-second bar for the Overview stays a hard limit for every tier when warm. The earlier `--advisory xl` switch (reported, no ceiling, XL only) is gone: every tier's cold time is reported, and the XL block ceiling is what fails.

#### 4.3 The scaled dataset

CI seeds every tier once and the XL workspace (`--scale 0.02`, about 2.6 million rows, a few minutes). There the XL workspace is most of `cost_daily`, and reading the whole table would be the planner's right choice; at 3x volume it is about 5% of the table and is read by index. The gate therefore plans with `enable_seqscan = off` in CI (`--no-seqscan`): the plans are the 3x volume's plans, and a statement that cannot use an index at all still shows a Seq Scan. The full-volume local run (§6) uses the planner's defaults.

### 5. k6 scenarios and the staging runs

- **One iteration is one page view**: the page's requests in their waves (`http.batch`, 6 at once like a browser), tagged with the page, the request and its kind. `overview_ms` is the whole Overview, first request to last answer.
- **Arrival-rate executors** (open model): the rate does not drop when the system slows down, and iterations k6 could not start are counted (`dropped_iterations`, threshold 1%).
- **load-3x**: 2 minutes up to 30 page views a minute, 10 minutes at it, 1 minute down. **soak-24h**: 4 a minute for 24 hours. **spike**: 60 Overviews a minute within 10 seconds, for 3 minutes. Every scenario but the spike also opens the XL workspace's Overview twice a minute (`overview_ms{tier:xl}`: at the mix it would get a handful of views) and probes `/readyz` every 10 seconds (`probe_ms`: it checks a connection out of the API's pool, so a leak or a saturated pool shows there first).
- **Thresholds**: `overview_ms` p95 < **1,750 ms** (and for the XL workspace, and in the soak's first and last hour), cost requests p95 < 2 s and p99 < 4 s (NFR-PERF-01), other requests p95 < 500 ms (NFR-PERF-02), errors < 1%, checks > 99%, `/readyz` p99 < 1 s; the run aborts above 5% errors after a minute. `http_req_waiting{kind:setup}` min < 1 s is a sanity bound: its use is to put the runner's round trip in the summary (next point). In load-3x, the XL workspace's first Overview in setup() is held to 2,760 ms (§7.3).
- **Why 1,750 ms and not 2,000.** The 2-second bar is for a user in Lagos (150 ms a round trip to London, A9). k6 runs on a GitHub-hosted runner, and the runner that ran CI run 51588978624 reported Azure `eastus2` in its log (GitHub's page on hosted runners names no region, so a run may land elsewhere), about 70 ms from London (A12, an estimate for the US East coast to London, to be read from the run itself). The Overview has three waves, so a Lagos user waits 3 × (150 − 70) = 240 ms more than the runner does: the runner's bar is 2,000 − 240 = 1,760 ms, rounded down to 1,750 (`runner_bar_ms()` in `workload.py`, written into `workload.json` as `runnerBarMs`; a test keeps every `overview_ms` threshold on it). RB-24 step 9 checks the 70 ms against the run's own round trip and has the owner recompute the threshold if the runner was closer to London. **Staging sits behind a CDN.** Its domain is served through App Platform's "built-in CDN powered by Cloudflare" (DigitalOcean, external CDN page); "the application is located in the region where you create the app", and an IP lookup shows "the IP address of the CDN's load balancer" (DigitalOcean support, US-based IP page). So the runner's TCP connection ends at the nearest Cloudflare edge, a few ms away: `http_req_connecting` ("Time spent establishing TCP connection to the remote host", k6 metrics reference) measures that hop, not London. Read against 70 ms it would always say "closer" and push the bar to about 1,550 ms, about 200 ms too strict. The round trip is read instead from `http_req_waiting` ("time to first byte"): runner → edge → the app in London → back, plus the request's own time in the app, so a small over-estimate. RB-24 takes its **min over the setup requests** (`/readyz`, then `/v1/me` for each test user, all before any load), not the first request alone: a first request can carry one-off costs (in a local check with k6 v2.4.0 the first setup request waited 160 ms and the next four 1 to 6 ms), and DigitalOcean does not document how the edge connects to the app. The over-estimate can leave the bar up to three times that request's own time too loose (about 10 ms with `/readyz`, which checks a connection out of the pool). A Lagos user also reaches the app through a nearby Cloudflare edge, so A9's 150 ms and the runner's value are both trips to the app in London. The other option, keeping 70 ms and only recording the value, was not taken: GitHub names no region for its runners, so 70 ms is an estimate, and the check costs one line of the summary. A sub-metric appears in the summary only when a threshold names it (k6 docs, thresholds), hence the sanity bound above.
- **The soak** cannot run as one GitHub-hosted job (6-hour limit), so `load-soak.yml` runs it as legs of at most 5 hours, one after another (a matrix with `max-parallel: 1`). The verdict (`cloudoptics.perf.soak`) compares the Overview's p95 in the first hour after warm-up (first leg) with the last hour (last leg): at most 1.25 times, both under 1,750 ms; the worst `/readyz` p99 under 1 s with no failure; the API's memory from the DigitalOcean monitoring API, last hour against first hour, at most 10 points more and never at the 85% alert; no restart; dropped iterations under 1%. What could not be read is "couldn't check" and the verdict is then "incomplete", never "passed". In particular:
  - the verdict reads every leg the plan made, in order (`--legs-dir`, `--expected-legs`): a leg with no readable k6 summary makes the day "incomplete" (exit code 3), it is never skipped. It is also "incomplete" unless the staging legs' job ended `success` (`needs.staging.result`; GitHub's other values are failure, cancelled and skipped);
  - a DigitalOcean series must cover the run from its first leg's start to its last leg's end (10 minutes' slack), and every value must be a finite number (`NaN`, infinities, empty strings and other text are unreadable);
  - restarts pass only when every reading of every instance is 0. DigitalOcean's API reference shows `restart_count` as a Prometheus-style series but does not say whether a value counts restarts in that interval or since the instance started, so any value above 0 is "couldn't check" with the largest value shown, for the owner to look at in the app's Insights.
- **DigitalOcean token.** The verdict job runs in the `staging` environment and reads `DIGITALOCEAN_MONITORING_TOKEN`, a token with the `monitoring:read` scope only (DigitalOcean API scopes), never the repository's deploy token `DIGITALOCEAN_TOKEN`: an environment secret is only read by jobs that name the environment (GitHub docs, secrets). Creating it is an owner step (RB-24 step 4); without it the verdict says "incomplete".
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
4. **What is left for the XL workspace is reading rows.** Every scan now uses the workspace-and-date index, with nothing filtered late and nothing on disk. One Overview still reads about a million rows: this month three times (totals, breakdown, changes), last month twice (its total, the monthly charges), the last 30 days twice (daily, credits) and the last 7 days. The next step, if the XL workspace had to meet the cold budget, would be a daily total per workspace, service, region, usage type and charge type written at bill load (a summary table: 290 rows a day for the seeded XL workspace instead of 4,800; the accounts filter and the monthly charges would still read `cost_daily`). It changes the ingestion write path; the founder decided not to build it now and accepted the XL workspace's cold first load instead (§7.3).

#### 6.3 In CI (Linux runner, `--scale 0.02`, sequential scans off)

The same Overview SQL on a GitHub-hosted runner (PostgreSQL 16 in Docker, `work_mem` 4 MB), six workspaces (the five tiers and the XL workspace, 2,615,844 cost rows in all, seeded in 27 to 39 s):

| Run | XL warm | t5 warm | XL cold | t5 cold |
|---|---|---|---|---|
| 51574622414 (fixes 1 to 3) | 828 ms (fails) | 577 ms | not run | not run |
| 51577949014 (and JIT off) | **418 ms** | **100 ms** | 2,055 ms | 446 ms |
| 51585908833 (same SQL, cold judged alone) | **306 ms** | **72 ms** | **1,057 ms** | **277 ms** |
| 51588978624 (a docs-only commit, same SQL) | **441 ms** | **104 ms** | **2,404 ms** (fails 1,400) | **547 ms** |
| 51626190518 (fix round 1: same Overview SQL, generic replay added) | **512 ms** | **124 ms** | **2,748 ms** (within the 3,000 ms ceiling) | **1,122 ms** |
| 51628172127 (fix round 1 on the rebased branch, same Overview SQL) | **433 ms** | **98 ms** | **2,333 ms** (summary 2,030 ms; within the ceiling) | **612 ms** |
| 51648779490 (PR #201's last head, same Overview SQL) | **449 ms** | **109 ms** | **1,809 ms** | **466 ms** |
| 51655436213 (`main` after #201 merged) | **540 ms** | **121 ms** | **2,312 ms** | **544 ms** |
| 51656403092 (`main`, a later merge) | **526 ms** | **116 ms** | **2,036 ms** | **466 ms** |
| 51658001804 (this follow-up's first commit, docs) | **372 ms** | **84 ms** | **1,852 ms** | **467 ms** |
| 51658275676 (PR #202, a CI test file only) | **496 ms** | **110 ms** | **4,700 ms**, retry on the same runner **3,324 ms** (failed the 3,000 ms ceiling twice) | **1,137 ms**, retry **618 ms** |
| 51658677246 (another pull request) | **523 ms** | **116 ms** | **2,221 ms** | **521 ms** |
| 51659023455 (another pull request) | **323 ms** | **73 ms** | **1,019 ms** | **266 ms** |

Blocks read by the XL workspace's cold Overview in the same runs (shared hit plus read, every statement): 56,062 (51577949014), 54,114 (51585908833), 55,271 (51588978624), 54,976 (51626190518), 53,620 (51628172127), 52,642 (51648779490), 53,266 (51655436213), 53,276 (51656403092), 54,475 (51658001804), 56,943 (51658275676, the same on its retry), 53,116 (51658677246) and 53,671 (51659023455). Time moved by a factor of 4.6, blocks by about 8%: that is why blocks are the guard that fails, with 62,000 about 9% over the most measured, and time is reported (§4.2).

**The XL workspace's cold time ranged from 1,057 to 2,748 ms** over the first five cold runs (1,019 to 4,700 ms over all twelve); its summary request alone took 2,095 ms of database time in run 51588978624 and 2,416 ms in run 51626190518. The SQL and the seeded rows were the same each time (the seed is deterministic, §3; until 3a-2c their places on disk were not, which moved the blocks by about 8%, §4.2); only the runner changed. The cold time is almost all the first reads of this month and last month from disk (point 6 below), so it moves with the runner's disk: a GitHub-hosted runner is a new virtual machine for each job, and GitHub's docs give no disk speed for it. Warm times moved far less (306 to 512 ms for XL), because they read from memory. A run with the `--advisory xl` switch passed while XL cold was at 2,404 ms, which is why the switch is replaced by a ceiling (§4.2, §7.3). The t5 workspace, the largest tier in the PRD's range, stayed within 1,400 ms cold in every run (266 to 1,137 ms). Run 51626190518, the first under the ceiling, measured XL cold at 2,748 ms: above the accepted ~2.4 s on that runner and inside the 3,000 ms ceiling, 252 ms from failing; run 51628172127 measured 2,333 ms. A margin that thin would flake, so a cold run over time was then run once more before it failed, and the blocks read, which move far less, became the guard that fails at once. Run 51658275676 showed the retry does not help: 4,700 ms cold, then 3,324 ms on the same runner after another restart and cache drop, with the most blocks of any run (56,943, still 8% under the ceiling) and a normal warm time (496 ms). The retry runs on the same machine and reads the same disk, so cold time is now reported, not failed (§4.2).

5. **JIT compiling took most of CI's time.** PostgreSQL compiles a statement with JIT when its estimated cost passes `jit_above_cost`, and inlines and optimises it above two higher thresholds (PostgreSQL docs, "When to JIT?": "For short queries the added overhead of performing JIT compilation will often be higher than the time it can save"). On the runner the connections list (one block read) took 61 ms and the monthly charges 270 ms, most of it compiling (4 and 41 functions); with JIT off they take 0.06 ms and 73 ms (XL workspace, runs 51574622414 and 51577949014). Sequential scans off makes every estimate huge, so in CI it hit nearly every statement. Without that, at 3x volume (the local run in §6.2), 8 of the XL workspace's Overview statements are estimated above 100,000, the default `jit_above_cost`, and 5 above 500,000, where inlining and optimising start; the largest is the monthly charges at 1,290,113. The app's connections now open with JIT off (`-c jit=off`; `CLOUDOPTICS_DB_JIT=true` turns it back on), and the gate replays with the same setting. DigitalOcean's managed PostgreSQL has a `jit` switch in its advanced configuration; whether it is on for the staging cluster couldn't be checked from here, and the app's setting holds either way.

   **That setting needs a direct connection.** `-c jit=off` travels in libpq's `options` startup parameter (PostgreSQL docs 34.1.2). The app connects to the database directly today: `infra/digitalocean/provision.py` builds both URLs from the cluster's own host and port, not a connection pool's (a test checks this and the parameter together). DigitalOcean's connection pooler is PgBouncer (DigitalOcean, connection pools), and PgBouncer raises an error for a startup parameter it does not track, including one inside `options`, unless it is named in `track_extra_parameters` or `ignore_startup_parameters` (pgbouncer.org, configuration; ignoring it would also drop the setting without a word). DigitalOcean's pool page lists a pool's name, database, user, mode and size and no way to change PgBouncer's configuration. Other ways were weighed and not taken in this change: a migration's `ALTER ROLE cloudoptics_app SET jit = off` needs a superuser or a role with CREATEROLE and ADMIN OPTION on that role, and `ALTER DATABASE … SET` needs the database's owner (PostgreSQL 16 docs); DigitalOcean gives no superuser, its docs do not say that `doadmin` holds either right over a role or database made through its API, and the migration tests run as a plain owner without them. So **the pooler remedy (§7.2) needs a JIT change first**, one of: the app role sets its own default once (PostgreSQL: "Ordinary roles can only set defaults for themselves", taking effect "whenever the role subsequently starts a new session"; an owner step as `cloudoptics_app`: `ALTER ROLE CURRENT_USER SET jit = off`), or `jit: false` in the cluster's advanced configuration through DigitalOcean's API (every role). Then set `CLOUDOPTICS_DB_JIT=true` so the app stops sending the parameter, and only then move the API's URL to the pool. 3a-CONN chooses between them.
6. **Cold is reading from disk.** After the restart, the first two statements that read costs read this month and last month of the XL workspace from disk (11,742 blocks, about 92 MB, 1,688 ms); everything after them was in memory. The runner's disk is not staging's: the owner's staging run measures the real first loads (k6 `overview_ms`, RB-24). DigitalOcean's default `work_mem` for a 1 GB cluster is about 1.8 MB (1 MB plus 0.075% of RAM, DigitalOcean API reference), below the 4 MB used here. The largest sort measured (XL, t5 and t1) used 30 kB; the largest hash, the monthly charges' grouping for the XL workspace, peaked at 1,745 kB, and a hash may use `work_mem` times `hash_mem_multiplier` (2.0 by default), so about 3.6 MB there. Both stay in memory; the gate's "on disk" rule would show it if a future change did not.

#### 6.4 k6 smoke, locally

One minute at the 3x rate against the full 3x dataset, with the API, PostgreSQL and k6 on the same loaded laptop: 41 page views, 2,158 requests, **0 errors**, 222 of 222 checks, `/readyz` p99 184 ms, no dropped iterations, Overview p95 7.7 s (XL 11.9 s). The Overview and request-time thresholds failed and k6 exited 99, as it should on that machine: the script, dev sign-in for 964 users, the thresholds and the exit code work. Real numbers come from the runner target of `load-soak.yml` and from staging (RB-24).

### 7. Capacity findings (for the owner)

#### 7.1 Staging data size (decided 24 Dec 2026: `--scale 0.33`, no disk resize)

**Founder decision 24 Dec 2026: staging runs at `--scale 0.33`, with no disk resize.** The full 3x dataset is 12.9 GB of `cost_daily`; staging's database has 10 GiB of disk and 1 GiB of memory. RB-24 seeds **`--scale 0.33`**: 81 workspaces (16 per tier and the XL one), about 13.9 million rows, about 4.7 GB at 341 bytes a row.

**Why that is a valid proxy for 3x.** The Overview reads one workspace through its `(tenant_id, usage_date)` index (the gate fails any plan that does not, §4.1), so what a request reads depends on the workspace, not on the table. Every seeded workspace is full size, the XL one included. The table's size changes how much of it fits in memory: with 1 GiB of RAM even expected volume (about 4.2 GB) cannot be cached, so the 0.33 run is already in the same "does not fit in memory" regime as 3x, where a first read comes from disk. The full-3x numbers come from the local run (§6.2).

**Disk safety (RB-24 steps 2, 7 and 11).** Before seeding, the owner works out the projected peak: the disk used now, plus the seed (`--dry-run` prints it), plus the WAL the bulk load writes (`max_wal_size`, 1 GB by default, is "a soft limit; WAL size can exceed `max_wal_size` under special circumstances, such as heavy load", PostgreSQL 16 docs), and stops if it would pass **70%** of the disk. DigitalOcean's limits and resize pages (read 24 Dec 2026) say nothing about what happens when a managed database's disk fills, so the run never goes near it. Owner step: turn on DigitalOcean's storage autoscaling for the cluster (resize page: a threshold of 15 to 95% of disk, 80% when not given; increments of 10 to 500 GiB; "It runs without downtime"). After `--purge`, run `VACUUM (FULL, ANALYZE)` on `cost_daily` and the other seeded tables in the same window: plain VACUUM "will not return the space to the operating system" and VACUUM FULL "requires an `ACCESS EXCLUSIVE` lock on the table it is working on" and "extra disk space for the new copy of the table" (PostgreSQL 16 docs, routine vacuuming; after the purge that copy is the real data only, a small fraction). Staging users are told of the window beforehand.

**Production.** Expected volume is about 12.2 million rows, about 4.2 GB of `cost_daily` (§2.2). A 10 GiB disk holds up to roughly 1.6 times expected with headroom. Before the pilot grows: turn on storage autoscaling and a 70% disk alert, and cap `cost_daily` retention at 13 months plus a buffer (the retention work in #200).

#### 7.2 Connections (decided 24 Dec 2026: the changes go to 3a-CONN, PR #203, ADR-029)

**Founder decision 24 Dec 2026: the connection changes below are 3a-CONN, PR #203 (ADR-029), not this PR.** The figures are measured from the code on main.

DigitalOcean allows **22** connections on a 1 GiB cluster (25 per GiB less 3 reserved for maintenance; limits and connection-pool pages). The code on main can ask for more:

| Who | Connections at most | From |
|---|---|---|
| API | 19 | SQLAlchemy's defaults, a pool of 5 plus 10 overflow (`platform/db.py`), and the side pool's 2 plus 2 |
| API, each job it queues | 4 more, for a moment | `defer_once` opens Procrastinate's whole pool for the call when the app is not open (`platform/jobs.py`); psycopg_pool's `min_size` is 4 by default and `open(wait=True)` waits for all of them |
| Worker | 5 for Procrastinate, plus up to 19 for its jobs | its pool of 4 and a separate connection for LISTEN; the jobs use the same engines as the API |
| Pre-deploy migration | 1 | `alembic upgrade` |

At the 3x rate (2.9 requests a second) the API rarely needs more than a few at once, but a spike can ask for more than are left: requests then fail with connection errors and `/readyz` fails too, which is why k6 probes it. **For the test window (RB-24)** the owner records the peak of `SELECT count(*) FROM pg_stat_activity WHERE datname = current_database()` once a minute during each staging leg and cancels the run if it reaches **20**, leaving two of the 22 for an owner's console and a spare (the check's own connection is in the count).

**The pooler remedy, corrected.** DigitalOcean's pooler is PgBouncer in transaction mode by default (DigitalOcean, connection pools). In transaction mode PgBouncer never supports `LISTEN` or `SET`/`RESET`, and protocol-level prepared plans need `max_prepared_statements` set above zero (pgbouncer.org, features). So the worker keeps a direct connection for Procrastinate's LISTEN/NOTIFY; the pool could front only the API, with psycopg's `prepare_threshold` set to `None` and JIT handled first as §6.3 says (the `-c jit=off` startup parameter would be refused).

**3a-CONN** (PR #203, ADR-029): explicit pool sizes as settings, a test that adds up the connections the API, the worker and a deploy can open and keeps it under the cluster's limit, and opening the API's Procrastinate app once at startup instead of a pool per queued job. Both PRs touch `platform/db.py`: #203 moves engine creation into an `_engine()` helper, and this PR's engines pass `connect_args=_connect_args()` (JIT off, §6.3). Whichever merges second adds that argument inside `_engine()`; the JIT test (`test_3a_2_app_connections_run_without_jit`) fails until it does.

#### 7.3 The XL workspace, cold (decided)

**Founder decision 24 Dec 2026: XL cold first load up to ~2.4 s accepted.** Warm, the XL workspace's Overview SQL takes 306 to 512 ms in CI (budget 700 ms); right after a database restart it took **1,019 to 4,700 ms** on different runners (budget 1,400 ms; eight of the twelve cold runs were above 2,000 ms and three above the accepted ~2.4 s, §6.3), most of it reading its two months from disk (§6.3). Every tier in the PRD's range (t1 to t5) is within both budgets. The XL workspace is a customer three times the largest expected one, seen once after a restart or when its data has left memory. No daily summary table is built (§6.2, 4).

**Where the cold first load is judged: staging (RB-24 steps 7, 9 and 11.5).** CI only reports cold time (§4.2). On staging nothing used to make the XL workspace's first Overview cold, and `overview_ms{tier:xl}` under load is end to end, with queueing behind other requests, for an Overview that is warm after its first iteration. Two changes close that gap. First, the seeder writes the XL workspace before every other workspace, so about 4 GB written after it most likely push its data out of the 1 GB database's memory. DigitalOcean documents no restart action for a managed database cluster, so a cold cache cannot be forced. Second, k6's setup() loads the XL Overview twice once the test users are signed in and before any load: `xl_setup_overview_ms{view:first}` is the first read since the seed, and `{view:second}` the same Overview warm. load-3x holds the first view to 2,760 ms: the accepted 2,400 ms of database time plus, for each of the three waves, the runner's round trip (70 ms, A12) and the app's work (50 ms) (`xl_first_bar_ms()` in `workload.py`, `xlFirstBarMs` in `workload.json`). Being end to end, the first view can only overstate the database's share. If it is less than 1.5 times the second, the data was still in memory, and the run records "not cold" rather than a cold time. `overview_ms{tier:xl}`'s max under load stays in the summary as a conservative upper bound for an XL Overview under load, not as the cold time. The gate fails CI if the XL workspace's cold Overview reads more than **62,000 blocks**, and reports its cold database time with a warning above **3,000 ms** without failing (a runner's disk, §4.2), so a slow runner alone does not fail a pull request and a plan that reads more does. The accepted ~2.4 s is checked on staging (RB-24 step 11.5). The warm bar and every other tier stay at 2 seconds.

#### 7.4 One API instance

The API is one instance of 1 vCPU and 1 GB. The load-3x rate is 171 requests a minute; the CPU alert is at 80% for 10 minutes. The staging run measures the headroom; if the Overview's p95 passes its threshold there (1,750 ms from the runner, §5) while the SQL is within budget, the next step is a second instance.

## Consequences

- Every pull request now proves the Overview's SQL still uses the workspace's index with the dates in it and fits the budget at 13 months; a slow query fails CI with the statement, its plan and its time in the job summary and the `perf-gate` artifact.
- The 2-second bar is now a number the gate checks (1,400 ms of database time, half of it on a warm CI run; a cold run's time is reported, and the XL workspace's cold Overview fails above 62,000 blocks read) and a threshold k6 checks from the runner (1,750 ms); the factor between CI and staging (A10) and the runner's round trip (A12) are assumptions until the owner's staging run measures them.
- The app's database connections run without JIT compilation (`db_jit`, default off). A long analytical statement that JIT would have sped up runs without it; none of the app's statements measured here is one. The setting is a startup parameter, so the app must connect directly (as it does) until §6.3's JIT change is made; a test ties the two together.
- Migration 0080 runs one ANALYZE of `cost_daily` at deploy: it reads a random sample of a large table and "requires only a read lock on the target table, so it can run in parallel with other activity on the table" (PostgreSQL docs, ANALYZE). The statistics object is refreshed by autovacuum's ANALYZE from then on.
- The CI job adds about 5 to 8 minutes of runner time to each pull request (free on a public repository).
- The staging runs are owner actions (RB-24). 3a-2 stays "partial" in the PRD trace until both hold: the staging run passes (load, spike and the soak's verdict), and the XL workspace's cold first load stays within the accepted figure (§7.3). What "3x" means for staging is decided (§7.1).
- CI's performance gate runs on a fixed calendar (24 Dec 2026, §4.2). It proves the Overview's plans and reads stay the same on that day's data; a month's end reads about 14% more and is measured on staging by a load-3x run in a month's last 3 days (RB-24 step 9).
- A soak verdict is never "passed" on less than every leg and every DigitalOcean reading over the whole run (§5); missing evidence makes it "incomplete".

## Alternatives considered

- **Seeding through the bill loader (synthetic CUR files read by the real parser).** Truer to ingestion but far slower: 37.8 million rows would take hours of Parquet writing and parsing. The seeder writes the loader's tables and columns directly, and a test keeps the column lists equal.
- **Timing only (no plan-shape rules).** A query that lost its index can stay under budget on a small dataset; the shape rules catch it at any size.
- **Searching EXPLAIN's text for index names.** A plan can name the index while filtering the workspace or dates after the scan; the gate reads the Index Cond itself.
- **A self-hosted runner or a droplet for the 24-hour soak.** One job could run 24 hours (self-hosted jobs may run 5 days), but it costs money and needs looking after; legs on GitHub-hosted runners are free and the gaps (about a minute every 5 hours) do not hide a leak.
- **Keeping a time limit on the cold run in CI: a retry, a higher ceiling, or re-running the job on a new runner.** The retry ran on the same runner and failed (run 51658275676). A ceiling high enough for 4,700 ms would let a doubling of a fast runner's time through and still not bound the next slow disk. A new runner costs another 5 to 8 minutes and still measures a disk GitHub does not specify. Blocks, plans and warm time catch a slower cold path on any runner; the cold time itself is judged on staging's real disk.
- **The full 3x dataset on staging.** It does not fit (§7); the owner seeds about expected volume there plus the XL workspace, and the full-volume numbers come from the local run (§6).

## Where the documents disagree

- docs/11f §1.5 gives "3× expected peak (e.g., 200 tenants, 50 concurrent users)". That example predates PRD v2; the model gives 240 workspaces at 3x and 30 page views in the busiest minute. 11f now points here.
- docs/06 NFR-SCA-01 sizes for 200 tenants, 1,000 AWS accounts and 500 million rows over 13 months, and NFR-PERF-01 for tenants up to $250,000 a month. PRD v2's customer is $500 to $50,000 a month; 3x of that is 37.8 million rows (§2.2, with the XL workspace). The older figures are a long-term scale target, not stage 3a's.
- docs/11f §1.5 says "24h staging run"; a GitHub-hosted job stops at 6 hours, hence the legs (§5).
- The WorkOS sessions page does not state a default access-token lifetime, so the k6 script refreshes from the token's own `exp`.
- DigitalOcean's docs give no superuser and do not say whether `doadmin` holds CREATEROLE with ADMIN OPTION over a user made through its API, or owns a database made through it (managed PostgreSQL limits, user privileges and users-and-databases pages); PostgreSQL needs one or the other for `ALTER ROLE … SET` and `ALTER DATABASE … SET`. Hence the startup parameter and the JIT change before any pooler (§6.3).
- DigitalOcean's API reference documents `restart_count` and `memory_percentage` as Prometheus-style series but not what a restart value counts (per interval or since start); the verdict treats any value above 0 as "couldn't check" (§5).
- GitHub's hosted-runner docs name no region; the 70 ms round trip (A12) comes from one run's log, so RB-24 reads it from each staging run.
- GitHub's hosted-runner docs give a standard Linux runner's CPU, memory and SSD size, but no disk speed, and say a standard runner is a new virtual machine (only single-CPU runners are "hosted in a container on a shared VM"); they do not say whether that VM shares its host or disk. The cold-time spread (§6.3) is what CI measured, not a documented figure.
- k6's metrics reference describes `http_req_connecting` as "Time spent establishing TCP connection to the remote host" and `http_req_waiting` as "time to first byte"; behind App Platform's CDN the remote host is a Cloudflare edge, not the app. DigitalOcean's pages say the app runs in its region and its IP is the CDN's, but not how or from where the edge connects to the app, so RB-24 reads the min over several unloaded requests, not the first one. Checked locally with k6 v2.4.0 (24 Dec 2026): `http_req_waiting{kind:setup}` with a `min` threshold appears in the summary, and its first request waited 160 ms against 1 to 6 ms for the next four. An earlier version of this ADR read `http_req_connecting{kind:setup}`, which on staging measures the edge (review of PR #201).
- DigitalOcean's limits and resize pages do not say what happens when a managed database's disk fills; the runbook stops at 70% (§7.1).

## Sources (read 24 Dec 2026)

- k6, scenarios: https://grafana.com/docs/k6/latest/using-k6/scenarios/
- k6, ramping-arrival-rate: https://grafana.com/docs/k6/latest/using-k6/scenarios/executors/ramping-arrival-rate/
- k6, constant-arrival-rate: https://grafana.com/docs/k6/latest/using-k6/scenarios/executors/constant-arrival-rate/
- k6, dropped iterations: https://grafana.com/docs/k6/latest/using-k6/scenarios/concepts/dropped-iterations/
- k6, thresholds (sub-metrics by tag, `max`): https://grafana.com/docs/k6/latest/using-k6/thresholds/
- k6, built-in metrics (`http_req_connecting`, `http_req_waiting`): https://grafana.com/docs/k6/latest/using-k6/metrics/reference/
- DigitalOcean App Platform, Use an External CDN in Front of an App Platform App ("a built-in CDN powered by Cloudflare"): https://docs.digitalocean.com/products/app-platform/how-to/configure-external-cdn/
- DigitalOcean support, Why does my app have a US-based IP address when I created it in a different region?: https://docs.digitalocean.com/support/why-does-my-app-have-a-us-based-ip-address-when-i-created-it-in-a-different-region/
- GitHub, GitHub-hosted runners ("each GitHub-hosted runner is a new virtual machine (VM) hosted by GitHub"; Linux runners "on virtual machines in Azure"): https://docs.github.com/en/actions/concepts/runners/github-hosted-runners
- GitHub, GitHub-hosted runners reference (standard runner: 4 CPUs, 16 GB memory, 14 GB SSD): https://docs.github.com/en/actions/reference/runners/github-hosted-runners
- GitHub, Workflow commands for GitHub Actions (`::warning::`): https://docs.github.com/en/actions/reference/workflows-and-actions/workflow-commands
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
- PostgreSQL 16, ALTER ROLE and ALTER DATABASE (who may set a role's or database's defaults): https://www.postgresql.org/docs/16/sql-alterrole.html and https://www.postgresql.org/docs/16/sql-alterdatabase.html
- PostgreSQL 16, libpq connection parameters (`host`, `hostaddr`, `options`, `service`) and environment variables (PGHOST, PGHOSTADDR, PGSERVICE): https://www.postgresql.org/docs/16/libpq-connect.html and https://www.postgresql.org/docs/16/libpq-envars.html
- PostgreSQL 16, `plan_cache_mode`: https://www.postgresql.org/docs/16/runtime-config-query.html; PREPARE: https://www.postgresql.org/docs/16/sql-prepare.html; Using EXPLAIN (parallel workers): https://www.postgresql.org/docs/16/using-explain.html
- PostgreSQL 16, routine vacuuming (VACUUM and VACUUM FULL, disk space): https://www.postgresql.org/docs/16/routine-vacuuming.html
- PostgreSQL 16, WAL configuration (`max_wal_size`): https://www.postgresql.org/docs/16/runtime-config-wal.html
- PgBouncer, features (transaction pooling) and configuration (`track_extra_parameters`, `ignore_startup_parameters`): https://www.pgbouncer.org/features.html and https://www.pgbouncer.org/config.html
- DigitalOcean Managed PostgreSQL, connection pools: https://docs.digitalocean.com/products/databases/postgresql/how-to/manage-connection-pools/
- DigitalOcean Managed PostgreSQL, resize and storage autoscaling: https://docs.digitalocean.com/products/databases/postgresql/how-to/resize/
- DigitalOcean Managed PostgreSQL, user privileges and users and databases: https://docs.digitalocean.com/products/databases/postgresql/how-to/modify-user-privileges/ and https://docs.digitalocean.com/products/databases/postgresql/how-to/manage-users-and-databases/
- DigitalOcean API, restart count metrics: https://docs.digitalocean.com/reference/pydo/reference/monitoring/get_app_restart_count_metrics/
- DigitalOcean API, token scopes (`monitoring:read`): https://docs.digitalocean.com/reference/api/scopes/
- GitHub Actions, contexts (`needs.<job_id>.result`): https://docs.github.com/en/actions/reference/workflows-and-actions/contexts
- GitHub Actions, secrets (environment secrets and their precedence): https://docs.github.com/en/actions/reference/security/secrets and https://docs.github.com/en/actions/how-tos/write-workflows/choose-what-workflows-do/use-secrets
- GitHub-hosted runners: https://docs.github.com/en/actions/concepts/runners/github-hosted-runners
- psycopg 3, `conninfo_to_dict`, `ConnectionInfo.host`/`hostaddr`, prepared statements (`prepare_threshold`): https://www.psycopg.org/psycopg3/docs/api/conninfo.html, https://www.psycopg.org/psycopg3/docs/api/objects.html, https://www.psycopg.org/psycopg3/docs/advanced/prepare.html
- psycopg_pool, `min_size` and `open(wait=True)`: https://www.psycopg.org/psycopg3/docs/api/pool.html
- Python 3.13, `os.cpu_count`: https://docs.python.org/3.13/library/os.html#os.cpu_count
