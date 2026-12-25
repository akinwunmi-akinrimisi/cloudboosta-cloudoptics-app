# 11f — Quality, Testing & Release Strategy

**Product:** Cloudoptics by Cloudboosta · **Phase:** 11 · **Date:** 22 October 2026
**Inputs:** `06_…` (NFRs, release criteria §8), `10_…` (CI/CD, environments), `11a_…`–`11e_…`
**Status:** Draft for engineering review

---

## 1. Testing Strategy

### 1.1 Test pyramid & ownership

| Level | Share of tests | Owner | Runs |
|---|---|---|---|
| Unit | ~70% | Engineers (author) | Every commit (CI) |
| Integration (DB, queue, storage, AWS mocks, API) | ~20% | Engineers + SDET | Every PR |
| Contract (OpenAPI, AWS response recordings) | small | Engineers | Every PR |
| End-to-end (critical journeys) | ~5–10% | SDET | PR (smoke subset) + merge to main (full) + nightly |
| Performance/load | targeted | SDET + Tech Lead | Nightly (small) + before each increment (full) |
| Security | continuous + periodic | DevOps + Tech Lead | Every PR (SAST/SCA/secrets/IaC) + periodic audits/pen test |
| Accessibility | continuous + manual | Frontend + Designer | Every PR (axe) + manual each increment |

### 1.2 Unit testing

| Area | Framework | Coverage expectation | Focus |
|---|---|---|---|
| Backend (Python) | **pytest**, `pytest-asyncio`, **Hypothesis** (property-based), `freezegun`/`time-machine` | **≥ 80% line coverage overall; ≥ 90% for `analysis`, `recommendations`, `ingestion` mapping, `fx` and RBAC policy modules** (diff coverage ≥ 80% enforced per PR) | Engine rules and edge cases; scoring maths; FX conversion and decomposition; state-machine transitions; permission checks; money rounding |
| Frontend (TS) | **Vitest** + Testing Library | ≥ 70% for `features/` and `components/` (MoneyValue, formatting at 100%) | Currency formatting (NGN/KES/ZAR/EGP/GHS), toggles, filter-state logic, error mapping |

**Engine testing approach:**
- **Golden datasets:** versioned fixture sets (inventory + metrics + prices) with expected recommendations per engine version. Any change to the outputs must be reviewed and approved.
- **Property tests:** e.g., savings ≥ 0; risk score within 0–100; dedupe never double-counts; a recommendation never targets a resource tagged `cloudoptics:ignore`.

### 1.3 Integration testing

| Target | Approach |
|---|---|
| **Database** | Testcontainers PostgreSQL 16 with migrations applied; **RLS tests**: every tenant table queried under another tenant's context returns 0 rows; migration lint (tables with `tenant_id` must have RLS policies) |
| **Job queue** | Procrastinate against the test DB: chaining, locks, retries, DLQ, idempotent re-runs |
| **Object storage** | MinIO container (S3 API) for raw/norm paths; DuckDB `httpfs` against MinIO |
| **AWS connectors** | **moto** (and LocalStack where moto lacks coverage) for S3, STS, EC2, RDS, ELB, CloudWatch, Organizations; **recorded responses** (botocore stubber/VCR) for Cost Explorer, Cost Optimization Hub, Compute Optimizer, Savings Plans; error-path tests (AccessDenied, throttling, opt-in required) |
| **Real AWS (scheduled)** | Nightly job against Cloudoptics **test AWS accounts** (incl. `af-south-1` and a Lagos Local Zone resource where feasible): connect, ingest real CUR, scan inventory, run engines; compare with expected ranges |
| **Ingestion** | Golden-file tests: synthetic and anonymised real CUR → FOCUS Parquet → `cost_daily` totals that match expected sums (to the cent); restatement scenario; credits/SP amortisation; Local Zones |
| **API** | FastAPI TestClient/httpx with a real DB: auth, RBAC matrix (generated from OpenAPI `x-required-role`), problem+json errors, pagination, ETags, rate limits |
| **Notifications** | Slack/Postmark mocked at HTTP level; templates rendered with malicious metadata (escaping tests) |
| **FX** | Provider adapters with recorded responses; fallback and carry-forward behaviour |

### 1.4 End-to-end testing (critical user journeys)

**Framework:** Playwright (TypeScript) against staging (and preview environments for the smoke subset), using seeded tenants and test AWS accounts.

| E2E journey | Phase 7 ref | Key assertions |
|---|---|---|
| Sign up → create workspace → choose currency → connect AWS (test account) → validation passes | J1 | Connection Healthy; first insights within the test SLA |
| Overview → "What changed" → Explorer drill-down → export CSV | J2 | Totals match the fixture; CSV contents and formula guard |
| Recommendation list → detail → assign → mark done → (simulated change) → verified | J3 | Status transitions; Slack DM mocked; verified savings shown |
| Create local-currency budget → simulate overspend data → alert delivered | J4 | Alert once per threshold; correct amounts in both currencies |
| Admin: invite user (Viewer) → Viewer cannot change settings → remove user → access revoked | J5 | RBAC enforced in UI and API |
| Monthly report generation → PDF content | J6 | PDF renders; both currencies; FX basis disclosed |
| Currency toggle USD / Local / Both across pages | — | Consistent values and formatting |

Run on Chromium + WebKit (desktop) and a mobile viewport (Pixel/Android emulation) with network throttling for the Overview.

### 1.5 Performance & load testing

| Test | Tool | Target (from NFRs) |
|---|---|---|
| API load (cost summary, explorer queries, recommendations list) | **k6** | p95 ≤ 2s for cost queries, p95 ≤ 500 ms for other endpoints at 3× expected peak (e.g., 200 tenants, 50 concurrent users) |
| Ingestion throughput | Python harness with synthetic CUR (5M, 20M, 50M rows/month) | 5M rows ≤ 30 min (NFR-PERF-04); memory under limits; no OOM |
| Analysis runtime | Synthetic inventories (1k, 5k, 20k resources) | ≤ 15 min at 5k resources (NFR-PERF-05) |
| Queue/backpressure | Burst of 1,000 tenants' scheduled jobs | Fair scheduling; no tenant starved > 1h; KEDA scaling behaviour |
| Frontend performance | **Lighthouse CI** with throttled "Fast 3G" | Overview LCP ≤ 4s; JS budget ≤ 300 KB gz |
| Soak | 24h staging run | No memory leaks; stable latency |

**As built for PRD v2 stage 3a (ADR-028, 24 Dec 2026).** "Expected peak" now comes from a written workload model (`cloudoptics.perf.workload`, ADR-028 §2): 80 workspaces at expected volume and 240 at 3x, 10 page views in the busiest minute (30 at 3x), each page sending its requests in the web app's waves. The example above (200 tenants, 50 concurrent users) predates PRD v2 and is not what the tests use. The load test (`apps/e2e/load/scenarios.js`: `load-3x`, `soak-24h`, `spike`) runs on demand from the `load-soak` workflow; against staging it is an owner action (docs/11g RB-24). Every pull request runs the performance gate (`perf-gate` in ci.yml): the Overview's own SQL at 13 months on a seeded dataset, with the plans and the database time held to a budget derived from the PRD v2 §8 bar.

### 1.6 Security testing

| Activity | Tooling / approach | When |
|---|---|---|
| SAST | Semgrep (Python, TS rulesets + custom rules: missing RBAC dependency, raw SQL without tenant context) | Every PR (blocking on High) |
| SCA | Dependabot/Renovate + `pip-audit` + `npm audit` | Every PR + daily |
| Secrets | Gitleaks + GitHub push protection | Pre-commit + every PR |
| IaC & containers | Trivy (Terraform, K8s manifests, images), Kyverno policy tests | Every PR + nightly image rescans |
| DAST | OWASP ZAP baseline against staging (authenticated) | Nightly; full scan before each increment |
| Tenant-isolation suite | Automated cross-tenant API + DB tests: `test_rls_lint.py`, `test_cross_tenant.py`, `test_route_membership.py`, `test_isolation_and_audit.py` (docs/09 §2.3) | Every PR |
| Security code audit | **Cloudflare `security-audit` skill**, full audit mode, multiple runs; findings triaged into the backlog | Before alpha (S3), before beta (S6), before v1, then quarterly |
| Penetration test | External firm (web app, API, tenancy, AWS access path) | Before v1 paid launch (S11) |
| Threat model review | Update Phase 10 threat model | Each increment + new integrations |

### 1.7 Backend tests in CI: shards and combined coverage

**As built 25 Dec 2026 (CI-SPEED).** One job used to run lint, types, the whole suite with coverage and judge (d), one after another: 22 minutes on main at 98328dd against a 25-minute limit, and PR #222 was cancelled at the limit with all 3,990 tests passed. The backend's checks now run side by side in `.github/workflows/ci.yml`:

| Job | What it runs |
|---|---|
| Backend lint, types and audits | `ruff check`, `ruff format --check`, `mypy`, `cfn-lint`, `pip-audit`, once |
| Backend tests (1) to (4) | The suite without judge (d) and without the timing tests, split four ways by the durations recorded in `.test_durations` (pytest-split, `least_duration`) |
| Backend tests (timing) | Only the tests marked `timing`, on a runner of their own |
| Backend judge (d) | `test_judge_d.py` with 10,000 examples per property (no database) |
| **Backend (lint, types, tests)** | Runs after all of the above whatever they did, and fails unless each one passed. Then it combines the five shards' coverage data (`coverage combine`, paths mapped by `[tool.coverage.paths]` in `pyproject.toml`), fails if any shard's data is missing, unreadable or holds no executed line, and prints the same report as before with the same 80% gate (`coverage report --fail-under=80`) |

On PR #230's CI (main f0dbcffd underneath) the whole workflow took 6m32s and 6m30s from start to finish in two runs (51796842067, 51799481467), against 19m27s for the single Backend job on main at the same commit. Each numbered shard's tests ran in 3m24s to 5m39s and the timing shard's in 1m26s and 1m03s; the combined coverage was 91.04% against the single job's 91.03% (3 to 4 statements apart). The last job keeps the name that README.md's branch-protection setup requires (`main` has no protection rule yet). Each shard has its own runner and its own PostgreSQL, runs its tests one at a time (no in-process parallelism), and uploads only its coverage data file (artifact `backend-coverage-<shard>`, kept 7 days). `apps/api/tests/test_ci_backend_shards.py` holds the workflow to all of this; change the matrix, `SPLITS` and `SHARDS` together (the test checks that they agree).

**Same shard every time.** For a given `.test_durations` the split is the same on every run. A test with no recorded duration counts as the average and still runs, in exactly one shard, so new tests need no refresh first.

**Timing tests.** A test that asserts a wall-clock bound (an elapsed time under a limit, or a short wait that must not run out) carries `@pytest.mark.timing` (on the test, on its class, or in the module's `pytestmark`) and runs in the timing shard, away from the heavy tests. The guard test (`test_every_test_that_times_itself_runs_in_the_timing_shard`) finds a test that times itself when it:
- reads an elapsed-time clock: `time.monotonic()`, `time.perf_counter()` and their `_ns` forms, or an event loop's `loop.time()`, however it is imported or aliased (`from time import monotonic`, `clock = time.perf_counter`, a clock as a default argument), directly or through a function, method or lambda of its own module, or a function imported from a module beside the tests;
- asserts an order (`<`, `>`) on any clock reading (`time.time()`, `datetime.now()` and `datetime.datetime.now()` included) or on a name computed from one (`took = end - start`);
- waits with `asyncio.wait_for` or `asyncio.timeout` for less than 10 s, given as a number or a module constant (10 s or more counts as a guard against a hang).

Such a test without the mark fails the guard unless `CLOCK_WITHOUT_BOUND` lists it with the reason it asserts no bound a slow runner could break; a helper that reads a clock only for a deadline far away is listed in `HELPER_CLOCK_WITHOUT_BOUND`. Every other `timing` mark must be listed in `TIMING_BY_HAND` with its reason, so no mark is added or dropped silently. Two are listed today: `test_health.py`'s readyz flood test (the app holds the bound, `READY_CACHE_S` and readyz's own check; it answered 503 on a cold connection in a local shard) and `test_perf_seed.py`'s writer test (thread scheduling).

What the guard cannot see, so the author marks it by hand: a bound the app or the database holds (a cache window, a pool or lookup timeout the test sets); waits outside asyncio (`threading.Event.wait`, `queue.get(timeout=...)`, `subprocess.run(timeout=...)`, `Future.result(timeout=...)`); a timeout passed in a local variable or an argument; a clock read in a fixture or `conftest.py`; a clock reached through more than one module; and a test that hangs on thread or task scheduling without reading a clock.

**A cancelled run shows Backend red.** When a run is cancelled, for example when a newer push to the same branch supersedes it (`cancel-in-progress`), the Backend check still runs and fails at its first step, so it shows red (failed) instead of grey (cancelled). That is on purpose: the check never passes or goes missing unless every backend job passed.

**Re-running a flaky shard.** "Re-run failed jobs" re-runs the failed shard and, because it needs that shard, the Backend job (GitHub docs, "Re-running workflows and jobs"). The re-run Backend job still finds every shard's data: the shards that passed keep their artifacts from the earlier attempt, and a re-run shard replaces its own. Checked on PR #230, run 51811395899: in attempt 1 the timing shard failed on purpose and Backend failed; "Re-run failed jobs" (attempt 2) re-ran the timing shard and Backend, which downloaded four shards' data from attempt 1 and the timing shard's from attempt 2, combined 5 files and passed; "Re-run all jobs" (attempt 3) re-uploaded all five under the same names and passed too. actions/upload-artifact issue #526 (only the latest attempt's artifacts are merged) is about `upload-artifact/merge`, which this workflow does not use. A shard's data that is still missing fails the check with "No coverage data from test shard N".

**Refreshing `.test_durations`.** Refresh when the same numbered shard's test step runs about two minutes longer than the others in several runs in a row, or after a large change to the suite. One slow run is not a reason: runners differ in speed, and in PR #230's runs a different shard was the slowest each time. Two ways:
1. On Linux with PostgreSQL 16 (the devcontainer), from the repository root, run the suite the way the shards do and record every test's time:
   `CLOUDOPTICS_REQUIRE_DB=1 uv run pytest --cov=cloudoptics --cov=cur_fixture --cov-report= -m "not timing" --ignore=apps/api/tests/test_judge_d.py --store-durations --clean-durations --durations-path .test_durations` (with coverage on, as in the shards, which it slows)
2. On CI's own runners (the timings the split is for), in a draft PR: add `--store-durations --clean-durations` to the shard's pytest command, and an `upload-artifact` step for `.test_durations` (`include-hidden-files: true`). Download the shards' files, merge them into one JSON object (keys sorted, indent 4, as pytest-split writes it), commit that, and drop the temporary commit. PR CI-SPEED made the first file this way.

Commit the refreshed file in a PR of its own.

---

## 2. Environments & Release Flow

### 2.1 Environments
As defined in Phase 10 B2: **Local → Preview (per PR) → Staging → Production**. No customer data outside production.

### 2.2 Promotion criteria

| From → To | Criteria |
|---|---|
| **PR → main** | Review by ≥ 1 engineer (2 for `connectors`, `identity`, RLS/migrations, IAM templates); all CI checks green (tests, coverage gates, scans, OpenAPI diff, bundle budget, template validation); linked story; DoD checklist |
| **main → Staging** (automatic) | Build signed; migrations applied (expand-only); smoke tests pass |
| **Staging → Production** (manual approval) | Full E2E suite green; no open Critical/High bugs or security findings for the release; nightly real-AWS test green within 24h; release notes; feature flags configured; rollback plan noted for risky changes; approval by the Tech Lead (or delegate) |
| **Production canary → 100%** | Canary (10% of pods) for 15–30 min: error rate and latency within SLO, no new Sentry issue spikes, job success rates normal; automatic rollback on breach |

### 2.3 Feature flag strategy
- **Tool:** PostHog feature flags behind an OpenFeature-style interface. Server-side evaluation for the API/engines; client SDK for UI.
- **Flag types:**
  - **Release flags** (temporary): hide incomplete features; removed within 2 sprints of full rollout.
  - **Ops/kill switches** (permanent): per recommendation engine (`engine.R5.enabled`), paid AWS API usage (`connector.metrics.enabled`), notifications per channel, PDF rendering.
  - **Entitlements:** plan-based features (v1).
  - **Experiments:** onboarding copy, pricing page (v1).
- **Targeting:** by tenant (design partners, internal tenant first), then percentage rollout.
- **Rules:**
  - Default to safe values if the flag service is unavailable.
  - Flags are listed in a registry with owner and expiry.
  - Stale flags are flagged in CI.
- **Engine rollout pattern:**
  1. Internal tenant (dogfooding).
  2. One design partner, with the FinOps SME reviewing the outputs.
  3. All design partners.
  4. GA.
  - New engine versions can run in **shadow mode** (computed, logged, not shown) for comparison.

### 2.4 Rollback plans

| Change type | Rollback |
|---|---|
| Application code | Argo CD rollback to the previous image (one click / automated on canary failure); target < 10 min |
| DB migrations | Expand → migrate → contract: releases are backward-compatible with the previous app version; contract steps ship one release later; down-migrations tested for expand steps; PITR as last resort |
| Feature behaviour | Disable via flag (seconds) |
| Recommendation engine output | Kill switch per engine + revert engine version; recompute; affected recommendations auto-expired with an in-app note |
| Ingestion mapping bug | Revert the mapping version; reprocess affected periods from `raw/`; "data restated" notice |
| Infrastructure (Terraform) | Revert PR + apply; state backups; destructive changes require a 2-person review |
| CloudFormation template (customer-facing) | Versioned templates; previous version remains available; customers are not forced to update; changes that need customer action are communicated via in-app + email |

### 2.5 Release cadence & communication
- Beta: deploys to production up to daily, behind flags; a weekly release summary to design partners (Slack Connect).
- v1: weekly release train (Tuesday–Thursday, 09:00–15:00 WAT); no Friday deploys except fixes; maintenance windows outside 07:00–20:00 WAT/EAT/SAST.
- Changelog in-app ("What's new") and on the docs site.

---

## 3. Definition of Done (DoD)

A story is **Done** only when all applicable items are true:

**Code & review**
- [ ] Code merged to `main` via PR with the required reviewers (2 for security-critical areas).
- [ ] Follows module boundaries (import-linter passes) and coding standards (lint/format/type-check clean).
- [ ] No new High/Critical findings from SAST/SCA/secrets/IaC scans.

**Tests**
- [ ] Unit tests added/updated; coverage gates met (diff ≥ 80%; ≥ 90% for critical modules).
- [ ] Integration tests for DB/queue/AWS interactions where touched; RLS/tenant-isolation tests for new tenant tables or endpoints.
- [ ] E2E updated if a critical journey changed; all tests green in CI.
- [ ] For engines: golden datasets updated and reviewed; FinOps SME sign-off on rule changes.

**Observability**
- [ ] Structured logs with `tenant_id`/`request_id`/`job_id`; no secrets or PII in logs.
- [ ] Metrics (RED/job metrics) and traces for new endpoints/jobs; dashboards/alerts updated if a new failure mode exists.
- [ ] Product analytics events added per PRD §7 where relevant.

**Security & privacy**
- [ ] RBAC requirement declared (`x-required-role`) and tested.
- [ ] Untrusted input/metadata encoded in all outputs (UI, Slack, PDF, CSV).
- [ ] Audit log entries for state-changing actions.
- [ ] Threat model note if a trust boundary changed.

**UX & accessibility** (UI stories)
- [ ] Matches the approved design (design QA passed), including empty/loading/error states and both currency views.
- [ ] axe checks pass; keyboard navigation verified; responsive at the defined breakpoints.

**Documentation**
- [ ] OpenAPI updated (generated) and API docs reviewed; changelog entry.
- [ ] Runbook created/updated for new operational behaviour (11g).
- [ ] ADR written for significant decisions.
- [ ] User-facing help/"Learn" content updated if behaviour changed.

**Release**
- [ ] Behind a feature flag if incomplete or risky; flag registered with owner/expiry.
- [ ] Deployed to staging and verified by the author (and QA for risky changes).
- [ ] PM acceptance against the story's acceptance criteria (Given/When/Then).

### Definition of Ready (summary)
Story has acceptance criteria, designs (if UI), API contract changes identified, dependencies resolved, estimated, and test approach noted.
