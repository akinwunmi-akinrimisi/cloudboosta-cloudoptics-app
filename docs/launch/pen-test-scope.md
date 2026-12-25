# Penetration test: scope and request for proposal

**Product:** Cloudoptics by Cloudboosta · **PRD v2 item:** 4d-1, "Pen test by an outside firm" ([docs/15_prd_v2.md](../15_prd_v2.md) §5 stage 4d, §8 "Security") · **Written:** 25 Dec 2026 · **Code described:** `main` at commit `71bdde0`

**For:** the founder, who commissions the test, and the firms asked to quote.

**Status:** Draft for the founder. Nothing here is commissioned yet. The founder decisions this scope needs are in §12.

**This repository is public.** This document names no secrets, keys, account IDs, hostnames or personal email addresses. The founder sends those to the chosen firm privately. Placeholders look like `<app-origin>`.

---

## 1. What we are asking for

We want an outside penetration test of Cloudoptics before paid launch. The PRD makes it a launch condition: "outside pen test before launch" ([docs/15_prd_v2.md:427](../15_prd_v2.md)). The test must also cover the planned write role before that role is switched on for any customer ([docs/15_prd_v2.md:461](../15_prd_v2.md); [docs/prd-trace.yaml](../prd-trace.yaml) item `6b-gate`). The write role is not built yet (§4).

We want a grey-box test. The source code is public, so testers should read it alongside the running system. ASVS 5.0 also warns that its Level 1 "is not necessarily penetration testable by an external tester without internal access to documentation or code" (Sources, [2]).

We expect a report with CVSS v4.0 scores, a retest after we fix, and a short attestation letter we can show customers (§8).

## 2. The system in brief

| Part | What it is | Reference |
|---|---|---|
| Hosting | DigitalOcean App Platform, London region, one app with six components: API, worker, migrate job, web app, demo and public site. One origin, split by path: `/api` (API), `/app` (web app), `/demo` (demo build), `/` (public site) | `infra/digitalocean/app.yaml:3-4`, `infra/digitalocean/app.yaml:23-32`, [ADR-013](../adr/013-digitalocean-app-platform-staging.md), [ADR-016](../adr/016-public-site-astro-static-and-path-split-hosting.md) |
| Edge | App Platform's own edge. DigitalOcean serves the static components (the site, the app and the demo, `infra/digitalocean/app.yaml:137-175`) through the Cloudflare CDN. The repository does not show whether `/api` passes through it. We have no Cloudflare account, WAF rules or edge configuration of our own in the repository | [docs/legal/sources.md:101](../legal/sources.md), `docs/11g_runbooks_and_operational_readiness.md:546` |
| API | Python, FastAPI. Bearer tokens only, no cookies | `apps/api/src/cloudoptics/main.py`, `apps/api/src/cloudoptics/identity/auth.py:341-349` |
| Worker | Same code base, a separate process running the Procrastinate job queue in PostgreSQL | `infra/digitalocean/app.yaml:96-98`, [ADR-003](../adr/003-procrastinate-postgresql-backed-job-queue.md) |
| Database | Managed PostgreSQL 16. Row-level security is enabled and forced on workspace tables. The app's role has `NOBYPASSRLS`. The database firewall admits only the app | `apps/api/migrations/versions/0001_tenancy_identity_connections_audit.py:22`, `:137-151`, `infra/digitalocean/provision.py:261-266` |
| Web app | React single-page app. The WorkOS refresh token is kept in browser local storage, because there is no custom WorkOS auth domain yet | `apps/web/src/app/AuthGate.tsx:24` |
| Public site | Astro, static output, with a `'self'`-only CSP set by a meta tag | `apps/site/astro.config.mjs:11-12`, `apps/site/src/layouts/Base.astro:76` |
| Sign-in | WorkOS AuthKit. Roles are Admin, Member and Viewer per workspace | [ADR-006](../adr/006-workos-authkit-for-authentication.md), `apps/api/src/cloudoptics/identity/deps.py:200-238` |
| AWS access | The customer deploys our CloudFormation template. It creates read-only roles that trust our broker principal, with a per-connection External ID | `infra/cloudformation/cloudoptics-access.yaml:702-710`, [infra/cloudformation/published/README.md](../../infra/cloudformation/published/README.md) |
| Email | Postmark | `apps/api/src/cloudoptics/notifications/email.py` |

Size, to help you quote: about 170 API route handlers (`@router` decorators under `apps/api/src/cloudoptics`). 18 of them belong to the Google Cloud, Azure and DigitalOcean connectors, which are parked until Phase 7. There are three customer roles, one staff group, six CloudFormation templates and 73 database migrations.

## 3. In scope

Test the system as configured for launch (§5). Each row lists what we most want examined. The lists are focus areas, not limits.

### 3.1 The web app (`/app`) and the demo (`/demo`)

- Stored and DOM-based XSS from data that comes from customers' AWS accounts: tag values, resource names, account names and stack outputs. The API treats this data as untrusted ([docs/10](../10_security_devops_and_gtm_foundations.md) threat T4).
- Token handling: the refresh token in local storage (`apps/web/src/app/AuthGate.tsx:24`). The app, the demo and the public site share one origin (`infra/digitalocean/app.yaml:23-32`). Script running on any of the three paths can therefore read that storage. Test the demo and the site with this in mind.
- Content Security Policy. The site sets one by meta tag (`apps/site/src/layouts/Base.astro:76`). Check what the app and the demo set.
- Client-side authorisation. Hidden buttons and screens must not be the only control. Confirm the API refuses every action the UI hides.

### 3.2 The API (`/api`)

**Authentication**

- WorkOS token checks: signature (RS256 from the WorkOS JWKS), issuer, the `client_id` claim and expiry (`apps/api/src/cloudoptics/identity/auth.py:187-211`).
- The development token route. It must not be reachable when `auth_mode` is `oidc`. It is mounted only in dev mode (`apps/api/src/cloudoptics/main.py:281-282`), and staging and production refuse to start in dev mode (`apps/api/src/cloudoptics/platform/settings.py:410-417`).
- First sign-in, and email collisions between accounts (`apps/api/src/cloudoptics/identity/deps.py:3-11`).
- The workspace MFA policy and how it is enforced (`apps/api/src/cloudoptics/identity/deps.py:225-226`, [RB-17](../11g_runbooks_and_operational_readiness.md#rb-17-mfa-lockout)).

**Authorisation and multi-tenancy**

- Every route under `/v1/tenants/{tenant_id}/…` checks membership and role (`apps/api/src/cloudoptics/identity/deps.py:200-233`; `apps/api/tests/test_route_membership.py`).
- Row-level security is the second line of defence. The request's tenant is set per transaction (`apps/api/src/cloudoptics/platform/db.py:275-289`). Try to break isolation with object IDs from another workspace, on every route type: read, write, export and audit log.
- Four switches open cross-workspace reads for specific purposes. They are `app.scheduler`, `app.support_console`, `app.analytics_read` and `app.deploy_review` (`apps/api/src/cloudoptics/platform/db.py:55-61`). Check that no customer request can turn one on.
- Tenant context when a request gives its connection back during an outside call and takes another. This is new on 25 Dec 2026 (PR #218, [ADR-029 §8](../adr/029-database-connection-budget.md)). `release` and `resume` live in `apps/api/src/cloudoptics/platform/db.py:237-272`. `resume` refuses a connection that still carries another request's context (`apps/api/src/cloudoptics/platform/db.py:265-267`). Under parallel load, try to make one workspace's second transaction run with another workspace's context.

**Abuse and resource consumption**

- Rate limits per user, per workspace and per client address (`apps/api/src/cloudoptics/platform/ratelimit.py`, [RB-13](../11g_runbooks_and_operational_readiness.md#rb-13-rate-limiting-and-abuse)). The client address comes from App Platform's `do-connecting-ip` header (`apps/api/src/cloudoptics/platform/api.py:31-40`).
- Request time limits on routes that call AWS or send email: an 8 s deadline for outside calls, each AWS call bounded, and a worst-case total of 29 s against App Platform's 30 s window ([ADR-029 §8](../adr/029-database-connection-budget.md)).

**Error handling and exposure**

- Problem responses (RFC 9457) and whether any stack trace or SQL reaches a client (`apps/api/src/cloudoptics/main.py`).
- The OpenAPI and docs endpoints in the launch configuration (`apps/api/src/cloudoptics/main.py:153`).
- HTTP security headers on every path.

### 3.3 Support and staff access paths

Staff are the users listed in `CLOUDOPTICS_PLATFORM_ADMIN_EMAILS` whose email WorkOS reports as verified (`apps/api/src/cloudoptics/identity/deps.py:58-61`). Test every staff route for three things: staff identity, MFA, and an audit entry.

| Path | What it does | Reference |
|---|---|---|
| Break-glass support access, `/v1/admin/support-access` | Read-only, time-limited access to one workspace (15 to 120 minutes), with a written justification and a ticket reference. Workspace admins are emailed. GET and HEAD only, in a read-only transaction, MFA required. Each request is logged | `apps/api/src/cloudoptics/support/service.py:1-12`, `:38-41`, `:54-55`, `apps/api/src/cloudoptics/support/routes.py:62-68`, `apps/api/src/cloudoptics/identity/deps.py:184-192`, migration `0035_support_access.py` |
| Cost-map review screen, `/v1/admin/costmap` | Staff approve re-platform recommendations before a client sees the numbers (PRD stage 3d). Reads across workspaces under `app.deploy_review` | `apps/api/src/cloudoptics/costmap/review_routes.py:409`, migration `0071_deploy_review_requests.py` |
| Analytics, `/v1/admin/analytics` | Funnel and site counts across workspaces | `apps/api/src/cloudoptics/analytics/routes.py` |
| Exchange rates, `/v1/admin/fx/rates` | Staff set the rates every customer's figures use ([ADR-010](../adr/010-exchange-rates-are-set-by-hand-by-cloudoptics-staff.md)) | `apps/api/src/cloudoptics/fx/routes.py:136-148` |

Abuse cases to try: a staff user without MFA; a former staff user still signed in; a staff user writing data during a grant; a grant used on a second workspace; a grant used after it ends.

### 3.4 Exports

CSV exports run in the request up to 50,000 rows and in the worker above that. The limits are 1M rows, 50 MB compressed, 10 exports an hour per user and expiry after 7 days ([RB-15](../11g_runbooks_and_operational_readiness.md#rb-15-exports)). Focus on four things:

- Formula injection. The guard is in `apps/api/src/cloudoptics/exports/service.py:61-79`. Use cloud metadata as the input.
- Downloading another user's or another workspace's export.
- The download filename and headers.
- Ways round the quotas.

### 3.5 Inbound callbacks and webhooks

- **The CloudFormation stack callback, `POST /v1/cfn/callback`.** It carries no user sign-in. The stack's setup function proves itself with the connection's External ID, which is compared in constant time (`apps/api/src/cloudoptics/connectors/access.py:306`, `:475`; `infra/cloudformation/cloudoptics-access.yaml:594-600`). After the first audit, a callback no longer acts on the External ID alone ([docs/handoff/staging-next-steps.md:69](../handoff/staging-next-steps.md), PR #78). Unused one-click links expire after 7 days and stop connecting accounts once their maker is no longer an admin. A link that has connected an account keeps working for its own stack's updates and delete (`apps/api/src/cloudoptics/connectors/access.py:10-11`; [docs/handoff/staging-next-steps.md:69](../handoff/staging-next-steps.md)). A reported delete is checked against AWS before anything is disconnected. Try replay, races, links from removed admins, and a known External ID used against another workspace.
- **Payment webhooks (Paystack, Stripe).** These are not built yet: there is no billing code on `main` ([docs/prd-trace.yaml](../prd-trace.yaml) item `4a-2`, status `todo`). If stage 4a merges before the test window, add them: signature checks, replay, idempotency, amount and currency tampering, and plan changes that skip payment. If it merges after, order a delta test before billing goes live ([launch-checklist.md](launch-checklist.md) §D).

### 3.6 Email links

| Link | How it works today | Reference |
|---|---|---|
| Connect invite to an outside cloud admin ([ADR-022](../adr/022-connect-invites-for-the-cloud-admin.md)) | A random token in the URL path, stored only as a SHA-256 hash. It lasts 7 days, is limited to 10 sends a day per workspace, and dies when the sender stops being an admin. Opening it starts a separate invite session | `apps/api/src/cloudoptics/connectors/handoff.py:70`, `:182`, `:299`, `:478`, `:597`, `:705` |
| Workspace invite | No token. The person joins at sign-in when WorkOS reports their email as verified and it matches the invite | `apps/api/src/cloudoptics/identity/invites.py` |
| Support-access notice, build-request notice to staff | Links to signed-in pages only, with no token | `apps/api/src/cloudoptics/support/service.py:173`, `apps/api/src/cloudoptics/costmap/jobs.py` |

Also test the sender domain's SPF, DKIM and DMARC. They are planned, with DMARC at `p=reject` ([docs/10](../10_security_devops_and_gtm_foundations.md) threat T14). Also try link-token leakage through the `Referer` header and through logs.

### 3.7 The AWS CloudFormation templates and their permissions

Run these tests **only in AWS accounts Cloudoptics owns and lists in the test plan** (§5, §6).

| Template | What it creates | Reference |
|---|---|---|
| `cloudoptics-access.yaml` (published 2.3.0; 2.4.0 merged, not published) | Three reader roles that trust our broker principal, each with `sts:ExternalId` and sessions of at most 1 hour. A setup role and setup function that run in the customer's account and are never assumed by us. The setup role has some write actions in the customer account. An export bucket and the CUR 2.0 export. The setup function calls back to Cloudoptics | `infra/cloudformation/cloudoptics-access.yaml:11`, `:38`, `:142`, `:165`, `:702-710`, `:898-907`, `:1008`, [published/README.md](../../infra/cloudformation/published/README.md) |
| `billing-role.yaml`, `resource-role.yaml`, `resource-stackset.yaml` | Earlier templates that existing connections may still use | `infra/cloudformation/` |
| `scheduler/cloudoptics-scheduler.yaml` | Customer-owned start and stop of tagged EC2 and RDS resources. Cloudoptics never assumes it | `infra/cloudformation/scheduler/cloudoptics-scheduler.yaml` |
| `nat-cost-allocation.yaml` | Cost allocation only; it grants Cloudoptics nothing | `infra/cloudformation/nat-cost-allocation.yaml` |

Cloud-role abuse cases are in §7.6. The map role's allow and deny lists are explained in [docs/aws-map-permissions.md](../aws-map-permissions.md). Our broker may assume only named customer roles (`infra/aws/bootstrap.py:55-61`, `:173-177`).

### 3.8 The public site (`/`)

- Static pages, the security page's claims (`apps/site/src/pages/security.astro`), and the template downloads under `/cfn/`.
- The first-party visit beacon, `POST /v1/site/visits`. It has a 2 KB body limit and a per-address rate limit (`apps/api/src/cloudoptics/analytics/site.py`).
- The meta-tag CSP.
- The legal pages, which are built only behind build switches ([ADR-025](../adr/025-legal-pages-behind-build-switches.md); `infra/digitalocean/app.yaml:153-158`).
- Because the site shares the app's origin (§3.1), an XSS here is an app finding.

### 3.9 The job worker's outward calls

The worker and some API routes call outside services. Hosts are fixed in code or settings, and customer-supplied parts are checked against patterns. There is no egress allow-list or proxy. Test for SSRF (API7:2023) and unsafe consumption (API10:2023).

| Service | Purpose | Reference |
|---|---|---|
| AWS STS, then customer accounts (Cost Explorer, CUR exports in S3, EC2 and other describe calls, CloudWatch, Organizations) | Read bills and metadata with the customer's roles | `apps/api/src/cloudoptics/connectors/aws.py:17`, `:284`, `:406` |
| AWS KMS, IAM Roles Anywhere | Envelope encryption of stored secrets; broker credentials | `apps/api/src/cloudoptics/connectors/crypto.py`, `apps/api/src/cloudoptics/connectors/rolesanywhere.py`, [RB-20](../11g_runbooks_and_operational_readiness.md#rb-20-secrets-under-kms-and-broker-credentials-from-roles-anywhere-adr-007) |
| WorkOS | User and MFA-factor lookups, JWKS | `apps/api/src/cloudoptics/identity/auth.py` |
| Postmark | Email, with an 8 s cap on the whole send | `apps/api/src/cloudoptics/notifications/email.py:25` |
| Exchange-rate feed | Reference rates from a URL set in settings | `apps/api/src/cloudoptics/fx/feed.py` |
| Anthropic | Report wording. Off unless switched on and a key is set. The model sees labels, never resource names | `apps/api/src/cloudoptics/costmap/report/narrative.py:1-18`, `:269-273` |

AWS responses are untrusted input. Follow them into the database, the UI, CSV exports, emails and, if it is on, the report wording.

### 3.10 Optional add-ons (quote separately)

1. Configuration review of our AWS broker account (IAM, KMS key policy, Roles Anywhere, CloudTrail), DigitalOcean team and App Platform settings.
2. Review of the CI/CD pipeline and GitHub settings: workflow permissions, environments, fork pull requests, image signing and deploy checks (`.github/workflows/`, [docs/11g §4.4](../11g_runbooks_and_operational_readiness.md#44-image-signing-and-the-admission-check-ops-9)).
3. The OWASP Top 10 for LLM Applications 2025 against the report wording, if the founder turns it on for launch (§7.7).

## 4. Out of scope, and why

| Excluded | Why |
|---|---|
| Any customer's AWS account, workspace or data, and any AWS account not listed in the test plan | We have no authority to test them. Cloudoptics promises read-only access (PRD principle 1, [docs/15_prd_v2.md](../15_prd_v2.md) §4). AWS's policy covers customers testing their own AWS infrastructure (Sources, [10]) |
| The platforms of our providers: DigitalOcean, AWS services, WorkOS, Postmark, Anthropic, GitHub and Cloudflare | Each has its own rules. AWS forbids testing "AWS infrastructure or the AWS services themselves" ([10]). DigitalOcean allows tests of services hosted on it only if they do not affect other customers ([11]). We test our use and configuration of these services, not the services themselves |
| Denial of service, load and flood testing | Forbidden by AWS for its services ([10]) and limited by DigitalOcean ([11]). Load is tested separately ([ADR-028](../adr/028-load-and-soak-testing.md), [RB-24](../11g_runbooks_and_operational_readiness.md#rb-24-load-test-at-3x-volume-and-the-24-hour-soak-on-staging-owner-action-adr-028)). Rate-limit checks at low volume are in scope (§6) |
| Social engineering, phishing of staff, physical testing | The company is very small and these add little now. Reconsider for the second test |
| The Google Cloud, Azure and DigitalOcean connectors as features | Parked until Phase 7. The PRD audits them again before they are offered ([docs/15_prd_v2.md](../15_prd_v2.md) §5, items 3a-1 and 7a). **But their routes are mounted in every environment** (`apps/api/src/cloudoptics/main.py:247-251`). Unless the founder removes them from the launch build (decision F3), test that they cannot reach another workspace's data and cannot be used for SSRF |
| The write role and one-click fixes | Not built (no code under `apps/api` or `infra`). They need their own test before they are switched on ([docs/prd-trace.yaml](../prd-trace.yaml) `6b-gate`) |
| A full source-code security audit | The internal second audit does this ([docs/prd-trace.yaml](../prd-trace.yaml) item `3a-1`). Use the source to guide the test; do not quote for a line-by-line review |
| Cloudoptics' own AWS broker account, DigitalOcean team and GitHub configuration | Optional add-on, quoted separately (§3.10) |

## 5. Environment and test accounts (owner to provide)

Today there is one environment: the staging app (`infra/digitalocean/app.yaml:3`). No production app spec exists in the repository.

**Recommendation:** test a dedicated copy built from `infra/digitalocean/app.yaml`. It should have its own database, its own WorkOS environment and its own AWS sandbox accounts. Do not test the staging app while design partners or pilot clients use it, because their data would be in reach. If the founder prefers to test production before launch, it must hold no customer data at that point (decision F1).

**Settings for the test environment.** Run it as it will run at launch:

- `CLOUDOPTICS_ENVIRONMENT=production`. This turns off `/docs` only; `/redoc` and `/openapi.json` stay on (`apps/api/src/cloudoptics/main.py:150-155`). It also applies the start-up guard (`apps/api/src/cloudoptics/platform/settings.py:410-420`).
- `auth_mode=oidc`, `jobs_mode=queue`, `kms_required=true` and Roles Anywhere broker credentials ([RB-20](../11g_runbooks_and_operational_readiness.md#rb-20-secrets-under-kms-and-broker-credentials-from-roles-anywhere-adr-007) steps 1 to 6).
- Rate limits on, which is the default (`apps/api/src/cloudoptics/platform/settings.py:295`).
- Every launch feature switch at its launch value ([launch-checklist.md](launch-checklist.md) §D.2).

**Accounts the owner provisions and sends to the firm privately:**

| What | How many | Notes |
|---|---|---|
| Workspaces | 2 (A = target, B = attacker) | Synthetic data only |
| Users per workspace | Admin, Member, Viewer, plus a second Admin | One user per workspace with an MFA factor enrolled; workspace A with "MFA required" on |
| Staff users | 2 | Both in `CLOUDOPTICS_PLATFORM_ADMIN_EMAILS`. One with MFA, one without, to test enforcement |
| A user removed from workspace A after sign-in | 1 | For stale-access tests |
| Cloudoptics-owned AWS sandbox accounts | 3 | One per workspace, plus one AWS Organizations management account for the StackSet path. Each needs the CUR 2.0 export running for at least a day before the window, so bills exist. Give the testers administrator access in these accounts, so they can play a malicious customer admin |
| Email | One test domain with a catch-all mailbox | So invite and notice links arrive. No real people's addresses |
| Anthropic key | 1, with a low monthly spend limit | Only if the report wording is in scope (F4) |
| Test window and freeze | 2 to 3 weeks | Freeze changes to auth, tenancy, callbacks and templates during the window, and record the commit SHA tested |

## 6. Rules of engagement

**Allowed**

- Testing the in-scope paths (§3), authenticated and not, from the source IP addresses the firm declares in advance, inside the agreed window.
- Reading the public source code and running it locally.
- Creating, changing and deleting data in the two test workspaces.
- Deploying, updating, tampering with and deleting the Cloudoptics stacks, including the setup function, in the listed sandbox AWS accounts.
- Checking rate limits at low volume: for example, up to twice a limit for one minute, then stopping.
- Automated scanners, throttled to avoid the load described below.

**Not allowed**

- Any customer AWS account, any real customer workspace, or any AWS account not listed.
- Any test of the providers' platforms themselves (§4).
- Denial of service, flooding, load beyond the rate-limit check, or anything that degrades the App Platform or the database for others. DigitalOcean names "large bandwidth usage, CPU resource usage" as negative impacts ([11]).
- Social engineering or physical access.
- Changing our DigitalOcean, GitHub, WorkOS, Postmark or AWS broker account settings, except in an agreed add-on.
- **Opening GitHub issues, pull requests or discussions about findings.** The repository is public. Send findings only through the agreed private channel.
- Email to any address outside the test domain.
- Leaving backdoors, persistent accounts or uploaded tools behind.
- Paid AWS API calls in the sandbox accounts beyond an agreed cap. Cost Explorer and CloudWatch metric reads are charged per request.

**Stop and call**

- If you see what looks like real customer data, or data from outside the test workspaces, stop that line of testing. Phone the founder within 1 hour. We treat it as P1 ([RB-05](../11g_runbooks_and_operational_readiness.md#rb-05--on-call-escalation-flow), [RB-10](../11g_runbooks_and_operational_readiness.md#rb-10-incident-response-staging-practical)).
- Report any Critical or High finding within 24 hours, not only in the final report.
- Report any service outage you cause at once.

**Data handling**

- Use synthetic data only.
- Keep evidence encrypted and stored in the UK or the EU (or say where).
- Delete evidence within 90 days after the retest, and confirm the deletion in writing.
- Tell us before you use AI tools on our data or evidence, and say how that data is handled (§9).

**Authority.** Cloudboosta signs an authorisation letter that names the targets, the window, the source IPs and the sandbox accounts. AWS lets customers test listed services in their own accounts without prior approval ([10]). DigitalOcean lets customers test services they host there, within the limits above ([11]).

## 7. Methodology we require

### 7.1 OWASP Web Security Testing Guide v4.2

Cover all twelve WSTG v4.2 categories where they apply: INFO, CONF, IDNT, ATHN, ATHZ, SESS, INPV, ERRH, CRYP, BUSL, CLNT and APIT ([1]). WSTG v4.2's API category has a single test, for GraphQL. We have no GraphQL, so the API Security Top 10 (§7.3) drives the API work.

### 7.2 OWASP ASVS 5.0.0, Level 2

ASVS 5.0.0 is the current release, published 30 May 2025 ([2]). Report against its identifiers in the form `v5.0.0-<chapter>.<section>.<requirement>`. Note that 5.0 renumbered every chapter from 4.0.3, so do not use 4.0.3 numbers.

**We ask for Level 2.** ASVS leaves the choice to the organisation, after a risk analysis ([2]). Our analysis:

- Level 1 is "the minimum requirements … a critical starting point". That is too low for a service that holds a path into customers' AWS accounts and their billing data ([docs/10](../10_security_devops_and_gtm_foundations.md) §A2 rates that access path "Critical").
- Level 2 is the level ASVS says "most applications should be striving to achieve".
- Level 3 is for applications "looking to demonstrate the highest levels of security". It would add cost without matching our risk at launch. Instead of asking for Level 3 in general, we name the deep tests we want in §7.4 to §7.6.

### 7.3 OWASP API Security Top 10 2023

Test each item ([3]). Where to start for each:

| Item | Where to start in Cloudoptics |
|---|---|
| API1 Broken Object Level Authorization | Every `{tenant_id}` and object-ID route; exports; audit log; connect-invite sessions |
| API2 Broken Authentication | WorkOS token checks; dev token; invite session tokens; the stack callback |
| API3 Broken Object Property Level Authorization | Extra fields in request bodies, for example role, tenant, `mfaRequired` and staff-only fields |
| API4 Unrestricted Resource Consumption | Rate limits, export quotas, invite caps, the scan route's outside calls (§3.2) |
| API5 Broken Function Level Authorization | Member and Viewer calling Admin routes; customers calling `/v1/admin/*` |
| API6 Unrestricted Access to Sensitive Business Flows | Connect links, invites, deletion scheduling, the review gate on recommendations |
| API7 Server Side Request Forgery | Any field that reaches an outside host (§3.9), including the Phase 7 connector routes |
| API8 Security Misconfiguration | Headers, CORS (`apps/api/src/cloudoptics/main.py:156-162`), OpenAPI exposure, errors |
| API9 Improper Inventory Management | Routes mounted but not offered (Phase 7 connectors), `/demo`, old template versions |
| API10 Unsafe Consumption of APIs | AWS responses, WorkOS profiles and the exchange-rate feed, used as input |

### 7.4 Multi-tenant isolation tests (required)

1. With workspace B's users, call every workspace route with workspace A's IDs: tenant, connection, account, recommendation, budget, anomaly, export, invite, report and cost-map objects. Expect 404, not 403 ([docs/10](../10_security_devops_and_gtm_foundations.md) threat T3).
2. Try to make workspace A and workspace B claim the same AWS account. An account is reserved only after a validation has assumed the role ([docs/handoff/staging-next-steps.md:67](../handoff/staging-next-steps.md)).
3. Run the same requests from both workspaces in parallel on routes that release and resume their connection (§3.2). Check that no response mixes their data.
4. Check that background jobs never write one workspace's results to another.
5. Check that staff paths (§3.3) cannot be reached, or switched on, from a customer account.
6. We already test isolation in CI. Use these tests as a map, and try what they miss: `apps/api/tests/test_rls_lint.py`, `apps/api/tests/test_cross_tenant.py`, `apps/api/tests/test_route_membership.py` and `apps/api/tests/test_isolation_and_audit.py`.

### 7.5 Business-logic tests (required, WSTG-BUSL)

- Raise your own role, remove the last admin, or keep access after removal or a role change.
- Get past the workspace MFA policy, and past MFA on every staff route.
- Abuse break-glass: write during a grant, use a grant on another workspace, or extend or reuse a grant after it ends.
- Change exchange rates in ways that skip the confirmation step for large moves ([ADR-010](../adr/010-exchange-rates-are-set-by-hand-by-cloudoptics-staff.md); `apps/api/src/cloudoptics/fx/service.py:195`).
- Stack callbacks: replay, an old link, a link from a removed admin, out-of-order create, update and delete, or bringing back a disconnected connection.
- Data deletion: cancel and race the grace period; check what is left after deletion ([RB-14](../11g_runbooks_and_operational_readiness.md#rb-14-data-deletion-requests-adm-7)).
- The cost-map review gate: see a re-platform recommendation's numbers before staff approve it (PRD stage 3d).
- Billing, if built (§3.5): get a paid plan without paying, cross currencies, replay webhooks.

### 7.6 Cloud-role abuse (required, in the sandbox accounts only)

- **Confused deputy.** Make Cloudoptics read an account you do not control: give another account's role ARN, guess or reuse an External ID, or use another workspace's External ID ([docs/10](../10_security_devops_and_gtm_foundations.md) threat T1).
- **External ID exposure.** Inside a customer account, the External ID is readable in trust policies and in the setup function's environment ([docs/handoff/staging-next-steps.md:69](../handoff/staging-next-steps.md)). Show what a low-privilege user in that account, or a former admin, can do with it.
- **Setup role and setup function.** Look for privilege escalation inside the customer account from the setup role's write actions (`infra/cloudformation/cloudoptics-access.yaml:142`, `:165`). Try invoking the function with a crafted event; it takes its trust values from its environment, not the event ([docs/handoff/staging-next-steps.md:68](../handoff/staging-next-steps.md)). Try changing the callback URL parameter (`infra/cloudformation/cloudoptics-access.yaml:38`).
- **Reader roles.** Check that no allowed action returns secrets or data: object contents, secret values, environment variables, user data or log contents. Check that the map role's explicit deny holds (`infra/cloudformation/cloudoptics-access.yaml:1008`; [docs/aws-map-permissions.md](../aws-map-permissions.md)).
- **Template integrity.** Check how customers get templates: the public template bucket (`infra/aws/bootstrap.py:69-75`) and the site's `/cfn/` path. Could someone substitute a template, or make the quick-create link point at a different one?
- **Session limits.** Sessions last 1 hour (`infra/cloudformation/cloudoptics-access.yaml:702`). Deleting the stack ends access; check that nothing in Cloudoptics can recreate it.

### 7.7 Report wording by an LLM (only if switched on for launch)

Test against the OWASP Top 10 for LLM Applications 2025 ([7]). Focus on:

- LLM01 prompt injection, through anything that reaches the evidence pack.
- LLM02 sensitive information disclosure.
- LLM05 improper output handling: model text is shown only after a validator checks its figures (`apps/api/src/cloudoptics/costmap/report/narrative.py:1-18`).
- LLM10 unbounded consumption.

## 8. Deliverables we expect

1. **Kick-off and rules of engagement**, agreed in writing before testing starts (§6).
2. **Early warning.** Each Critical or High finding by the agreed private channel within 24 hours.
3. **Report.** It must contain:
   - an executive summary for a non-technical founder;
   - the scope as tested (commit SHA, dates, source IPs, accounts) and any limits on testing;
   - the methodology, mapped to WSTG v4.2, ASVS 5.0.0 Level 2 and the API Security Top 10 2023;
   - a coverage matrix that shows what was tested with no finding, which we will reuse as SOC 2 evidence ([soc2-readiness-gap.md](soc2-readiness-gap.md));
   - each finding as set out below.
4. **Each finding** contains:
   - a title and the affected component and route;
   - a **CVSS v4.0** score with its nomenclature (CVSS-B, or CVSS-BT where threat data is used) **and the full vector string**. FIRST requires anyone who publishes CVSS data to give both the score and the vector ([4]);
   - the FIRST qualitative rating: None 0.0; Low 0.1 to 3.9; Medium 4.0 to 6.9; High 7.0 to 8.9; Critical 9.0 to 10.0 ([4]);
   - the ASVS 5.0.0, WSTG and API Top 10 identifiers;
   - **reproduction steps** we can follow: requests and responses, with secrets and tokens redacted;
   - the impact in business terms, and fix advice.
5. **Debrief call** with the founder and engineering.
6. **Retest** of every Critical, High and Medium finding within 60 days of the report, included in the price, with a retest report giving each finding's status.
7. **Attestation letter**: one page, dated, naming the scope and the retest outcome, which we can share with customers.
8. **Data destruction confirmation** (§6).

FIRST also says base scores "should not be used alone to assess risk" ([5]). We decide fixes and accept risk ourselves, as the NCSC advises ([6]). Give your view of each finding's real-world risk beside its score.

## 9. Supporting material we provide

### 9.1 Known security controls

| Control | Where | How we check it |
|---|---|---|
| Forced row-level security on workspace tables; app role without `BYPASSRLS` | Migration `0001` lines 22 and 137-151 | `apps/api/tests/test_rls_lint.py`, `apps/api/tests/test_cross_tenant.py` (CI) |
| Membership and role on every workspace route | `apps/api/src/cloudoptics/identity/deps.py:200-238` | `apps/api/tests/test_route_membership.py` (CI) |
| Append-only, hash-chained audit log; app role may only SELECT and INSERT | `apps/api/src/cloudoptics/audit/log.py:1-10`, migration `0001` line 161 | `apps/api/tests/test_isolation_and_audit.py`; the restore test verifies every chain (`infra/digitalocean/restore_test.py:207-243`) |
| Stored secrets (External IDs, provider tokens) encrypted with AES-256-GCM, with KMS envelope encryption bound to the workspace | `apps/api/src/cloudoptics/connectors/crypto.py` | `apps/api/tests/test_crypto_kms.py` |
| Start-up guard: no dev sign-in, inline jobs or development data key in staging or production | `apps/api/src/cloudoptics/platform/settings.py:410-420` | `apps/api/tests/test_settings_guard.py` |
| Break-glass access: read-only, time-limited, MFA, every request logged | `apps/api/src/cloudoptics/support/` | `apps/api/tests/test_support_access.py` |
| Stack callback lifecycle (link expiry, admin check, verified delete, pending changes) | `apps/api/src/cloudoptics/connectors/access.py` | `apps/api/tests/test_callback_lifecycle.py` |
| Rate limits | `apps/api/src/cloudoptics/platform/ratelimit.py` | `apps/api/tests/test_rate_limits.py` |
| CSV formula-injection guard | `apps/api/src/cloudoptics/exports/service.py:61-79` | `apps/api/tests/test_exports.py` |
| No outside call while a request holds a database connection or lock (most routes; the rest are listed in ADR-029 §8) | `apps/api/src/cloudoptics/platform/db.py:237-272` | `apps/api/tests/test_outside_calls.py` |
| Database reachable only from the app, over TLS | `infra/digitalocean/provision.py:122-131`, `:261-266` | Applied by Staging setup ([RB-09](../11g_runbooks_and_operational_readiness.md#rb-09-staging-setup-what-it-changes-and-rotates)) |
| CI security job: Gitleaks, Semgrep, Trivy (dependencies, IaC, secrets) and an SPDX SBOM; also `pip-audit`, `pnpm audit` and `cfn-lint` | `.github/workflows/ci.yml:44`, `:55`, `:179`, `:206-236` | Blocks merges on failure (once branch protection is on, see the SOC 2 gap CC8.1) |
| Signed images: cosign keyless signing, verified before deploy | `.github/workflows/container.yml:78-84`, `.github/workflows/deploy-staging.yml:44-72` | [docs/11g §4.4](../11g_runbooks_and_operational_readiness.md#44-image-signing-and-the-admission-check-ops-9) |
| Actions pinned to commit SHAs; weekly Dependabot updates | `.github/workflows/*.yml`, `.github/dependabot.yml` | Review |

### 9.2 Prior internal reviews

| When | Review | Outcome | Where |
|---|---|---|---|
| 24 to 27 Oct 2026 | Template 2.0.2 and 2.0.3 checks against the AWS docs; API-side security review | Setup function takes trust values from its environment; reader roles drop calls that can return secrets; accounts reserved only after a verified assume-role | [docs/handoff/staging-next-steps.md:61](../handoff/staging-next-steps.md), `:67`, `:68` |
| Nov 2026 | Security audit run 1 (code audit, Sprint 6) | No confirmed findings. Every lead was "needs validation" because no code could be run in a sandbox. Fixes merged in PRs #76, #77, #78 and #83. The report is kept outside the repository | [RB-19](../11g_runbooks_and_operational_readiness.md#rb-19-security-audit-follow-ups), [docs/handoff/staging-next-steps.md:69](../handoff/staging-next-steps.md) |
| 24 Dec 2026 | Privacy engineering review of the legal pages | 34 decisions (D1 to D22, R1 to R12) and 11 draft choices (C1 to C11) for the PM; retention and deletion gaps listed | [docs/legal/decisions-for-pm.md](../legal/decisions-for-pm.md), [docs/legal/sources.md](../legal/sources.md) |
| 24 to 25 Dec 2026 | Connection budget and outside calls | Pools sized. PR #218 gives the connection back during the outside calls of the scan, the two invites and the workspace-deletion emails, and reports each request's wait for a connection. The paths that still hold one are listed for the next package | [ADR-029](../adr/029-database-connection-budget.md) §8, §9 |
| Planned, before beta | Second internal security audit, focused on AWS connect, sign-in and everything since the first audit | To do | [docs/prd-trace.yaml](../prd-trace.yaml) item `3a-1` |

The founder shares two things with the chosen firm privately, under NDA: the run-1 audit report and the current list of open leads. Open leads are logged privately, as [RB-19](../11g_runbooks_and_operational_readiness.md#rb-19-security-audit-follow-ups) requires, never in this public repository.

## 10. Questions for firms that quote

**Accreditation and people**

1. Is your company CREST-accredited for penetration testing? Give the accreditation reference ([8]).
2. Who will test, and what do they hold? We look for CREST Certified Tester – Application (CCT APP) or CREST Registered Penetration Tester (CRT), or OffSec Certified Professional (OSCP) ([8], [9]). Send short CVs, with experience of multi-tenant SaaS and AWS IAM.
3. NCSC CHECK is aimed at public sector and critical national infrastructure systems, so we do not require it ([6]). Say if your team holds it anyway.
4. Do you use subcontractors? If so, who, and where are they?

**Data handling (UK and Nigeria)**

5. Where will testers work from, and where will evidence be stored? Is any of it outside the UK or EU?
6. How is evidence encrypted, who can see it, and when is it deleted?
7. Will you sign our NDA and, if you might handle personal data, a data processing agreement under UK GDPR Article 28? Some of our future customers are in Nigeria. Confirm you will treat any Nigerian personal data under the Nigeria Data Protection Act 2023 transfer rules (sections 41 to 43) ([12]).
8. Do you or your testers use AI tools during testing? Which ones, and does our data leave your control? CREST began an AI-enabled penetration testing accreditation in July 2026 ([8]).

**Method and report**

9. Confirm WSTG v4.2, ASVS 5.0.0 Level 2, the API Security Top 10 2023, and CVSS v4.0 with vector strings.
10. Show a sanitised sample report, including a coverage matrix.
11. Do you have AWS IAM and CloudFormation experience? Give an example of a confused-deputy or cross-account test you have run.
12. What retest terms and timing do you offer, and is the retest in the price?

**Commercial**

13. Price, in days per area (§3), with assumptions.
14. Professional indemnity and cyber insurance cover.
15. The earliest start date, and the time from the end of testing to the report.

## 11. Exit criteria: what must be true before launch

1. The test covered every area in §3. Any area left out appears in the report as a limit on testing, with the founder's written acceptance.
2. **No open Critical or High findings** after the retest. The PRD's 3a exit gate has the same rule for internal findings ([docs/15_prd_v2.md](../15_prd_v2.md) §5 stage 3a).
3. Each Medium finding is either fixed and retested, or accepted in writing by the founder with a fix date within 90 days. That is the Medium SLA in [docs/10](../10_security_devops_and_gtm_foundations.md) §A8.
4. Each Low finding is logged privately with an owner.
5. Each fix has a regression test, as [RB-19](../11g_runbooks_and_operational_readiness.md#rb-19-security-audit-follow-ups) requires.
6. The attestation letter has been received and the security page is updated ([launch-checklist.md](launch-checklist.md) §A).
7. If billing merged after the test, the delta test of payments and webhooks has also met points 2 to 5.
8. The write role stays off. If the founder wants it at launch, it has its own test first.

## 12. Founder decisions this scope needs

| # | Decision | Recommendation |
|---|---|---|
| F1 | Which environment to test | A dedicated copy built from `infra/digitalocean/app.yaml`, with no customer data |
| F2 | When to test | After the second internal audit's fixes (`3a-1`) and after stage 4a (billing) merges, so one test covers what launches. If 4a is late, test now and order a delta test for billing |
| F3 | Phase 7 connector routes | Remove them from the launch build, so the attack surface matches what is offered. Otherwise keep them in scope |
| F4 | Report wording by Anthropic at launch | Keep it off for the test unless the pilot needs it. If it is on, add §7.7 |
| F5 | Budget and firm | Ask three CREST-accredited firms to quote against this document |

## Sources

Read 25 Dec 2026 unless stated otherwise.

1. OWASP Web Security Testing Guide v4.2: https://owasp.org/www-project-web-security-testing-guide/ and https://wstg.owasp.org/v4.2/ ("Latest Version" 4.2; v5.0 in development). Test category IDs were read from each category's first test page.
2. OWASP Application Security Verification Standard 5.0.0: https://asvs.owasp.org/ ("Published 30 May 2025", stable release), with level definitions and chapter list from https://github.com/OWASP/ASVS/tree/v5.0.0/5.0 (`0x03-What-is-the-ASVS.md`, `0x05-For-Users-Of-4.0.md`).
3. OWASP API Security Top 10 2023: https://api-security.owasp.org/editions/2023/en/0x11-t10
4. FIRST, CVSS v4.0 Specification Document: https://www.first.org/cvss/v4.0/specification-document (initial publication 1 Nov 2023; metric groups, CVSS-B/BT/BE/BTE nomenclature, qualitative scale, vector string requirement).
5. FIRST, CVSS v4.0 User Guide: https://www.first.org/cvss/v4.0/user-guide
6. NCSC, Penetration testing: https://www.ncsc.gov.uk/guidance/penetration-testing (published 8 Aug 2017, reviewed 10 Jan 2022). NCSC, CHECK penetration testing: https://www.ncsc.gov.uk/information/check-penetration-testing
7. OWASP Top 10 for LLM Applications 2025: https://genai.owasp.org/llm-top-10/
8. CREST accreditation: https://www.crest-approved.org/membership/accreditation/. CREST certifications: https://www.crest-approved.org/skills-certifications-careers/crest-certifications/. CREST AI-enabled penetration testing announcement (3 Sep 2026): https://www.crest-approved.org/crest-first-ai-pt-accredited-members/
9. OffSec PEN-200 and OSCP: https://www.offsec.com/courses/pen-200/
10. AWS, Penetration Testing policy: https://aws.amazon.com/security/penetration-testing/ (no date on the page).
11. DigitalOcean, Trust FAQ (penetration tests by customers): https://www.digitalocean.com/trust/faq (no date on the page).
12. Nigeria Data Protection Act 2023, Official Gazette No. 119 Vol. 110 (Act No. 37): https://ncc.gov.ng/media/801/view. The official NDPC copy is listed in [docs/legal/sources.md](../legal/sources.md).
