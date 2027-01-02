# 11g — Runbooks & Operational Readiness

**Product:** Cloudoptics by Cloudboosta · **Phase:** 11 · **Date:** 22 October 2026, updated 19 November 2026 (Sprint 6: §4)
**Inputs:** `09_…`, `10_…` (security operations, observability, DR), `11b_…`, `11c_…`, `11f_…`
**Status:** Sections 1 to 3 were written for a production design on DOKS (ADR-008); that design is **superseded for production by [ADR-036](adr/036-production-environment.md) (25 Dec 2026)**: production is a second App Platform app with its own managed PostgreSQL, set up and run by **RB-25 (§5)**. Their Trigger → Diagnose → Resolve steps still say what to check; their commands do not exist. **Staging today runs on App Platform (ADR-013): use §4**, which has the runbooks as built with exact commands, the on-call rota, alerting, backups and restore tests, worker scaling and our infrastructure budget. The release checklist (PRD §8) is in [release-checklist.md](release-checklist.md).

---

## 1. Key Runbooks

Each runbook follows: **Trigger → Impact → Diagnose → Mitigate → Resolve → Communicate → Follow-up**. RB-01 to RB-07 were written for the DOKS design (ADR-008, superseded for production by ADR-036): commands such as `coctl`, `kubectl` and Argo CD, and the dashboards, exist neither on staging nor in production. Use RB-08 to RB-24 in §4 for staging and RB-25 (§5) for production.

### RB-01 — Handling connector failures

**Triggers:**
- Alert `ConnectorFailureRateHigh` (> 5% of connections Failed/Degraded in 1h).
- Alert `ConnectionFailed` (single tenant, escalated after 24h).
- Email `Our own AWS access is failing (RB-34)` or `AWS is not answering our own calls (RB-34)`: our own credentials, or our worker's way to AWS, not the customers'. Go to RB-34.
- Support ticket.

**Impact:** stale or missing data for affected tenants; recommendations not refreshed.

**Diagnose:**
1. Open the *Connector Health* dashboard. Is it one tenant, one AWS API/service, one region, or all tenants?
2. **All tenants failing at AssumeRole** → likely our side (broker/Roles Anywhere/CA). Go to RB-01a.
3. **One AWS API failing for many tenants** → AWS service issue or a breaking change. Check the AWS Health Dashboard and botocore version; check recorded error codes.
4. **Single tenant** → inspect `permission_check` and `sync_run` errors: `AccessDenied` on AssumeRole (role deleted / ExternalId mismatch), missing export, bucket policy changed, SCP blocking. A `cur.ingest` run with `error_code` `internal` failed on our side, not the customer's. `error_detail` lists each version that failed as `<month>@<executionId>: <error>` (a manifest by its key): the error's type and, for a database error, its SQLSTATE and constraint (`DataError (InvalidTextRepresentation, SQLSTATE 22P02)`), never its message. Runs coded `load_failed` name the bill's or the bucket's errors: an AWS error code (`NoSuchKey`, `SlowDown`), an S3 time limit (`ReadTimeoutError`, `ConnectTimeoutError`: botocore retries a request's first, but not one while a data file's body streams, so that version waits for the next poll), `ManifestError`, `too_large: ...` or a file error. An Arrow error (`ArrowInvalid`, `ArrowTypeError`, `ArrowNotImplementedError`) is recorded there too, but it can come from our own mapping as well as a damaged file: the same version failing with it at every poll is ours (the mapping), not AWS's. Two cases (CUR-CONTINUE):
   - **That version was skipped; newer months still load; fix and re-run.** Our code could not read or store one version (`ValueError`, `TypeError`, `KeyError`...), or the database refused a value of that version (SQLSTATE class 22, 23 or 54, or the driver refused it before sending: `DataError (NumericValueOutOfRange, SQLSTATE 22003)`, `IntegrityError (CheckViolation, SQLSTATE 23514)`, `OperationalError (ProgramLimitExceeded, SQLSTATE 54000, constraint cost_resource_daily_resource_idx)` for a resource id too long for an index, `DataError (DataError)`). The run is `partial` when other months loaded, and the job does not fail. The worker log has `cur.ingest: <month> of <connection> was skipped (<type>)`. The version is not stored, so every poll (6-hourly) tries it again and records another `internal` run, and the customer's figures for that month stay as they were (an older version, or none), with nothing on the page that says so. **Until a staff alert exists (a follow-up), a skipped version shows only there, in `sync_run` and that log line: RB-12's weekly check looks for it.** Fix our code and deploy; the next poll, or an admin's Ingest now, loads it. A later run with that version in `scope.loaded` confirms it.
   - **The run was stopped**: any other database error (the connection, a read-only database after a failover, a serialization failure or deadlock, a lock or statement time limit, the server shutting down or short of memory, our schema), or `CancelledError` (usually the job's 60-minute limit: the worker log then shows `ran for more than 3600 s`; a job aborted by hand records the same). The job failed too (RB-12 step 4; `aborted` if it was aborted by hand) and its retry runs. The months stored before it are kept, and their follow-ups (reconciliation, budgets, anomalies, the map's costs) were queued before the job failed. If queueing them failed as well, the worker log has `cur.ingest: the follow-ups of <connection> were not queued (<type>)`: budgets and anomalies catch up at their hourly runs and the map's costs at the next new bill, but those months are not reconciled until AWS delivers them again. A later `succeeded` run of the connection means the retry loaded the rest.
   - A reload (`cur.reload`) works the same way: a month our code could not read or store, or whose values the database refused, is `failed` in the run's `scope.periods` with detail `internal: <type>` (`Could not read the export's manifest (internal: <type>)` for its manifest), and the other months are reloaded; a stopped reload leaves its run `running` (the page says it did not finish), after queuing the follow-ups of the months it reloaded. So does a reload whose outcome could not be recorded at the end.
   - **The row-count check runs on real exports for the first time (1 Jan 2027).** Completeness now compares the rows read with the manifest's `additionalInfo.rowCount`, where AWS writes it; before, our code read a field AWS does not write, so the check never ran. A mismatch rejects that version as `quality_check_failed` (the earlier version stays live); a manifest without a row count gives the check `warning`. Check the first real delivery on staging: its `ingest_batch.checks` entry with `id` `completeness` should have `status` `ok`.
5. Check the throttling metrics and the per-tenant AWS API budget state.

**Mitigate:**
- Single tenant: the system has already emailed admins. If a design partner, the solutions engineer reaches out with the guided fix. Use `coctl conn validate <id>` after the customer's fix.
- AWS-wide issue: pause affected job types (flag `connector.<service>.enabled=false`) to avoid retry storms; post a status-page notice if freshness SLO is at risk.
- Throttling: reduce concurrency for the affected service (config), extend jitter.

**RB-01a (broker/CA failure):**
1. Check AWS Private CA status and certificate issuance logs.
2. Check Roles Anywhere `CreateSession` errors (CloudTrail in the broker account).
3. Check the cert-renewal sidecar logs in DOKS.
4. If the certs expired, force renewal (`kubectl rollout restart` worker deployments after fixing the issuer).
5. If the trust anchor or profile was modified unexpectedly, **treat as a security incident (RB-06 + incident response plan)**: disable the trust anchor, rotate, and investigate.
6. Last-resort fallback: enable the documented emergency IAM-user path (break-glass, time-limited, logged).

**Resolve:** confirm validations are green; trigger catch-up syncs (`coctl sync catchup --since <ts>`); verify freshness metrics recover.

**Communicate:** status page (if > 5% of tenants or > 6h delay); in-app banner auto-shown by state; post-incident note to affected tenants if data was delayed > 24h.

**Follow-up:** post-incident review if SLO impact; add tests or alerts for any new error code.

### RB-02 — Investigating data discrepancies

**Triggers:**
- Alert `ReconciliationMismatch` (> 1% vs invoice).
- A customer report ("numbers don't match AWS").
- DQ `Drift` warnings.

**Diagnose:**
1. Identify tenant, period and metric (unblended/amortised/net) and the currency view (USD vs local).
2. **If local currency:** check `fx_rate` for the dates (basis, estimated flag). Compare with the customer's rate expectation (official vs market). Often a rate-basis issue, not a cost issue.
3. Compare: our `cost_daily` sum vs normalised Parquet sum (`coctl cost compare --tenant --period`) vs raw CUR sum (DuckDB on `raw/`) vs Cost Explorer `GetCostAndUsage` for the same filters vs the invoice PDF total (customer-provided).
4. Locate the stage that diverges:
   - **Raw ≠ CE:** export settings (e.g., the customer compares unblended vs amortised; taxes; credits; mid-month restatement).
   - **Raw ≠ norm:** mapping bug.
   - **Norm ≠ aggregate:** aggregation bug or a stale version.
5. Check `billing_file` versions: was the latest delivery processed? Any `superseded`/`failed`?

**Mitigate:**
- Explain the metric differences to the customer (template answers: amortised vs unblended, credits, tax, FX basis).
- If ours is wrong: set the tenant banner "figures under review"; disable affected report sends.

**Resolve:**
- Fix the mapping/aggregation and bump `MAPPING_VERSION` (`ingestion/focus.py`).
- **Reload.** The automatic reload is off by default: `CLOUDOPTICS_MAPPING_RELOAD_ENABLED`, the GitHub variable `MAPPING_RELOAD_ENABLED` (production `PRODUCTION_MAPPING_RELOAD_ENABLED`). Switch it on with the value `true` and a Staging setup run, off with `false` and a run (RB-18, switches); never in the DigitalOcean console, which the next run undoes.
  - **Switch on** when the corrected mapping should rewrite stored months: from the next 6-hourly poll, each AWS connection's months loaded under the older mapping that are still in the bucket and within 120 days of its last bill day are reloaded on their own (`sync_run` `cur.reload` with `scope.reason` `mapping_change`; `ingestion/reload.py`). The first poll queues one run per such connection, after its ingest; each run reads like one "all months" Reload bills. Avoid windows when a reader needs the rows unchanged (for example the S5b price check on staging, 4 to 11 Jan 2027).
  - **A month S3 did not give** (SlowDown, AccessDenied, a bad file, a bucket that cannot be listed), or one whose load the job deadline or a crash cut off, is tried again a day later, at most three times; the Reload bills page then says the automatic reload stopped. Check the bucket access (or, for a cut-off month, the worker log), then use Reload bills for those months. The other months of that run are not held by it.
  - **Switched off, or for an older month, or to do it now:** an admin uses Reload bills (Connections), which reloads a month whose mapping differs. A 409 "already queued" means a reload of the connection waits in the queue: try again when it finishes.
  - Check: `SELECT billing_period, mapping_version FROM ingest_batch WHERE connection_id = … AND status = 'succeeded'`.
- Verify reconciliation passes.
- Record a "data restated" note (shown in the next report).

**Communicate:** reply to the customer with findings; if a bug affected multiple tenants, notify affected tenants with the impact and correction.

**Follow-up:** add the case to the golden fixtures; regression test.

### RB-03 — Responding to performance degradation

**Triggers:** `APILatencySLOBurn` (p95 above target with fast burn), `QueueAgeHigh` (oldest job > 30 min in a critical queue), `DBCPUHigh` / `DBConnectionsSaturated`, synthetic checks failing from African probes.

**Diagnose:**
1. *System Health* dashboard: which endpoints/queues? When did it start? Was there a recent deploy (release markers)?
2. Traces (Tempo): slow spans: DB, DuckDB, external calls?
3. DB: `pg_stat_statements` top queries; locks; autovacuum; connection pool saturation. Connections per component (ADR-029, PGAPPNAME): `SELECT application_name, state, count(*) FROM pg_stat_activity WHERE usename = 'cloudoptics_app' GROUP BY 1, 2;` The budget is 6 per API instance, 6 for the worker, 20 of the 1 GiB node's 22 in all (2 spare); requests that find their pool full get 503 `busy` after 5 s (API log: `busy: TimeoutError on ...`), and waits show earlier: the `Server-Timing: db-wait` header on every response and an API warning `db wait <ms> ms on <route>` above 250 ms. Requests waiting on each other show as `wait_event_type = 'Lock'` in the same view.
4. Queues: depth/age per queue; KEDA scaling at max? A large tenant backfill?
5. Edge: Cloudflare analytics (errors, origin latency); regional network issues affecting Africa routes.

**Mitigate (fastest first):**
- Recent deploy suspected → roll back (Argo CD).
- Pause non-critical jobs (flags: metrics pulls, digests); move the large tenant to the large-job pool; raise KEDA max temporarily (within budget).
- DB: kill runaway queries; add the missing index via a hotfix migration (expand-only); scale the DB vertically (managed resize, with a brief failover warning).
- API: increase cache TTL; enable the stricter rate-limit profile.

**Resolve:** root cause fix (query plan, index, batching); confirm SLOs recover.

**Communicate:** status page if user-visible > 15 min; internal channel updates every 30 min during the incident.

**Follow-up:** post-incident review; capacity planning update; consider the ClickHouse scale trigger (Phase 9).

### RB-04 — Rotating credentials & managing secrets

**Scheduled rotations:**

| Secret | Rotation | Method |
|---|---|---|
| Roles Anywhere certs | Automatic (≤ 24h) | Issuer + sidecar; monitor expiry |
| Broker-account break-glass IAM user (if any) | 90 days or after use | Secrets Manager rotation + verification job |
| DB credentials (app roles) | 90 days | Create new user/password → update Secrets Manager → ESO sync → rolling restart → revoke old |
| Valkey password | 90 days | As above |
| Spaces access keys | 90 days | New key → ESO → restart → delete old |
| Postmark, FX, PostHog, Sentry tokens | 180 days or on staff change | Provider console → Secrets Manager → restart |
| Slack app signing secret / client secret | On compromise or staff change | Slack app config → Secrets Manager |
| KMS keys | Automatic yearly rotation (AWS KMS) | Old versions retained for decryption |
| Cloudflare / DO / GitHub tokens (CI) | Prefer OIDC (no static); otherwise 90 days | Scoped tokens |
| Connection ExternalIds (one per connection) | Not rotated routinely (customer-side change); rotate on suspected exposure | Generate new ExternalId → customer updates stack parameter → validate |

**Procedure (generic):**
1. Create the new secret version in Secrets Manager (do not delete the old one).
2. Wait for the ESO sync, or force refresh.
3. Rolling restart of the consuming deployments.
4. Verify health (logs, metrics, synthetic checks).
5. Revoke/delete the old credential.
6. Record in the audit log (ops) and the rotation tracker.

**Emergency rotation (suspected compromise):** follow the incident response plan:
- Rotate immediately.
- Invalidate sessions if auth-related.
- Review access logs (CloudTrail, DO, provider logs) for misuse.
- Assess whether customer notification is needed (72h breach rules).

### RB-05 — On-call escalation flow

**Rota:** (target design; the rota in force for staging is §4.2)
- Weekly primary + secondary on-call from the engineering team (Grafana IRM).
- Business-hours coverage across WAT/EAT/SAST plus UK hours.
- Out-of-hours paging **only for P1/P2**.
- Compensation and handover per policy.

**Severity levels:**

| Severity | Definition | Response | Examples |
|---|---|---|---|
| **P1 — Critical** | Security incident; cross-tenant exposure; full outage; data corruption visible to customers | Page primary immediately; ack ≤ 15 min; incident commander assigned; updates every 30 min | Tenant data leak; app down; broker compromise |
| **P2 — High** | Major degradation; freshness SLO breach for > 10% of tenants; key feature broken | Page primary; ack ≤ 30 min (business hours) / ≤ 1h (out of hours) | Ingestion stopped; alerts not sending |
| **P3 — Medium** | Partial degradation; single-tenant failures; non-critical job failures | Ticket; next business day | One tenant's connection failing; PDF rendering failing |
| **P4 — Low** | Minor bugs; cosmetic | Backlog | — |

**Escalation path:**
1. Primary on-call.
2. Secondary on-call (if no ack in 15 min, or more help is needed).
3. Tech Lead (P1/P2 or no progress in 60 min).
4. Engineering Manager/CTO.
5. Security lead + legal/DPO (security/privacy incidents).
6. CEO/comms (customer-wide communication, regulator notification).

**Incident roles (P1/P2):** Incident Commander (coordinates), Ops Lead (hands-on), Comms Lead (status page, customer updates), Scribe (timeline).

**After the incident:** blameless post-incident review within 5 working days for P1/P2; action items tracked with owners and dates.

### RB-06 — Security event (summary)
Triggers: CloudTrail alert on the broker account (trust anchor/role/policy change), unusual AssumeRole volume, audit-chain verification failure, cross-tenant test failure in production checks, credential leak report.
Steps: declare P1 → contain (disable the trust anchor or broker role, revoke sessions, block IPs at the WAF) → preserve evidence → assess scope (which tenants/data) → eradicate → recover → notify per the legal timelines (72h) → post-incident review. Full plan per Phase 10 A8.

### RB-07 — Other runbooks to write before beta
Now written for staging in §4: backup restore and DB failover (RB-11), tenant data deletion verification (RB-14), and the list below (31 Dec 2026). `apps/api/tests/test_runbooks_sql.py` runs each one's SQL as written.
- [x] FX feed failure (stale rates): RB-27, written; usable once §4.2 names the on-call rota.
- [x] Price catalogue refresh failure: RB-28, written; usable once §4.2 names the on-call rota.
- [x] Notification delivery failure (Slack/Postmark): RB-29 (Postmark; Slack and Teams are not built yet, stage 4b), written; usable once §4.2 names the on-call rota.
- [x] PDF renderer failures: RB-30 (not applicable until built: nothing renders PDFs).
- [x] Region DR (Phase 10 B5): RB-31, written; usable once §4.2 names the on-call rota. Recovery from losing London depends on the owner decision at its end.
- [x] Engine kill switch & recompute: RB-32, written; usable once §4.2 names the on-call rota.
- [x] Customer-side API budget exhausted: RB-33, written; usable once §4.2 names the on-call rota.
- [x] Our own AWS access failing (3a-HOLD-3): RB-34, written; usable once §4.2 names the on-call rota.

---

## 2. Operational Metrics & SLOs

### 2.1 Service level objectives (MVP)

| SLO | Indicator (SLI) | Target | Window | Error budget policy |
|---|---|---|---|---|
| **Availability (web/API)** | Successful requests (non-5xx) ÷ total, excluding planned maintenance; plus synthetic login + Overview checks | **99.5%** | 30 days | Budget < 25% remaining → freeze risky releases; focus on reliability |
| **Data freshness** | % of active tenants with cost data < 24h old relative to the latest AWS delivery | **95%** | Rolling daily | Breach 2 days running → P2 |
| **API latency (non-analytical)** | p95 latency for non-cost endpoints | **≤ 500 ms** | 7 days | — |
| **API latency (cost queries)** | p95 for `/costs/summary` and `/costs/query` | **≤ 2 s** (p99 ≤ 4 s) | 7 days | Trigger performance review / scale plan |
| **Error rate** | 5xx rate per endpoint group | **< 0.5%** (page at > 2% for 5 min) | 1h / 30 days | — |
| **Analysis job success** | Successful `analysis.run` ÷ attempted (after retries) | **≥ 99%** | 7 days | Investigate each failure class |
| **Ingestion job success** | Successful `cur.ingest`/`cost.aggregate` ÷ attempted (after retries) | **≥ 99%** | 7 days | — |
| **Alert delivery** | Budget/anomaly notifications sent ≤ 1h after data | **≥ 99%** | 7 days | — |
| **Reconciliation** | Tenant-periods within ±1% of invoice | **≥ 99%** (closed months) | Monthly | Each miss investigated (RB-02) |

### 2.2 Error rate thresholds (alerting)

| Signal | Warning (ticket) | Critical (page) |
|---|---|---|
| API 5xx rate | > 1% for 10 min | > 2% for 5 min, or availability SLO fast burn (2% budget in 1h) |
| Job failure rate (per queue) | > 2% over 1h | > 10% over 15 min |
| DLQ size | > 20 jobs | > 100 jobs or any P1 job type in DLQ |
| Queue age (critical queues) | > 30 min | > 2h |
| Connector failures (all tenants) | > 5% Degraded/Failed | > 20% Failed (likely our side) |
| Freshness | < 97% tenants fresh | < 95% (SLO breach) |
| Auth failures | Spike > 3× baseline | Sustained credential-stuffing pattern |

---

## 3. Monitoring & Alerting Design

### 3.1 Alert routing (page vs ticket)

| Page (on-call, P1/P2) | Ticket (business hours, P3) |
|---|---|
| Availability SLO fast burn; synthetic login/Overview down from ≥ 2 regions | Slow SLO burn |
| API 5xx > 2% for 5 min | Single endpoint degradation |
| Ingestion stopped globally (no successful aggregate in 6h while deliveries exist) | Single tenant ingestion failure |
| Connector failures > 20% (broker/CA suspect) | Single tenant connection Failed > 24h |
| Broker-account security events (trust anchor/role/policy change; abnormal AssumeRole volume) | Certificate expiring in < 7 days (if not auto-renewed) |
| DB down / failover loop / storage > 90% | DB storage > 75%; slow queries |
| Audit-chain verification failure | FX feed stale > 24h |
| Cross-tenant check failure in production canary tests | Price catalogue stale > 10 days |
| Backup failure (2 consecutive) | DLQ > 20 |

All alerts link to a runbook, include tenant counts (not tenant data) and are de-duplicated and grouped.

### 3.2 Dashboards

| Dashboard | Audience | Panels |
|---|---|---|
| **System Health** | On-call, engineers | Availability and SLO burn; request rate/errors/latency by endpoint; pod health; DB (CPU, connections, replication lag, slow queries); Valkey; Spaces errors; Cloudflare edge errors; synthetic checks by African probe location; deploy markers |
| **Data Pipeline Status** | Engineers, on-call | Per-stage throughput and duration (poll → land → normalise → aggregate → reconcile → analyse); queue depth/age per queue; DLQ; freshness distribution (% tenants < 24h); reconciliation pass rate; ingestion lag top-10 tenants; DuckDB memory/spill; FX/price refresh status |
| **Connector Health** | Engineers, support | Connections by state (Healthy/Pending/Degraded/Stale/Failed); top error codes; AWS throttling by service; per-tenant AWS API cost (customer-side) vs budget; Roles Anywhere session success; cert expiry |
| **Recommendations Quality** | PM, FinOps SME, data engineer | Recommendations by type/risk; action rate; dismissal reasons ("wrong/unsafe" rate); realised ÷ estimated savings by engine version; verification lag; engine run failures |
| **Business Metrics** | Leadership, PM, GTM | Sign-ups; tenants with connected accounts; active tenants (weekly); connected AWS accounts; monitored spend (USD); identified vs realised savings (USD and by currency); budgets created; alerts sent; report opens; design-partner health; plan distribution (v1) |
| **Security** | Tech Lead, security | Auth failures/MFA adoption; admin actions; break-glass uses; WAF blocks; broker-account CloudTrail events; vulnerability backlog by severity |
| **Our Own Cloud Costs (FinOps on ourselves)** | Engineering manager | DO + AWS spend vs budget; cost per active tenant (target ≤ USD 5); top cost drivers |

### 3.3 Operational readiness checklist (before beta, end of S6)

| Area | Ready when |
|---|---|
| Monitoring | All dashboards above live; synthetic checks from Lagos/Nairobi/Johannesburg |
| Alerting | Page/ticket rules configured, tested (fire drill), linked to runbooks |
| On-call | Rota staffed; escalation contacts verified; paging tested end-to-end |
| Runbooks | RB-01–RB-06 written and reviewed; RB-07 list scheduled |
| Backups/DR | Restore test passed this month; DR plan reviewed; RPO/RTO measured |
| Security | Full security-audit skill run; Critical/High fixed; incident response plan approved; security pack published |
| Support | Support channels (email, in-app, Slack Connect for partners) with African-hours coverage; macros for common issues (connection setup, data differences, FX basis) |
| Status page | Public status page live and linked in-app |
| Data | Reconciliation passing for all design partners' last closed month |
| Legal/privacy | ToS, privacy policy, DPA (with NDPA/Kenya/POPIA clauses), sub-processor list published |
| Capacity | Load tests passed at 3× expected beta load |

---

## 4. Staging on App Platform: runbooks as built (Sprint 6, 19 Nov 2026)

Sections 1 to 3 describe the DOKS design (ADR-008), superseded for production by ADR-036 (production is this same App Platform layout in its own team, RB-25). Staging actually runs on **DigitalOcean App Platform with one managed PostgreSQL cluster** ([ADR-013](adr/013-digitalocean-app-platform-staging.md)): no Kubernetes, no Argo CD, no Grafana stack, no `coctl`. The runbooks below are the ones to use today. Kubernetes-only items of the backlog have an App Platform equivalent here: Kyverno (OPS-9) in §4.4, KEDA (OPS-10) in §4.5.

### 4.1 Access and handles

| Thing | Value or how to find it |
|---|---|
| App | `cloudoptics-staging`, ID `3294882e-35ce-45b0-bb33-e7ce55062f22`, region `lon` |
| URL | `https://cloudoptics.cloudboosta.com`: public site at `/` (also `/cfn/*` templates and the 404 page that forwards old app paths), app at `/app/`, demo at `/demo/`, API at `/api`. App Platform strips each prefix |
| Components | `api` (service, apps-s-1vcpu-1gb-fixed), `worker` (apps-s-1vcpu-1gb-fixed since 24 Dec 2026), `migrate` (PRE_DEPLOY job, apps-s-1vcpu-0.5gb), `site`, `web` and `demo` (static) |
| Database | Managed PostgreSQL 16 `cloudoptics-pg`, database `cloudoptics`, owner `doadmin`, app role `cloudoptics_app` (no BYPASSRLS) |
| Image | `ghcr.io/akinwunmi-akinrimisi/cloudoptics-api:main`, also tagged `sha-<commit>`; signed (§4.4) |
| Spec and scripts | `infra/digitalocean/app.yaml`, `provision.py`, `restore_test.py` |
| Workflows | Container (build, push, sign), Deploy staging, Staging setup, Restore test |

One-time setup on the operator's machine (doctl 1.110 or later; a DigitalOcean token with app and database scopes):

```bash
doctl auth init --context cloudoptics          # paste a personal token; never commit it
doctl auth switch --context cloudoptics
export APP=3294882e-35ce-45b0-bb33-e7ce55062f22
export DB=$(doctl databases list --format ID,Name --no-header | awk '$2=="cloudoptics-pg"{print $1}')
```

Everyday reads (no change to anything):

```bash
doctl apps get $APP                                   # active and in-progress deployment
doctl apps list-deployments $APP --format ID,Phase,Cause,Created | head
doctl apps logs $APP api --type run --tail 200        # add --follow to stream
doctl apps logs $APP worker --type run --tail 200
doctl apps logs $APP api --type deploy                # last deployment's deploy log
doctl apps list-alerts $APP                           # alert rules and recipients
doctl databases get $DB                               # status, size, connection host
doctl databases backups $DB                           # daily backups (7 days kept)
```

**What the logs hold** (LOG-HYGIENE, `apps/api/src/cloudoptics/platform/logs.py`; the API, the worker, the migrate job and the console tools all install it). Ids, error types, SQLSTATEs and constraint names; never an email address, a secret, a bound parameter or a database row. Constraint names are schema identifiers, not customer data, and stay because diagnosis needs them (decided 1 Jan 2027). A database error reads like `IntegrityError (UniqueViolation, SQLSTATE 23505, constraint app_user_email_key)`. An AWS error names AWS's code and the operation: `ClientError (InvalidCiphertextException, Decrypt)`, `BrokerRenewalError (ExpiredToken, AssumeRole)`. A traceback shows the code lines and each exception's type, without its message; text made from an exception (`str(exc)`, `%r`) is replaced by the same summary. Errors whose message is only our own words keep it (`OWN_WORDS` in `apps/api/tests/test_log_hygiene.py`): `RolesAnywhereError` and `StaleAlertNotSentError` (RB-27, RB-34), the billing webhook's `SignatureError` (RB-26 quotes the reason alone), the sign-in provider's `ProviderError` (a status code), a refused sign-in token's `TokenRefusedError` (`token was issued to another client`, `user not found in WorkOS`), the start-up refusal `StartupRefusedError` (the settings to fix, never their values: `settings refused: CLOUDOPTICS_WORKER_CONCURRENCY: Input should be less than or equal to 32`; a refused billing catalogue names the price and the field, `prices[3].provider_ref is not a stripe reference`, RB-18) and a job's `JobDeadlineError` (`<task> ran for more than <n> s and was stopped`, RB-12). An `OSError` names its errno (`OSError (EADDRINUSE)`). An uncaught exception, one in a thread or in a finaliser (`Exception ignored in: <function name>`) and a log call that fails its own formatting (`--- Logging error ---`, with the file and line of the call) print the same traceback. A Python warning is logged as its file, line and category, not its text. Procrastinate's job lines show ids, periods and dates, lists of UUIDs and numbers of up to three digits (`connection_id='<uuid>'`, `period='2026-12'`, `timestamp=<n>`) and `[hidden]` for any other argument; to read a hidden one, take the job id from the line and run `SELECT task_name, args FROM procrastinate_jobs WHERE id = <id>;` in the worker console below. Request lines show the client address, the method, the path and the status; the query string reads `?[query hidden]`. The client address is the proxy's: `FORWARDED_ALLOW_IPS` is left unset on purpose, because a client's IP address is personal data and no runbook needs it. The API serves no WebSockets (`--ws none` in `apps/api/Dockerfile`), so no WebSocket line carries a query. uvicorn's two warnings for a request asking to upgrade (`Unsupported upgrade request.`, `No supported WebSocket library detected`) are DEBUG lines, shown only at `--log-level debug`: anyone can send such a request, and its request line records it. Text made from an exception is recognised only whole and while that exception is being handled or logged, and a structlog field only at its top level (`str(exc)` inside a dict field is printed); the source scan in `apps/api/tests/test_log_hygiene.py` keeps our own handlers from each of these. Three things would put values back in the logs and are not used: a log formatter or shipper that prints a record's extra fields (Procrastinate puts a job's arguments and its exception's text there), asyncio's debug mode (`PYTHONASYNCIODEBUG` or `python -X dev`, which prints a callback's arguments), and sending pickled log records (`logging.handlers.SocketHandler`). To see a failing value, reproduce it with the ids the log gives (owner access below, scoped to the workspace).

**Shell in a running component** (for the SQL in these runbooks): `doctl apps console $APP worker`. The container has Python and psycopg, and `CLOUDOPTICS_APP_DATABASE_URL` in its environment, which connects as `cloudoptics_app` (row-level security applies; the queue tables have no RLS). Put the whole block in place of `SELECT 1;`, every statement of it: each statement's column names and rows print in turn, so a block that first scopes the session (`set_config`) prints that value, then the rows (`apps/api/tests/test_runbooks_sql.py` runs RB-27 to RB-34's blocks through this code):

```bash
python - <<'PY'
import os, psycopg
url = os.environ["CLOUDOPTICS_APP_DATABASE_URL"].replace("postgresql+psycopg://", "postgresql://")
QUERY = """
SELECT 1;
"""
with psycopg.connect(url) as c:
    cur = c.execute(QUERY)
    while True:  # one result per statement: print each
        if cur.description:
            print(" | ".join(col.name for col in cur.description))
            for row in cur:
                print(row)
        if not cur.nextset():
            break
PY
```

**Owner (doadmin) access** is break-glass: the database firewall admits only the app. Add your address for the session, then remove it:

```bash
doctl databases firewalls append $DB --rule ip_addr:$(curl -s https://api.ipify.org)
doctl databases connection $DB --format URI --no-header   # prints the doadmin password: do not paste it anywhere
psql "<that URI with /cloudoptics instead of /defaultdb>"
doctl databases firewalls list $DB                        # note the UUID of your rule
doctl databases firewalls remove $DB --uuid <rule-uuid>
```

Workspace tables use FORCE row-level security, which binds the owner too: `doadmin` sees a workspace's rows only after `SELECT set_config('app.tenant_id', '<tenant-id>', false);` (the queue, rate-limit and migration tables have no RLS). Platform audit rows (`audit_log.tenant_id IS NULL`) are readable by the owner without scoping (policy `audit_platform_owner`, migration 0037). Every owner session is noted in the incident or change record (who, why, start, end). The next Staging setup run also resets the firewall to "only the app".

### 4.2 On-call rota (OPS-7; replaces the Grafana IRM plan in RB-05 for now)

Cloudoptics has no 24/7 team yet. Until the beta grows past the design partners, on-call is business hours with best-effort evenings, and pages are email (App Platform alerts and Uptime, §4.3).

| | Who | Hours | Notes |
|---|---|---|---|
| Primary | TODO (founder to name) | Mon to Fri 08:00 to 18:00 WAT (07:00 to 17:00 UTC) | Covers WAT (Lagos, UTC+1), SAST (Johannesburg, UTC+2) 09:00 to 19:00 and EAT (Nairobi, UTC+3) 10:00 to 20:00 |
| Secondary | TODO (founder to name) | Same hours; takes over when the primary is away | Holds the DigitalOcean, GitHub and WorkOS admin access too |
| Out of hours | Primary, best effort | Evenings and weekends | Only P1 (security incident, cross-tenant exposure, full outage, data loss) |
| Escalation | TODO: founder / CTO | Any time for P1 | Then security and legal (TODO: name) for a personal-data breach (72-hour notification, docs/10 A8) |

Severity and response times follow RB-05. Handover: the outgoing primary writes open issues, running deployments and anything left half-done (an owner firewall rule, a kept restore cluster) into the on-call channel (TODO: name it) on Friday.

Daily checks, by the primary: each working morning, the staff Exchange rates page (RB-27; on Mondays before the stale-rate alert) and RB-34's queries A1, A2 and A4. RB-34's alert emails when our own AWS access fails, but it cannot see a worker that is not running or a sweep with no staff address to email; those queries do (RB-34, "What it cannot see").

Before the rota counts as staffed (docs/11g §3.3): every person on it is a member of the DigitalOcean team (alert emails go only to team members), is in `ALERT_EMAILS`, has GitHub write access to the repository, and has received one test alert (run Staging setup, then trigger a failed deployment on a branch or wait for the next real alert).

### 4.3 Alerting as built (OPS-7)

Defined in `infra/digitalocean/app.yaml`, applied by `provision.py` during **Staging setup** (not by an ordinary deploy, which reuses the app's stored spec). Rule names are from the [App Platform app spec reference](https://docs.digitalocean.com/products/app-platform/reference/app-spec/).

| Where | Rule | Fires when |
|---|---|---|
| App | `DEPLOYMENT_FAILED`, `DOMAIN_FAILED` | A deployment or the domain/certificate fails |
| `api` | `CPU_UTILIZATION` > 80 % for 10 min; `MEM_UTILIZATION` > 85 % for 10 min; `RESTART_COUNT` > 2 in 30 min; `REQUEST_DURATION_P95_MS` > 2000 for 10 min | Load, memory leak, crash loop, slow API |
| `worker` | `CPU_UTILIZATION` > 90 % for 1 h; `MEM_UTILIZATION` > 85 % for 10 min; `RESTART_COUNT` > 2 in 30 min | Stuck at full CPU, close to an out-of-memory kill, crash loop |
| Uptime | `https://cloudoptics.cloudboosta.com/api/readyz`: down for 2 min, latency > 2 s for 10 min. `https://cloudoptics.cloudboosta.com/`: down for 2 min, certificate expiring in < 14 days | Checked from eu_west and us_east (DigitalOcean Uptime has no African probe) |

**Recipients.** The app spec has no field for recipients. `provision.py` reads the GitHub secret `ALERT_EMAILS` (comma-separated) and, after applying the spec, assigns those addresses to every rule (`POST /v2/apps/{app}/alerts/{alert}/destinations`) and creates or updates the two Uptime checks and their alerts (`/v2/uptime/checks`), matched by name so a re-run never duplicates them. Each address must belong to a member of the DigitalOcean team. Without `ALERT_EMAILS`, the rules exist but keep the recipients they had (DigitalOcean emails the team for failed deployments and domains by default), and no Uptime checks are created. Slack is out of scope (ADR-014).

To change recipients: update the `ALERT_EMAILS` secret in the GitHub environment that Staging setup uses, then run **Actions → Staging setup**.

**Not covered by an alert yet** (check by hand, §4.5 and RB-12): queue depth and age, failed jobs, emails with an unknown outcome (every Monday from about 08:10 in the workspaces' time zones (the weekly job runs hourly at :07 and reports a line from the first run after it has waited 15 minutes), search the worker log for `still 'sending' after 15 minutes`, and on any day for `no clear answer`, `sent; the others are not tried again` and `could not be`; after a worker restart, run RB-12 step 6's query), data freshness, audit-chain verification (only the restore test checks it), database CPU and storage (managed database alerts are configured in the DigitalOcean console under Monitoring, not in the app spec; add CPU > 80 %, disk > 75 % there).

### 4.4 Image signing and the admission check (OPS-9)

- **Signing.** `.github/workflows/container.yml` builds the image on every pull request and pushes it from `main`. A separate job, `sign`, runs only for pushes and is the only job with `id-token: write`. It signs the pushed digest with cosign keyless (Sigstore; the certificate names `container.yml` on `refs/heads/main`), verifies the signature, and attaches an SPDX SBOM as a signed attestation (best effort: an SBOM failure does not block the deploy, a signing failure does).
- **Kyverno equivalent.** App Platform has no admission controller, so `deploy-staging.yml` runs `cosign verify` on `ghcr.io/akinwunmi-akinrimisi/cloudoptics-api:main` before it starts the deployment. An unsigned or foreign image stops the deploy. Limits: App Platform pulls the tag itself a moment later, and a deploy started from the DigitalOcean console skips the check.
- **Verify by hand** (any machine with cosign 2.4 or later):

```bash
IMG=ghcr.io/akinwunmi-akinrimisi/cloudoptics-api
cosign verify $IMG:main \
  --certificate-identity https://github.com/akinwunmi-akinrimisi/cloudboosta-cloudoptics-app/.github/workflows/container.yml@refs/heads/main \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com
cosign verify-attestation $IMG:main --type spdxjson \
  --certificate-identity https://github.com/akinwunmi-akinrimisi/cloudboosta-cloudoptics-app/.github/workflows/container.yml@refs/heads/main \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com > /dev/null && echo "SBOM attested"
```

Images pushed before this change are unsigned; the first push to `main` after it produces the first signed image, which the deploy that follows verifies.

### 4.5 Worker scaling, resource limits and our cost budget (OPS-10 equivalent)

**No queue-based autoscaling.** KEDA does not exist on App Platform, and App Platform autoscaling works on CPU only and only for dedicated-CPU sizes (`apps-d-*`). Our shared sizes scale by hand. Procrastinate is safe with several worker processes or instances: jobs are claimed with row locks, the `lock`/`queueing_lock` keys keep the same work from running twice, and periodic tasks are deferred once per timestamp.

**Sizing.** `CLOUDOPTICS_WORKER_CONCURRENCY` (default 2) is the number of jobs one worker process runs at once. Each slot can hold one bill load in memory, so it follows the instance's memory:

| Worker size (`instance_size_slug`) | Memory | Price/month (5 Nov 2026) | `CLOUDOPTICS_WORKER_CONCURRENCY` |
|---|---|---|---|
| `apps-s-1vcpu-0.5gb` (until 24 Dec 2026) | 512 MiB | $5 | 2 (default) |
| `apps-s-1vcpu-1gb-fixed` (today; one instance only) | 1 GiB | $10 | 2 (default; ADR-029 counts the worker's connections at 2) |
| `apps-s-1vcpu-1gb` | 1 GiB | $12 | 3 to 4 |
| `apps-s-1vcpu-2gb` | 2 GiB | $25 | 6 |
| 2 × `apps-s-1vcpu-1gb` (`instance_count: 2`) | 2 × 1 GiB | $24 | 3 to 4 each |

Change it in `app.yaml` (size or `instance_count`; for the concurrency add `{ key: CLOUDOPTICS_WORKER_CONCURRENCY, value: "4" }` to the worker's `envs`), merge, and run Staging setup. Watch `MEM_UTILIZATION` for a day afterwards: the alert at 85 % is the signal that concurrency is too high for the size. Per-job deadlines (`platform/jobs.py`, 15 min default, 60 min for bill loads and scans) and the bill-size limits (`CLOUDOPTICS_CUR_MAX_*`) bound what one job can take.

**When to scale.** Scale up when the queue query below shows ready jobs older than 30 minutes in `ingestion`, `analysis` or `connections` on two consecutive days, or when the worker's memory alert fires; scale out (more instances) when CPU, not memory, is the limit. Move to DOKS with KEDA when queue-driven scaling is needed (ADR-013).

**Queue depth and age** (run in a worker console, §4.1):

```sql
-- Ready, running and failed jobs per queue, and how long the oldest ready job has waited.
SELECT j.queue_name,
       count(*) FILTER (WHERE j.status = 'todo' AND (j.scheduled_at IS NULL OR j.scheduled_at <= now())) AS ready,
       count(*) FILTER (WHERE j.status = 'todo' AND j.scheduled_at > now())                              AS scheduled,
       count(*) FILTER (WHERE j.status = 'doing')                                                        AS running,
       count(*) FILTER (WHERE j.status = 'failed')                                                       AS failed,
       max(now() - e.at) FILTER (WHERE j.status = 'todo' AND (j.scheduled_at IS NULL OR j.scheduled_at <= now())) AS oldest_ready
FROM procrastinate_jobs j
LEFT JOIN procrastinate_events e ON e.job_id = j.id AND e.type = 'deferred'
GROUP BY j.queue_name ORDER BY ready DESC;

-- What is running now, and for how long.
SELECT j.id, j.queue_name, j.task_name, j.attempts, now() - max(e.at) AS running_for
FROM procrastinate_jobs j JOIN procrastinate_events e ON e.job_id = j.id AND e.type = 'started'
WHERE j.status = 'doing' GROUP BY j.id ORDER BY running_for DESC;

-- Live workers (a worker beats every 10 s; stalled after 120 s).
SELECT id, last_heartbeat, now() - last_heartbeat AS since FROM procrastinate_workers ORDER BY last_heartbeat DESC;
```

**Resource limits in force.** App Platform caps each component at its instance size (a component over its memory is killed and restarted, which `RESTART_COUNT` reports). The application's own limits: worker concurrency, job deadlines, bill-file limits, API rate limits (`CLOUDOPTICS_RATE_LIMIT_*`, RB-13), 10 exports an hour per user and 1M rows / 50 MB per export (RB-15), the per-tenant AWS metrics budget (`CLOUDOPTICS_METRICS_DAILY_BUDGET`).

**Our infrastructure budget (staging, list prices as of 19 Nov 2026; worker size corrected 25 Dec 2026):**

| Item | Size | $/month | Source |
|---|---|---|---|
| `api` | apps-s-1vcpu-1gb-fixed | 10.00 | [App Platform pricing](https://docs.digitalocean.com/products/app-platform/details/pricing/) (updated 5 Nov 2026) |
| `worker` | apps-s-1vcpu-1gb-fixed (since 24 Dec 2026; it was apps-s-1vcpu-0.5gb at $5) | 10.00 | same (last verified 5 Nov 2026; read 25 Dec 2026) |
| `migrate` | apps-s-1vcpu-0.5gb, billed only while it runs (about a minute per deploy) | < 0.10 | same |
| `web` | static site component | 0 to 3 (the page says only apps made solely of static sites are in the free tier; check the first invoice) | same |
| PostgreSQL | db-s-1vcpu-1gb, 1 node, 10 GiB, daily backups included | 15.15 ($0.02254/hour) | [Managed Databases pricing](https://www.digitalocean.com/pricing/managed-databases); the [docs](https://docs.digitalocean.com/products/databases/postgresql/details/pricing/) say "from $15.00" |
| Uptime | 2 checks (1 free per month, then $1 each) | 1.00 | [Uptime pricing](https://docs.digitalocean.com/products/uptime/details/pricing/) |
| Restore test | temporary db-s-1vcpu-1gb for about 1 hour, monthly | about 0.03 | Managed Databases pricing |
| Bandwidth | 150 GiB/month included across the two containers; $0.02/GiB beyond | 0 | App Platform pricing |
| GHCR, GitHub Actions | public repository | 0 | |
| **Total** | | **about $36 to $39** | ADR-013 estimated $35 with the $5 worker |

Budget: **$50/month for staging**. Set a DigitalOcean billing alert at $40 (console → Billing → Billing alerts) so a forgotten restore cluster or a size change is noticed. Production ([ADR-036](adr/036-production-environment.md), RB-25) is budgeted separately: about $53 a month, about $83 with a standby node; the docs/11g §3.2 target of ≤ $5 of our cloud cost per active tenant applies there.

---

### RB-08: Deploy and rollback

**Normal deploy.** Merge to `main` → **Container** builds, pushes and signs `cloudoptics-api:main` → **Deploy staging** verifies the signature, starts a deployment (`force_build`), waits for `ACTIVE`, and smoke-tests `/api/readyz` and `/` (plus `scripts/check-staging-layout.sh` once the app has the `site` component). A deploy redeploys the spec already on App Platform: changes to `infra/digitalocean/app.yaml` (components, routes, env) take effect only when **Staging setup** or `provision.py app` applies it. The `migrate` PRE_DEPLOY job runs `alembic upgrade head` as `doadmin` before the new `api` and `worker` start; if it fails, the deployment fails and the old version keeps serving.

**Deploy by hand:** Actions → Deploy staging → Run workflow (main), or `doctl apps create-deployment $APP --force-rebuild --wait`.

**Watch a deployment:**

```bash
doctl apps list-deployments $APP --format ID,Phase,Progress,Cause --no-header | head -3
doctl apps logs $APP api --type deploy
curl -sSf https://cloudoptics.cloudboosta.com/api/readyz && echo
```

**Roll back.** Decide first whether a migration came in with the bad release (`git log --oneline <good>..<bad> -- apps/api/migrations/versions`).

1. *No new migration:* App Platform rollback, which redeploys an earlier deployment's code and spec (one of the ten most recent successful ones; database data is not touched):
   ```bash
   doctl apps list-deployments $APP --format ID,Phase,Created --no-header   # pick the last good ACTIVE one
   curl -sSf -X POST -H "Authorization: Bearer $DIGITALOCEAN_TOKEN" -H "Content-Type: application/json" \
     -d '{"deployment_id": "<good-id>"}' https://api.digitalocean.com/v2/apps/$APP/rollback
   ```
   (Console: Apps → cloudoptics-staging → Activity → Rollback.) Then revert the bad commit on `main` with a pull request, or the next merge redeploys it.
2. *A new migration came in:* do not roll back the app. The old release's `migrate` job would run `alembic upgrade head` against a database that is already at a revision the old code does not know, and the deployment would fail. Migrations are expand-only (docs/11f §2.4), so roll forward: revert the application change on `main` (keep the migration), let the normal deploy run. If the migration itself is the problem, write a new migration that undoes it.
3. *Pin an exact image* (rare): set `tag: sha-<good commit>` for the image in `app.yaml` on a branch and run `python infra/digitalocean/provision.py app --branch <branch>` with the Staging setup credentials, or run Staging setup from that branch. Put `tag: main` back afterwards.

**Procrastinate schema upgrades (pre then post).** Revisions 0060 (procrastinate 3.12 "pre") and 0061 ("post") must not run in one deploy while procrastinate 3.10 code is still serving. Staging took them in two deploys (20 Dec 2026). A database restored to 0059 or earlier, while the running image is older than 13d6def: run `alembic upgrade 0060`, deploy, then let the next deploy take it to head. A new environment or a restore that runs current code can go straight to head. Each `CONCURRENTLY` step has a 5-minute statement timeout; if one fires, the deploy fails, the old version keeps serving, and re-running Deploy staging repairs and rebuilds the index (`platform/migration_sql.py` `ensure_valid_index`). The next procrastinate bump that ships migrations fails CI (`test_procrastinate_upgrade.py`) until a revision applies them the same way.

**After any rollback:** note it in the incident record (RB-10), check the worker log for jobs that failed during the switch (RB-12), and confirm `/api/readyz`.

### RB-09: Staging setup (what it changes and rotates)

**Actions → Staging setup → Run workflow** (from `main`; inputs: the GitHub environment with the credentials, default `github-pages`; `kms`, `broker_credentials`, `certificate_days` and `delete_broker_user`, see RB-20; the defaults change nothing). Run it when settings change: a new WorkOS or Postmark value, `ALERT_EMAILS`, an `app.yaml` change other than the image, or a key rotation.

| Step | Effect |
|---|---|
| Credential checks | Fails early if AWS, WorkOS or DigitalOcean secrets are missing; checks the Postmark token and the WorkOS API key against their APIs |
| `infra/aws/bootstrap.py` | Template bucket `cloudoptics-public-<account>` and templates (re-uploaded), broker role `CloudopticsBroker`. With `broker_credentials=iam-user` (default): broker user `cloudoptics-staging-broker`, and **rotates its access key on every run** (creates a new key and deletes the older ones). With `roles-anywhere`: **rotates the Roles Anywhere certificate** instead (RB-20). With `kms`: the KMS key for connection secrets |
| `provision.py app` | Renders `app.yaml` (database URLs read from the DigitalOcean API; the existing data key kept), adds the broker key, template URLs, WorkOS and Postmark settings, validates and **replaces the app spec** (this is when alert rules and sizes change), resets the database firewall to "only the app", sets alert recipients and Uptime checks when `ALERT_EMAILS` is set |
| Wait and smoke test | Waits for the new deployment to be `ACTIVE`; checks `/api/readyz`, that sign-in is WorkOS, and that the template is reachable |

Not rotated: database passwords (RB-18), the data key `CLOUDOPTICS_LOCAL_DATA_KEY` (replacing it makes stored External IDs unreadable; once KMS is on it only reads secrets stored before KMS, RB-20), WorkOS and Postmark keys (re-applied from the secrets, which you rotate in RB-18).

Side effect to expect with `iam-user` (none with `roles-anywhere`, whose previous certificate stays valid): between the key rotation and the new deployment going live (a few minutes), the running app holds a deleted AWS key, so validations and syncs fail with an AWS authentication error and retry. Run it outside busy hours and check RB-12 for failed jobs afterwards.

### RB-10: Incident response (staging, practical)

1. **Declare.** Anyone who sees an alert or a report opens an incident note (TODO: where, for example a GitHub issue with the `incident` label in a private repository; never in this public repository) with the time, what is seen and a severity from RB-05. P1 and P2 go to the primary on call (§4.2) by phone as well as email.
2. **Stabilise first.**
   - Bad release → RB-08 rollback.
   - API down, release fine → `doctl apps get $APP`; `doctl apps logs $APP api --type run --tail 300`; is the database up (`doctl databases get $DB`)? Restart by redeploying: `doctl apps create-deployment $APP --wait`.
   - Worker stuck or backlog → RB-12.
   - Abuse or traffic spike → RB-13.
   - Suspected security incident (leaked key, unexpected admin action, failed audit-chain check, cross-tenant data seen) → treat as P1: rotate the affected secret now (RB-18), revoke WorkOS sessions of affected users (WorkOS dashboard → Users → the user → sessions), preserve logs (`doctl apps logs ... > file`, App Platform keeps them only briefly), then follow RB-06.
3. **Communicate.** Design partners hear from us by email within 1 hour for P1 and 4 hours for P2 if they are affected. A personal-data breach starts the 72-hour notification clock (docs/10 A8); involve the escalation contact at once.
4. **Resolve and verify.** `/api/readyz` green, queue drained (RB-12), no new errors in the last 15 minutes of logs.
5. **Review.** Blameless review within 5 working days for P1/P2, with actions as GitHub issues.

### RB-11: Database restore and disaster recovery

**What DigitalOcean gives us.** Daily automatic backups kept 7 days, and point-in-time restore within that window. A restore always creates a **new cluster**; the existing one is never overwritten. [Restore docs](https://docs.digitalocean.com/products/databases/postgresql/how-to/restore-from-backups/). Targets (docs/10 B5): RPO ≤ 24 h, RTO ≤ 8 h.

**Gap against the plan:** docs/09 and docs/10 B5 assume daily snapshots kept 30 days and a weekly encrypted dump in a second region. Staging has 7 days in one region (LON1). Open item for the owner, before production data arrives (RB-31 has the three options): a daily encrypted `pg_dump` to Spaces in AMS3 (recommended for the pilot; RPO about 24 hours), a standing read-only node in another region, or nothing beyond these 7 days in LON1.

**Restore test (monthly, owner approval each time).** `infra/digitalocean/restore_test.py` restores the latest backup into a temporary cluster `cloudoptics-pg-restore-test-<time>`, admits only the runner's address, runs `alembic current`, counts every table, checks that the core tables hold rows, verifies every workspace's audit-log hash chain, records the result and deletes the temporary cluster (also when a step fails). It writes only to the temporary copy, inside a transaction it rolls back. Cost: the temporary cluster for 30 to 60 minutes at $0.02254/hour.

**Not run yet (31 Dec 2026).** The Restore test workflow has never run, and no passing run of the script is recorded, so the restore is unproven on staging; production has no database yet (ADR-036). The first run, and any monthly schedule, need the owner's go-ahead (release checklist, OPS-8); until then the schedule in `restore-test.yml` stays commented out.

```bash
# Read-only preview: which backup, which cluster it would create.
DIGITALOCEAN_TOKEN=... uv run python infra/digitalocean/restore_test.py --plan
# The test (from a machine with the repository and `uv sync` done):
DIGITALOCEAN_TOKEN=... uv run python infra/digitalocean/restore_test.py --output restore-test-$(date +%Y%m).json
```

Or **Actions → Restore test** (type `restore` to confirm; the schedule is commented out until the owner approves a monthly run). The job summary shows pass/fail and timings; row counts stay out of the public logs. Keep the monthly JSON record (with `restore_seconds`, the measured part of the RTO) in the private ops notes. If a run is interrupted, find and delete the leftover: `doctl databases list | grep restore-test` then `doctl databases delete <id> --force`.

**Real restore (data loss or corruption):**

1. Stop writes: scale the worker to zero (console → worker → 0 instances, or `instance_count: 0` via a spec update) and, if the API is writing bad data, put the app in maintenance by rolling back or removing the `api` route. Note the time of the damage.
2. Restore to a new cluster just before that time: console → Databases → `cloudoptics-pg` → Backups → Restore to new cluster (point in time), or `doctl databases create cloudoptics-pg-restored --restore-from-cluster-name cloudoptics-pg --restore-from-timestamp "2026-11-18 09:00:00 +0000 UTC" --region lon1 --size db-s-1vcpu-1gb --version 16 --wait`.
3. Check it as the restore test does (`alembic current`, counts, audit chains), using the owner access in §4.1 on the new cluster.
4. **Re-apply deletions** (ADR-015, docs/10 T13): workspaces or connections deleted after the restore point come back. List completed deletions on the old cluster (as owner: `SELECT set_config('app.scheduler', 'on', false);` then `SELECT tenant_id, kind, target_label, completed_at FROM data_deletion WHERE status = 'completed' AND completed_at > '<restore point>';`) or, if the old cluster is gone, from the "deletion completed" emails in Postmark's activity log; run each again (RB-14).
5. Point the app at the new cluster: rename is not possible, so set `DB_CLUSTER` in `provision.py` to the new name on a branch, run Staging setup from it (it reads the new passwords, sets the firewall and redeploys), then merge the change. Scale the worker back.
6. Keep the old cluster for 7 days for investigation, then delete it. Record RPO (data lost) and RTO (time to service) in the incident review.

**Region outage (LON1):** there is no second-region copy on staging. Recovery would be a fresh `provision.py database` and `app` in another region, with data from the last backup only if DigitalOcean can still restore it. Accepted risk for staging; production needs the second-region dump above.

### RB-12: Worker stuck or backlog

**Signs:** worker `CPU_UTILIZATION` or `RESTART_COUNT` alert, users see "pending" for long, budgets or digests late. Emails whose outcome is unknown (step 6) show in the worker log only, with ids and counts; no alert fires for any of these lines, so look for them by hand every Monday:
- on a Monday, `weekly review for tenant <id>: N email(s) of the week of <date> still 'sending' after 15 minutes: the outcome is unknown, so not sent again (docs/11g RB-12)` (`weekly digest for tenant <id>: ...` while the review is off);
- on any day, `<what> email <ref>: no clear answer (<error type>), so it may have been sent; it is not sent again`;
- `<what> email <ref>: <n> of <m> sent; the others are not tried again, so nobody gets it twice`: an alert sent as one email per reader's currency that went to some readers only (step 6, last paragraph);
- an email whose claim or record failed (a database error): `weekly review for tenant <id>: one person's email could not be made or recorded (<error type>); ...`, `weekly digest for tenant <id>: one person's email could not be claimed or recorded (<error type>); ...`, `monthly report for tenant <id>: one email could not be claimed or recorded (<error type>); ...` or `budget alert <id> for tenant <id> could not be claimed or recorded (<error type>)`; for the other alerts the job fails (step 4). The next run tries it again unless its line is already `sending`, which is step 6's case;
- in the API's log, not the worker's: `after-commit _email_assignee.<locals>.send for assignment <key>, tenant <id> not finished: <error type>`: the assignment was saved, but its email could not be queued (the database was busy or down after the commit), so it has no line and is never sent; tell the assignee by hand if it matters.
- `cur.ingest: <YYYY-MM> of <connection> was skipped (<error type>)`: one AWS bill version our code could not read or store, skipped while the newer months load (RB-01 step 4, CUR-CONTINUE). The customer sees that month's earlier figures, and nothing else tells staff until an alert exists. The line comes back at every 6-hourly poll until the code is fixed, so the last day's log lists every version still skipped. `sync_run` has no cross-workspace read, so take the connection from the line and list its skipped or stopped loads of the last 7 days, as the app role in the worker console (§4.1):
  ```sql
  -- W1 (app role): one connection's bill loads that failed on our side in the last 7 days.
  SELECT set_config('app.scheduler', 'on', false);
  SELECT set_config('app.tenant_id', tenant_id::text, false) FROM cloud_connection
  WHERE id = '<connection-id>';
  SELECT started_at, status, error_detail FROM sync_run
  WHERE connection_id = '<connection-id>' AND job_type = 'cur.ingest' AND error_code = 'internal'
    AND started_at > now() - interval '7 days'
  ORDER BY started_at DESC;
  ```
  One row per poll naming the same `<month>@<executionId>` is a version still skipped: fix it as RB-01 step 4 says.

A worker that dies after it claimed an email, before Postmark's answer was recorded, writes no line at all: its line stays `sending`. After a worker restart, a redeploy or `Stalled job ... queued again` (step 1), run step 6's query: it is the only way to find such a line (until the staff count of ADR-038 §8 is built).

1. Is the worker running? `doctl apps get $APP` (worker instance status) and `doctl apps logs $APP worker --type run --tail 300`. Look for `JobDeadlineError: <task> ran for more than <n> s and was stopped` (deadline), `Stalled job ... queued again`, out-of-memory kills, AWS errors, `still 'sending' after 15 minutes` and `no clear answer` (step 6).
2. Run the queue queries in §4.5 from `doctl apps console $APP worker`. (`oldest_ready` counts from when a job was first queued, so a job retried by hand looks old.) Many ready jobs in one queue with nothing running there → the worker is busy elsewhere or dead; a job running far past its deadline → blocked in a thread.
3. **Mitigate:**
   - Worker dead or wedged: redeploy (`doctl apps create-deployment $APP --wait`). Jobs the old worker held are queued again by `jobs.recover_stalled` within about 10 minutes (at most twice per job; then marked failed).
   - One tenant's huge bill or scan crowding others: it is bounded by the deadlines and `CLOUDOPTICS_CUR_MAX_*`; if it keeps retrying, it fails after its retries. Lower the limit for the period (env var, then Staging setup) if needed.
   - General backlog: raise capacity (§4.5).
4. **Failed jobs:** `SELECT task_name, count(*) FROM procrastinate_jobs WHERE status = 'failed' AND id > (SELECT max(id) - 5000 FROM procrastinate_jobs) GROUP BY 1 ORDER BY 2 DESC;`. Polls re-create most work on their next run (bill polls, health checks, analysis). To run one failed job again, as the app role in the console: `UPDATE procrastinate_jobs SET status = 'todo', attempts = 0, scheduled_at = now() WHERE id = <id> AND status = 'failed';` (only for jobs that are safe to repeat; all Cloudoptics jobs re-read their inputs).
5. Do not delete rows from `procrastinate_jobs` by hand; failed rows are the record.
6. **Emails with an unknown outcome** (ADR-038 §1 and §8). Every email that a later run or a job's retry may try again (the weekly review and the weekly digest; the anomaly, budget, commitment expiry, credits and connection alerts; assignment emails; the monthly report) is claimed in the email log before Postmark is called, so one whose outcome is unknown is never sent again by itself: its line stays `sending`, with the error `outcome unknown: ...`. The worker logs it two ways, with ids and counts only:
   - when it happens: `<what> email <ref>: no clear answer (<error type>), so it may have been sent; it is not sent again` (`<what>` is `weekly review`, `weekly digest`, `anomaly alert`, `budget alert`, `commitment expiry alert`, `credits alert`, `connection alert`, `assignment` or `monthly report`);
   - for the weekly emails, on Monday: `weekly review for tenant <id>: N email(s) of the week of <date> still 'sending' after 15 minutes: the outcome is unknown, so not sent again` (`weekly digest for tenant <id>: ...` while the review is off).

   Those people may or may not have the email: the worker stopped while Postmark was called, or Postmark's answer was unclear (a timeout, a lost connection, a 5xx). As the owner, for that workspace:
   ```sql
   SELECT set_config('app.tenant_id', '<tenant-id>', false);
   SELECT id, kind, dedupe_key, recipients, created_at, error FROM notification
   WHERE status = 'sending' AND created_at < now() - interval '15 minutes';
   ```
   (for one week's review or digest, add `AND dedupe_key LIKE 'digest:<week date>:%'`). Look each address up in Postmark's Activity by the email's tag (`weekly-review`, `weekly-digest`, `anomaly-alert`, `budget-alert`, `commitment-expiry`, `credits-alert`, `connection-alert`, `assignment`, `monthly-report`) and the line's time. Delivered or sent: `UPDATE notification SET status = 'sent' WHERE id = '<id>';`. No trace in Postmark: `UPDATE notification SET status = 'failed' WHERE id = '<id>';`, and the next run sends it where a failure is tried again: the review and the digest that Monday (after Monday they are not sent; the week's actions are on the app's review page), an anomaly or budget alert while its anomaly or month is still open, a commitment expiry at the next refresh, the monthly report on its day (an admin's "Make again and send" sends it too, but never to a reader whose line is still `sending`: the page says delivery to that many recipients cannot be confirmed, and the `report.sent` audit row's `heldBack` counts them). A connection alert and an assignment email are never tried again after a failure, as before, and neither is a credits alert whose threshold was closed: tell the person by hand if it matters. Note the change in the incident record. Never set it to `failed` while Postmark shows it sent: the person would get a second email (for the review, with a second set of links). An error `outcome unknown: postmark_400: ...` (a status Postmark does not document for sending) is checked the same way: with no trace in Postmark, set it `failed`.

   An alert that goes as one email per reader's currency shares one line: when Postmark took some and refused the others, the line is `sent` with the error `partly sent (<n> of <m>): ...`, and the refused ones are not tried again, so nobody gets it twice (ADR-038 §8). The readers it names did not get that alert. When Postmark took some and another's answer never came, the line stays `sending` with the error `outcome unknown (<n> of <m> sent): ...`: set it `sent`, never `failed`, since `failed` sends it again to every reader, those who have it included. The worker logs either case as `<what> email <ref>: <n> of <m> sent; ...`. When Postmark refused one reader's address as inactive and the others' emails certainly failed, nobody got it: the line is `failed`, and the next run tries it again for everyone (the inactive address is refused again, nothing more).

   **Inactive addresses.** Postmark refuses an address it has marked inactive (a hard bounce, a spam complaint or a manual suppression) with `422`, `ErrorCode` 406. That line is `skipped` with the error `inactive recipient: postmark_422: 406: ...` and is not tried again (an alert's next event is sent as usual). For the weekly review and the weekly digest (one line per person and week, shared by both), in later weeks the workspace's line for that address is `skipped` with `inactive recipient: Postmark refused this address before`, without calling Postmark, until the person's address changes. To send to the same address again, first reactivate it in Postmark (the server's Suppressions tab, or Postmark's support for a spam complaint), then, as the owner for that workspace:
   ```sql
   SELECT set_config('app.tenant_id', '<tenant-id>', false);
   UPDATE notification SET error = 'reactivated: ' || error
   WHERE kind IN ('weekly_review', 'weekly_digest') AND status = 'skipped'
     AND error LIKE 'inactive recipient:%'
     AND recipients = ARRAY[lower('<address>')];
   ```
   The log carries no address, so take it from Postmark's Suppressions list; the review stores addresses in lower case, and `lower(...)` matches it however it is written. The next week's review or digest goes to it (that week's line stays skipped; the week's actions are on the app's review page). `test_review.py::test_rev_ac1_the_runbook_lets_a_reactivated_address_have_the_review_again` and `test_email_once.py::test_once_the_digest_rests_an_inactive_address_until_the_runbook_lifts_it` run this SQL as written here.

### RB-13: Rate limiting and abuse

**How it works** (WBS API-8): fixed one-minute windows in `rate_limit_counter`, shared by every API instance. Per signed-in user 300/min, per workspace 1,000/min, per client address on public routes 60/min (sign-in config, dev token) and 20/min on the stack callback. A limited request gets `429` with `code: rate_limited`, `Retry-After` and `RateLimit` headers. The client address is App Platform's `do-connecting-ip` header; `X-Forwarded-For` is never trusted.

**Diagnose:**

```sql
-- Busiest buckets in the last 5 minutes (user:<id>, tenant:<id>, ip:<route>:<hash>).
SELECT bucket, sum(hits) AS hits, max(window_start) AS last
FROM rate_limit_counter WHERE window_start > now() - interval '5 minutes'
GROUP BY bucket ORDER BY hits DESC LIMIT 20;
```

Addresses are stored hashed, so the counter shows which route is hit, not who; `doctl apps logs $APP api --type run` shows request lines (method, path and status; the query string is not logged, §4.1).

**Mitigate:**
- A legitimate customer hitting limits (a script, a big team): raise `CLOUDOPTICS_RATE_LIMIT_TENANT_PER_MINUTE` or `..._USER_PER_MINUTE` for the api component (console → api → Environment variables, which redeploys; record it, and put it in `app.yaml` by PR if it should stay: the next Staging setup run removes a console value, RB-18).
- Abuse by a signed-in user: remove them from the workspace (Settings → Users & roles, or ask the workspace admin), and in WorkOS delete or block the user and revoke their sessions.
- Abuse from addresses on public routes: lower `CLOUDOPTICS_RATE_LIMIT_PUBLIC_PER_MINUTE` / `..._CALLBACK_PER_MINUTE`. App Platform has no IP block list; a CDN/WAF in front (Cloudflare, docs/10) is the long-term answer.
- Gap: workspace `status = 'suspended'` exists in the schema but is not enforced by the API yet.

### RB-14: Data deletion requests (ADM-7)

**Self-service (preferred):** a workspace admin uses Settings → Workspace → Danger zone:
- *Delete a connection's data*: the connection must be disconnected; the admin types its AWS account ID; runs at once (`POST /v1/tenants/{t}/connections/{id}/delete-data`).
- *Delete the workspace*: the admin types the workspace name; it runs after the grace period (`CLOUDOPTICS_TENANT_DELETION_GRACE_DAYS`, 7 days) and any admin can cancel until then (`POST` / `DELETE /v1/tenants/{t}/deletion`). Admins are emailed when it is scheduled, cancelled and completed.

**A request by email** (an admin who cannot sign in, or a regulator-driven request):
1. Verify the requester is an admin of that workspace (their WorkOS identity and membership), or get written authority from one. Log the request and the verification in the private ops notes.
2. If they can sign in, walk them through the self-service steps. If not, a staff member acts only through break-glass (RB-16), never by direct SQL deletes.
3. A request to delete a **person's account** (not a workspace) is not built (ADR-015): remove their memberships, delete the user in WorkOS, and record it; `app_user` and audit rows stay until the retention purge is built. Say so in the reply.

**Check progress and the certificate:**

```sql
-- As owner (§4.1). FORCE row-level security applies to doadmin too: scope to the workspace first.
SELECT set_config('app.tenant_id', '<tenant-id>', false);
SELECT id, kind, target_label, status, scheduled_for, completed_at, verification
FROM data_deletion WHERE tenant_id = '<tenant-id>' ORDER BY requested_at DESC;
```

`verification` holds the per-table counts before and after; it is the certificate of deletion (also in the audit log as `connection.data_deleted` / `tenant.data_deleted`). A `failed` row means rows were left: the job rolled back and retried 3 times; check the worker log for `privacy:deletion.run`, fix, and the next `deletion.poll` picks it up while it is `scheduled` (reschedule with `UPDATE data_deletion SET status = 'scheduled' WHERE id = '<id>' AND status = 'failed';` as owner).

**What stays:** the audit log (ADR-015), `data_deletion` records, backups until they age out (7 days on staging). The customer's own AWS stacks are theirs to delete; the completion email lists them.

### RB-15: Exports

- Up to 50,000 rows an export is made in the request (`201`); larger exports go to the `exports` queue (`202`, task `export.generate`) and show progress. Limits: 1M rows, 50 MB compressed, 10 exports an hour per user; files expire after 7 days (`410`) and `export.expire` deletes them daily. Only the user who made an export can download it, and membership is re-checked on download.
- **Stuck export** (`queued` or `running` for more than 30 minutes): check the `exports` queue (§4.5) and the worker log for `export.generate`. A worker restart re-queues it (RB-12); otherwise the user can start a new one.
- **Failed export:** usually the row or size cap; the user narrows the date range or grouping. Any other failure logs `export <id> failed: <error type>` in the worker (a database error adds its SQLSTATE and constraint, §4.1).
- **Status by hand:** in a worker console or as owner, scoped to the workspace (`SELECT set_config('app.tenant_id', '<tenant-id>', false);`), then `SELECT status, count(*) FROM export_job GROUP BY 1;`.
- Files are workspace data: they are removed with the workspace (RB-14).

### RB-16: Break-glass access (ADM-6)

Staff read a workspace's data only through support access (ADM-6, PRD FR-SEC-07; apps/api/src/cloudoptics/support/, migration 0035), never by SQL. Who: an address in CLOUDOPTICS_PLATFORM_ADMIN_EMAILS, with a verified email, signed in with MFA. Open it in the staff console (Staff → Support access; POST /v1/admin/support-access) with the workspace, a reason (at least 10 characters), the support ticket reference and 15 to 120 minutes (default 60). The workspace's admins are emailed, and support_access.granted (reason, ticket, end time) goes into the workspace's audit log and the platform log. While it lasts, the staff member sees the workspace's viewer pages read-only: GET and HEAD, in a read-only transaction; anything else is refused with support_read_only. Each request is recorded, and a request that cannot be recorded is refused. End it when the ticket is answered (End; POST /v1/admin/support-access/{id}/end, which logs support_access.ended with the request count); otherwise it lapses at its end time. Note the grant in the ticket. The owner database access in §4.1 is for platform repair (queues, migrations, restores), not for reading a customer's data; every use is recorded in the incident or change note.

### RB-17: MFA lockout

Workspaces can require MFA (`mfaRequired`). The API checks the user's enrolled WorkOS authentication factor (cached 60 s) and answers `401 mfa_required` on workspace routes without it; an admin cannot turn the requirement on from a session without MFA (`409 mfa_not_enabled`).

- **User lost their authenticator:** verify the person (a call or video with a known admin of their workspace; never on email alone). In the WorkOS dashboard (the environment of `WORKOS_CLIENT_ID`) → Users → the user → remove the authentication factor and revoke sessions. They enrol a new factor at the next sign-in. Record who verified and when.
- **The only admin is locked out and the workspace requires MFA:** same factor reset in WorkOS; the admin enrols again and signs in. Changing `tenant.mfa_required` directly in the database is break-glass only (RB-16) and must leave an audit entry.
- **Everyone suddenly gets `mfa_required`:** check the WorkOS API key works (Staging setup does this) and the API logs for errors from `/user_management/users/{id}/auth_factors`; a wrong or revoked key looks like "no factor".

### RB-18: Secret rotation (staging)

Rotate on schedule (RB-04 periods), when someone leaves, and at once on suspected exposure. Every secret lives in GitHub environment secrets (logs are public, so never as variables) and, after Staging setup, as encrypted App Platform values.

**Never type a setting into the DigitalOcean console.** App Platform keeps console values in the app spec, and every Staging setup and Production setup run sends the whole spec, so:

- a setting that neither the spec nor `provision.py`'s `RUNTIME_PLAIN` / `RUNTIME_SECRET` carry is removed, and the run's log names it (`settings removed from the app (not carried): api:KEY, …`);
- a console change to a value the spec sets is put back to the spec's value, and the log names it too (`settings put back to the app spec's value (changed in the console): api:KEY, …`);
- a carried setting typed as an **app-level** variable (App-Level Environment Variables, which reach every component and the static sites' builds) is moved onto `api` and `worker`, with its type (a secret stays encrypted) and scope `RUN_TIME`, and the app-level copy goes (`moved from the app's level to api and worker`). Only a value the running app could see moves (scope `RUN_TIME` or `RUN_AND_BUILD_TIME`, App Platform's default); a `BUILD_TIME` one never reached the app, so it is removed and named, not turned on;
- a switch value typed in the console (below) is read as the app reads it (`yes`/`no`, `on`/`off`, `1`/`0`, `t`/`f`, `y`/`n`, any case, nothing around it), written back as `true` or `false` and named (`switch values written back as true or false`). A value the app would refuse (it could not start with it, so no running deployment has it) is taken off, so the switch is off, and named in a warning (`switch values the app would refuse, taken off the app`); the run goes on. An encrypted value cannot be read and is kept as it is.

The log prints names, never values. Where a setting belongs:

- **The same in every environment and public** (tuning, public URLs, the switches not listed below): both app specs, `infra/digitalocean/app.yaml` and `app.production.yaml`, in one pull request (ADR-036 keeps them equal). A spec change reaches staging at the **next Staging setup run**, not on merge: Deploy staging only redeploys the spec already on App Platform. Production gets it with the next promotion.
- **Secret, personal or different per environment**: a GitHub secret or variable of the environment, carried to the API and the worker as in the table below. Staging setup reads the environment chosen by its `environment` input: **`github-pages` by default**. Production setup reads `production`.
- A run that does not supply one keeps the value already on the app, so deleting the GitHub secret does not take it off the app: replace it with the new value, or, to remove it altogether, delete the GitHub secret first and then delete the variable on the app's `api` and `worker` components **in the DigitalOcean console** (deleting there is safe, the next run does not undo it; typing there is not).

| GitHub name in Staging setup's environment (`github-pages` by default; production: `PRODUCTION_` + the same name, RB-25) | Kind | App setting (API and worker) |
|---|---|---|
| `WORKOS_CLIENT_ID` | variable or secret | `CLOUDOPTICS_WORKOS_CLIENT_ID` |
| `WORKOS_API_KEY` | secret | `CLOUDOPTICS_WORKOS_API_KEY` |
| `POSTMARK_API` | secret | `CLOUDOPTICS_POSTMARK_SERVER_TOKEN` |
| `POSTMARK_FROM` | variable or secret | `CLOUDOPTICS_EMAIL_FROM` |
| `PLATFORM_ADMIN_EMAILS` | secret (addresses) | `CLOUDOPTICS_PLATFORM_ADMIN_EMAILS` |
| `FX_RATE_OWNER_EMAILS` | secret (addresses) | `CLOUDOPTICS_FX_RATE_OWNER_EMAILS` (empty: the staff above, ADR-010) |
| `FX_FEED_URL` | secret (a keyed feed puts its key in the URL, for example ExchangeRate-API's `/v6/<key>/latest/USD`) | `CLOUDOPTICS_FX_FEED_URL` (empty: no reference feed, ADR-010) |
| `JIRA_CLIENT_ID` | variable or secret | `CLOUDOPTICS_JIRA_CLIENT_ID` (ADR-033 §8) |
| `JIRA_CLIENT_SECRET` | secret | `CLOUDOPTICS_JIRA_CLIENT_SECRET` |
| `CLOUDOPTICS_ANTHROPIC_API_KEY` (production: `PRODUCTION_ANTHROPIC_API_KEY`) | secret | `CLOUDOPTICS_ANTHROPIC_API_KEY` (unused while `NARRATIVE_ENABLED` is off, O11). Not `ANTHROPIC_API_KEY`: that is the repository secret the Claude GitHub App's setup asks for (CI's own key), and Staging setup would read it whenever its environment held none |
| `MAP_GATE_EXCLUDED_WORKSPACES`, `COSTMAP_DEPLOY_WORKSPACES`, `COSTMAP_MOVES_WORKSPACES`, `COSTMAP_ROUNDTRIP_WORKSPACE` | secret (workspace ids: each step's settings are printed in the public log, and only secrets are masked) | the same names with `CLOUDOPTICS_` in front |
| `BILLING_STRIPE_SECRET_KEY`, `BILLING_STRIPE_WEBHOOK_SECRET`, `BILLING_PAYSTACK_SECRET_KEY`, `BILLING_PAYSTACK_WEBHOOK_SECRET` (optional: kept only after RB-26's staging check), `BILLING_DESIGN_PARTNERS` | secret (test keys and webhook secrets; the design partners' workspace ids, comma-separated) | the same names with `CLOUDOPTICS_` in front (ADR-032 §10) |
| `BILLING_CATALOGUE_JSON`, `BILLING_DESIGN_PARTNER_UNTIL` | variable (the vendors' price ids and plan codes, public; the partners' last free day, `YYYY-MM-DD` in UTC) | the same names with `CLOUDOPTICS_` in front (ADR-032 §1, §7) |
| `JIRA_ISSUES`, `COSTMAP_MOVES`, `DATA_LOCATION`, `FX_STALE_ALERTS`, `MAPPING_RELOAD_ENABLED`, `NARRATIVE_ENABLED`, `WEEKLY_REVIEW`, `BILLING_ENABLED` | variable, `true` or `false` (the switches below) | the same names with `CLOUDOPTICS_` in front |
| `CLOUDOPTICS_DO_OAUTH_CLIENT_ID`, `CLOUDOPTICS_DO_OAUTH_CLIENT_SECRET` (secret), `CLOUDOPTICS_GCP_WORKLOAD_PROVIDER`, `CLOUDOPTICS_GCP_SERVICE_ACCOUNT_PROJECT` | as named | the same names; staging only until other clouds reach production (PRD Phase 7) |
| none: made by the run | | the broker's credentials, role ARN, template URLs and KMS key (`infra/aws/bootstrap.py`); Azure's certificate (`infra/azure/entra_certificate.py`, staging); database URLs and the data key (from the cluster) |

**Switches each environment turns on by itself.** Each is off until its environment's GitHub variable says `true`; a variable never set leaves the setting off the app, so the code's default (off) applies.

| Switch (GitHub variable) | App setting | What it turns on |
|---|---|---|
| `JIRA_ISSUES` | `CLOUDOPTICS_JIRA_ISSUES` | Jira issues from a recommendation (ADR-033 §8; needs the Jira client ID and secret above) |
| `COSTMAP_MOVES` | `CLOUDOPTICS_COSTMAP_MOVES` | the architecture moves, for the workspaces in `COSTMAP_MOVES_WORKSPACES` (ADR-023 §6) |
| `DATA_LOCATION` | `CLOUDOPTICS_DATA_LOCATION` | the data-location map and region planner (ADR-035) |
| `FX_STALE_ALERTS` | `CLOUDOPTICS_FX_STALE_ALERTS` | the stale exchange-rate email (ADR-010) |
| `MAPPING_RELOAD_ENABLED` | `CLOUDOPTICS_MAPPING_RELOAD_ENABLED` | the automatic reload after a bill-mapping change (RB-02, ADR-035) |
| `NARRATIVE_ENABLED` | `CLOUDOPTICS_NARRATIVE_ENABLED` | the report's wording by Claude (O11; needs `CLOUDOPTICS_ANTHROPIC_API_KEY`) |
| `WEEKLY_REVIEW` | `CLOUDOPTICS_WEEKLY_REVIEW` | the founder weekly review in place of the weekly digest (ADR-038; before it goes on, the Monday checks in RB-12) |
| `BILLING_ENABLED` | `CLOUDOPTICS_BILLING_ENABLED` | plans and billing, test mode (ADR-032 §11). Set the billing secrets and the real `BILLING_CATALOGUE_JSON` first: with it on, the app refuses to start in staging or production without the Stripe secret key and webhook secret, the Paystack secret key, a real catalogue and `PLATFORM_ADMIN_EMAILS` (ADR-032 §10). With it `true`, the run's first step stops, naming each of those GitHub names that is missing, before anything is rotated or written. That is stricter than the app (a value still on the app but no longer in GitHub stops it too), and it cannot see a `BILLING_ENABLED` set on the app but not in GitHub: keep GitHub complete |

- **Switch on (staging):** Settings → Environments → `github-pages` (Staging setup's default) → Variables → add the variable with the value `true`; then run Staging setup. The run puts it on the API and the worker as a plain value.
- **Switch off:** set the same variable to `false`, then run Staging setup. Deleting the variable does **not** switch it off: a run without it keeps the value already on the app.
- **Production:** the same with `PRODUCTION_` + the name (for example `PRODUCTION_DATA_LOCATION`) in the `production` environment, then Production setup with `release: current` (RB-25). Staging can be on while production stays off.
- **Not one of these:** the AWS access alert (`CLOUDOPTICS_OURSIDE_ALERTS`, RB-34) is on in staging and production because their `CLOUDOPTICS_ENVIRONMENT` says so, with no GitHub variable; production needs `PRODUCTION_PLATFORM_ADMIN_EMAILS` for it.
- A switch variable is `true` or `false` (any case, spaces around it ignored). Any other value stops the run in its first step, "Check the credentials are present", before anything is created, rotated or written: no new broker key, no database change, nothing on App Platform. `provision.py` checks again with the same rule. The message names the variable, never its value. A new switch needs a line in `provision.py` (`RUNTIME_SWITCHES`) and both setup workflows; CI fails until a new `bool` setting has a route or a recorded reason to live in the specs (`test_provision.py`, `SPEC_SWITCHES`).

| Secret | How to rotate | Downtime |
|---|---|---|
| AWS broker key (`cloudoptics-staging-broker`) | Run Staging setup: it creates a new key, deletes the old and deploys it. Gone once Roles Anywhere is on (RB-20 step 6) | A few minutes of AWS errors (RB-09) |
| Roles Anywhere certificate and key | Staging setup with `broker_credentials=roles-anywhere`, before `certificate_days` (default 30) runs out | None |
| KMS key (`alias/cloudoptics-staging-secrets`) | Automatic yearly rotation by KMS; old versions keep decrypting | None |
| AWS admin key used by Staging setup (`AWS_ACCESS_KEY_ID`/`AWS_SECRET_ACCESS_KEY`) | IAM → the admin user → create a second key → update both GitHub secrets → run Staging setup to prove it → deactivate, then delete the old key | None |
| WorkOS API key | WorkOS dashboard (same environment as the client ID) → API Keys → create → update `WORKOS_API_KEY` → Staging setup (it checks the key) → revoke the old key | None |
| DigitalOcean token (`DIGITALOCEAN_TOKEN`) | DigitalOcean → API → Tokens → new token with the same scopes (apps, databases, uptime, monitoring) → update the secret in every place that has it (`github-pages`, Staging setup's default environment; `staging`; the repository secret) → run Deploy staging by hand to prove it → delete the old token | None |
| Postmark server token (`POSTMARK_API`) | Postmark → the server → API Tokens → add a token → update the secret → Staging setup (it checks the token) → delete the old token | None (emails are logged, not sent, if it is missing) |
| Jira app secret (`JIRA_CLIENT_SECRET`) | Atlassian developer console → staging's app → its settings: a new secret → update the GitHub secret → Staging setup → connect a test site to prove it | Jira calls may be refused until the deploy is live; grants are kept (only `invalid_grant` ends one, ADR-033 §8) |
| Anthropic API key (`CLOUDOPTICS_ANTHROPIC_API_KEY`) | Anthropic Console → API keys → create (with a monthly spend limit) → update the GitHub secret → Staging setup → disable the old key | None (reports fall back to template text) |
| Keyed rate feed (`FX_FEED_URL`) | The provider's dashboard: a new key → update the GitHub secret with the new URL → Staging setup → revoke the old key | None (the feed is reference only) |
| Staff and rate-owner addresses (`PLATFORM_ADMIN_EMAILS`, `FX_RATE_OWNER_EMAILS`) | Not credentials: when someone leaves, update the secret and run Staging setup the same day | None |
| Database app password (`cloudoptics_app`) | `doctl databases user reset $DB cloudoptics_app` then run Staging setup at once (it reads the new password and redeploys) | API and worker fail until the deploy is live (about 5 minutes) |
| Database owner password (`doadmin`) | `doctl databases user reset $DB doadmin`, then Staging setup (the `migrate` job uses it) | None for users; the next deploy needs the new value |
| Data key (`CLOUDOPTICS_LOCAL_DATA_KEY`) | Not rotatable: it reads External IDs stored before KMS. Turn KMS on and re-encrypt (RB-20); afterwards it is no longer needed | |
| GHCR, signing | No secrets: `GITHUB_TOKEN` and keyless signing | |

After any rotation: smoke test (`/api/readyz`, sign in, one connection Check), and note the date in the private rotation tracker.

### RB-20: Secrets under KMS and broker credentials from Roles Anywhere (ADR-007)

The full owner steps, in order, with costs, are in the ADR-007 amendment. In short, one Staging setup run each:

| # | Inputs | Result |
|---|---|---|
| 1 | `kms=optional` | KMS key created; new secrets encrypted under it |
| 2 | (none) | In the worker console: `python -m cloudoptics.connectors.reencrypt`, then `--check` until it exits 0. The hourly job does the same |
| 3 | `kms=required` | API and worker refuse to start without KMS |
| 4 | `broker_credentials=roles-anywhere` | Trust anchors, profile and certificate; the app uses Roles Anywhere |
| 5 | (none) | Check a connection on staging; CloudTrail shows `CreateSession`. To go back: `broker_credentials=iam-user` |
| 6 | `broker_credentials=roles-anywhere`, `delete_broker_user=true` | IAM user and its key deleted, and taken off the app |
| 7 | `broker_credentials=roles-anywhere`, every 3–4 weeks | New certificate before the old one expires |

**All AWS calls fail with `RolesAnywhereError`:** the message says why. `expired`: run step 7 now. `HTTP 403 Untrusted certificate`: the anchor no longer holds the certificate's CA (two rotations without a deployment going live); run step 7. `AccessDenied` on the broker role: check its trust policy names both anchors (re-run step 4). To stop a leaked certificate at once: disable its trust anchor in IAM Roles Anywhere, then run step 7.

**`InvalidCiphertextException` or `AccessDeniedException` from KMS** (the log reads `ClientError (InvalidCiphertextException, Decrypt)`, or `GenerateDataKey` when storing): the key policy must name `CloudopticsBroker` (re-run with `kms` set), and the key must be enabled. A ciphertext copied between workspaces fails this way by design.

### RB-21: Google Cloud connections (ADR-019)

**Set up (once per environment):** `PROJECT_ID=<our project> AWS_ACCOUNT_ID=<broker account> ./infra/gcp/setup.sh` in Cloud Shell, then add the two printed settings (`CLOUDOPTICS_GCP_WORKLOAD_PROVIDER`, `CLOUDOPTICS_GCP_SERVICE_ACCOUNT_PROJECT`) as GitHub **variables** in the `github-pages` environment and run Staging setup, which puts them on the API and worker (a value set by hand in App Platform is replaced on the next run). `CLOUDOPTICS_GCP_QUERY_PROJECT` is optional (default: the same project). Nothing is secret; there is no key to rotate. Use a project that holds nothing else: the broker can impersonate every service account in it.

**One service account per connection.** Connecting creates `co-<12 hex>@<project>.iam.gserviceaccount.com` (audit `gcp.service_account_created`); disconnecting deletes it (`gcp.service_account_deleted`), so whatever the customer shared with it stops working at once. If Google could not be reached, the audit says `gcp.service_account_delete_failed`, `gcp_connection.service_account_state` is `delete_pending`, and the delete is retried at the connection's or workspace's data deletion. To find leftovers: list the project's service accounts (`gcloud iam service-accounts list --project <project> --filter="email~^co-"`) and compare with `SELECT service_account_email FROM gcp_connection WHERE service_account_state = 'active'` (owner SQL); delete any account not in the list. An account created by a request whose database commit then failed has no grants and is safe to delete.

**Raising the service account quota.** Each live connection uses one account; deleted ones do not count. In the console, IAM & Admin, Quotas & System Limits for the project, filter "Service Account Count", tick it and choose Edit quota (or Request adjustment); give the new limit and the reason ("one service account per customer connection"). If the console offers no edit, open a Google Cloud support case. Check the count monthly; ask for more at 80%. When it is full, new connections fail with 503 "Cloudoptics has reached its Google Cloud limit for connection accounts" and nothing is written.

**Capping the query bill.** Queries run in our project, at our cost. Set the BigQuery custom quotas on it (IAM & Admin, Quotas): "Query usage per day" for all of Cloudoptics, and "Query usage per day per user", which applies to each service account and so to each connection. Over the cap, queries fail with `quotaExceeded` (shown as a failed `cur.ingest`) until the next day. Each query is also capped by `CLOUDOPTICS_GCP_MAX_BYTES_BILLED` (20 GiB).

| Symptom (check or `sync_run.error_code`) | Cause | Fix |
|---|---|---|
| `federation` / `GcpNotConfigured` | The settings are not set | Set them and redeploy |
| `federation` / `invalid_grant` or `PERMISSION_DENIED` | The pool's AWS provider does not admit the broker role (wrong account, or the broker role was renamed), or the project-level Workload Identity User binding is missing | Re-run `infra/gcp/setup.sh`; check the broker works for AWS first (RB-20) |
| `federation`: "still being set up" | A just-created account is not visible yet (Google: 60 s or more) | Check again in a minute |
| `federation` / `ServiceAccountUnavailable`, or 503 on connect | The service account quota is full, or the broker lacks Create Service Accounts | Raise the quota (above), or re-run setup.sh |
| `dataset` / `accessDenied`: "finish step 2" | The customer has not shared the dataset with this connection's account (or shared it with another workspace's) | Ask them to follow step 2 with the account the page shows |
| `billing_account` / `AccountInUse` | The billing account is proven in another workspace | As for AWS accounts (ADR-017): disconnect it there or invite the person |
| `billing_account` error "finish step 2 for every dataset it reads" | A FOCUS view whose source datasets are not shared with the account | Share the detailed export's dataset too |
| `query_jobs` error, "on Cloudoptics' side" | Job User for the project's service accounts is missing | Re-run setup.sh (step 4) |
| `query_jobs` error, "finish step 3" | The connection uses its own query project and has no Job User there | The customer grants BigQuery Job User there, or connects again without a query project |
| `cur.ingest` `quotaExceeded` | Our custom query quota is reached | Wait for the next day, or raise the quota after checking why |
| `cur.ingest` detail `too_large: ...` | A period's query would scan more than `CLOUDOPTICS_GCP_MAX_BYTES_BILLED` (20 GiB) or return more than 500,000 groups | Check the table is the FOCUS export (partitioned) and not a copy; raise the limit only after checking the cost |
| Batch failed with `fx` error | A non-USD bill and no Cloudoptics rate nor Google rate for those days | Staff set the rate (Exchange rates page), then Reload bills |
| `cost.reconcile` mismatch | BigQuery's total changed since the load (Google restates until the invoice closes) | The next 6-hourly poll reloads it; Reload bills to do it now |

Who pays: by default queries run in our project; `sync_run.scope.bytesBilled` shows each run's bytes and `est_customer_api_cost_usd` is 0. A connection with its own query project pays for its queries, and the estimate shows its share.


### RB-22: DigitalOcean connections (ADR-021)

Symptoms, fixes and owner steps are in `apps/api/src/cloudoptics/providers/digitalocean/README.md`. In short: a `failed` connection whose "Read the team" check says the token was not accepted means the customer deleted the token or it expired, and they use **Replace token…**; a `degraded` one is missing a read scope (costs still load). Never ask a customer for their token or print one: the checks say what it can do.

**Signed-in connections ("Connect DigitalOcean", OAuth, since 20 Nov 2026).** The Connections page shows **Reconnect** instead of Replace token. Tokens are checked hourly and renew about every 23 days (`connectors:connections.refresh_tokens`, one connection at a time under a row lock). A `failed` connection with the check "Renew access" (`last_error.code = refresh_refused`) means DigitalOcean refused the refresh token, usually because the customer removed Cloudoptics in DigitalOcean: the admins were emailed, and an admin uses **Reconnect** (history stays). A renewal job retrying with `server_error` or `network:…` is DigitalOcean's token endpoint being down; nothing changes until it answers. Sign-in errors at onboarding: "expired or was already used" (click again; states are single-use, 10 minutes, per admin and workspace) and `oauth_refused` (check `CLOUDOPTICS_DO_OAUTH_CLIENT_ID` / `_SECRET` and the registered callback URL `https://cloudoptics.cloudboosta.com/app/connect/digitalocean/callback`). Setup, the owner steps and the one-hour scope test: the same README. Never print an access or refresh token.

### RB-23: Azure connections (ADR-020)

**Set up (once per environment):** the owner steps in ADR-020 (the Cloudoptics app, the deployer
app with its GitHub federated credential, four GitHub variables), then Staging setup with
`azure_certificate=true`. **Rotate** with the Roles Anywhere certificate (`certificate_days`).
Details per check: `apps/api/src/cloudoptics/providers/azure/README.md`.

| Symptom (check or `sync_run.error_code`) | Cause | Fix |
|---|---|---|
| `consent` "could not sign in" (AADSTS700027 / 7000215) | Our certificate expired or is not on the app | Staging setup, `azure_certificate=true` |
| `consent` AADSTS700016 / 65001 | The customer's admin has not consented | They open the consent link (Set up again shows it) |
| `ownership` error | The storage account lacks the `cloudoptics-verify` tag with this connection's code | They run the Cloud Shell script again |
| `ownership` "another workspace" | The scope is verified in another workspace (ADR-017) | Disconnect it there or invite the person |
| `blob_reader` / `cur.ingest` `AuthorizationPermissionMismatch` | No Storage Blob Data Reader on the container | The script; role assignments take up to 10 minutes |
| Batch failed with `fx` error | A non-USD bill, no Cloudoptics rate and no `x_BilledCostInUsd` | Staff set the rate, then Reload bills |
| `cost.reconcile` mismatch | Microsoft restated the month after the run | The next daily run reloads it; Reload bills to do it now |

Azure does not charge for these calls. Cost Management queries are limited per customer directory (QPU quotas; a 429 is retried after the wait Azure gives).

**"Connect Azure" (sign in with Microsoft, since 20 Nov 2026).** Needs ADR-020 owner steps 7-8
(the Web redirect URI `<app URL>/connect/azure/callback` and the delegated permission Azure
Service Management `user_impersonation`); the button hides itself while the client ID or the
certificate is missing. The customer's token is held only encrypted in `oauth_state.token_enc`
for at most 15 minutes and is cleared before Create's first call; `signin.purge` (every 5
minutes) wipes any left by abandoned sign-ins. Never print a token: the audit row
(`connection.created` with `method: sign_in`, or `connection.signin_failed`) and
`azure_connection.setup_log` list each call and its result.

| What the customer sees (`code`) | Cause | Fix |
|---|---|---|
| "expired or was already used" (`signin_state`, `signin_session`) | States are single use, 10 minutes, per admin and workspace; sessions 15 minutes | Click Connect Azure again |
| `signin_refused` | Microsoft refused the code: wrong redirect URI on the app, the delegated permission missing, or our certificate (log line "the code was refused (AADSTS…)") | Owner steps 7-8; certificate as above |
| Consent page says the app is unverified or needs admin approval | Tenant allows consent only to verified publishers (publisher verification pending, owner step 9) | An admin consents, or the customer uses Deploy to Azure under "Set it up yourself" |
| `missing_role_rights` "can't assign roles on this subscription" | The user is Contributor without User Access Administrator or RBAC Administrator | Sign in as an Owner, or send the Deploy to Azure link to one |
| `missing_write_rights`, `missing_billing_rights` | No write access to the subscription; no enrollment writer (EA) or billing account owner (MCA) | Same: someone with the role |
| `account_in_use` | Another workspace has the subscription verified (ADR-017) | Disconnect it there or invite the person |
| `signin_principal` | Our service principal was not found in the directory yet (just created) | Wait a minute and try again |
| `azure_error` on a step | Azure refused or failed one call | Sign in again and Create: finished steps are found, not made twice |
| Check access: `blob_reader` or `cost_reader` errors right after Create | Role assignments can take up to 10 minutes | Check again later |

### RB-24: Load test at 3x volume and the 24-hour soak on staging (owner action; ADR-028)

PRD v2 3a-2 and the §8 bar ("Overview loads in under 2 seconds for 13 months of data at 3 times expected volume"). Every pull request already runs the performance gate on a seeded copy (`perf-gate` in CI) and the scripts can be rehearsed for free on a runner (Actions → **Load and soak (manual)**, `target: runner`). This runbook is the part only the owner may start: load on staging.

**What it costs.** The API, worker and database are already paid monthly and nothing is resized by this runbook, so compute adds **$0**. Traffic: the 3x load test sends about 171 requests a minute for about 13 minutes, the soak about 23 a minute for 24 hours; at an assumed 15 KB a response that is well under 1 GiB in all, inside the 150 GiB a month App Platform includes ($0.02 per GiB beyond). GitHub Actions minutes are free on this public repository. The seeded workspaces use about 4.7 GB of the database's 10 GiB disk until they are purged (step 11). Storage autoscaling (step 2) costs nothing unless it adds disk; disk it adds stays and is billed at DigitalOcean's database storage price, so check that price before turning it on. WorkOS test users: couldn't check whether they count towards a paid tier; check the WorkOS dashboard's billing page first. **Expected total: $0** if autoscaling never triggers.

**What it does to staging.** Staging is slower during the runs and may answer 5xx if a limit is reached. The database allows 22 connections. Since PR #203 the API opens at most 6 per API instance (12 during a deploy, old and new instance side by side), 6 for the worker, and with the migrate job and one admin session the budget is 20 of 22 (ADR-029 §2). A request that waits 5 s for a connection gets a 503 "busy" answer with `Retry-After: 5` instead of reaching the database (ADR-029 §4); k6 counts those (`busy_answers`) and the wait itself (`db_wait_ms`, ADR-028 §5). The soak takes about 24.5 hours.

1. **Approval, window and notice.** Agree a window when no design partner needs staging; note it in the change record. Tell staging's users (design partners and the team) at least a day ahead: when it starts, that staging will be slow or briefly unavailable for about 25 hours, and when it ends.
2. **Disk (control panel → Databases → `cloudoptics-pg`).** Turn on **storage autoscaling** for the cluster (the resize page: a threshold of 15 to 95% of the disk, 80% when not given; increments of 10 to 500 GiB; "It runs without downtime"). Then work out the projected peak: the disk used now (Insights) plus the seed (step 4 prints it: about 4.7 GB at `--scale 0.33`) plus about 2 GB of WAL from the bulk load (`max_wal_size` is 1 GB by default and "a soft limit; WAL size can exceed `max_wal_size` under special circumstances, such as heavy load", PostgreSQL 16 docs). **Stop if that passes 70% of the disk** (7.5 GB of 10 GiB) and ask the founder: the founder decided on 24 Dec 2026 that staging runs at `--scale 0.33` with no disk resize (ADR-028 §7.1), so a projection over 70% needs a new decision, a smaller `--scale` or a larger disk. Autoscaling is the safety net, not the plan. DigitalOcean's limits and resize pages say nothing about what happens when a managed database's disk fills, so never go near it.
3. **Test users (WorkOS dashboard, the staging environment).** Turn on email-and-password sign-in if it is off. Create **at least 4** users on an address you control, e.g. `loadtest-1@<your domain>` (never a real person's address), all with one long random password. Each user may send 300 requests a minute (`rate_limit_user_per_minute`); the spike sends about 600 Overview requests a minute, so with 2 users it would be throttled by our own limit and measure that instead of the app. Leave refresh-token rotation as it is (exchanges with the client secret do not rotate by default; k6 relies on that).
4. **The workspace list (your machine, no database needed).** From `apps/api`, with one `--member-email` per test user:
   ```sh
   uv run python -m cloudoptics.perf.seed --database-url postgresql://localhost/none --dry-run \
     --scale 0.33 --no-users --member-email loadtest-1@<domain> --member-email loadtest-2@<domain> \
     --member-email loadtest-3@<domain> --member-email loadtest-4@<domain> \
     --manifest staging-workspaces.json
   ```
   It prints the plan (81 workspaces: 16 per tier and the XL one, about 13.9 million cost rows, its size) and writes the list. Never commit the file.
5. **Secrets (GitHub → Settings → Environments → `staging`).** `LOAD_TEST_WORKSPACES` = the file's content, `LOAD_TEST_PASSWORD` = the test users' password, `WORKOS_API_KEY` and `WORKOS_CLIENT_ID` (as in Staging setup), and **`DIGITALOCEAN_MONITORING_TOKEN`**: a new DigitalOcean token (API → Tokens → custom scopes) with the `monitoring:read` scope only, read by the soak verdict for the API's memory and restarts. It is an environment secret of `staging`, not a repository secret; never use the deploy token `DIGITALOCEAN_TOKEN` for this. Without it the verdict says "incomplete".
6. **Sign the test users in once** (creates their user rows): Actions → Load and soak (manual) → Run workflow from `main`: scenario `signin`, target `staging`, confirm `load staging`.
7. **Seed staging** from the worker's console, so the database firewall stays "only the app" (§4.1). Same arguments as step 4, without `--dry-run`, with the database's exact host:
   ```sh
   doctl apps console $APP worker
   HOST=$(python -c "import os, urllib.parse; print(urllib.parse.urlsplit(os.environ['CLOUDOPTICS_APP_DATABASE_URL']).hostname)")
   python -m cloudoptics.perf.seed --database-url "$CLOUDOPTICS_APP_DATABASE_URL" --allow-host "$HOST" \
     --scale 0.33 --no-users --member-email loadtest-1@<domain> --member-email loadtest-2@<domain> \
     --member-email loadtest-3@<domain> --member-email loadtest-4@<domain>
   ```
   It writes through the app role (row-level security applies) and prints one line per workspace. It writes the XL workspace first, so the roughly 4 GB of other workspaces written after it most likely push the XL data out of the database's 1 GB of memory before step 9 reads it. Away from this machine it refuses without an explicit `--scale`, makes and writes one month at a time (the database has one vCPU and 22 connections; leave `--jobs` out), refuses more than 16 million rows without an explicit `--max-rows`, checks the server it actually reached is `$HOST`, and never runs where `CLOUDOPTICS_ENVIRONMENT` is `production`. If the console drops, run it again: it skips what is there. Check the disk again afterwards against step 2's projection. The full 3x dataset does not fit (ADR-028 §7.1); this is expected volume with full-size workspaces, including the XL one (founder decision 24 Dec 2026: `--scale 0.33`, no disk resize).

   **Residual risk: the production refusal trusts the console.** The seeder refuses production by reading `CLOUDOPTICS_ENVIRONMENT` where it runs. A laptop has no such setting: run from a laptop with `--allow-host` naming the production cluster's host, and with a trusted-source exception that lets the laptop reach that cluster, it would seed the production database. The risk is low today (there is no production database yet, and the cluster's firewall admits only the app), and the rule that keeps it low: **never add a trusted-source exception for a laptop to the production cluster.** Seed only from staging's worker console, as above.
8. **Connections, during every staging run below** (the load test, the spike and each soak leg). From a second worker console, record the count once a minute and **cancel the run if it reaches 20** (22 allowed, less the console's own and one spare):
   ```sh
   python - <<'PY'
   import os, time, psycopg
   url = os.environ["CLOUDOPTICS_APP_DATABASE_URL"].replace("postgresql+psycopg://", "postgresql://", 1)
   peak = 0
   while True:
       with psycopg.connect(url) as c:
           n = c.execute("SELECT count(*) FROM pg_stat_activity WHERE datname = current_database()").fetchone()[0]
       peak = max(peak, n)
       print(time.strftime("%H:%M"), n, "peak", peak, "CANCEL THE RUN" if n >= 20 else "", flush=True)
       time.sleep(60)
   PY
   ```
   The count includes this check's own connection. Record the peak for each run.
9. **Load test, then spike.** Run the workflow with scenario `load-3x`, target `staging`, confirm `load staging` (about 15 minutes), then `spike` (about 4 minutes). load-3x must be the first run after step 7: nothing else (no spike, smoke or soak leg, nobody opening the XL workspace) may read the XL workspace between the seed and it. Watch the app's Insights (API CPU and memory), the database's CPU and step 8's count. Cancel the run if errors pass 5% for a minute (k6 also stops itself), database CPU stays above 80% for 5 minutes, or connections reach 20. The job summary and the `load-staging-leg-1` artifact hold the k6 summary. **Check the runner's round trip:** k6 runs on a GitHub-hosted runner, not in Lagos, so its Overview threshold is 1,750 ms, not 2,000 (ADR-028 §5: three waves × (150 ms from Lagos − 70 ms from the runner)). Staging is served through App Platform's built-in CDN, powered by Cloudflare (DigitalOcean docs), so the runner's TCP connection ends at the nearest Cloudflare edge, a few ms away: `http_req_connecting` measures that hop, not London, and must not be used here. In the k6 summary, read **`http_req_waiting{kind:setup}`, its `min`**: the time to first byte of the fastest of setup's requests (`/readyz`, then `/v1/me` for each test user, all before any load starts), which goes runner → edge → the app in London → back. It also includes that request's own time in the app (a few ms for `/readyz`), so it slightly over-estimates the round trip. If it is below 70 ms, the runner was closer to London than assumed and 1,750 ms is too loose: recompute 2,000 − 3 × (150 − that value) and judge `overview_ms` against it. If it is 70 ms or more, keep 1,750 ms. Either way the over-estimate leaves the bar at most about 10 ms too loose; record the value in step 11.4. (Its threshold, `min<1000`, is there so the summary shows it; a failure there means staging was unreachable or broken, not slow.) **Record the day of the month** next to `overview_ms{tier:xl}`'s max: the Overview reads more as the month fills (14% more blocks on the 31st than on the 24th in CI's dataset, ADR-028 §4.2), so run load-3x in a month's last 3 days at least once before the pilot. **Read the XL workspace's cold first load.** Once every test user is signed in and before any load starts, k6's setup() loads the XL Overview twice: `xl_setup_overview_ms{view:first}` is the first read of the XL data since the seed, `xl_setup_overview_ms{view:second}` the same Overview again straight after, from memory. Both are end to end from the runner (three waves of round trip, the app's work and the database's time). load-3x holds the first to 2,760 ms: the accepted 2,400 ms of database time plus 3 × (70 ms round trip + 50 ms of app work) (`xlFirstBarMs` in workload.json). If this step's round trip was below 70 ms, recompute 2,400 + 3 × (that value + 50) and judge the first view against that. A cold first view reads two months from disk and is clearly slower than the second: in CI the XL workspace's cold database time was 3 to 10 times its warm time (ADR-028 §6.3). If the first view is less than 1.5 times the second, the XL data was still in memory: record "not cold" in step 11.4, and the cold first load stays unmeasured for 11.5. Record both views in step 11.4. **Read the wait for a connection and the busy answers** (ADR-028 §5): load-3x fails if any request got a busy answer (`busy_answers` count 1 or more), if `db_wait_ms`'s p95 reached 250 ms (ADR-029 §9), or if 1% or more of the successful answers came without their `db-wait` (`db_wait_missing`: the header was lost on the way, so the p95 would be judged on no data); the spike records them without failing on them. Known limitation (PR #218's review): a request that timed out waiting for a connection gets the busy answer without `db-wait`, so `db_wait_ms` leaves out the longest waits when the pool is full; until 3a-HOLD-2, read it with `busy_answers` (each busy answer is a wait of about 5 s the p95 does not show). Record `busy_answers`' count and `db_wait_ms`'s p95 and max for both runs in step 11.4. A busy answer in the spike is a finding even though the run passed: a request found no connection for 5 s, its pool (3 request connections per API instance, ADR-029 §2) or the job queue's full, or the database had no slot left (ADR-029 §4).
10. **Soak.** Scenario `soak-24h`, target `staging`, confirm `load staging`. It runs as five legs of about 4 h 50 min one after another, then **Soak verdict**: passed, failed (with what), or incomplete (what couldn't be checked). It reads every leg the plan made: a leg without a readable k6 summary, a staging job that did not end `success`, a DigitalOcean series that does not cover the whole run or holds a value that is not a number all make it "incomplete", never "passed". A restart reading above 0 is "couldn't check": DigitalOcean does not document what the value counts, so look at the API's restarts in the app's Insights for the run's dates. The verdict also lists, under "recorded", the busy answers added up over the legs (`busy_answers`) and the worst leg's p95 wait for a connection (`db_wait_ms`); they do not change the verdict, but record them in step 11.4, and any busy answer is a finding for the owner. A failed leg stops the rest.
11. **Afterwards, in the same window.**
    1. Purge the seeded workspaces from the worker console (the same command as step 7 with `--purge`; it deletes only workspaces whose id and name the seeder made, and prints how many). Staging's seed made no sign-in users (`--no-users`), so there are none to delete.
    2. Give the disk back: plain VACUUM "will not return the space to the operating system" (PostgreSQL 16 docs, routine vacuuming). As the database owner (`doadmin`, from the control panel's connection details; add your address to the cluster's trusted sources for the session and remove it afterwards), run `VACUUM (FULL, ANALYZE)` on `cost_daily`, `cost_reconciliation`, `billing_file`, `ingest_batch`, `recommendation`, `credit_balance`, `tag_set`, `cloud_account`, `cloud_connection`, `notification_preference`, `membership` and `tenant`. VACUUM FULL "requires an `ACCESS EXCLUSIVE` lock on the table it is working on" (staging pauses on that table meanwhile) and "extra disk space for the new copy of the table" (after the purge, only the real data). Check the disk is back near step 2's starting figure.
    3. Delete or disable the WorkOS test users, and delete `LOAD_TEST_PASSWORD` (and `DIGITALOCEAN_MONITORING_TOKEN`, or revoke it in DigitalOcean) if you will not run again soon. Tell staging's users the window is over.
    4. Record the k6 summaries, the soak verdict, the connection peaks, every run's `busy_answers` count and `db_wait_ms` p95 and max, the disk peak and the dashboards' peaks in the release notes and in ADR-028 §6.
    5. **3a-2 is done only when both hold:** the staging run passed (load-3x and spike within their thresholds, the soak verdict "passed"); and the XL workspace's cold first load stays within the accepted ~2.4 s (founder decision 24 Dec 2026). CI's gate fails the XL workspace's cold Overview above 53,000 blocks read but only reports its cold time, with a warning above 3,000 ms: on a CI runner that time measures the runner's disk (ADR-028 §4.2). This run is the cold-time verdict: step 9's `xl_setup_overview_ms{view:first}`, read from a cold first view, within its 2,760 ms threshold (or step 9's recomputed figure). It is end to end, so the database's share can only be smaller. `overview_ms{tier:xl}`'s max under load is not the cold time: by then the data is warm, and the figure includes the network and queueing behind other requests. Record it as a conservative upper bound for an XL Overview under load. What "3x" means for staging is decided (founder decision 24 Dec 2026: `--scale 0.33`, no disk resize, ADR-028 §7.1). Until then 3a-2 stays "partial" in docs/prd-trace.yaml.

**If a threshold fails.** `overview_ms` or cost requests over their threshold: open the `perf-gate` artifact of the latest CI run for the slowest statement and its plan, and RB-03. Busy answers, a `db_wait_ms` p95 at 250 ms or more, or connections near 20: the connection budget (ADR-029 §2 and §4; the API's log names the route of each wait over 250 ms). `db_wait_missing` at 1% or more: successful answers came without `Server-Timing` (a proxy or the CDN dropping it, or the API's middleware), so that run's `db_wait_ms` cannot be judged; find where the header is lost before rerunning. `/readyz` slow or failing: the database itself, since `/readyz` has its own connection (ADR-029 §5). Memory growth: a leak; capture `doctl apps logs $APP api` around the growth and open an issue.

### RB-19: Security-audit follow-ups

The Sprint 6 audit (security-audit run 1, report kept outside the repository) had no confirmed findings: every candidate was left as "needs validation" because no target code could be run in a sandbox. Fixes have shipped for the leads in #76 (deploy guards: owned template URLs, push-only staging deploys, secrets-only setup, no public dev-auth port), #77 (MFA policy enforced), #78 (stack callback cannot act on the External ID alone; links expire) and #83 (bounded worker work per tenant, leads 11 to 17).

Still open (owner checks, outside the code):

| Check | Where | Owner |
|---|---|---|
| WorkOS MFA settings match the product promise (factor types, enrolment) | WorkOS dashboard | TODO |
| Fork pull requests need approval before workflows run; required reviewers on the `staging` and Staging setup environments | GitHub → Settings → Actions, Environments | TODO |
| No credentials in the Variables tab of any environment | GitHub → Settings → Environments | TODO |
| `cloudoptics-public-<account>` bucket is ours, and nothing refers to the old `cloudoptics-public` name | AWS S3, repository search | TODO |
| Branch protection on `main` (README "Repository settings to apply") | GitHub | TODO |
| Validate each lead that is still "needs validation" with a running copy, or mark it resolved by the fix PRs, in the audit report | Audit report | TODO |

When a new lead is reported (audit, disclosure, dependency alert): log it privately, triage within 24 hours, fix within the docs/10 A8 SLAs (Critical 7 days, High 30, Medium 90), and add a regression test with the fix.

### RB-26: Billing alerts: an event not applied, a plan change's outcome not known (Paystack; ADR-032)

Billing is off by default and in test mode (ADR-032 §11). These alerts start only once it is on. They go to `CLOUDOPTICS_PLATFORM_ADMIN_EMAILS`, with the subject "Cloudoptics billing: …". An alert names the provider, a reference and, for a plan change, the checkout id. It never names the customer or carries an event body. Work from the Paystack dashboard of the environment's own Paystack account (test mode on staging). Keep the incident note (RB-10) to subscription codes, event ids and checkout ids: never paste a customer's email or name into GitHub.

**Three queries** (review round 6). Run them as the owner (RB-11's connection), in a read-only transaction (`BEGIN READ ONLY;` first, `ROLLBACK;` after), for each subscription in question, with its code, its customer's code and its plan's code (`PLN_…`) from Paystack. They find a workspace through every record that can name it: its plan (R1), its checkouts and changes (R2) and what we hold or did about the subscription (R3). A new workspace whose first payment still waits for its subscription has no plan, so no account names its customer: only R2 shows it.

```sql
-- R1. The payer's workspaces that have a plan.
SELECT tenant_id, plan, status, subscription_ref, cancel_at_period_end
FROM billing_account WHERE provider = 'paystack' AND customer_ref = '<customer code>';

-- R2. Every checkout and change on that plan that may be the payer's: paid by the customer,
--     made in one of R1's workspaces, or not paid here yet (its payer is not known until it
--     is): open, or lapsed here ('expired') within the last 72 hours. A Paystack payment can
--     be made just before its checkout lapsed here, and Paystack retries its webhook for 72
--     hours. The app counts such a checkout for those 72 hours only (review round 7).
SELECT tenant_id, id, kind, status, customer_ref, subscription_ref, starts_at, created_at
FROM billing_checkout
WHERE provider = 'paystack' AND price_ref = '<plan code>'
  AND (customer_ref = '<customer code>'
       OR tenant_id IN (SELECT tenant_id FROM billing_account
                        WHERE provider = 'paystack' AND customer_ref = '<customer code>')
       OR (kind = 'checkout' AND customer_ref IS NULL
           AND (status = 'open'
                OR (status = 'expired'
                    AND coalesce(expires_at, created_at + interval '30 minutes')
                        > now() - interval '72 hours'))))
ORDER BY created_at;

-- R3. What we hold or did about the subscription: the workspace whose plan it is, a checkout
--     or change that names it, a deleted workspace's tombstone, our calls to end it.
SELECT 'account' AS found, tenant_id::text AS who, status AS what, updated_at AS at
FROM billing_account WHERE provider = 'paystack' AND subscription_ref = '<subscription code>'
UNION ALL
SELECT 'checkout', tenant_id::text, kind || ' ' || status, created_at
FROM billing_checkout WHERE provider = 'paystack' AND subscription_ref = '<subscription code>'
UNION ALL
SELECT 'tombstone', deletion_id::text, kind, created_at
FROM billing_tombstone WHERE provider = 'paystack' AND ref = '<subscription code>'
UNION ALL
SELECT 'task', kind || ' ' || reason, status, created_at
FROM billing_task WHERE provider = 'paystack' AND ref = '<subscription code>';
```

**Whose is it?** Go down this list and stop at the first that applies. **Never end a subscription bound to another workspace, or one a payment may still bind.**
1. R3 shows `account` or `checkout`: a workspace holds it (its plan, a paid checkout, a refused one or a change). It is that workspace's. Do not end it. Report the event to engineering.
2. R3 shows `tombstone`, or a `task` `end_subscription`: our side ended it, or owes its end (a deleted workspace's, or a duplicate). In Paystack its status should be `non-renewing`. If it is still `active` and the task is `failed`, end it (below). Nothing else. A `non-renewing` status alone does not mean our side ended it: a payer who cancels on Paystack's page makes it `non-renewing` too, and it stays theirs (review round 7). Only R3 says what our side did.
3. R2 shows a `checkout` that is `open` or `paid` with no `subscription_ref`, created before the subscription: a payment may still bind it. **Do not end it.** An `open` one lapses 30 minutes after it was created, so look again then. For an `expired` one (R2 lists those that lapsed in the last 72 hours) created before the subscription, open Paystack's **Transactions** and search its reference `co-<its id>`: if that payment succeeded and was made by this customer, or names no customer, it may bind the subscription, so do not end it either; report it to engineering. The app asks Paystack the same (Verify Transaction) and holds the subscription back only then, or while Paystack does not answer. 72 hours after it lapsed, or after it was paid if that was later, it holds nothing back, here or in the app. One that lapsed more than 72 hours ago but was paid since is not in R2: step 4 finds its payment by time.
4. In Paystack, open the payments of the customer (**Transactions**, filtered by the customer) and look for a successful one a few seconds before the subscription was created. Its reference `co-<checkout id>` names our checkout, and R2 names that checkout's workspace. If such a payment exists, the subscription is that payment's. Do not end it; report it to engineering.
5. R2 shows a `change` of one of R1's workspaces to that plan, `starting`, with `starts_at` on the subscription's next payment day: that change is still being made and may take it. Look again in an hour.
6. Otherwise it is not ours to keep. If R2 shows a `scheduled` change to that plan on the same day with another `subscription_ref`, it is that change's duplicate: **end it** (below). If its first payment was already taken (its next payment date has passed), refund that charge.

**Trigger A: "an event could not be applied"** (`event_failed`). The reference is the event type and id. The event was tried 8 times, 2 minutes apart, and never applied.

- **`subscription.create`**: a subscription no workspace holds, which was not ended as a change's duplicate. That happens when two of one payer's plan changes are alike (the same plan, due the same renewal day: Paystack charges every subscription at one time of day), or when a payment on its plan never bound it.
  1. In Paystack: **Subscriptions** → search or filter (plan, creation date) → open the subscription. Note its code, customer, plan, status, creation time and next payment date. Then **Subscribers** → that customer → **Recent Subscriptions**, for every subscription the payer has.
  2. Run R1, R2 and R3 for it, and go down "Whose is it?". A payment that never bound it (3 or 4) is reported to engineering, who apply the event again once the cause is fixed: never bind it by hand in SQL.
- **`charge.success`**: a payment whose subscription never arrived, or never bound. In Paystack, look for a subscription of that customer on the paid plan created after the payment. If one exists, run the three queries for it: R3 empty and R2 showing this payment's checkout `paid` with no `subscription_ref` means the binding failed. Report it to engineering. If none exists after a day, refund the payment and tell the customer.

**Trigger B: "a plan change's outcome is not known"** (`change_unknown`). The reference is the workspace's old subscription, and the checkout id is the change's. Paystack did not say whether the change made a new subscription. Open both in Paystack: the old one (by its code), and every subscription of the same customer on the new plan created since the change was requested (Subscribers → the customer → Recent Subscriptions).

Before the table, find which new-plan subscription is **this change's**. The payer may have bought the same plan in another workspace, due the same renewal day: that is another workspace's purchase, never this change's. Run R1, R2 and R3 for each new-plan subscription and go down "Whose is it?". Strike each that another workspace holds (1), that our side ended (2), or that a payment may bind (3 and 4). Only one left over, with R2 showing this change's row (`kind` `change`, the alert's checkout id), is "the new-plan one" below. If more than one is left, or you cannot tell, change nothing and report it to engineering.

Keep exactly one of this workspace's subscriptions that will charge, and never enable the old one while this change's new one is `active`:

| Old one | This change's new one | Do |
|---|---|---|
| `active` | none | Nothing to end: the change was not made. The customer can make it again (Settings → Plan and billing). |
| `active` | `active` | **End the new one**, or both charge. |
| `non-renewing` | `active` | **End the new one**, then ask the customer to keep their plan (Settings → Plan and billing: this enables the old one again), and to make the change again. |
| `non-renewing` | none | The plan ends at its period end. Ask the customer to keep it (Settings → Plan and billing), as for "a plan change could not be undone". |
| cannot be read | any | Wait and look again; change nothing until both are read. |

**Ending a subscription in the Paystack dashboard** (Paystack Support, "Subscriptions and Plans", read 30 Dec 2026):
1. Open **Subscriptions**, select or search for the subscription and click it. From **Subscribers**, the customer's **Recent Subscriptions** → **View Subscription** leads to the same page. One customer can hold several subscriptions (one per workspace) and the same plan twice, so check the subscription code before going on.
2. Click **Cancel Subscription** at the bottom of the right side.
3. Check its status: `non-renewing`, "currently active, but we won't be charging it on the next payment date". Paystack sends `subscription.not_renew` now and `subscription.disable` on the next payment date (Paystack, Subscriptions). Both name a subscription no workspace holds, so each may end in Trigger A again. If the code is the one you ended, note it in the incident and do nothing more.

**Before setting the optional Paystack webhook signing secret** (ADR-032 §5 and owner action 3; review round 7). The app checks `x-paystack-signature` (HMAC-SHA512 of the body with the secret key, docs-v2 Webhooks) unless a signing secret is set. With one set, it accepts only `Paystack-Signature`, computed as paystack.com/docs describes (HMAC-SHA512 of `t.body` keyed with the whole `whsec_` secret, `t` within 300 seconds). That page answers 403 to automated reads, so nobody here has confirmed those three details on a page they could read. If any is wrong, every Paystack webhook is refused (401) while the secret is set. So keep one set only after this check has passed on staging, in test mode, and set one for live mode only after that:
1. Make the test-mode signing secret (Paystack dashboard, API Configuration, Webhook Signing Secrets) and store it as the secret `BILLING_PAYSTACK_WEBHOOK_SECRET` of the `github-pages` environment (Staging setup's default; RB-18). Run Staging setup.
2. Send a test-mode webhook: the dashboard's test webhook if it offers one, else pay a staging checkout with Paystack's test card (it sends `charge.success`).
3. Read the API's log for the webhook route. Accepted: `billing: paystack webhook accepted (<event type>, paystack-signature)`. Refused: `billing: paystack webhook refused: <reason>` (for example `no signature matches`). The lines name the event type, the header and the reason only, never a secret, a signature or a body.
4. Accepted with `paystack-signature`: the signing secret may stay. Refused (`no signature matches`), or no line within 10 minutes:
   - If you think the value itself was wrong (for example the live one was pasted), you may replace the GitHub secret with the test-mode `whsec_` value once, run Staging setup, and send the test webhook again. A value the run supplies replaces the one on the app. The log cannot tell a wrong value from a signature the app computes differently from Paystack: both say `no signature matches`.
   - If it is refused again, remove it as RB-18 removes a setting: delete the GitHub secret first, then delete `CLOUDOPTICS_BILLING_PAYSTACK_WEBHOOK_SECRET` from the app's `api` and `worker` components in the DigitalOcean console. Deleting there is safe: nothing supplies it, so the next run does not put it back (never type a value there). A run keeps a carried value it was not given, so deleting the GitHub secret alone changes nothing. The app then goes back to `x-paystack-signature` (`accepted (<event type>, x-paystack-signature)`).
   - Replacing it with the Paystack secret key (`sk_test_…`) does not work: the setting must start with `whsec_` (the app does not start otherwise), and the app checks `x-paystack-signature` with the secret key only while the signing-secret setting is empty.

   Paystack retries undelivered webhooks for 72 hours, so the refused ones arrive again once it is fixed or removed: do this the same day. Report the refusal to engineering.
5. Live mode (production) only after this passed: the live signing secret is `PRODUCTION_BILLING_PAYSTACK_WEBHOOK_SECRET` in the `production` environment, checked the same way after Production setup.

Until that check has passed, only `x-paystack-signature` is used. The code stays fail-closed: with the secret set, a webhook without a good `Paystack-Signature` is refused, never let through on the other header.

Sources (read 30 Dec 2026): Paystack Support, "Subscriptions and Plans", https://support.paystack.com/en/articles/2133058; Paystack, Subscriptions (statuses; "Cancelling a subscription will also trigger events"), https://docs-v2.paystack.com/docs/payments/subscriptions/. Read again 31 Dec 2026 (review round 6): Paystack, Subscriptions (`non-renewing`: "currently active, but we won't be charging it on the next payment date"; `subscription.create`, then `charge.success` when the subscription came from a payment); the queries above are run against these states by `tests/test_billing_change_outcomes.py` (`test_rb26_…`). Read 31 Dec 2026 (review round 7): Paystack, Webhooks ("In live mode, we'll send webhooks every 3 minutes for the first 4 tries, then we switch to sending hourly for the next 72 hours"; test mode "hourly for the next 72 hours"; a delivery fails without a `200 OK`), https://docs-v2.paystack.com/docs/payments/webhooks/; Paystack, Transaction API, Verify Transaction (`GET /transaction/verify/:reference`, "Confirm the status of a transaction"), https://docs-v2.paystack.com/docs/api/transaction/. Read again 31 Dec 2026 (review round 8): the same page's example answer has `data.paid_at` (`"2022-08-09T14:21:32.000Z"`), the time the app's 72 hours run from when it is later than the lapse; it documents no lifetime for a transaction or its `authorization_url`.

### RB-27: Exchange rates stale (ADR-010)

**What runs.** Exchange rates are set by hand by Cloudoptics staff (ADR-010). `fx:fx.stale_alert` runs each working day at 08:15 Lagos time (queue `notifications`). With `CLOUDOPTICS_FX_STALE_ALERTS` on (GitHub variable `FX_STALE_ALERTS`, RB-18; off by default) it emails each rate owner (`CLOUDOPTICS_FX_RATE_OWNER_EMAILS`, else every `CLOUDOPTICS_PLATFORM_ADMIN_EMAILS` address), one email each, when a currency and basis's manual rate in force is more than 3 working days old. Working days are Monday to Friday in Lagos; public holidays count as working days, so the alert comes a day early rather than late. The reference feed (`fx:fx.fetch`, daily 06:00 UTC, only with `CLOUDOPTICS_FX_FEED_URL` set) is used only for a currency that never had a manual rate, always shown as estimated; it never makes a manual rate fresh.

**Signs.**
- The email "Exchange rates more than 3 working days old" (Postmark tag `fx-stale-rates`), listing each stale currency, basis, date and age, with a link to the staff Exchange rates page (`/staff/rates`).
- That page: a row with the badge "Stale" (in words and colour), and the line "1 rate is stale." or "N rates are stale."
- Worker log lines (warnings, printed as the bare message):
  - `fx stale-rate email <Lagos date> not sent: <error type>`: Postmark refused one owner's email (RB-29).
  - `fx stale-rate email <Lagos date>: no clear answer (<error type>), so it may have been sent; it is not sent again`: that owner may have it (RB-29 step 3).
  - `fx stale-rate alert for <date>: N of M emails sent`: the others wait for the next working day.
  - `fx stale-rate alert for <date>: no rate owner or staff address to email`: neither setting holds an address, so nothing is sent.
  - `fx stale-rate alert for <date>: out of time after N of M emails`.
  - No email went to anyone, and Postmark certainly did not take any (a refusal, or no connection made): the job is tried twice more, 10 minutes apart, then logs `Job fx:fx.stale_alert[<id>](timestamp=…) ended with status: Error, …` with `StaleAlertNotSentError` (`sent to nobody`). An unknown outcome or an inactive address is not tried again: the next working day's run alerts again for a rate still stale.
- With the switch off nothing alerts: look at the page each working morning.

**What customers see meanwhile.** A day without a rate of its own uses the newest earlier manual rate for up to 5 days, shown as estimated ("≈" before the amount). After 5 days that currency has no rate: amounts stay in USD and say so (for example "$1,234.00 (no NGN rate)"), and budgets in that currency are not checked at a made-up rate. Nothing is shown as zero. Over a weekend the alert can come after the 5 days have run out (a Wednesday rate is stale on the next Tuesday, 6 days later; ADR-010), so on Mondays look at the page before the alert.

**Steps.**
1. Find the stale rates: the staff page, or F1 below.
2. Take the new rate from its source and note the source in `sourceNote`.
3. Set it. The staff page has no form yet (WBS ADM-10): staff signed in with MFA send `POST /v1/admin/fx/rates` to the API with this body (rates are local currency per 1 USD):
   ```json
   {"currency": "NGN", "basis": "official", "rate": "1530.25", "rateDate": "2026-12-31", "sourceNote": "where the rate came from"}
   ```
   - **The Lagos date rule.** Ages, "today" and the page's dates are Lagos dates (UTC+1, no daylight saving). Without `rateDate` the API dates the rate with today's date in UTC, which from 00:00 to 01:00 Lagos time is still yesterday: the rate would start a working day old. Always send `rateDate`, the Lagos date the rate takes effect. A date before today's UTC date needs a `reason` (use it to give past days a rate after a gap). A rate dated after today in Lagos is not in force, not listed and not used until that date.
   - **The 5% confirm rule.** A rate more than 5% away from the previous manual rate for that currency and basis, or from the feed's rate, is refused with `409`: "The new rate differs from the previous rate (…) by +6.2%. Check it and resend with confirm set to true." Check the figure against the source; if it is right, send the same body with `"confirm": true`. A move of more than 10% is recorded with `second_approval_required` in the platform audit log. The second person's approval is not built yet (ADM-10): tell the founder the same day.
4. Check: the page shows the row "Up to date" with 0 working days, and F1 shows the new date. Pages convert amounts when they are read (`fx/shown.py`), so nothing needs recomputing.
5. A stale rate and no email: F2 shows whether the job ran (it reports `succeeded` also when the switch is off or nothing was stale); F3 shows what each alert reported. Then the log lines above, and RB-29.

Run F1 and F2 as the app role in the worker console (§4.1); F3 as the owner (§4.1), in a read-only transaction (`BEGIN READ ONLY;` first, `ROLLBACK;` after).

```sql
-- F1 (app role): each currency and basis's manual rate in force today (Lagos) and its age in
--     working days, counted as the staff page counts it (stale when more than 3).
WITH today AS (SELECT (now() AT TIME ZONE 'Africa/Lagos')::date AS d),
in_force AS (
  SELECT DISTINCT ON (currency, basis) currency, basis, rate, rate_date
  FROM fx_rate, today
  WHERE source = 'manual' AND rate_date <= today.d
  ORDER BY currency, basis, rate_date DESC, created_at DESC, id DESC)
SELECT f.currency, f.basis, f.rate, f.rate_date,
       (SELECT count(*) FROM generate_series(f.rate_date + 1, t.d, interval '1 day') AS g(day)
        WHERE extract(isodow FROM g.day) < 6) AS working_days
FROM in_force f, today t
ORDER BY f.currency, f.basis;
```

```sql
-- F2 (app role): the stale-rate alert job's last ten runs and how each ended.
SELECT j.id, j.status, j.attempts, min(e.at) AS queued_at, max(e.at) AS last_event
FROM procrastinate_jobs j JOIN procrastinate_events e ON e.job_id = j.id
WHERE j.task_name = 'fx:fx.stale_alert'
GROUP BY j.id ORDER BY j.id DESC LIMIT 10;
```

```sql
-- F3 (owner): the alerts that went: the Lagos date, the stale rates, the emails sent and owners.
SELECT target_id AS lagos_date, occurred_at, jsonb_array_length(after -> 'rates') AS stale_rates,
       after -> 'sent' AS sent, after -> 'recipients' AS owners
FROM audit_log
WHERE tenant_id IS NULL AND action = 'fx_rate.stale_alert'
ORDER BY id DESC LIMIT 10;
```

### RB-28: Price catalogue refresh failure (cost map prices; ADR-024 §3.2)

**What runs.** Public AWS prices are read from **our** AWS account (the broker's own session, so customers pay nothing and see no call): the Price List `GetProducts` API in us-east-1, paced under AWS's quota, cached in `aws_price_rate`; Spot prices from `DescribeSpotPriceHistory` per Region, with each Region's last good fetch in `aws_spot_fetch`. The jobs, all in queue `costmap`:

| Job | When | Runs only with |
|---|---|---|
| `costmap:catalogue.verify_prices` | Mondays 05:10 UTC: refreshes the catalogue's prices, records one `catalogue_price_check` row per option and Region, emails what couldn't be priced | `CLOUDOPTICS_COSTMAP_DEPLOY` |
| `costmap:catalogue.freshness` | daily 05:20 UTC: emails the options whose sources were last verified more than 120 days ago | same |
| `costmap:pricing.spot_history` | daily 05:30 UTC | same |
| `costmap:pricing.missing_refs` | daily 05:40 UTC: fetches up to 100 prices that reports of the last 7 days lacked, then queues those reports again | same |
| `costmap:costmap.arch_prices` | when the architecture moves need prices; again after 15 minutes, 1 hour and 4 hours if the fetch fails | `CLOUDOPTICS_COSTMAP_MOVES` |
| `location:location.prices` | when the region planner needs prices; a price whose last ask failed is not asked for again for an hour | `CLOUDOPTICS_DATA_LOCATION` |

Today `CLOUDOPTICS_COSTMAP_DEPLOY` is set in neither app spec, so the first four return at once and call nothing, on staging and in production; the last two run only where their GitHub variable is `true` (RB-18).

**Which prices a report reads, and what "stale" means.** For each service and Region a report reads one Price List version: the newest AWS published, by publication date, then version, then the latest fetch (`CURRENT_RATES`, `costmap/price_source.py`), never the run that started last. A fetch writes its service and Region all or nothing, one writer at a time: a failed call, an incomplete fetch of a new version (`partial_version`) or one that mixes versions (`mixed_versions`) writes nothing, so the current version stays. A fetch older than the current version writes nothing either (`stale_version`; the next fetch gets the newer one). A fetch that would switch to a new version first fetches the prices cached under the current one that a caller asked for in the last 60 days (`LISTED_ASKED_DAYS`), at most 400 of them (`MAX_WIDEN_REFS`), the most recently asked first, so the callers still reading them move together. A price left out (not asked for in 60 days, or past the 400) is not fetched by the switch: after it, that price reads "couldn't price: price not cached yet" until its own caller asks for it again (the daily missing-prices job for a report, the region planner's next read). If the switch cannot finish, it is refused (`group_busy`, an AWS error code, or `mixed_versions`), and the current version stays for everyone. Once the current version was last fetched more than 35 days ago (`STALE_AFTER_DAYS`, `costmap/options/rates.py`), every price from it is refused with "prices are out of date; we'll try again": a report never prices with old rates and never shows a made-up number. Spot follows the same 35 days from the Region's last good fetch.

**When AWS throttles.** GetProducts allows a bucket of 10 calls, refilled at 5 a second, per AWS account and Region, and every call goes to us-east-1. So every process that asks for prices shares one bucket: each worker, a deploy's old and new worker side by side, and the API if it ever asks. The app stays a tenth under AWS's numbers (9 at once, then 4.5 a second). Before each call the app books its turn in the database (one row of `aws_price_quota` per quota), then waits without holding a connection. Price jobs running at the same time take turns. A version switch that fetches 400 cached prices takes about 90 s with no other price job running, and about 90 s more for each other price job calling at the same time: about 180 s with the worker's 2 jobs at once, and about 360 s while a deploy runs two workers. 360 s is longer than the moves job's 5 minutes, so that job writes nothing for that service and Region and the old prices stay. The moves job does not try again after its time limit stops it; the next price job that fetches that service and Region switches it (the daily missing-prices job, the region planner, or the weekly check on Monday at the latest). If AWS still answers `ThrottlingException` after the AWS SDK's own 3 tries (something else in our account used the same quota, for example someone running the AWS CLI's pricing commands with our account's credentials), that service and Region's fetch writes nothing and the last good prices stay. The log line reads `costmap.prices.fetch_failed service=… region=… error=<type>`, or `costmap.prices.widen_failed service=… region=… error=<type>` when it happened during a version switch, with the type `ClientError (ThrottlingException, GetProducts)`. The next run asks again: the weekly check next Monday, the missing prices the next day, the region planner an hour after the failed ask, and the moves the next time someone opens an application's architecture moves (working them out asks again for the prices still missing). The moves job's own retries after 15 minutes, 1 hour and 4 hours are for a fetch that could not run at all (our database, or an error that is not AWS's answer), not for a throttle: a throttled service and Region is reported in the run's result, and the job ends normally. Do not re-run in a loop: it meets the same quota. A job that cannot book its turn logs `costmap.prices.quota_unshared error=<type>` and paces only itself for a minute, one call at a time at 4.5 a second (no burst), then tries to book again; it logs the line once each time it starts pacing alone. While it paces alone it can meet other jobs' calls and be throttled: two jobs pacing alone send 9 calls a second together, against AWS's 5. The error type says why: `OperationalError (LockNotAvailable, …)` is the quota row held for more than 2 s by another session (an open transaction on `aws_price_quota`: find it in `pg_stat_activity` and end it), any other `OperationalError (…)` is our database unreachable (RB-10), `ProgrammingError (UndefinedTable, …)` is migration 0095 not run (RB-08).

**Signs.**
- Email to every `CLOUDOPTICS_PLATFORM_ADMIN_EMAILS` address (tag `costmap-catalogue`): "Cost map: N deployment options couldn't be priced" (each option with its Region and reason, for example `<service>: refresh_failed`), or "Cost map: N deployment options need their sources re-checked" (a catalogue edit for engineering, not a refresh).
- A report line reads "couldn't price: price not cached yet" (the daily missing-prices job fetches it, then queues the report again) or "prices are out of date; we'll try again".
- Worker log lines, each with a time and a level: `costmap.catalogue.verify_prices.fetch_failed error=<type>` (nothing checked this week), `costmap.missing_refs.fetch_failed refs=N error=<type>`, `costmap.arch_prices.fetch_failed`, `location.prices.fetch_failed refs=N error=<type>`, `costmap.prices.fetch_failed service=… region=… error=<type>` (one service and Region fetched nothing this run; `ClientError (ThrottlingException, GetProducts)` is AWS's quota), `costmap.prices.widen_failed service=… region=… error=<type>` (a version switch was refused; the old version stays), `costmap.prices.quota_unshared error=<type>` (the job could not book its turn in the shared bucket and paced only itself), `costmap.prices.page_cap`, `costmap.spot.region_failed region=… error=<AWS code>`, and `costmap.catalogue.no_admins` (no staff address, so the email went to nobody).
- When AWS has published a new version: `costmap.prices.widen service=… region=… refs=N` (info: the switch first fetches the prices cached under the current version); `costmap.prices.switch_refused service=… region=…` (our own writers kept adding prices meanwhile, `group_busy`: the current version stays and the next run asks again); `costmap.prices.widen_unfetched service=… region=… error=<type>` (one cached price that fails the same way every time; it does not hold the switch, and its callers read it as couldn't price until their own fetch of it succeeds); `costmap.prices.widen_deferred service=… region=… refs=N` (the switch left N cached prices out, past the 400 it fetches; they read "price not cached yet" until their callers ask again; if it shows every week, tell engineering); `costmap.prices.listed_unreadable service=… region=…` (a cached price's record could not be rebuilt, so the switch does not fetch it); `costmap.prices.stale_version service=… region=…` (info: a fetch older than the current version wrote nothing; nothing to do).
- The region planner: `location.prices.cancelled refs=N` (the job's time limit stopped the fetch; those prices wait an hour), `location.prices.attempt_not_recorded error=<type>` (the ask could not be recorded, so the next one may come within the hour), and `location.prices.cooling_down refs=N` (info: every price asked for failed within the last hour, so nothing was fetched).
- A job that failed outright: `Job costmap:catalogue.verify_prices[<id>](timestamp=…) ended with status: Error, …`, and a failed row in P5. The Monday email failing does not fail the job: it logs `cost map catalogue email costmap-catalogue not sent: <error type>` (RB-29), after that week's check rows were written.

**Steps.**
1. Find what failed: P1 to P5 (app role, worker console, §4.1), and the log lines above.
2. An error type about our own credentials (`ExpiredToken`, `InvalidClientTokenId`, `RolesAnywhereError`, `BrokerRenewalError`; an AWS error reads like `BrokerRenewalError (ExpiredToken, AssumeRole)`): RB-34 first; every price job uses our account.
3. Run a job again once the cause is gone: P6 queues it now. A second request while one is waiting is folded into it, but a job queued while a scheduled run is already going can run beside it. Repeating is safe because each service and Region is written all or nothing, one writer at a time (a lock per service and Region), and a price seen again only moves its `fetched_at`. With its switch off it does nothing. `location:location.prices` is queued by the region planner's page: open it again an hour after a failed ask. `costmap:costmap.arch_prices` is queued by the moves page and tries again by itself after 15 minutes, 1 hour and 4 hours when its fetch could not run at all; after a throttle it does not, and opening the moves page again asks again.
4. Never add or change prices by SQL. A price past 35 days stays refused, and the reports say so, until a fetch succeeds.

```sql
-- P1 (app role): each service and Region's current version (the one reports read: newest
--     publication date, then version, then fetch), when it was last fetched, and whether it is
--     past the 35-day rule.
WITH cur AS (
  SELECT DISTINCT ON (service, region) service, region, version, publication_date
  FROM aws_price_rate
  ORDER BY service, region, publication_date DESC, version DESC, fetched_at DESC)
SELECT c.service, c.region, c.version, c.publication_date, max(r.fetched_at) AS last_fetched,
       (max(r.fetched_at) AT TIME ZONE 'UTC')::date < (now() AT TIME ZONE 'UTC')::date - 35 AS stale
FROM cur c JOIN aws_price_rate r USING (service, region, version)
GROUP BY c.service, c.region, c.version, c.publication_date
ORDER BY last_fetched, c.service, c.region;
```

```sql
-- P2 (app role): each Region's last good Spot price fetch (stale after 35 days too).
SELECT region, fetched_at,
       (fetched_at AT TIME ZONE 'UTC')::date < (now() AT TIME ZONE 'UTC')::date - 35 AS stale
FROM aws_spot_fetch
ORDER BY fetched_at;
```

```sql
-- P3 (app role): the last weekly check's options that couldn't be priced, and why.
SELECT run_at, region, option_id, reason
FROM catalogue_price_check
WHERE run_at = (SELECT max(run_at) FROM catalogue_price_check) AND NOT ok
ORDER BY region, option_id;
```

```sql
-- P4 (app role): the region planner's Price List asks of the last day that did not succeed
--     (outcome: AWS's error code such as ThrottlingException, or partial_version,
--     mixed_versions, group_busy, cancelled, PageCapError; stale_version needs nothing).
SELECT service, region, outcome, count(*) AS prices, max(attempted_at) AS latest
FROM aws_price_attempt
WHERE attempted_at > now() - interval '1 day' AND outcome NOT IN ('ok', 'no_product')
GROUP BY service, region, outcome
ORDER BY latest DESC;
```

```sql
-- P5 (app role): price jobs that failed in the last 14 days.
SELECT j.id, j.task_name, j.attempts, max(e.at) AS failed_at
FROM procrastinate_jobs j JOIN procrastinate_events e ON e.job_id = j.id AND e.type = 'failed'
WHERE j.status = 'failed' AND e.at > now() - interval '14 days'
  AND j.task_name IN ('costmap:catalogue.verify_prices', 'costmap:catalogue.freshness',
                      'costmap:pricing.spot_history', 'costmap:pricing.missing_refs',
                      'costmap:costmap.arch_prices', 'location:location.prices')
GROUP BY j.id ORDER BY failed_at DESC;
```

P6, in the worker console (`doctl apps console $APP worker`). Set `TASK` and `LOCK` to one pair: `costmap:catalogue.verify_prices` and `catalogue.verify_prices`, `costmap:pricing.missing_refs` and `pricing.missing_refs`, `costmap:pricing.spot_history` and `pricing.spot_history`, or `costmap:catalogue.freshness` and `catalogue.freshness`.

```bash
python - <<'PY'
# P6: queue one price job now, under its own lock.
import asyncio
import time

from cloudoptics.platform.jobs import defer_once, get_job_app

TASK, LOCK = "costmap:catalogue.verify_prices", "catalogue.verify_prices"
queued = asyncio.run(defer_once(get_job_app(), TASK, LOCK, timestamp=int(time.time())))
print("queued" if queued else "one is already waiting")
PY
```

Sources (read 31 Dec 2026): AWS Billing User Guide, "Quotas and restrictions", AWS Price List ("Some Price List Query API and Price List Bulk API operations are throttled by using a token bucket scheme to maintain service availability. These quotas are per AWS account on a per Region basis"; GetProducts: bucket 10, refill 5 a second), https://docs.aws.amazon.com/awsaccountbilling/latest/aboutv2/billing-limits.html.

### RB-29: Email delivery failure (Postmark)

**What runs.** Every email goes through Postmark's Email API with the server token `CLOUDOPTICS_POSTMARK_SERVER_TOKEN` (GitHub secret `POSTMARK_API`, RB-18), from `CLOUDOPTICS_EMAIL_FROM`. An email sent through `deliver` or `attempt` (`notifications/email.py`) gets 8 seconds in all, and so does the deletion email (`privacy/service.py`, its own limit); the build-request email calls the mailer directly and has only the HTTP client's limits: about 6 seconds to connect (2 for the connection itself, 2 more for TLS, 2 to get a connection from the pool), 10 seconds for each read or write, and no total. Without a token nothing is sent, and the line saying so is an info line the worker log does not print. **Slack and Microsoft Teams alerts are not built yet** (PRD v2 stage 4b): email is the only channel.

**Signs.**
- Worker or API log lines (warnings, printed): `<what> email <ref> not sent: <type>`, where `<type>` is the error's type, or the type and Postmark's code, as in `EmailError (ErrorCode 406)`, and `<what>` is `anomaly alert`, `assignment`, `billing alert`, `broker access alert`, `budget alert`, `commitment expiry alert`, `connect invite`, `connect invite outcome`, `connection alert`, `cost map catalogue`, `credits alert`, `fx stale-rate`, `invite`, `monthly report`, `support access`, `weekly digest` or `weekly review`. The two emails sent otherwise log `deletion email not sent: <type>` and `costmap build request <id> email not sent (<type>)`, with the type only.
- `<what> email <ref>: no clear answer (<type>), so it may have been sent; it is not sent again`, from any email step 3 lists as following the rule; for the weekly emails, on Mondays, the `still 'sending' after 15 minutes` line; and the lines for an email sent to some readers only or whose claim or record failed. RB-12's Signs list them all, and step 6 settles them.
- The email log of a workspace (E1): lines `failed`, `skipped` (an inactive address) or `sending` (outcome unknown), whose error names Postmark's status (`postmark_<status>: <ErrorCode>: …`), `postmark_unreachable: <type>`, or an error type.
- Postmark's status page (https://status.postmarkapp.com) shows an incident or maintenance; Postmark's Activity has no message with the email's tag at that time; a customer says an email never came.

**Steps.**
1. Postmark or us? Look at Postmark's status page. Then run E2 in the worker console: it asks Postmark about the token the app runs with and prints only the HTTP status. `200`: the token works. `401` (Postmark: "Missing or incorrect API token in header"): the token was revoked or replaced; follow RB-18's Postmark row (a new token in `POSTMARK_API`, then Staging setup, whose step "Check the Postmark token works" checks it again; that run also rotates the broker's key, RB-09). "no Postmark token": `POSTMARK_API` was never set for this environment.
2. Read the status in the error (E1; a log line carries only Postmark's code, `(ErrorCode <n>)`):
   - `postmark_401`: as step 1.
   - `postmark_422: 406: …`: Postmark has marked the address inactive (a hard bounce, a spam complaint or a manual suppression); sending again changes nothing. Reactivate it in Postmark first (RB-12, inactive addresses; the weekly review and the weekly digest also need RB-12's SQL).
   - `postmark_422` with another ErrorCode: Postmark refused the request ("Something with the request isn't quite right"), for example a sender that is not a confirmed sender on the server: fix it in Postmark or in `POSTMARK_FROM` (RB-18).
   - `postmark_429` (too many requests) or `postmark_503: 100: …` (offline for maintenance): refused, so nothing went; the next run or retry sends it.
   - `postmark_500`, our 8-second limit, a read timeout or a connection lost mid-send: the outcome is unknown, so Postmark may have sent it.
3. **The rule for an unknown outcome.** An email whose outcome is unknown is not sent again: Postmark has no idempotency key, so a second send could deliver a second copy. Every email that a later run or a job's retry may try again follows this rule (`notifications.email.attempt`): the weekly review and the weekly digest, the anomaly, budget, commitment expiry, credits, connection and billing alerts, assignment emails, the stale-rate alert, the monthly report and the broker access alert (RB-34). Those with a line in the email log keep it `sending`, and RB-12 step 6 settles it from Postmark's Activity; the broker access alert's lines are staff's, in `staff_notification` (E3), and are settled the same way; the stale-rate alert waits for the next working day (RB-27), and a billing alert is not tried again. These do not follow it, since nothing sends them again by itself, and treat any failure as not sent: invites, connect invites and their outcome emails, support access and the catalogue email (`deliver`), and the build-request and deletion emails. An admin's "Make again and send" of the monthly report holds back every reader whose line is still `sending` and sends only the lines it claimed; the page then says "We can't confirm delivery to N recipient(s); they may have it, so it won't be sent to them again." (RB-12 step 6). Never resend an email by hand before Postmark's Activity shows that it did not go.
4. After an outage, emails Postmark certainly refused go out with their next run or retry, where a failure is tried again (RB-12 step 6 says which); those with an unknown outcome wait for RB-12 step 6; the stale-rate alert's unsent owners wait for the next working day (RB-27).

```sql
-- E1 (app role): one workspace's emails of the last 14 days that did not go out, by kind.
SELECT set_config('app.tenant_id', '<tenant-id>', false);
SELECT kind, status, split_part(error, ':', 1) AS error_kind, count(*) AS emails,
       max(created_at) AS latest
FROM notification
WHERE status <> 'sent' AND created_at > now() - interval '14 days'
GROUP BY kind, status, split_part(error, ':', 1)
ORDER BY latest DESC;
```

```sql
-- E3 (app role): the broker access alert's staff emails (RB-34) of the last 14 days left
--     `sending` for more than 15 minutes (outcome unknown: settle them from Postmark's
--     Activity, RB-12 step 6) or `failed` (the next sweep tries them again while due).
SELECT status, dedupe_key, subject, split_part(error, ':', 1) AS error_kind, count(*) AS emails,
       max(created_at) AS latest
FROM staff_notification
WHERE created_at > now() - interval '14 days'
  AND (status = 'failed' OR (status = 'sending' AND created_at < now() - interval '15 minutes'))
GROUP BY status, dedupe_key, subject, split_part(error, ':', 1)
ORDER BY latest DESC;
```

```bash
python - <<'PY'
# E2: does Postmark accept the token the app runs with? Prints the HTTP status only.
import os

import httpx

token = os.environ.get("CLOUDOPTICS_POSTMARK_SERVER_TOKEN", "")
if not token:
    print("no Postmark token: emails are not sent")
else:
    headers = {"Accept": "application/json", "X-Postmark-Server-Token": token}
    answer = httpx.get("https://api.postmarkapp.com/server", headers=headers, timeout=10)
    print("Postmark answered HTTP", answer.status_code)
PY
```

Sources (read 31 Dec 2026): Postmark, "API overview" (HTTP 200 "Everything went smooth"; 401 "Missing or incorrect API token in header"; 422 "Something with the request isn't quite right"; 429; 500 "an issue with Postmark's servers processing your request"; 503 for planned outages; ErrorCode 10, 300, 406 "Inactive recipient", 100 "The Postmark API is offline for maintenance"; the `X-Postmark-Server-Token` header), https://postmarkapp.com/developer/api/overview; Postmark status page (current status and notices, a status API), https://status.postmarkapp.com.

### RB-30: PDF renderer failures

**Not applicable until built:** nothing renders PDFs; the monthly report and the application report are saved as PDF by the reader's own browser (`window.print()` with a print stylesheet), so there is no renderer to fail.

### RB-31: Region disaster recovery (docs/10 B5)

**Current state (31 Dec 2026).** Everything runs in one DigitalOcean region, London: staging's app (`region: lon`, `infra/digitalocean/app.yaml`) and database cluster (`lon1`, `provision.py` `REGION`), and production's app once built (`region: lon`, `app.production.yaml`). Backups are DigitalOcean's daily backups with point-in-time restore within the last 7 days (RB-11); no DigitalOcean page read says where the backups are stored. There is no second region, no copy of the data outside London and no tested region recovery. The docs/10 B5 plan is not built. It covers two different losses: point-in-time restore, RPO 24 hours or less, for a database lost or damaged while London runs (that part exists, RB-11); and a copy in a second region for London lost (the owner's choice below). Its RTO is 8 hours, and a game day twice a year tests the region-loss path.

**What a London outage means for customers.** The app, the API, the public site and every job stop: no sign-in, no pages, no emails, no bill loads, no budget or anomaly alerts. Nothing changes in the customers' AWS accounts: our access is read-only and their roles stay. When London is back, the regular jobs catch up on their next scheduled run; a scheduled run that was due during the outage is skipped, not run late.

**What we would do.**
1. Declare P1 (RB-10), email the design partners within an hour, and follow DigitalOcean's status page.
2. An outage of hours: wait. Afterwards check `/api/readyz`, the queue (RB-12) and the bill loads.
3. Past the 8-hour RTO, or London lost: the founder decides. A new environment in another region means `REGION` in `provision.py` and `region:` in the app spec changed on a branch, then `provision.py database` and `app`, as RB-11 describes. Changing the app's region redeploys the app there; the database stays where it is. What DigitalOcean documents for the data (read 31 Dec 2026):
   - a fork of the cluster, from any point in the last 7 days, into a different datacenter region (console or API: `doctl databases fork` has no region option);
   - a read-only node in another region, promoted to an independent cluster there (only if one was added beforehand);
   - relocation of a cluster to another datacenter, for Standard Edition clusters only;
   - a restore from backup into another region: not documented.

   No page says that any of these works while London is down. If none does, every workspace starts empty and customers connect again: tell the founder before starting.
4. After any restore, re-apply deletions (RB-11 step 4).

Owner decision still open (RB-11), before production data arrives. One of:
1. A daily encrypted copy of the database (`pg_dump`) to Spaces in another region, recommended for the pilot. It works with London gone: restore it into a new cluster there. The RPO is the age of the last good copy, about 24 hours, which meets docs/10 B5's RPO ≤ 24h. The database firewall admits only the app, so the copy would run from inside it, and an alert would fire when the newest copy is more than about 26 hours old.
2. A standing read-only node in another region, promoted if London is lost. The RPO is minutes, since it is copied continuously. Its promotion is documented, but not while London is down.
3. Nothing extra. A lost or damaged database while London runs is covered by RB-11 (7 days of point-in-time restore); losing London means waiting for it.

Either copy keeps customer data outside London: counsel names that region in the legal pages (the privacy notice and the data processing terms) before the copy starts. Asking DigitalOcean support whether a fork or a promotion works while the source region is down would settle option 2.

Sources (read 31 Dec 2026): DigitalOcean, PostgreSQL features ("Full cluster backups are taken daily and write-ahead-logs are maintained"; restore "to any point-in-time within the previous seven days"), https://docs.digitalocean.com/products/databases/postgresql/details/features/; "How to Restore PostgreSQL Clusters from Backups" ("PostgreSQL cluster backups run automatically once per day and are retained for seven days"; "Restoring creates a new copy of the cluster's primary node"; nothing about another region or where backups are stored), https://docs.digitalocean.com/products/databases/postgresql/how-to/restore-from-backups/; "How to Fork PostgreSQL Clusters" ("You can select the same datacenter or a different datacenter for the forked cluster"; "any point in time within the last 7 days"), https://docs.digitalocean.com/products/databases/postgresql/how-to/fork-clusters/; doctl reference, `databases fork` (flags `--restore-from-cluster-id`, `--restore-from-timestamp`, `--wait`, `--wait-timeout`; none for the region), https://docs.digitalocean.com/reference/doctl/reference/databases/fork/; "How to Add Read-Only Nodes" (nodes "located in additional geographical regions"; "promote a read-only node to create a new database cluster in a different datacenter region"; the two "do not remain in sync"), https://docs.digitalocean.com/products/databases/postgresql/how-to/add-read-only-nodes/; "How to Relocate" ("Cluster relocation is available for PostgreSQL Standard Edition clusters only"), https://docs.digitalocean.com/products/databases/postgresql/how-to/relocate/; App Platform, "How to Change an App's Region" ("This automatically triggers a redeployment into the new region"; a managed database "remains in the original region"), https://docs.digitalocean.com/products/app-platform/how-to/change-region/; App Platform, "How to Manage Deployments" ("Rolling back an app restores the app's code, configuration, and app spec, but does not affect database data"; "the deployment must be in the same region as the app"), https://docs.digitalocean.com/products/app-platform/how-to/manage-deployments/; App Platform, "How to View Logs" (`doctl apps logs <app> <component> --type build`; "To retain runtime logs, configure log forwarding to an external provider"), https://docs.digitalocean.com/products/app-platform/how-to/view-logs/.

### RB-32: Engine switches and recompute

**Switches that exist.** Each is a setting (RB-18), and none acts at once. A GitHub variable reaches staging with the next Staging setup run and production with the next Production setup run. A switch set in the app specs (`CLOUDOPTICS_COSTMAP_DEPLOY`, `CLOUDOPTICS_GUARDRAIL_CHECK`) is changed in both specs in one pull request; it reaches staging with the next Staging setup run and production with the next promotion (RB-25).

| Engine | Switch | Off |
|---|---|---|
| Recommendation rules (`analysis:analysis.run`) | **None.** No platform switch stops the rules or hides recommendations. A workspace admin can turn single rules off for their own workspace (rule settings, `PUT /v1/tenants/{t}/rule-settings`, `disabledRules`), which runs the analysis again for that workspace | |
| Budgets, anomalies, the weekly digest, bill loads, inventory scans, the cost map's builds and costs | **None.** The cost map runs per connection only where the customer turned map access on | |
| Deployment advice (S5b): reports, price jobs, judges | `CLOUDOPTICS_COSTMAP_DEPLOY` (app specs; off in both today) with `CLOUDOPTICS_COSTMAP_DEPLOY_WORKSPACES`; judges also `CLOUDOPTICS_COSTMAP_DEPLOY_JUDGES` | every S5b job does nothing |
| Architecture moves | `COSTMAP_MOVES` with `COSTMAP_MOVES_WORKSPACES` | the route answers 404, the price job does nothing |
| Report wording by Claude | `NARRATIVE_ENABLED` | template text |
| Budget guardrail check | `CLOUDOPTICS_GUARDRAIL_CHECK` (app specs) | not checked |
| Data location and region planner | `DATA_LOCATION` | routes answer 404 |
| Reload after a bill-mapping change | `MAPPING_RELOAD_ENABLED` | no automatic reload |
| Weekly review | `WEEKLY_REVIEW` | the weekly digest instead |
| Stale-rate alert | `FX_STALE_ALERTS` | no email |

**To stop an engine without a switch**, deploy a change: revert the bad commit on `main` (RB-08). A rollback does not remove what the engine already wrote; the next run replaces it (below).

**Recompute after a fix.**
1. Merge and deploy the fix (RB-08).
2. Recommendations: the analysis runs by itself after every inventory scan (`inventory:inventory.poll`, every 12 hours at :47, then the scan and the metrics pull) and after bill loads. To run it now, list the workspaces with K1 and queue the analysis for them with K3. With the rules unchanged, repeating it is safe: each recommendation is stored by workspace and fingerprint, so a run updates it in place and keeps its status, owner and history. The lock `analysis:<tenant>` folds a second request into one already waiting, and the run lock `recommendations:<tenant>` keeps two runs of one workspace from overlapping.

   **A rule change bumps the rule's version.** Each stored recommendation keeps the version of the rule that found it (`RuleSpec.version`, set only in the rule registry, `analysis/registry.py`), and a change to what a rule finds must bump that version: CI fails with "bump the rule version" otherwise (`apps/api/tests/test_rule_versions.py`). After the deploy, an open recommendation the changed rule no longer finds ends `expired` with the check `rule_changed`: it is never verified or counted in realised savings, and a later run reopens it if the changed rule finds it again. Only evidence still closes it: the resource gone (`resolved_externally`), or the rule's own check or the bill showing the change (`verified`). One marked done is verified only from that evidence, and is `not_verified` after 72 hours without it; for a rule with no check of its own (R6b, R7, R8, the GCP, Azure and DigitalOcean rules) it shows the check `rule_changed` and ends `expired` 10 days after it was marked done, once a run under the new version no longer finds it: the daily check before that run moves nothing, and a workspace whose connection failed gets no run, so its rows wait. The daily check reads the newest run only for rows whose rule changed, and each run stores above the newest run stored, so a worker clock that ran ahead cannot make it close a row a later run found. A run and a daily check of one workspace hold its lock in the database (`pg_advisory_xact_lock` on `recommendations:<tenant>`) for their whole transaction: in `pg_locks`, a second one waiting on an `advisory` lock is waiting for the first to commit, not stuck. A row a run opens again forgets its earlier mark, as a reopen by hand does. A change to the shared engine path (the resources read, the fingerprint that keys a row, the upsert) bumps `ENGINE_VERSION` in the same way: CI fails with "bump the engine version" otherwise, and every row the next run does not find is then read as found by a changed rule.

   So running K3 after a change is safe for what the guard covers: the code of each rule and what it reaches, the engine path, and for R8 the savings of the R4-R7 and R16 recommendations it nets. It does not cover, and K3 after such a change can still credit withdrawn rows of a rule with no check of its own: a workspace admin's own rule-settings change (thresholds, patterns, schedule hours), which is not versioned yet; a rule that stops finding a row for another reason (a metrics gap, R4 taking a server over from R7, R8's advice not ready); and a change read through a local alias the guard does not follow (ADR-031, "Rule changes are not the customer's fix", decisions 5 and 8).
3. Cost map: a fix that changes `GRAPH_VERSION` (`costmap/graph.py`) or `COST_VERSION` (`costmap/costs.py`) makes `costmap:costmap.build_sweep` (hourly at :41) queue a rebuild or a cost run of every map; nothing to do by hand. A deployment-advice report runs again from its page (`POST /v1/tenants/{t}/map/applications/{g}/report/run`, any member).
4. Check with K2; failed runs: RB-12 step 4.

```sql
-- K1 (app role): the workspaces with a usable connection.
SELECT set_config('app.scheduler', 'on', false);
SELECT DISTINCT tenant_id FROM cloud_connection
WHERE status IN ('healthy', 'degraded')
ORDER BY tenant_id;
```

```sql
-- K2 (app role): analysis runs queued in the last day, by status.
SELECT j.status, count(*) AS runs, max(e.at) AS latest
FROM procrastinate_jobs j JOIN procrastinate_events e ON e.job_id = j.id AND e.type = 'deferred'
WHERE j.task_name = 'analysis:analysis.run' AND e.at > now() - interval '1 day'
GROUP BY j.status
ORDER BY j.status;
```

```bash
python - <<'PY'
# K3: queue the recommendation engine for the workspaces K1 listed.
import asyncio

from cloudoptics.analysis.jobs import defer_analysis
from cloudoptics.platform.jobs import get_job_app

TENANTS = ["<tenant-id>"]


async def main() -> None:
    for tenant_id in TENANTS:
        await defer_analysis(get_job_app(), tenant_id)


asyncio.run(main())
print(len(TENANTS), "workspaces asked for (one already waiting is not queued twice)")
PY
```

### RB-33: Customer-side API budget exhausted

Some AWS calls cost the customer money in their own account. What limits each:

| Calls | Cost to the customer | Limit | Resets |
|---|---|---|---|
| Cost Explorer: each validation, the provisional costs until the month's bill export loads, reconciliation, commitments | $0.01 a call (`CE_CALL_COST_USD`), recorded per run in `sync_run.est_customer_api_cost_usd` | **No cap and no setting**, a fixed pace in code: one call per validation; provisional costs at most every 6 hours per connection; commitments at most every 20 hours per connection (8 calls, $0.08) | none |
| CloudWatch `GetMetricData` for the rules, and the cost map's load balancer request counts | $0.01 per 1,000 metrics | `CLOUDOPTICS_METRICS_DAILY_BUDGET` metric queries per workspace per day (default 20,000, about $0.20 a day), counted in `aws_api_usage` | 00:00 UTC |
| CloudWatch reads for deployment advice (only where it is on and an admin accepted the charge) | priced per Region from the rate card | the month's read limit per connection (`map_cw_budget`): planned monthly reads × 1.25, rounded up to 1,000, at least 1,000; at most 50 workloads per connection are read (FQ6); and the daily budget above | the 1st of the month (UTC), with last month's limit |
| The budget guardrail check | none: reads only (ADR-026) | at most 100 budgets inspected per check | |

**Signs.**
- Metrics (daily budget): no screen names it, and no log line prints. Resources wait for the next day, those with no data first, so rules that need usage see the newest data a day later. B1 shows the day's count at the budget; B3 shows `metrics.pull` runs held for it (`scope.over_budget`, error detail `budget: N resources wait for tomorrow's budget`).
- Deployment advice (month's limit): the application's "How it runs" page shows "Paused: this month's CloudWatch read limit is reached"; reads stop until next month and the last profiles stay. B2 shows `paused_at` set. A refused daily budget only stops that day's run.
- Cost Explorer: nothing pauses; B3 shows the month's estimate per job type.

**Steps.**
1. Confirm with B1 to B3 for the workspace (app role, worker console).
2. **The month's read limit** is the customer's money and the customer's choice: their admin raises it on the CloudWatch panel ("Raise the limit", `PUT /v1/tenants/{t}/connections/{c}/map/cloudwatch-limit`), up to 10 times the planned monthly reads. It is never lowered, and raising it above what was used lifts the pause. Staff do not raise it for them.
3. **The daily metrics budget** is one setting for every workspace. Raising it costs every customer more, so it needs the founder's approval first. Then add `CLOUDOPTICS_METRICS_DAILY_BUDGET` to the `api` and `worker` envs in both app specs in one pull request (RB-18), merge, and run Staging setup (production with its next promotion). Otherwise wait: it resets at 00:00 UTC.
4. **Cost Explorer** has nothing to raise. A cost that looks too high: B3 by job type, then report it to engineering.

```sql
-- B1 (app role): one workspace's CloudWatch metric queries counted today and yesterday (UTC
--     days), against CLOUDOPTICS_METRICS_DAILY_BUDGET (default 20,000 a day).
SELECT set_config('app.tenant_id', '<tenant-id>', false);
SELECT day, api, units FROM aws_api_usage
WHERE day >= (now() AT TIME ZONE 'UTC')::date - 1
ORDER BY day DESC, api;
```

```sql
-- B2 (app role): this month's deployment-advice read limit, per connection.
SELECT set_config('app.tenant_id', '<tenant-id>', false);
SELECT connection_id, month, cap_metrics, used_metrics, spent_usd, unpriced_metrics, paused_at
FROM map_cw_budget
WHERE month = date_trunc('month', now() AT TIME ZONE 'UTC')::date
ORDER BY connection_id;
```

```sql
-- B3 (app role): the last 30 days' runs by job type: the estimated Cost Explorer spend (empty
--     for runs that record none) and the metrics pulls held for the daily budget.
SELECT set_config('app.tenant_id', '<tenant-id>', false);
SELECT job_type, count(*) AS runs, sum(est_customer_api_cost_usd) AS est_cost_usd,
       count(*) FILTER (WHERE (scope ->> 'over_budget')::int > 0) AS held_for_budget
FROM sync_run
WHERE started_at > now() - interval '30 days'
GROUP BY job_type
ORDER BY job_type;
```

### RB-34: Our own AWS access failing (3a-HOLD-3, ADR-007)

Every AWS call starts from the broker's own credentials: an access key (`iam-user`), or a session from IAM Roles Anywhere signed with our certificate (`roles-anywhere`, ADR-007). If they fail, every connection's checks fail at once. Since 3a-HOLD-3 that decides nothing about any customer: no status change, and no alert or email to the customer.

**The alert (OURSIDE-ALERT).** Every 15 minutes the worker's `connectors:ourside.sweep` asks AWS who we are (STS GetCallerIdentity on the broker's session: it needs no permission, an explicit deny does not stop it, and it touches no customer). Every failure of that call is ours. Either AWS refused it, for a reason in our credentials or our configuration: no credentials at all (`NoCredentialsError`), a key that cannot be read (`ValueError`), a wrong secret (`SignatureDoesNotMatch`), an expired or unknown key, or a refused renewal. Or AWS gave no answer: unreachable or timed out, another caller's renewal of our credentials not yet ended (`RenewalInProgress`; a caller that waited on a renewal AWS refused gets that refusal), AWS throttling or a server error (at the broker role's renewal too), or IAM Roles Anywhere answering 429 or 5xx or not reachable. The sweep also reads what the connection checks recorded about our own access: a code about our credentials at the AssumeRole (`SignatureDoesNotMatch` among them), a refused renewal of the broker role, a refused `RolesAnywhereError`, and no answer at the AssumeRole. It reads the renewals of our credentials refused while the current ones still worked (`broker credentials not renewed`) too. Nothing a customer can cause counts: a customer's role refusing us (`AccessDenied`) is that customer's answer and their own connection alert, a later check, made as the customer's role in their account, says nothing about ours, and a timeout of another cloud's check is not our AWS access. Our own wrong secret never sets a customer's connection to `failed` or sends their connection alert.
- **Threshold, refused.** The sweep's own call refused, and refusals (the sweep's, the checks' or the renewals') going back at least 10 minutes, with no sweep in between whose own call worked or got no answer. That is two sweeps in a row refused, or one refused sweep after 10 minutes of refused checks. Two one-off refusals with a sweep between that got no answer open nothing by this count; the next one counts them. A failure that heals within about 10 minutes (a key rotation, RB-09; IAM's few minutes of eventual consistency; a clock skew, `RequestExpired`) sends nothing; one that heals in 10 to 25 minutes may send both emails.
- **Threshold, failing.** 4 sweeps in a row whose own call failed, refused or no answer in any mix (45 minutes from the first), restarted only by a sweep whose own call worked: refusals and no answers taking turns are an outage too. The email names the last sweep's failure, no answer or the refusal. Customers' data stops as surely when AWS does not answer us as when it refuses us, so an outage of AWS, or of our worker's way to it, is emailed at the 4th failing sweep: normally within 45 to 60 minutes of its start, from about 30 when a sweep runs late or a stalled one is queued again just before the next, and 75 with one sweep missed. An outage of 90 minutes is always emailed while it lasts (ADR-029 §8). Shorter gaps only log `our own AWS access: the check of our credentials got no answer: <code>` each sweep.
- **Emails.** Each staff address gets one `Our own AWS access is failing (RB-34)`, or, when the sweep that opened it got no answer, one `AWS is not answering our own calls (RB-34)`: what failed (the code and the call), since when, the calls that failed (refused or no answer) by code, how many workspaces had a connection check stopped on our side since then, and the credentials in use; never a workspace, connection, account or key. Nothing more while it lasts. When the sweep's own call works again, one `Our own AWS access is working again (RB-34)`, due for a day: one Postmark refused is tried again by each sweep that day, even after a new incident has opened. A failure after that is a new incident with its own two emails. Another failure, or no answer, never ends one.
- **Certificate.** With Roles Anywhere, one `Roles Anywhere certificate expires within 7 days (RB-34)` 7 days before it expires and one `Roles Anywhere certificate expires within 1 day (RB-34)` 1 day before (only the second, when first seen within a day). An expired certificate is the failing email (CreateSession fails).
- **Who and how.** Every `PLATFORM_ADMIN_EMAILS` address. Each email goes at most once (RB-29: a send with no clear answer is never repeated; one Postmark refused is tried again by the next sweep; E3 lists the lines left `sending`). On in staging and production, where their `CLOUDOPTICS_ENVIRONMENT` turns it on; `CLOUDOPTICS_OURSIDE_ALERTS=false` turns it off, and no GitHub variable sets it. Off in development and CI unless set. Production refuses to start with it on and no staff address (`refusing to start in production: CLOUDOPTICS_PLATFORM_ADMIN_EMAILS is not set (the AWS access alert emails staff there, docs/11g RB-34)`), and Production setup stops at its first step without the production staff addresses (RB-25). Staging starts, with the warning `CLOUDOPTICS_PLATFORM_ADMIN_EMAILS is not set: the AWS access alert emails no one (docs/11g RB-34)`; each sweep then logs `our own AWS access alert (<stage>): no staff address to email` and marks the incident (A5). Each run that sent writes one platform audit row, `ourside.alert`; each sweep that reached its end writes a row that A4 reads (`ourside_sweep`). Staff email lines are kept 90 days, the alert's other rows 30 days; none holds a workspace, a connection or AWS's message.
- **What it cannot see.** A worker that is not running, or a sweep that never reaches its end (the queue stalled, RB-12): no sweep, no email. A worker in a crash loop raises DigitalOcean's restart-count alert (§4.3); otherwise A4 (the last sweep) and the daily A1 (connections not checked for 7 hours) show it. No staff address: nothing is emailed; A5 shows the incidents nobody was emailed about, and the daily A1 and A2 show the outage itself. Checks refused while the sweep's own call works open nothing, since the sweep's call decides: the API process or a second worker with credentials of its own, or the broker role refusing only the AssumeRole. The daily A2 shows those checks failing, and RB-01's per-connection lines name them. A policy fault on the broker role reads as each customer's own `AccessDenied` (ADR-029 §8), so it raises no staff alert at all.
- A1 and A2 confirm it and look back; run them when the alert comes or a customer reports stale data, and each working morning with A4 (§4.2).

**Signs.**
- The emails above.
- Many worker log lines (errors, printed), for different workspaces at once: `connection <id> of tenant <id> not checked: AWS gave no answer at <check> (<code>)`. A code about our credentials (`ExpiredToken`, `InvalidClientTokenId`, `UnrecognizedClientException`, `IncompleteSignature`, `RequestExpired`) means ours. One workspace with `ThrottlingException` is AWS throttling that check, not our credentials failing.
- `broker credentials not renewed, the current ones are used until they expire: <code>`: a renewal failed; the next one fails the calls if it is not fixed. A refused one is recorded for the alert.
- The sweep's own call failing for a reason in our configuration: `NoCredentialsError` (no key at all), `ValueError` (a key or certificate that cannot be read) or `SignatureDoesNotMatch` (the secret does not match the key), in `our own AWS access refused: <code> at get_caller_identity (broker_credentials)`.
- With Roles Anywhere, jobs end `Job connectors:connection.check[<id>](…) ended with status: Error, …` with `RolesAnywhereError`: "the Roles Anywhere certificate has expired: run Staging setup or Production setup …", "CreateSession failed: HTTP 403 …", "CreateSession failed: <type>" or "CreateSession answered without credentials". In the certificate's last 7 days, each renewal logs the warning `roles_anywhere.certificate_expiring expires=<time>`.
- A1 shows many connections not checked for more than 7 hours (the health check runs every 6 hours); A2 shows failed checks in many workspaces.
- What customers see: connections keep their last status; bills, scans and prices stop updating; "Check again" says "We couldn't check this connection just now. Nothing about it has changed; try again in a few minutes."

**Steps.**
1. Confirm it is ours, not one customer's: A1 and A2, and the codes above.
2. Which credentials does the app use, and when does the certificate expire? A3 prints both (never a key).
3. `iam-user`: was a Staging setup run or a key rotation just made (RB-09: a few minutes of AWS errors until the new deployment is live)? If not, run Staging setup, which makes a new key and deploys it (RB-18); in production, Production setup with `broker_credentials=iam-user` (RB-25).
4. `roles-anywhere`: a certificate that has expired or is close to it means RB-20 step 7 now (Staging setup with `broker_credentials=roles-anywhere`; Production setup in production). `HTTP 403`, `AccessDenied` on the broker role, or a certificate that may have leaked: RB-20's list. There is no AWS Private CA: ADR-007's amendment chose a self-managed CA, whose certificate lives in the trust anchor and expires an hour after the certificate A3 shows, so the certificate's date is the one to watch.
5. Nothing to clean up afterwards: checks that got no answer stored nothing, a new connection left waiting is checked again by the next 6-hourly run, and the bill and scan polls catch up on their next run.
6. Who: the primary in §4.2's on-call rota, then the secondary. Many workspaces affected is P2 (RB-05).

```sql
-- A1 (app role): AWS connections by status, and how many the 6-hourly check has not checked
--     for more than 7 hours.
SELECT set_config('app.scheduler', 'on', false);
SELECT status, count(*) AS connections,
       count(*) FILTER (WHERE last_validated_at < now() - interval '7 hours') AS not_checked_7h,
       min(last_validated_at) AS oldest_check
FROM cloud_connection
WHERE provider = 'aws' AND health IS NOT NULL AND status <> 'disconnected'
GROUP BY status
ORDER BY connections DESC;
```

```sql
-- A2 (app role): connection checks and validations that failed in the last 12 hours, and in
--     how many workspaces.
SELECT j.task_name, count(DISTINCT j.id) AS failed_jobs,
       count(DISTINCT j.args ->> 'tenant_id') AS workspaces, max(e.at) AS latest
FROM procrastinate_jobs j JOIN procrastinate_events e ON e.job_id = j.id AND e.type = 'failed'
WHERE j.status = 'failed' AND e.at > now() - interval '12 hours'
  AND j.task_name IN ('connectors:connection.check', 'connectors:connection.validate')
GROUP BY j.task_name;
```

```sql
-- A4 (app role): when the alert's sweep last reached its end, what its own call said, and
--     whether it ran in the last 30 minutes (two sweeps). false, or no row: the sweep has
--     stopped (What it cannot see).
SELECT max(finished_at) AS last_sweep,
       (array_agg(probe ORDER BY finished_at DESC))[1] AS last_probe,
       count(*) FILTER (WHERE finished_at > now() - interval '24 hours') AS sweeps_24h,
       coalesce(max(finished_at) > now() - interval '30 minutes', false) AS ran_30m
FROM ourside_sweep;
```

```sql
-- A5 (app role): the alert's incidents of the last 30 days, open ones first, and whether one
--     found no staff address to email.
SELECT kind, code, started_at, ended_at, workspaces, no_recipient
FROM ourside_incident
WHERE ended_at IS NULL OR ended_at > now() - interval '30 days'
ORDER BY ended_at IS NULL DESC, started_at DESC;
```

```bash
python - <<'PY'
# A3: which credentials the broker uses, and when its certificate expires. Prints no secret.
from cloudoptics.connectors.rolesanywhere import load_certificates
from cloudoptics.platform.settings import get_settings

settings = get_settings()
if settings.uses_roles_anywhere:
    certificate = load_certificates(settings.roles_anywhere_certificate)[0]
    print("roles-anywhere; certificate expires", certificate.not_valid_after_utc.isoformat())
else:
    print("iam-user (access key)")
PY
```

Sources (read 31 Dec 2026): AWS IAM Roles Anywhere, "The IAM Roles Anywhere trust model" ("IAM Roles Anywhere checks that the certificate was issued by a certificate authority configured as a trust anchor in the account"), https://docs.aws.amazon.com/rolesanywhere/latest/userguide/trust-model.html; "IAM Roles Anywhere CreateSession API" (`durationSeconds` "from 900 seconds (15 minutes) up to 43200 seconds (12 hours)"; "If the action is successful, the service sends back an HTTP 201 response"), https://docs.aws.amazon.com/rolesanywhere/latest/userguide/authentication-create-session.html; AWS Private CA, "Terms and concepts" (a client "checks that the end-entity certificate has not expired"; the certificate's validity "Not After"), https://docs.aws.amazon.com/privateca/latest/userguide/PcaTerms.html, read to confirm the expiry rule although our CA is self-managed (ADR-007 amendment).

Sources (read 1 Jan 2027): AWS STS API reference, "GetCallerIdentity" ("No permissions are required to perform this operation. If an administrator attaches a policy to your identity that explicitly denies access to the `sts:GetCallerIdentity` action, you can still perform this operation."), https://docs.aws.amazon.com/STS/latest/APIReference/API_GetCallerIdentity.html; AWS IAM user guide, "Troubleshoot Signature Version 4 signing for AWS API requests" (`SignatureDoesNotMatch`: "the signature value in your HTTP request to AWS did not match the signature that the AWS service calculated"; one cause, "The secret access key does not match the access key ID that you specified"), https://docs.aws.amazon.com/IAM/latest/UserGuide/reference_sigv-troubleshooting.html.

---

## 5. Production on App Platform (ADR-036, 25 Dec 2026)

Production is staging's App Platform layout again, in its **own DigitalOcean team, AWS account, WorkOS environment, Postmark server and GitHub environment** ([ADR-036](adr/036-production-environment.md)). It replaces the DOKS design of sections 1 to 3 (ADR-008) for production. Nothing below exists until the owner runs these steps; the founder approves each one that creates something or costs money.

### RB-25: Production environment: setup, promotion, rollback (ADR-036)

| Thing | Value |
|---|---|
| App | `cloudoptics-production` from `infra/digitalocean/app.production.yaml`, region `lon`, project `Cloudoptics Production` |
| Database | `cloudoptics-production-pg`, `db-s-1vcpu-2gb` (47 connections, ADR-029), storage autoscaling on, standby optional |
| AWS | its own account: bucket `cloudoptics-public-<account>`, broker role `CloudopticsProductionBroker`, KMS `alias/cloudoptics-production-secrets`, Roles Anywhere anchors `cloudoptics-production-a/-b`, CI role `CloudopticsProductionDeployer` |
| Workflows | Production setup, Deploy production (promote, rollback), Restore test (`target: production`); all from `main` only, all in the GitHub environment `production` (no other job can name it), one at a time (concurrency group `production`, which the production restore test joins too) |
| Rulesets | `main`: changes only through pull requests, no force push, no deletion (step 0). `production/**`: production static-site branches are protected: created once by the workflows, never updated, force-pushed or deleted (step 6) |
| Secrets (environment `production`) | `PRODUCTION_DIGITALOCEAN_TOKEN`, `PRODUCTION_AWS_DEPLOYER_ROLE_ARN`, `PRODUCTION_WORKOS_API_KEY`, `PRODUCTION_POSTMARK_API`, `PRODUCTION_ALERT_EMAILS`, `PRODUCTION_PLATFORM_ADMIN_EMAILS` (the staff who get RB-34's alert: production does not start without it); optional `PRODUCTION_FX_RATE_OWNER_EMAILS`, `PRODUCTION_FX_FEED_URL`, `PRODUCTION_JIRA_CLIENT_SECRET` (ADR-033 §8), `PRODUCTION_ANTHROPIC_API_KEY` (O11), and the pilot customers' workspace ids `PRODUCTION_MAP_GATE_EXCLUDED_WORKSPACES`, `PRODUCTION_COSTMAP_DEPLOY_WORKSPACES`, `PRODUCTION_COSTMAP_MOVES_WORKSPACES`, `PRODUCTION_COSTMAP_ROUNDTRIP_WORKSPACE` (secrets: each step's settings are printed in the public log, and only secrets are masked) |
| Variables (environment `production`) | `PRODUCTION_PUBLIC_HOST`, `PRODUCTION_WORKOS_CLIENT_ID`, `PRODUCTION_POSTMARK_FROM`; optional `PRODUCTION_JIRA_CLIENT_ID` (variable or secret) and the switches, `true` or `false` (RB-18): `PRODUCTION_JIRA_ISSUES`, `PRODUCTION_COSTMAP_MOVES`, `PRODUCTION_DATA_LOCATION`, `PRODUCTION_FX_STALE_ALERTS`, `PRODUCTION_MAPPING_RELOAD_ENABLED`, `PRODUCTION_NARRATIVE_ENABLED`, `PRODUCTION_WEEKLY_REVIEW` |
| Anything else the app needs | Nothing is typed into production's DigitalOcean console: Production setup removes any setting it does not carry, puts back any value the spec sets, and names both in its log (RB-18). A new one gets a `PRODUCTION_` name here and a line in `provision.py` and both setup workflows (tested). A setting production cannot start without also goes in the setup job's "Check the credentials are present" step, and reaches production as below ("A release that adds a required setting") |
| Cost | about $53 a month; about $83 with the standby node (ADR-036 §9; at most $3 more if DigitalOcean bills the static components) |

Every production name starts `PRODUCTION_` on purpose: a GitHub environment secret only replaces a repository secret of the **same** name, so a job reading `DIGITALOCEAN_TOKEN` would get staging's when production's is missing. CI fails if a production job reads anything else, or another job reads a `PRODUCTION_` name.

#### Owner steps, in order (once)

0. **Prerequisites.** This change is merged, and Deploy staging has run once since: `curl -s https://<staging host>/api/healthz` shows a 40-character `build`. Without it nothing can be promoted. **Before any production secret exists**, confirm that a ruleset makes `main` take changes only through pull requests and refuse force pushes and deletion (create it if not; production runs only what is on `main`). From a checkout of this repository (`gh` fills in `{owner}` and `{repo}`):

   ```bash
   gh api --method POST "repos/{owner}/{repo}/rulesets" --input - <<'EOF'
   {
     "name": "main",
     "target": "branch",
     "enforcement": "active",
     "bypass_actors": [],
     "conditions": {"ref_name": {"include": ["~DEFAULT_BRANCH"], "exclude": []}},
     "rules": [
       {"type": "deletion"},
       {"type": "non_fast_forward"},
       {"type": "pull_request", "parameters": {
         "required_approving_review_count": 0,
         "dismiss_stale_reviews_on_push": false,
         "require_code_owner_review": false,
         "require_last_push_approval": false,
         "required_review_thread_resolution": false
       }}
     ]
   }
   EOF
   ```

   `gh api "repos/{owner}/{repo}/rulesets"` lists the repository's rulesets. Set `required_approving_review_count` to the number of approvals the team requires.
1. **Domain (founder decision, ADR-036 §6; A recommended).** For option A, move staging first and **keep the old host on staging as an alias** until just before step 8: in one PR change staging's host in the files ADR-036 §6 lists and add the old host `cloudoptics.cloudboosta.com` to staging's spec `domains` as `type: ALIAS`; add `staging.cloudoptics.cloudboosta.com` to the WorkOS **staging** environment's redirect URIs (keep the old one for now); merge; run Staging setup (it applies the domains; App Platform adds the records in the `cloudboosta.com` zone it manages and issues the certificate); wait until `https://staging.cloudoptics.cloudboosta.com/api/readyz` answers. Disconnect any staging connection whose stack points at the old host and reconnect it on the new one (stack updates and deletes ignore a failed callback, creates do not). The old host keeps answering for staging until step 8.
2. **DigitalOcean team.** Create a new team (top-left team menu → Create a team), name "Cloudoptics Production", billing on the founder's card, members with 2FA only. In that team: API → Generate New Token, name `github-production`, 90 days, **custom scopes**: `app:create`, `app:read`, `app:update`; `database:create`, `database:read`, `database:update`, `database:delete` (only the restore test's temporary cluster is ever deleted), `database:view_credentials`; `project:create`, `project:read`, `project:update`, `project:assign_resource`; `uptime:create`, `uptime:read`, `uptime:update`. If a run fails with 403 on a call, add that scope (the error names the path). Set a billing alert at $70 (Billing → Billing alerts).
3. **AWS account.** Create a new member account for production (AWS Organizations → Add an AWS account; root MFA; a $10 budget alert). Account-level S3 Block Public Access must allow a public **bucket policy** (the templates bucket is public read of `cfn/v1/*` only, ACLs stay blocked), as in staging's account. Read the repository's OIDC subject prefix (GitHub's immutable format, `repo:<owner>@<owner id>/<repo>@<repo id>`) from a checkout of this repository:

   ```bash
   gh api "repos/{owner}/{repo}/actions/oidc/customization/sub" --jq 'select(.use_default and .use_immutable_subject) | .sub_claim_prefix'
   ```

   It prints one line starting `repo:` and holding two `@<id>` parts. If it prints nothing, the repository uses a customised or name-only subject: stop and open an issue (the deployer trusts GitHub's default immutable subject only, and the stack refuses any other prefix). In the new account, eu-west-2: CloudFormation → Create stack → upload `infra/aws/production-deployer.yaml`, stack name `cloudoptics-production-deployer`, `GitHubSubjectPrefix` = the printed line, `GitHubRepository` as shown (`<owner>/<repo>`), `CreateOidcProvider` `true` (or `false` if the account already has GitHub's provider). The role then trusts only Production setup on `main` in this repository's `production` environment. Copy the output `DeployerRoleArn`. If the repository is ever renamed or moved, update the stack with the new prefix and name before the next Production setup.
4. **WorkOS production environment.** Dashboard → switch to Production → add a payment method (WorkOS requires one to activate production; AuthKit is free to 1M monthly active users). Redirect URI `https://<production host>/app/`, the same sign-in and sign-out settings as staging, MFA settings as RB-19. API Keys → create one: **it is shown once**. Copy the production client ID and API key.
5. **Postmark.** Servers → Create server, named **"Cloudoptics Production"** (Production setup refuses a server whose name lacks "production"). Same sender signature or domain as staging (or verify the production one: DKIM and Return-Path). Copy its Server API token.
6. **GitHub environment.** Settings → Environments → create `production`, or open it if it already exists and check every setting below. Do not run Production setup, Deploy production or the production restore test before this step: a run that names an environment that does not exist creates it, without reviewers or branch rules. Settings:
   - Required reviewers, one of two set-ups (a founder decision, ADR-036 §10, recorded at step 7): **(a)** two or more reviewers, with **Prevent self-review** on, so whoever starts a run cannot approve it; or **(b)** a single reviewer with Prevent self-review **off**, the reason recorded in the step 7 approval. (GitHub needs one approval from the listed reviewers; with one reviewer and Prevent self-review on, that reviewer's own runs cannot be approved.)
   - **Allow administrators to bypass** off.
   - Deployment branches: Selected branches → `main` only.
   - The secrets and variables in the table above.

   Then confirm that a ruleset protects the production static-site branches `production/**` (create it if not): the workflows create `production/<commit>` once and never move it. From a checkout of this repository:

   ```bash
   gh api --method POST "repos/{owner}/{repo}/rulesets" --input - <<'EOF'
   {
     "name": "production releases",
     "target": "branch",
     "enforcement": "active",
     "bypass_actors": [],
     "conditions": {"ref_name": {"include": ["refs/heads/production/**"], "exclude": []}},
     "rules": [
       {"type": "update", "parameters": {"update_allows_fetch_and_merge": false}},
       {"type": "deletion"},
       {"type": "non_fast_forward"}
     ]
   }
   EOF
   ```

   It leaves creation open (the workflows push each new release branch with their own token). If a ruleset ever restricts branch creation, allow GitHub Actions to create `production/**`.
7. **Approval point.** The founder approves, in writing (issue or PR comment): the domain option (A: when to drop the old host's alias from staging), about **$53 a month** (or about **$83** with the standby; at most $3 more if DigitalOcean bills the static components), standby on or off, Roles Anywhere or the IAM user, the reviewers of step 6 (option a or b, with the reason for b), and the rulesets of steps 0 and 6.
8. **Create production.** Option A only, first: drop the old host's alias from staging's spec (a PR), merge, run Staging setup, and remove the old host from WorkOS staging's redirect URIs. Production setup refuses a host that staging's spec still names, as its domain or an alias. Then Actions → Production setup → Run workflow on `main`: `release: staging`, `kms: required`, `broker_credentials: roles-anywhere`, `standby` as approved. Its first job, without secrets, shows the release (the commit staging runs and its cosign-verified image digest) in the run summary; approve the `setup` job only if that is the release you mean. After approval it verifies the release again, checks the credentials (Postmark server name, WorkOS key), sets up the AWS account as the deployer role, **proves the broker credentials** (`check_broker.py`), creates the database (a few minutes), the app and the firewall, waits for the deployment and smoke-tests the app's own address. If the broker check fails with Roles Anywhere, run it again with `broker_credentials: iam-user` and open an issue.
9. **DNS.** In staging's team (which holds the `cloudboosta.com` zone): Networking → Domains → `cloudboosta.com`. First delete any record App Platform left there for the production host (an A, AAAA or CNAME record named after it, from staging's old domain or alias). Then add a CNAME from the production host to the app's default address (`<app>.ondigitalocean.app`, production team → Apps → cloudoptics-production → Settings → Domains shows it and the record it expects). Wait for the domain to show Active (App Platform issues the certificate). Then run Production setup again with `release: current` and `commit` = the commit production runs (step 8's run summary shows it): it creates the two uptime checks once the host answers.

#### A release that adds a required setting

A release that adds a setting production refuses to start without (for example #200's `RATE_LIMIT_KEY`) reaches production through **Production setup with `release: staging`**, never through Deploy production:

1. The pull request adds the setting's route (`provision.py` and both setup workflows) and its name to Production setup's "Check the credentials are present" step. CI checks it (`test_provision.py`): production's API and worker settings, built from exactly what a first Production setup run supplies (bootstrap's outputs and the values that step requires), must pass `Settings()` (its validators) and every public `require_*` method of `Settings`. A second test fails if `main.py` or `worker.py` calls any other method on their settings at start-up (name a new check `require_*` on `Settings`). A check made some other way is not seen.
2. After it merges and staging runs it: add the GitHub secret `PRODUCTION_<NAME>` to the `production` environment.
3. Actions → Production setup → `release: staging`. The workflow comes from `main`, so it passes `PRODUCTION_<NAME>` and refuses to go on without it; the release commit's `provision.py` (the new release) puts it on the app.

Why not the others: with `release: current` the release's own `provision.py` predates the setting and ignores it. Deploy production's promote step passes only the DigitalOcean token and the alert addresses, and the keep rule has no value on the app to keep, so the new release would fail to start: App Platform keeps the old deployment (no outage), but nothing is promoted. Later releases promote as usual: the value is on the app and every run keeps it.

#### Verification (after step 9)

- `curl -s https://<production host>/api/healthz` shows the released commit as `build`; `/api/readyz` answers 200; `scripts/check-staging-layout.sh https://<production host>` passes.
- Sign in with a WorkOS production user (not a staging one: users do not carry over); the invitation email arrives from Postmark's production server (its Activity tab shows it).
- An alert reaches `PRODUCTION_ALERT_EMAILS` (App Platform → Settings → Alerts shows the recipients; trigger a test from Uptime).
- The templates `https://cloudoptics-public-<production account>.s3.eu-west-2.amazonaws.com/cfn/v1/cloudoptics-access.yaml` and `https://<production host>/cfn/cloudoptics-access.yaml` answer.
- **First restore test:** Actions → Restore test → `target: production`, `confirm: restore`, `allow_empty: true` until the first workspace exists. About $0.05.
- In the production team only: one app, one database cluster (no restore-test leftovers). In staging's team: nothing named `cloudoptics-production*`.

#### Go-live checklist (before the first pilot customer)

- [ ] Domain final (step 1); no pilot stack exists on any other host.
- [ ] Legal pages: `SITE_LEGAL_PAGES` and `SITE_LEGAL_APPROVED` decided (both `off` in both specs today; ADR-025). Changing them is a spec change in both files, then a promotion.
- [ ] `CLOUDOPTICS_PLATFORM_ADMIN_EMAILS` set (`PRODUCTION_PLATFORM_ADMIN_EMAILS`) to staff only.
- [ ] A rollback drill: promote a second release, roll back (`action: rollback`), promote again. Rollback needs two releases, so do it before customers arrive.
- [ ] The founder's own AWS account disconnected from staging (stack deleted) before it connects to production: the customer roles have fixed names, so one AWS account connects to one environment at a time.
- [ ] On-call rota (§4.2) and RB-10 cover production; the Roles Anywhere certificate's expiry is on the calendar (Production setup at least every 30 days).
- [ ] Restore test passed; billing alerts set (DigitalOcean $70, AWS $10).

#### Routine operations

- **Promote** (the normal production deploy): Actions → Deploy production → `action: promote` (optionally `commit`: the commit you expect staging to run). The first job, without secrets, shows the commit and the cosign-verified digest in its summary; approve the `promote` job only if that is the release you mean. After approval it verifies the approved digest again, refuses an older release (use rollback), one that lacks a migration production has run, or one that changes `infra/cloudformation/published/` (run **Production setup** with `release: staging` instead: it uploads the templates first), deploys that commit's spec with the image by digest, waits and smoke-tests. Migrations run first in the PRE_DEPLOY job; if they fail, the old version keeps serving.
- **Roll back:** Deploy production → `action: rollback` (optionally `deployment`: an App Platform deployment ID). It picks the newest earlier deployment that ran another release and that App Platform accepts (the ten most recent successful ones), and **refuses when the two releases differ in migrations**: roll forward instead (RB-08). App Platform restores that deployment's code, configuration and app spec as a new deployment; the workflow waits for it and checks it runs the target's commit and digest. The image is the one verified when that release was promoted; it is not verified again. Data is never rolled back. Keep the `production/<commit>` branches: rollbacks and the console name them.
- **Re-apply settings or rotate credentials:** Production setup with `release: current` and `commit` = the commit production runs (the last run's summary, or `build` from `/api/healthz`); it refuses any other commit and keeps production's image (rotates the Roles Anywhere certificate and re-applies WorkOS, Postmark and alert settings). The certificate lasts `certificate_days` (30 by default); the app warns 7 days before expiry.
- **Secret rotation:** as RB-18, with production's values in the `production` environment, then Production setup `release: current` (with `commit`). Database passwords: `doctl databases user reset` with a production-team token, then Production setup at once.
- **Restore and DR:** RB-11 with `DEPLOY_ENVIRONMENT=production` and production's team token (locally) or the Restore test workflow with `target: production`. Production has no second-region copy either (docs/10 B5 gap, RB-11).
- **Failure in a run:** the log shows App Platform's failed steps, and the deploy and run logs only through `scripts/app-log-summary.sh` (exception classes, our frames, exit codes): the repository's logs are public. App IDs, the default address and the AWS account ID are masked. Use the App Platform console (production team) for the full logs.
