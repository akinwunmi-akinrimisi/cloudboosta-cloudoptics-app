# SOC 2 readiness: gap assessment

**Product:** Cloudoptics by Cloudboosta · **PRD v2 item:** 4d-2, "SOC 2 readiness review" ([docs/15_prd_v2.md](../15_prd_v2.md) §5 stage 4d) · **Written:** 25 Dec 2026 · **Code described:** `main` at commit `71bdde0`

**Criteria used:** AICPA 2017 Trust Services Criteria, with the revised points of focus of 2022 (Sources [1], [2]).

**For:** the founder, and later the auditor. This is a readiness review by the engineering side, not an audit opinion. A SOC 2 report is issued by a CPA acting as the practitioner ([3]).

**This repository is public.** No secrets, account IDs, hostnames or personal email addresses appear here.

---

## 1. Summary

**Cloudoptics is not ready for a SOC 2 Type 1 today.**

The technical controls in the product are strong for a company of this size:

- forced row-level security, tested in CI;
- an append-only, hash-chained audit log;
- secrets encrypted with AES-256-GCM, bound to their workspace, with KMS envelope encryption built (turning KMS on is an owner step, CC6.1);
- read-only AWS roles, with each permission documented;
- signed container images;
- security scanning on every pull request.

**The gaps are in governance and operations.** The company has one person. There are no written policies, no formal risk assessment, no vendor register and no HR controls. Nobody else reviews a change before it reaches `main`. On-call is not staffed. Monitoring stops at platform alerts. Backups cover 7 days in one region, and a restore has never been run. These are normal for a one-person company, but each one is a finding in an audit. They are named plainly in §5.

Most gaps are paperwork and settings, not code. The large items are:

- people (oversight, segregation of duties, on-call cover);
- a production environment, which does not exist yet;
- logging and monitoring that keep evidence long enough for a Type 2 period.

**Counts, from the table in §5.** Of the 33 Security criteria (CC1.1 to CC9.2):

| State | Count | Criteria |
|---|---|---|
| Largely in place | 4 | CC2.1, CC6.1, CC6.3, CC6.8 |
| Partly in place | 14 | CC2.3, CC3.1, CC3.2, CC4.1, CC4.2, CC5.1, CC5.2, CC6.2, CC6.5, CC6.6, CC6.7, CC7.1, CC7.4, CC8.1 |
| Not in place | 15 | CC1.1, CC1.2, CC1.3, CC1.4, CC1.5, CC2.2, CC3.3, CC3.4, CC5.3, CC6.4, CC7.2, CC7.3, CC7.5, CC9.1, CC9.2 |

## 2. Which categories to include

Security, the common criteria CC1 to CC9, is the base of every SOC 2. AICPA's text says an examination without it is possible but "uncommon", and the common criteria apply to every category anyway ([1], [3]).

| Category | Recommendation | Why |
|---|---|---|
| **Security** (CC1 to CC9) | **Include** | The base. Our customers' first question is how we protect access to their AWS accounts |
| **Confidentiality** (C1.1, C1.2) | **Include in the first report** | It adds only two criteria. Customer billing data is commercially sensitive ([docs/10](../10_security_devops_and_gtm_foundations.md) §A2), and buyers such as fintechs will ask. Deletion with proof already exists ([RB-14](../11g_runbooks_and_operational_readiness.md#rb-14-data-deletion-requests-adm-7)). The plan in docs/10 already named Security plus Confidentiality for Type 1 ([docs/10](../10_security_devops_and_gtm_foundations.md) §A7.3) |
| **Availability** (A1.1 to A1.3) | **Leave out of the Type 1; add it for the Type 2 period once A1.2 and A1.3 are closed** | The PRD sets 99.5% a month ([docs/15_prd_v2.md:430](../15_prd_v2.md)). But today backups are 7 days in one region, the restore test has never run, there is no second region and no on-call cover (§5, A1). Including it now would produce findings, not assurance. Add it when the second-region copy and quarterly restore evidence exist |
| Processing Integrity | Not now | "Totals within 1% of the invoice" is a product goal with a CI check ([docs/15_prd_v2.md](../15_prd_v2.md) §2), but this category is heavy to evidence. Reconsider if customers ask |
| Privacy | Not now | For customer cloud data we are a processor, and DPA terms cover that (legal C1 in [docs/legal/decisions-for-pm.md](../legal/decisions-for-pm.md)). NDPA and UK GDPR duties are handled in the launch checklist ([launch-checklist.md](launch-checklist.md) §B) |

**Watch the 2027 criteria.** On 28 Oct 2026 the AICPA proposed updated SOC 2 Trust Services Criteria. Comments close on 15 Jan 2027. If approved, they apply to engagements beginning on or after 31 Dec 2027, with early adoption allowed ([4]). A Type 1 in 2027 can use the 2017 criteria with the 2022 points of focus. Check the final text before planning the Type 2 period.

## 3. The system and its boundary

A SOC 2 report describes one system. Ours would be "the Cloudoptics service".

| In the system | Reference |
|---|---|
| API, worker, migrate job, web app, public site, demo (DigitalOcean App Platform, London) | `infra/digitalocean/app.yaml` |
| Managed PostgreSQL 16 database and its backups | `infra/digitalocean/provision.py:88-119`, [RB-11](../11g_runbooks_and_operational_readiness.md#rb-11-database-restore-and-disaster-recovery) |
| Cloudoptics' AWS broker account: broker role, KMS key, template bucket, Roles Anywhere | `infra/aws/bootstrap.py`, [ADR-007](../adr/007-iam-roles-anywhere-private-ca-secrets.md) |
| The customer-deployed CloudFormation templates | `infra/cloudformation/` |
| Source code, CI/CD and container registry (GitHub) | `.github/workflows/` |
| People and procedures: the founder, any staff in `CLOUDOPTICS_PLATFORM_ADMIN_EMAILS`, and the runbooks | [docs/11g](../11g_runbooks_and_operational_readiness.md) §4 |

**Subservice organisations.** We recommend the carve-out method: their controls are described, but not tested by our auditor. We then review each one's own SOC report every year (CC9.2).

| Organisation | What it provides |
|---|---|
| DigitalOcean | Hosting and the database. Its edge runs on Cloudflare ([docs/legal/sources.md:100-101](../legal/sources.md)) |
| AWS | The broker account, KMS, and the customers' accounts we read |
| WorkOS | Sign-in and MFA |
| Postmark | Email |
| GitHub | Code, CI and the image registry |
| Anthropic | Report wording, only when switched on |

**Complementary user entity controls.** The report will say which controls customers must run. Customers must:

- deploy our template and keep it current;
- manage who in their workspace is Admin, Member or Viewer;
- turn on "MFA required" if they want it (it is off by default: `apps/api/migrations/versions/0001_tenancy_identity_connections_audit.py:41`);
- protect the External ID in their own account;
- delete the stack when they leave.

## 4. How to read the table

Each row is one criterion of the 2017 Trust Services Criteria ([1], [2]).

- **Current state:** what exists today, with its evidence.
- **Gap:** what an auditor would not find.
- **Effort:** S = under a week of work; M = one to four weeks; L = more than a month, or it needs a hire, a vendor or money.
- **Owner:** Founder (a decision or a business action), Engineering (code or configuration), or Vendor (bought in).
- **IDs:** CC, A and C numbers are Trust Services Criteria. "Legal D5" or "legal R4" means that decision in [docs/legal/decisions-for-pm.md](../legal/decisions-for-pm.md). S1 to S6 are decisions and SO1 to SO3 owner actions from this document (§9).

Facts about GitHub settings were read with the GitHub API on 25 Dec 2026, because they live in GitHub, not in the repository:

- `main` has no branch protection and no rulesets;
- the deploy environments `staging` and `cba-cloudoptics` have no protection rules;
- secret scanning and push protection are on;
- Dependabot security updates are off;
- the repository has one collaborator.

## 5. Gap table

### CC1 Control environment

| Criterion | Current state and evidence | Gap | Effort | Owner |
|---|---|---|---|---|
| CC1.1 Integrity and ethical values | Not in place. No code of conduct or ethics policy in the repository (searched `docs/`). Product principles exist ([docs/15_prd_v2.md](../15_prd_v2.md) §4) | Write a code of conduct and an acceptable-use policy. Everyone with access signs them once a year | S | Founder |
| CC1.2 Board oversight, independent of management | Not in place. One founder makes every decision ([docs/15_prd_v2.md](../15_prd_v2.md) §11) | Name an oversight body: for example, an outside adviser who meets the founder quarterly to review security, risks and incidents. Keep minutes | M | Founder |
| CC1.3 Structures, reporting lines, authority | Not in place. The runbooks name roles (incident commander, on-call; [RB-05](../11g_runbooks_and_operational_readiness.md#rb-05--on-call-escalation-flow)), but the people are "TODO" (`docs/11g_runbooks_and_operational_readiness.md:324-325`). The PRD names a project manager and a technical lead without naming people ([docs/15_prd_v2.md](../15_prd_v2.md) §10) | An org chart; a named security owner; a privacy lead (legal D5 in [decisions-for-pm.md](../legal/decisions-for-pm.md)); a responsibility table | S | Founder |
| CC1.4 Attract, develop and keep competent people | Not in place. No job descriptions, hiring checks, training plan or records. docs/10 plans training at onboarding and every year ([docs/10](../10_security_devops_and_gtm_foundations.md) §A8) | Role descriptions, background checks where the law allows, security training at joining and every year, with records. Contractors too. GAID 2025 also asks for a written, published schedule of privacy sensitisation and training for staff (Art 7(g), Art 30; [6]) | M | Founder |
| CC1.5 Accountability for internal control | Not in place. No control owners or performance measures | Name an owner for each control in §5. Review the controls in the quarterly oversight meeting (CC1.2) | S | Founder |

### CC2 Communication and information

| Criterion | Current state and evidence | Gap | Effort | Owner |
|---|---|---|---|---|
| CC2.1 Relevant, quality information | Largely in place. Architecture, ADRs, runbooks and a PRD trace that CI checks ([docs/09](../09_architecture_data_and_api_design.md), [docs/adr](../adr/README.md), `scripts/prd_trace.py`). Every change after the first three commits (22 Oct 2026) has gone through a pull request. That is a practice, not enforced (CC8.1) | Write the SOC 2 system description. docs/09 describes the planned DOKS design; the as-built system is App Platform ([docs/11g](../11g_runbooks_and_operational_readiness.md) §4). Add an asset inventory and data-flow diagram of what runs (a 2022 point of focus) | M | Engineering |
| CC2.2 Internal communication | Not in place. Objectives and runbooks are written ([docs/10](../10_security_devops_and_gtm_foundations.md) §A1, [docs/11g](../11g_runbooks_and_operational_readiness.md)). No policy acknowledgements. Where to log an incident is still "TODO" (`docs/11g_runbooks_and_operational_readiness.md:476`) | A private place for incidents and security notes; policy sign-off; a way for anyone to report a concern | S | Founder |
| CC2.3 External communication | Partly in place. A security page (`apps/site/src/pages/security.astro`). Legal pages drafted but switched off (`infra/digitalocean/app.yaml:153-158`, [ADR-025](../adr/025-legal-pages-behind-build-switches.md)). A reporting address and `security.txt` are promised "before the beta opens to the public" (`apps/site/src/pages/security.astro:239-244`) but do not exist. No status page ([docs/11g §3.3](../11g_runbooks_and_operational_readiness.md#33-operational-readiness-checklist-before-beta-end-of-s6)) | Publish the terms, privacy notice, DPA and sub-processor list; `security.txt` and a disclosure policy; a status page; a written process for telling customers about incidents and template changes | M | Founder, Engineering |

### CC3 Risk assessment

| Criterion | Current state and evidence | Gap | Effort | Owner |
|---|---|---|---|---|
| CC3.1 Clear objectives | Partly in place. Security objectives ([docs/10](../10_security_devops_and_gtm_foundations.md) §A1), quality bars ([docs/15_prd_v2.md](../15_prd_v2.md) §8), SLOs ([docs/11g](../11g_runbooks_and_operational_readiness.md) §2.1) | The founder approves them as the company's objectives, with a stated risk tolerance | S | Founder |
| CC3.2 Identify and analyse risks | Partly in place. A threat model with T1 to T16 ([docs/10](../10_security_devops_and_gtm_foundations.md) §A3) and a risk register ([docs/11e](../11e_engineering_risk_register.md)), both dated 22 Oct 2026. The register says it is reviewed weekly (`docs/11e_engineering_risk_register.md:5`), but there is no record of any review, and it still describes the planned DOKS design | A dated risk assessment at least once a year and on major change. Cover business, legal, vendor and technology risks, and the 2022 points of focus: asset inventory, data classification, threats and vulnerabilities, residual risk ([2]). Keep the review minutes | M | Founder, Engineering |
| CC3.3 Fraud risk | Not in place. Insider risks are in the threat model (T11, [docs/10](../10_security_devops_and_gtm_foundations.md) §A3), but no fraud assessment exists | Assess fraud: staff reading customer data, changing exchange rates every customer's figures use ([ADR-010](../adr/010-exchange-rates-are-set-by-hand-by-cloudoptics-staff.md)), and, from stage 4a, payments and refunds | S | Founder |
| CC3.4 Significant changes | Not in place. ADRs and dated PRD amendments record design changes, for example AWS-only on 24 Dec 2026 ([docs/15_prd_v2.md](../15_prd_v2.md) §11). They are not checked against risk | Add "risk impact" to the ADR template and to the PRD decision log; re-run CC3.2 on big changes (payments, production launch, the write role) | S | Founder |

### CC4 Monitoring activities

| Criterion | Current state and evidence | Gap | Effort | Owner |
|---|---|---|---|---|
| CC4.1 Ongoing and separate evaluations | Partly in place. CI checks every pull request (`.github/workflows/ci.yml`). The first code security audit ran in Nov 2026 ([RB-19](../11g_runbooks_and_operational_readiness.md#rb-19-security-audit-follow-ups)). The second is to do ([docs/prd-trace.yaml](../prd-trace.yaml) `3a-1`). The outside pen test is scoped ([pen-test-scope.md](pen-test-scope.md)). The restore test is built but has never run (`.github/workflows/restore-test.yml:23-24`, [release-checklist.md](../release-checklist.md) item OPS-8) | A yearly calendar: quarterly access review and restore test, a code audit before each major release, a pen test every year, and a quarterly control self-check, each with a record | M | Founder, Engineering |
| CC4.2 Report and fix deficiencies | Partly in place. [RB-19](../11g_runbooks_and_operational_readiness.md#rb-19-security-audit-follow-ups) says to log leads privately, triage within 24 hours and fix within the SLAs: Critical 7 days, High 30, Medium 90 ([docs/10](../10_security_devops_and_gtm_foundations.md) §A8). Six owner checks there have been "TODO" since Nov 2026 (`docs/11g_runbooks_and_operational_readiness.md:772-777`) | A private tracker that shows each finding's dates against the SLA, reviewed by the oversight meeting. Close the six RB-19 owner checks | S | Founder |

### CC5 Control activities

| Criterion | Current state and evidence | Gap | Effort | Owner |
|---|---|---|---|---|
| CC5.1 Select controls that reduce risks | Partly in place. Each threat in the threat model names its controls ([docs/10](../10_security_devops_and_gtm_foundations.md) §A3) | A control matrix that maps risks to controls to evidence (this table can be its start) | M | Engineering |
| CC5.2 General controls over technology | Partly in place. See CC6 to CC8 | As CC6 to CC8 | — | Engineering |
| CC5.3 Policies and procedures | Not in place. Runbooks exist ([docs/11g](../11g_runbooks_and_operational_readiness.md) §4). **There are no written policies.** docs/10 planned about 15 ([docs/10](../10_security_devops_and_gtm_foundations.md) §A7.3) | Write and approve the policy set: information security; access control; change management; secure development; incident response; business continuity and disaster recovery; vendor management; data classification and retention; encryption and keys; logging and monitoring; vulnerability management; acceptable use; HR security; risk management; asset management | L | Founder (Engineering drafts) |

### CC6 Logical and physical access

| Criterion | Current state and evidence | Gap | Effort | Owner |
|---|---|---|---|---|
| CC6.1 Access security software, infrastructure and architecture | Largely in place:<br>• sign-in by WorkOS (`apps/api/src/cloudoptics/identity/auth.py`)<br>• a role check on every workspace route (`apps/api/src/cloudoptics/identity/deps.py:200-238`, `apps/api/tests/test_route_membership.py`)<br>• row-level security forced, with an app role that has `NOBYPASSRLS` (migration `0001`, lines 22 and 137-151), tested in CI (`apps/api/tests/test_rls_lint.py`, `apps/api/tests/test_cross_tenant.py`)<br>• secrets in AES-256-GCM with KMS envelope encryption (`apps/api/src/cloudoptics/connectors/crypto.py`), KMS key rotation on (`infra/aws/bootstrap.py:353`)<br>• database firewall open to the app only (`infra/digitalocean/provision.py:261-266`) | **KMS-required mode and Roles Anywhere are built but are owner steps** ([RB-20](../11g_runbooks_and_operational_readiness.md#rb-20-secrets-under-kms-and-broker-credentials-from-roles-anywhere-adr-007)). The repository does not show whether they are on.<br>Staff are an email list in a setting (`apps/api/src/cloudoptics/identity/deps.py:58-61`), not a managed group.<br>No asset inventory or data classification policy (2022 points of focus) | M | Engineering, Founder |
| CC6.2 Register, authorise and remove users | Partly in place. Customers: workspace invites need a verified email (`apps/api/src/cloudoptics/identity/invites.py:1-7`); admins remove members, and each step is audited. Staff: added by editing a setting. Infrastructure access (GitHub, DigitalOcean, AWS, WorkOS, Postmark): no written process | Joiner, mover and leaver steps for staff and every admin console, with a checklist and a record. Removal on the day someone leaves ([RB-18](../11g_runbooks_and_operational_readiness.md#rb-18-secret-rotation-staging) already rotates secrets "when someone leaves") | S | Founder |
| CC6.3 Role-based access, least privilege, segregation of duties | Largely in place in the product:<br>• Admin, Member and Viewer (`apps/api/src/cloudoptics/identity/deps.py:34-35`)<br>• break-glass for staff, read-only, MFA, 15 to 120 minutes, every request logged (`apps/api/src/cloudoptics/support/service.py:1-12`, `:38-41`)<br>• AWS reader roles that list their actions explicitly; the optional map role also has an explicit deny for data and secrets (`infra/cloudformation/cloudoptics-access.yaml:1008`, [docs/aws-map-permissions.md](../aws-map-permissions.md))<br>• the broker may assume only named roles (`infra/aws/bootstrap.py:173-177`) | **No segregation of duties between people.** One person writes code, merges it, deploys, administers the database and acts as staff. A quarterly access review is planned ([docs/10](../10_security_devops_and_gtm_foundations.md) threat T11) but has never been run.<br>Compensating controls to document: CI gates, signed images, the audit log, outside review. 192 of the 217 commits on `main` carry a Claude co-author trailer (git log, case-insensitive, 25 Dec 2026): changes are written and reviewed with AI coding agents. Agree with the auditor how that review is treated. It does not, by itself, give segregation between two people | M | Founder |
| CC6.4 Physical access | Not in place, and largely not ours: no data centres or offices of our own. DigitalOcean and AWS run the physical controls | Carve these out to the subservice organisations and review their SOC reports every year (CC9.2). Write a device policy for laptops: disk encryption, screen lock, updates. The ICO names Cyber Essentials as a good starting point for such basics ([7]) | S | Founder |
| CC6.5 Dispose of assets; data cannot be recovered | Partly in place. Workspace and connection deletion with before-and-after counts as a certificate (`apps/api/src/cloudoptics/privacy/deletion.py:17-24`, [RB-14](../11g_runbooks_and_operational_readiness.md#rb-14-data-deletion-requests-adm-7)). Exports expire after 7 days ([RB-15](../11g_runbooks_and_operational_readiness.md#rb-15-exports)). Backups age out after 7 days ([RB-11](../11g_runbooks_and_operational_readiness.md#rb-11-database-restore-and-disaster-recovery)) | Several retention purges are not built: the audit log, rate-limit counters, the email log, invitations and sign-up records. Deleting a person's account is not built either (legal R4, R5, R7, R8, R11 and R12 in [decisions-for-pm.md](../legal/decisions-for-pm.md); PR #200 is open, not merged). No device-disposal procedure | M | Engineering |
| CC6.6 Threats from outside the system boundary | Partly in place:<br>• rate limits per user, workspace and address (`apps/api/src/cloudoptics/platform/ratelimit.py`, [RB-13](../11g_runbooks_and_operational_readiness.md#rb-13-rate-limiting-and-abuse))<br>• the stack callback hardened after audit run 1 (PR #78)<br>• TLS at the platform edge | No WAF or IP block list: "App Platform has no IP block list" (`docs/11g_runbooks_and_operational_readiness.md:546`). HTTP security headers (HSTS, `frame-ancestors`) are not sent (`docs/14_landing_and_onboarding_plan.md:287`). The planned DAST scan ([docs/11f](../11f_quality_testing_and_release_strategy.md) §1.6) is not in any workflow. No outside pen test yet | M | Engineering, Vendor |
| CC6.7 Protect data in transmission | Partly in place. TLS at the edge; the database requires TLS (`infra/digitalocean/provision.py:122-123`); export downloads are `no-store` (`apps/api/src/cloudoptics/exports/routes.py`) | HSTS (above). Check and record the email domain's SPF, DKIM and DMARC, planned at `p=reject` (`docs/11a_technology_stack_and_platform_choices.md:173`) | S | Engineering |
| CC6.8 Prevent or detect malicious software | Largely in place for the software supply chain:<br>• Actions pinned to SHAs; lockfiles; weekly Dependabot (`.github/dependabot.yml`)<br>• `pip-audit` and `pnpm audit` (`.github/workflows/ci.yml:55`, `:179`)<br>• Gitleaks, Semgrep, Trivy and an SBOM (`.github/workflows/ci.yml:206-236`)<br>• images signed and verified before deploy (`.github/workflows/container.yml:78-84`, `.github/workflows/deploy-staging.yml:44-72`) | No scan of the built container image (Trivy scans the file system). Base images are not in Dependabot (no `docker` entry in `.github/dependabot.yml`). A deploy started from the DigitalOcean console skips the signature check ([docs/11g §4.4](../11g_runbooks_and_operational_readiness.md#44-image-signing-and-the-admission-check-ops-9)). No endpoint protection policy for laptops | M | Engineering |

### CC7 System operations

| Criterion | Current state and evidence | Gap | Effort | Owner |
|---|---|---|---|---|
| CC7.1 Detect configuration changes and new vulnerabilities | Partly in place. Scans on every pull request (CC6.8). Weekly Dependabot. `cfn-lint` on templates (`.github/workflows/ci.yml:44`). The app spec is in code (`infra/digitalocean/app.yaml`) | No drift detection on DigitalOcean, AWS or GitHub settings. CloudTrail alerts on the broker account are planned ([docs/10](../10_security_devops_and_gtm_foundations.md) §A6) but not built. Dependabot security updates are off | M | Engineering |
| CC7.2 Monitor for anomalies | Not in place beyond platform alerts:<br>• App Platform alerts on CPU, memory, restarts and p95 time (`infra/digitalocean/app.yaml:55-58`, `:100-103`)<br>• uptime checks once `ALERT_EMAILS` is set (`infra/digitalocean/provision.py:323-352`)<br>• the audit log<br>• each request's wait for a database connection in `Server-Timing` and in a log warning ([ADR-029](../adr/029-database-connection-budget.md) §9) | No central logs: "App Platform keeps them only briefly" (`docs/11g_runbooks_and_operational_readiness.md:482`). No alerts on queue depth, failed jobs, freshness, audit-chain checks or the database (`docs/11g_runbooks_and_operational_readiness.md:348`). Sign-ins and failed sign-ins are not in our audit log. No error tracking: [ADR-009](../adr/009-grafana-cloud-sentry-and-posthog-for-observability.md) is "Proposed" and none of it is built. For a Type 2, logs must be kept for the whole period | L | Engineering, Vendor |
| CC7.3 Evaluate security events | Not in place. Severity levels ([RB-05](../11g_runbooks_and_operational_readiness.md#rb-05--on-call-escalation-flow)) and a 24-hour triage target for reports ([docs/10](../10_security_devops_and_gtm_foundations.md) §A8) exist on paper. No incident register | An incident register, even if it shows "none" each month | S | Founder |
| CC7.4 Incident response programme | Partly in place. [RB-10](../11g_runbooks_and_operational_readiness.md#rb-10-incident-response-staging-practical) and [RB-06](../11g_runbooks_and_operational_readiness.md#rb-06--security-event-summary): declare, stabilise, tell partners within 1 hour for P1 and 4 hours for P2, and start the 72-hour breach clock | On-call people not named (`docs/11g_runbooks_and_operational_readiness.md:324-325`). Never rehearsed. Regulator steps are not written into the runbook: the UK Information Commission, and the NDPC within 72 hours under NDPA s.40 ([5]). The customer breach notice (48 hours recommended, legal D11) is not yet in force | M | Founder |
| CC7.5 Recover from incidents | Not in place as evidence. Rollback ([RB-08](../11g_runbooks_and_operational_readiness.md#rb-08-deploy-and-rollback)) and restore ([RB-11](../11g_runbooks_and_operational_readiness.md#rb-11-database-restore-and-disaster-recovery)) are written | No restore has been run; the monthly schedule is commented out (`.github/workflows/restore-test.yml:23-24`). No post-incident review on record | M | Founder, Engineering |

### CC8 Change management

| Criterion | Current state and evidence | Gap | Effort | Owner |
|---|---|---|---|---|
| CC8.1 Authorise, design, test, approve and implement changes | Partly in place:<br>• every change after the first three commits (22 Oct 2026) has gone through a pull request, though nothing enforces it; CI runs (`.github/workflows/ci.yml`), coverage of at least 80% is enforced (`.github/workflows/ci.yml:46`)<br>• migrations are expand-only ([RB-08](../11g_runbooks_and_operational_readiness.md#rb-08-deploy-and-rollback))<br>• images are signed; design decisions are ADRs; new features ship switched off ([docs/15_prd_v2.md](../15_prd_v2.md) §11) | **`main` is not protected** (GitHub API, 25 Dec 2026). The required checks and the one approving review are only a wish list (`README.md:95`, `docs/11g_runbooks_and_operational_readiness.md:776`). The two deploy environments, `staging` and `cba-cloudoptics`, have no protection rules; fork approvals are "TODO" (`docs/11g_runbooks_and_operational_readiness.md:773`). No CODEOWNERS file, though `docs/14_landing_and_onboarding_plan.md:379` relies on one. No emergency-change procedure. No second human approver (CC6.3) | M | Founder |

### CC9 Risk mitigation

| Criterion | Current state and evidence | Gap | Effort | Owner |
|---|---|---|---|---|
| CC9.1 Reduce business-disruption risk | Not in place. One region and 7-day backups, accepted for staging only (`docs/11g_runbooks_and_operational_readiness.md:513`). Insurance unknown (legal D20 in [decisions-for-pm.md](../legal/decisions-for-pm.md)) | A business continuity and DR plan. **Key-person risk**: one person holds every admin login; the secondary on-call is "TODO" (`docs/11g_runbooks_and_operational_readiness.md:325`). Sealed emergency access for a named second person. Cyber insurance | L | Founder |
| CC9.2 Vendor and partner risk | Not in place. The DPAs of DigitalOcean, WorkOS, Postmark and Anthropic were read and dated ([docs/legal/sources.md:99-109](../legal/sources.md)). A sub-processor list is drafted behind a switch ([ADR-025](../adr/025-legal-pages-behind-build-switches.md)). docs/10 plans a register and an annual review ([docs/10](../10_security_devops_and_gtm_foundations.md) §A8) | A vendor register: service, data, risk rating, contract and DPA, SOC report reviewed (date), owner, exit plan. Include GitHub and AWS, and, from stage 4a, Paystack and Stripe. Review every year | M | Founder |

### Availability (if added for the Type 2 period)

| Criterion | Current state and evidence | Gap | Effort | Owner |
|---|---|---|---|---|
| A1.1 Capacity | Partly in place. Load and soak tests are built ([ADR-028](../adr/028-load-and-soak-testing.md), `.github/workflows/load-soak.yml`). A database connection budget is checked in CI, and outside calls no longer hold connections ([ADR-029](../adr/029-database-connection-budget.md) §8, `apps/api/tests/test_outside_calls.py`). CPU and memory alerts are set | The staging load runs have not happened yet ([docs/prd-trace.yaml](../prd-trace.yaml) `3a-2` owner action). No capacity review on a cadence | M | Engineering, Founder |
| A1.2 Environmental protections, backups, recovery infrastructure | Partly in place. Daily backups kept 7 days, point-in-time restore ([RB-11](../11g_runbooks_and_operational_readiness.md#rb-11-database-restore-and-disaster-recovery)) | No second-region copy and no 30-day retention (`docs/11g_runbooks_and_operational_readiness.md:491`). No production environment yet | M | Founder (cost), Engineering |
| A1.3 Test recovery | Not in place. The restore test is built and checks the schema, the data and every audit chain (`infra/digitalocean/restore_test.py:207-243`) | Never run. The PRD asks for a restore test every quarter ([docs/15_prd_v2.md:430](../15_prd_v2.md)) | S | Founder |

### Confidentiality

| Criterion | Current state and evidence | Gap | Effort | Owner |
|---|---|---|---|---|
| C1.1 Identify and keep confidential information | Partly in place. Assets are rated by sensitivity ([docs/10](../10_security_devops_and_gtm_foundations.md) §A2). Isolation and encryption as in CC6.1 | A data classification policy. Confidentiality terms in force (terms and DPA are off: `infra/digitalocean/app.yaml:153-158`). Retention periods decided (legal R1 to R12 in [decisions-for-pm.md](../legal/decisions-for-pm.md)) | M | Founder |
| C1.2 Dispose of confidential information | Partly in place. Deletion with a certificate ([RB-14](../11g_runbooks_and_operational_readiness.md#rb-14-data-deletion-requests-adm-7)). The audit log is kept after deletion by design ([ADR-015](../adr/015-data-deletion-keeps-the-audit-log.md)) | Build the purges (CC6.5). Decide and publish the audit log's retention (legal R4) | M | Engineering |

## 6. HR controls: stated plainly

A one-person company cannot show most HR controls yet. An auditor will look for each of these. Today **none exists in writing**:

| Control | Criterion | What to put in place before the Type 1 |
|---|---|---|
| Background checks before access | CC1.4 | A check for every employee and contractor with production access, where local law allows (UK and Nigeria) |
| Confidentiality or NDA agreement | CC1.1, C1.1 | Signed by everyone with access, contractors included |
| Security and privacy training | CC1.4, CC2.2 | At joining and every year, with a record. GAID 2025 asks for a published training schedule (Art 7(g), Art 30; [6]) |
| Onboarding and offboarding checklists | CC6.2 | Per system: GitHub, DigitalOcean, AWS, WorkOS, Postmark, the staff list setting |
| Disciplinary process for policy breaches | CC1.5 | One paragraph in the information security policy |
| Job descriptions with security duties | CC1.3, CC1.4 | For each role, including the on-call and staff (platform admin) duties |

## 7. Path to the audit

The AICPA guide defines the two report types. A **Type 1** reports on the system description and whether the controls were suitably designed **as of a point in time**. A **Type 2** adds whether they **operated effectively throughout a period**, with the auditor's tests and results ([3]).

| Step | What | When (estimate) | Done when |
|---|---|---|---|
| 0. Foundations | The S-effort items in §5 and §6. Protect `main`. Name on-call. Run the first restore test. Write the policies. Hold the first risk assessment. Start the vendor register | Before the Nigeria launch where possible ([launch-checklist.md](launch-checklist.md)) | Each item has an owner and a record |
| 1. Outside pen test | [pen-test-scope.md](pen-test-scope.md) | Before launch | No open Critical or High findings |
| 2. Evidence running | Logging kept for at least the Type 2 period; access reviews, restore tests and risk reviews on a calendar | 2 to 3 months | Three months of records |
| 3. Readiness check (optional) | A short pre-assessment by the chosen audit firm or an adviser | After step 2 | A list of remaining gaps |
| 4. **Type 1** | Security and Confidentiality, at a date | After step 3 | Report received |
| 5. **Type 2** | The same scope, plus Availability once A1.2 and A1.3 are met, over an observation period agreed with the auditor | Right after the Type 1 | Report received |

docs/10 planned the Type 1 for about 3 months after the paid launch, and the Type 2 after a 6 to 12 month observation period ([docs/10](../10_security_devops_and_gtm_foundations.md) §A7.3). That plan still fits, if steps 0 to 2 start now.

**Choosing an auditor.** Use a CPA firm that does SOC 2 examinations for SaaS companies ([3]). Ask for experience with carve-outs of DigitalOcean and WorkOS, and how they treat AI-agent code review (CC6.3, CC8.1).

**Tooling options.** We recommend no vendor here; none has been evaluated for this document.

| Option | Fits when | Watch |
|---|---|---|
| A. Repository and spreadsheet: policies as Markdown in a **private** repository, evidence as dated exports, an issue tracker for findings and reviews | Budget is tight and the company has one or two people | Manual evidence collection each period. This repository is public: evidence never goes here |
| B. A compliance automation platform: policy templates, integrations that collect evidence, an auditor portal | The company has a few people, or several audits are planned (for example ISO 27001 later, [docs/10](../10_security_devops_and_gtm_foundations.md) §A7.3) | Check the integrations for **DigitalOcean App Platform, WorkOS and Postmark**, not only AWS and GitHub, before buying. Many of the integrations collect from AWS and GitHub. Prices and integrations change |
| C. A virtual CISO or compliance consultant, with A or B | The founder's time is the limit | Make sure the work produces evidence the company keeps |

Recommendation: start with option A for step 0, because the founder can do it now at no cost. Decide on B or C before step 2, when evidence collection begins to repeat.

## 8. Top 10 gaps, in order

1. **No written policies** (CC5.3, CC1.1). Fix: the policy set, approved and signed.
2. **No segregation of duties, and `main` unprotected** (CC6.3, CC8.1). Fix: branch protection with the required checks, a second reviewer or a documented compensating control, and environment reviewers.
3. **No governance or oversight** (CC1.2, CC1.3, CC1.5). Fix: a quarterly review with an outside adviser, with minutes; named roles.
4. **No formal risk assessment, including fraud** (CC3.2 to CC3.4). Fix: a dated yearly assessment that covers the 2022 points of focus.
5. **No vendor register or review of vendor SOC reports** (CC9.2). Fix: a register covering DigitalOcean, AWS, WorkOS, Postmark, GitHub, Anthropic, and later Paystack and Stripe.
6. **No HR controls** (CC1.4, §6). Fix: checks, NDAs, training and checklists.
7. **Monitoring and log retention too thin for a Type 2** (CC7.2, CC7.1). Fix: central logs kept for the period; alerts on jobs, freshness, audit chain and database; error tracking.
8. **Recovery not proven** (CC7.5, A1.2, A1.3). Fix: run the restore test now, then every quarter; add a second-region backup copy before production data.
9. **Incident response not staffed or rehearsed** (CC7.3, CC7.4, CC9.1). Fix: named on-call, an incident register, one tabletop exercise, regulator steps added to the runbook.
10. **Retention and disposal incomplete** (CC6.5, C1.2). Fix: merge the privacy operations work (PR #200), with periods the PM decides.

## 9. Founder decisions and owner actions

| # | Decision or action | Recommendation |
|---|---|---|
| S1 | Categories for the first report | Security and Confidentiality; Availability later (§2) |
| S2 | Oversight | Name an outside adviser for a quarterly security review |
| S3 | Second person for change review and emergency access | Name one, even part-time. Otherwise document compensating controls with the auditor |
| S4 | Tooling | Option A now; decide B or C before evidence collection (§7) |
| S5 | Production hosting and DR budget | Decide the production environment and the second-region backup copy; both are prerequisites for Availability |
| S6 | Audit firm | Shortlist after the pen test. Ask about carve-outs and AI-agent review |
| SO1 | Protect `main` and the deploy environments | Today (GitHub settings; [RB-19](../11g_runbooks_and_operational_readiness.md#rb-19-security-audit-follow-ups)) |
| SO2 | Turn on Dependabot security updates | Today (GitHub settings) |
| SO3 | Run and record the first restore test | Before launch ([RB-11](../11g_runbooks_and_operational_readiness.md#rb-11-database-restore-and-disaster-recovery)) |

## Sources

Read 25 Dec 2026 unless stated otherwise.

1. AICPA, *2017 Trust Services Criteria for Security, Availability, Processing Integrity, Confidentiality, and Privacy (With Revised Points of Focus – 2022)*. Official page: https://www.aicpa-cima.com/resources/article/2017-trust-services-criteria-with-revised-points-of-focus-2022. The PDF there needs an AICPA sign-in, so the criteria text was read in the AICPA's own red-lined 2022 version, hosted at https://assets.ctfassets.net/rb9cdnjh59cm/2sK6Ih6dzy6t7aU6RQvoeD/d97a2a14609e74a1af1ce9ab0b142b69/92317096_trust_services_criteria_red-lined_version.pdf. It was checked against a copy of the 2017 clean version (©2017 AICPA, ISBN 978-1-94549-881-7). Paragraphs .14 and .15 cover when Security may be left out.
2. Same red-lined version, Notice to Readers: the revised points of focus "do not, in any way, alter the criteria in the 2017 TSC." The list of 2022 changes was read in EY, *To the Point* No. 2022-13 (2 Nov 2022), ey.com.
3. AICPA Guide on SOC 2 examinations (©2018, AAG-SOP), chapter 1: paragraph 1.05 (type 1 "as of a point in time", type 2 "throughout the period"), paragraphs 1.32 and 1.41 (the common criteria), and footnote 5 ("The attestation standards refer to a CPA who performs an attestation engagement as a practitioner"). Read as the publisher's (Wiley) excerpt: https://catalogimages.wiley.com/images/db/pdf/9781945498602.excerpt.pdf
4. AICPA news, "AICPA proposes update of SOC 2 Trust Services Criteria…" (28 Oct 2026): https://www.aicpa-cima.com/news/article/aicpa-proposes-update-of-soc-2-r-trust-services-criteria-to-enhance-the-relevance-usability-and-value-of-cpas-reports
5. Nigeria Data Protection Act 2023 (Act No. 37), Official Gazette No. 119 Vol. 110: https://ncc.gov.ng/media/801/view. Also the NDPC copy listed in [docs/legal/sources.md](../legal/sources.md).
6. NDPC, General Application and Implementation Directive 2025 (NDPC/NDP ACT-GAID/01/2025, issued 20 Mar 2025): https://ndpc.gov.ng/wp-content/uploads/2025/07/NDP-ACT-GAID-2025-MARCH-20TH.pdf. Art 7 lists baseline duties; Art 30 covers the training schedule. In force 19 Sep 2025, per the NDPC Annual Report 2025: https://ndpc.gov.ng/wp-content/uploads/2026/06/NDPC-Annual-Report-2025-1.pdf
7. ICO, "A guide to data security" (UK GDPR security principle): https://ico.org.uk/for-organisations/uk-gdpr-guidance-and-resources/security/a-guide-to-data-security/. ico.org.uk refused automated reads, so the same page was read on the ICO's mirror host, cy.ico.org.uk.
