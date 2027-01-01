# Go-live checklist: the Nigeria launch

**Product:** Cloudoptics by Cloudboosta · **PRD v2 item:** 4d-3, "Launch in Nigeria" ([docs/15_prd_v2.md](../15_prd_v2.md) §5 stage 4d) · **Written:** 25 Dec 2026 · **Code described:** `main` at commit `71bdde0`

**For:** the founder, who decides go or no-go, and everyone who owns an item.

**Status of every item: as of 25 Dec 2026.** Update this file in a pull request as items close.

**This repository is public.** Keep secrets, account IDs, hostnames, personal addresses and the private evidence itself out of this file. Link to where the evidence is kept, not to its contents.

---

## How to use this list

- Each item has an **owner** and a **"done when"** condition. Owners are Founder, PM (the founder or whoever approves the legal texts, [docs/legal/decisions-for-pm.md](../legal/decisions-for-pm.md)), Engineering or Vendor.
- **Status** is Open, Partly or Done.
- **IDs.** Items are numbered by section: 0, A (security), B (privacy), AV (availability), BL (billing), E (support), RL (rollback) and L (decisions). "Legal D7" or "legal C8" means that decision in [docs/legal/decisions-for-pm.md](../legal/decisions-for-pm.md). "Pen-test decision F3" is in [pen-test-scope.md §12](pen-test-scope.md#12-founder-decisions-this-scope-needs).
- Every item marked **Gate** must be Done before go-live. The others must be Done or have a written, dated acceptance by the founder.
- The launch also needs the PRD's earlier exit gates:
  - stage 3a: "No open high-severity findings; restore tested; legal pages live" ([docs/15_prd_v2.md](../15_prd_v2.md) §5);
  - stage 4a: "Paid sign-up works end to end in both payment methods".
- The 4d exit gate, "at least 50% of design partners convert to paid", is measured after launch (§G).

## 0. Before anything else: where production runs

Today there is **only a staging app** (`infra/digitalocean/app.yaml:3`). No production app spec, workflow or environment exists in the repository.

The production design in [ADR-008](../adr/008-doks-helm-argo-cd-and-terraform.md) (DOKS) is still "Proposed". Staging runs on App Platform ([ADR-013](../adr/013-digitalocean-app-platform-staging.md)).

| # | Item | Owner | Done when | Status |
|---|---|---|---|---|
| 0.1 **Gate** | Decide production hosting. The options are a second App Platform app built from `infra/digitalocean/app.yaml`, or DOKS (ADR-008) | Founder | The decision is recorded in an ADR | Open |
| 0.2 **Gate** | Build the production environment with its own database, secrets, WorkOS environment and AWS broker. It runs with `CLOUDOPTICS_ENVIRONMENT=production`, so the start-up guard applies (`apps/api/src/cloudoptics/platform/settings.py:410-420`) | Engineering | The production app is healthy, `/readyz` answers, and no staging value is reused | Open |

## A. Security

| # | Item | Owner | Done when | Status |
|---|---|---|---|---|
| A1 **Gate** | Outside pen test, as scoped in [pen-test-scope.md](pen-test-scope.md) | Founder (commissions), Vendor | The exit criteria in [pen-test-scope.md §11](pen-test-scope.md#11-exit-criteria-what-must-be-true-before-launch) are met: no open Critical or High finding after the retest, Mediums fixed or accepted with a date, and the attestation letter received | Open |
| A2 **Gate** | Second internal security audit ([docs/prd-trace.yaml](../prd-trace.yaml) `3a-1`) | Engineering | Report kept privately; no open High; each fix has a regression test ([RB-19](../11g_runbooks_and_operational_readiness.md#rb-19-security-audit-follow-ups)) | Open |
| A3 | Leads from audit run 1 still "needs validation" | Engineering | Each one is validated on a running copy or marked resolved by its fix PR (the last row of [RB-19](../11g_runbooks_and_operational_readiness.md#rb-19-security-audit-follow-ups)) | Open |
| A4 **Gate** | Secrets under KMS and broker credentials from Roles Anywhere, in production | Founder, Engineering | [RB-20](../11g_runbooks_and_operational_readiness.md#rb-20-secrets-under-kms-and-broker-credentials-from-roles-anywhere-adr-007) steps 1 to 6 are done: KMS required, everything re-encrypted, the broker IAM user deleted | Open (the repository does not show the staging state) |
| A5 **Gate** | Every production secret is new: none copied from staging | Founder | Each secret in the [RB-18](../11g_runbooks_and_operational_readiness.md#rb-18-secret-rotation-staging) table has a production value created for production. Each is stored as an encrypted secret, never as a Variable. Creation dates are in the private rotation tracker | Open |
| A6 | Rotation calendar | Founder | The [RB-04](../11g_runbooks_and_operational_readiness.md#rb-04--rotating-credentials--managing-secrets) periods (database 90 days; Postmark and similar tokens 180 days; KMS yearly, automatic) are in a calendar with an owner | Open |
| A7 **Gate** | GitHub settings | Founder | **`main` is protected** with the four required checks and one approving review (`README.md:95`). The deploy environments have required reviewers. Fork pull requests need approval. No credentials are in any Variables tab. Dependabot security updates are on. (These are the [RB-19](../11g_runbooks_and_operational_readiness.md#rb-19-security-audit-follow-ups) owner checks. On 25 Dec 2026 `main` had no protection and Dependabot security updates were off, per the GitHub API) | Open |
| A8 **Gate** | Sign-in settings | Founder | WorkOS MFA settings match what the site promises ([RB-19](../11g_runbooks_and_operational_readiness.md#rb-19-security-audit-follow-ups)). Every staff account has MFA. `CLOUDOPTICS_PLATFORM_ADMIN_EMAILS` lists only named staff (`apps/api/src/cloudoptics/platform/settings.py:212`) | Open |
| A9 | Vulnerability reporting | Founder, Engineering | A reporting address, `security.txt` and a disclosure policy are live. The security page promises them "before the beta opens to the public" (`apps/site/src/pages/security.astro:239-244`; [docs/10](../10_security_devops_and_gtm_foundations.md) §A8) | Open |
| A10 **Gate** | Backups and restore | Founder | The first restore test has passed (**Actions → Restore test**, [RB-11](../11g_runbooks_and_operational_readiness.md#rb-11-database-restore-and-disaster-recovery)) and its record is kept privately. The schedule is turned on for **at least once a quarter**, the PRD minimum ([docs/15_prd_v2.md:430](../15_prd_v2.md)); RB-11 plans monthly. The schedule is commented out today (`.github/workflows/restore-test.yml:23-24`) | Open |
| A11 | Backup retention and second region | Founder | Accept 7 days in one region in writing, or add the weekly second-region copy before production data arrives (`docs/11g_runbooks_and_operational_readiness.md:491`) | Open |
| A12 | Edge protection | Founder, Engineering | Decide on a WAF in front of the app and on HTTP security headers (HSTS, `frame-ancestors`). Neither exists today (`docs/11g_runbooks_and_operational_readiness.md:546`, `docs/14_landing_and_onboarding_plan.md:287`) | Open |
| A13 | Routes for features not offered | Engineering | The Google Cloud, Azure and DigitalOcean connector routes are removed from the launch build, or they were in the pen test (`apps/api/src/cloudoptics/main.py:247-251`; pen-test decision F3 in [pen-test-scope.md §12](pen-test-scope.md#12-founder-decisions-this-scope-needs)) | Open |
| A14 **Gate** | Switches that must stay off | Founder | The write role stays off (not built: [docs/prd-trace.yaml](../prd-trace.yaml) `6b-gate` is todo; it stays off until the pen test, [docs/15_prd_v2.md:461](../15_prd_v2.md)). Report wording by Anthropic stays off unless the conditions in §D.2 step 10 are met | Done today; keep it so |

## B. Privacy and legal

Nigeria and the UK both apply. Cloudoptics is run from the UK, stores data in London (`infra/digitalocean/app.yaml:4`), and uses US vendors ([docs/legal/sources.md:99-109](../legal/sources.md)). Under GAID Art 8(2), "operating in Nigeria" includes targeting people in Nigeria (legal D7).

**These items need a lawyer.** [decisions-for-pm.md](../legal/decisions-for-pm.md) was written by a privacy engineer and lists the points for a UK lawyer and a Nigerian lawyer.

| # | Item | Owner | Done when | Status |
|---|---|---|---|---|
| B1 **Gate** | Privacy notice, terms, DPA and sub-processor list | PM, Founder | Every legal decision D1 to D22, R1 to R12 and C1 to C11 in [decisions-for-pm.md](../legal/decisions-for-pm.md) is made. A lawyer has reviewed the set. `SITE_LEGAL_PAGES` and then `SITE_LEGAL_APPROVED` are `"on"` (`infra/digitalocean/app.yaml:153-158`, [ADR-025](../adr/025-legal-pages-behind-build-switches.md)). The approved build refuses to run while any decision is blank. The privacy notice is given when data is collected ([7], right to be informed) | Partly (drafts built, switched off) |
| B2 **Gate** | Code the legal texts depend on | Engineering | The "Before approval" list in [decisions-for-pm.md](../legal/decisions-for-pm.md) is done: retention purges, deleting a person's account, and recorded acceptance of the terms at sign-up. PR #200 covers most of it and is open, not merged | Partly |
| B3 | Customer DPA ready to sign; sub-processor notice period set | Founder | Legal D16 is decided. The DPA carries the UK GDPR Article 28(3) terms ([7]) and can be signed by the design partners who convert | Open |
| **Nigeria: NDPA 2023 and GAID 2025** | | | | |
| B4 **Gate** | Registration with the NDPC | Founder, Nigerian lawyer | Decide whether Cloudoptics is a data controller or processor "of major importance" and register if so (NDPA s.44 [1]; GAID Art 9 [2]). GAID Schedule 7 counts any organisation processing the data of more than 200 people in six months, and sets higher tiers above 1,000 and 5,000 ([2]). Whether the sector list applies earlier is open (legal D7) | Open |
| B5 | Data Protection Officer | Founder | If B4 says "major importance": a DPO is named, the contact is published and sent to the NDPC (NDPA s.32 [1]; GAID Art 7(i) [2]) | Open |
| B6 **Gate** | DPIA for cross-border transfer | Founder, Nigerian lawyer | GAID Art 28(3)(o) makes a DPIA "mandatory" and to be "filed with the Commission" for cross-border data transfer. It is done before processing starts (Art 28(9)) and vetted by an NDPC-accredited DPO (Art 28(4)) ([2]). Our data goes to the UK and the US. **This is not in decisions-for-pm.md yet.** The lawyer confirms whether it applies, and if so it is filed before the first Nigerian customer | Open |
| B7 **Gate** | Transfer basis | Founder, Nigerian lawyer | The basis for each transfer is recorded: NDPA ss.41 to 43 ([1]); legal D12 | Open |
| B8 | Privacy and cookie notice on the homepage | PM, Nigerian lawyer | GAID Art 7(l) asks for "privacy and cookie notices at the homepage", with the option to accept or decline ([2]). The draft's "no cookie banner" choice (legal C8) is confirmed or changed | Open |
| B9 | Breach notice to the NDPC | Founder | The breach runbook (§H) says: tell the NDPC within 72 hours (NDPA s.40(2) [1]; GAID Art 7(p)), and tell people at high risk immediately (GAID Art 7(q) [2]) | Open |
| B10 | Compliance calendar | Founder | The NDPA compliance audit is in the calendar: within 15 months of starting business, then every year. If the tier needs it, the Compliance Audit Return is due by 31 March (GAID Art 7(b), (c) [2]) | Open |
| B11 | Staff privacy training schedule | Founder | A schedule is written and published to staff (GAID Art 7(g), Art 30 [2]) | Open |
| **UK: UK GDPR and the Data Protection Act 2018** | | | | |
| B12 **Gate** | Data protection fee | Founder | The fee is paid to the Information Commission and the registration number is in the privacy notice (legal D6; [3]) | Open |
| B13 | Record of processing | Founder, Engineering | A record of processing activities is kept privately ([docs/10](../10_security_devops_and_gtm_foundations.md) §A7.2) | Open |
| B14 **Gate** | International transfers | Founder | For each US vendor, the transfer tool (IDTA or UK Addendum) and a transfer risk assessment are recorded ([4]). The vendors' DPAs and their UK terms are listed in [docs/legal/sources.md:99-109](../legal/sources.md) | Partly |
| B15 | Complaints | Founder | The privacy contact (legal D4) is read every working day and complaints are acknowledged within 30 days (Data Protection Act 2018 s.164A, in force 19 Jun 2026: [docs/legal/sources.md:25](../legal/sources.md); [5]) | Open |
| B16 | Breach notice to the Information Commission | Founder | The breach runbook says: report within 72 hours where there is a risk to people ([6]); tell customers within the DPA's period (legal D11 recommends 48 hours) | Open |
| B17 | No third-party trackers | Engineering | PRD principle 8 holds. The site test that classifies every outside service passes in CI (`apps/site/tests/legal-pages.test.mjs`) | Done |

## C. Availability

The target is **99.5% a month** for the app ([docs/15_prd_v2.md:430](../15_prd_v2.md); [docs/11g §2.1](../11g_runbooks_and_operational_readiness.md#21-service-level-objectives-mvp)).

| # | Item | Owner | Done when | Status |
|---|---|---|---|---|
| AV1 | Measure the 99.5% | Engineering | A monthly availability figure comes from the uptime checks (`infra/digitalocean/provision.py:323-352`) or another source, and is kept with the month's records | Open |
| AV2 **Gate** | Alerts reach people | Founder | `ALERT_EMAILS` is set, the production provisioning has run, and every on-call person has received one test alert ([docs/11g §4.2](../11g_runbooks_and_operational_readiness.md#42-on-call-rota-ops-7-replaces-the-grafana-irm-plan-in-rb-05-for-now), [§4.3](../11g_runbooks_and_operational_readiness.md#43-alerting-as-built-ops-7)) | Open |
| AV3 | Database and billing alerts | Founder | The database CPU and disk alerts and a billing alert are set in the DigitalOcean console (`docs/11g_runbooks_and_operational_readiness.md:348`, `:425`) | Open |
| AV4 | Alerts not covered yet | Engineering | Alerts exist for queue depth, failed jobs, data freshness and audit-chain checks (`docs/11g_runbooks_and_operational_readiness.md:348`), or the founder accepts a daily manual check in writing | Open |
| AV5 **Gate** | On-call staffed | Founder | Primary, secondary and escalation are named (`docs/11g_runbooks_and_operational_readiness.md:324-325`). Each is a DigitalOcean team member and in `ALERT_EMAILS` | Open |
| AV6 | Status page | Founder, Engineering | A public status page is live and linked from the app ([docs/11g §3.3](../11g_runbooks_and_operational_readiness.md#33-operational-readiness-checklist-before-beta-end-of-s6)) | Open |
| AV7 **Gate** | Load and soak | Founder (approves), Engineering | Load at 3 times the volume, the spike test and the 24-hour soak have run and passed on staging ([RB-24](../11g_runbooks_and_operational_readiness.md#rb-24-load-test-at-3x-volume-and-the-24-hour-soak-on-staging-owner-action-adr-028); [docs/prd-trace.yaml](../prd-trace.yaml) `3a-2`) | Open |
| AV8 | Connection budget during deploys | Founder | Connections per component have been counted during one deploy. The 2 GiB database decision is made if old and new workers overlap ([ADR-029](../adr/029-database-connection-budget.md) §10; [docs/prd-trace.yaml](../prd-trace.yaml) `3a-3`) | Open |
| AV9 | Checks from Africa | Founder | Decide on an uptime probe near Lagos. DigitalOcean Uptime has no African probe ([docs/11g §4.3](../11g_runbooks_and_operational_readiness.md#43-alerting-as-built-ops-7)) | Open |

## D. Billing in live mode (Paystack and Stripe)

**Billing is not built.** There is no Paystack or Stripe code on `main`. Stage 4a is "todo" ([docs/prd-trace.yaml](../prd-trace.yaml) `4a-2`). The PRD says it is built against each vendor's test mode with its setting off ([docs/15_prd_v2.md:461](../15_prd_v2.md)). **So no billing switch exists yet.** Record the switch names below when 4a merges.

### D.1 Billing items

| # | Item | Owner | Done when | Status |
|---|---|---|---|---|
| BL1 **Gate** | Stage 4a built | Engineering | Merged, with every billing switch off by default and webhook signatures checked | Open |
| BL2 **Gate** | Prices per band | Founder | Set ([docs/prd-trace.yaml](../prd-trace.yaml) `4a-1`; [docs/15_prd_v2.md](../15_prd_v2.md) §7) | Open |
| BL3 **Gate** | Payment accounts ready for live payments | Founder | The Paystack and Stripe accounts are approved by each vendor for live payments, in the company's name (legal D1 and D3) | Open |
| BL4 **Gate** | Paid sign-up works end to end | Engineering, Founder | The 4a exit gate passes in test mode on staging, for both methods | Open |
| BL5 **Gate** | Payments in the pen test | Vendor | Covered in the main test or a delta test ([pen-test-scope.md §3.5](pen-test-scope.md#35-inbound-callbacks-and-webhooks)) | Open |
| BL6 **Gate** | Live keys and webhook secrets | Founder | Stored only as encrypted secrets in production; never in staging, Variables or this repository | Open |
| BL7 | Tax and invoices | Founder | An accountant has confirmed how UK and Nigerian sales are taxed and invoiced | Open |
| BL8 | Payment vendors on the records | Founder | Paystack and Stripe are on the vendor register ([soc2-readiness-gap.md](soc2-readiness-gap.md) CC9.2) and, if they receive customer personal data, on the sub-processor list, with the notice period kept (legal D16) | Open |

### D.2 Switches to turn on, in this order

Each switch is an environment setting, never typed in the DigitalOcean console (the next setup run undoes it). A setting the same in both environments: change it in `infra/digitalocean/app.yaml` and `app.production.yaml` in a reviewed pull request, then apply it with a Staging setup run ([RB-09](../11g_runbooks_and_operational_readiness.md#rb-09-staging-setup-what-it-changes-and-rotates); Deploy staging does not apply spec changes) and, for production, the next promotion. A switch each environment turns on by itself (`JIRA_ISSUES`, `COSTMAP_MOVES`, `DATA_LOCATION`, `FX_STALE_ALERTS`, `MAPPING_RELOAD_ENABLED`, `NARRATIVE_ENABLED`, `WEEKLY_REVIEW`, `SPIKE_WARNING`): the GitHub variable `PRODUCTION_<NAME>` = `true`, then Production setup with `release: current` ([RB-18](../11g_runbooks_and_operational_readiness.md#rb-18-secret-rotation-staging), switches). Check each step before the next.

| Step | Switch | Why this order | Reference |
|---|---|---|---|
| 1 | `CLOUDOPTICS_ENVIRONMENT=production`, `CLOUDOPTICS_AUTH_MODE=oidc`, `CLOUDOPTICS_JOBS_MODE=queue` | The start-up guard then refuses unsafe settings | `apps/api/src/cloudoptics/platform/settings.py:33`, `:78`, `:187`, `:410-420` |
| 2 | `kms_required` on, after re-encryption | Secrets under KMS before any customer connects | [RB-20](../11g_runbooks_and_operational_readiness.md#rb-20-secrets-under-kms-and-broker-credentials-from-roles-anywhere-adr-007) steps 1 to 3 |
| 3 | Broker credentials from Roles Anywhere, then delete the IAM user | No long-lived AWS key | RB-20 steps 4 to 6 |
| 4 | `CLOUDOPTICS_POSTMARK_SERVER_TOKEN` set | Without it, emails are logged and not sent | `apps/api/src/cloudoptics/platform/settings.py:282-284` |
| 5 | `CLOUDOPTICS_PLATFORM_ADMIN_EMAILS`: named staff with MFA only | Staff paths open only to them | `apps/api/src/cloudoptics/platform/settings.py:212` |
| 6 | `SITE_LEGAL_PAGES=on` to review, then `SITE_LEGAL_APPROVED=on` | Terms and privacy notice in force before anyone pays | `infra/digitalocean/app.yaml:153-158` |
| 7 | `CLOUDOPTICS_ACCESS_TEMPLATE_PUBLISHED` at the published template version | Customers are offered only published templates | `infra/digitalocean/app.yaml:84`, [published/README.md](../../infra/cloudformation/published/README.md) |
| 8 | Optional: publish template 2.4.0, then `CLOUDOPTICS_GUARDRAIL_CHECK=true` | The guardrail check needs the new read | [published/README.md](../../infra/cloudformation/published/README.md), [ADR-026](../adr/026-aws-budget-guardrail-check.md) |
| 9 | **Billing**, one payment method at a time: **Paystack first** (naira, the Nigeria launch), then Stripe | Each goes in four stages: (a) test mode on staging; (b) live keys in production with the switch off; (c) on for an internal workspace only, with one real small payment and refund; (d) on for design partners, then for everyone | Switch names: record when 4a merges |
| 10 | Optional: report wording by Anthropic (the GitHub variable `PRODUCTION_NARRATIVE_ENABLED` = `true` plus a key with a monthly spend limit, the GitHub secret `PRODUCTION_ANTHROPIC_API_KEY`) | Only after Anthropic is on the published sub-processor list and its retention is confirmed | `apps/api/src/cloudoptics/platform/settings.py:271`; [docs/15_prd_v2.md](../15_prd_v2.md) §10; legal C6 and "Before approval" item 7 in [decisions-for-pm.md](../legal/decisions-for-pm.md) |
| 11 | Pilot only: `costmap_deploy` with `costmap_deploy_workspaces` naming the pilot workspaces (the GitHub secret `PRODUCTION_COSTMAP_DEPLOY_WORKSPACES`; `costmap_deploy` itself is a spec value, the same in both environments) | Deployment advice for pilot clients (PRD stage 3d) | `apps/api/src/cloudoptics/platform/settings.py:251-252` |
| 12 | Optional: the founder weekly review in place of the weekly digest (the GitHub variable `PRODUCTION_WEEKLY_REVIEW` = `true`), after a Monday with it on in staging | Its emails are sent at most once, so a line with an unknown outcome waits for staff: every Monday someone reads the worker log for `still 'sending' after 15 minutes` (no alert fires) and acts the same day. Before it goes on, the owner confirms the privacy notice covers the review's links (kept about 37 days) | [ADR-038](../adr/038-founder-weekly-review.md) §1, §5; [RB-12](../11g_runbooks_and_operational_readiness.md#rb-12-worker-stuck-or-backlog) step 6 |
| 13 | Optional: the early spike warning (the GitHub variable `PRODUCTION_SPIKE_WARNING` = `true`), after a week with it on in staging | Each workspace still turns it on in its settings; its reads spend the CloudWatch limit the admin accepted for deployment advice, and its emails are sent at most once, so a line with an unknown outcome waits for staff (worker log: `still 'sending' after 15 minutes`) | [ADR-039](../adr/039-early-spike-warning.md) §1, §2, §5 |
| — | **Stay off:** the write role (not built) and the Phase 7 connectors | The PRD keeps them off until their own tests | [docs/15_prd_v2.md:461](../15_prd_v2.md) |

## E. Support

| # | Item | Owner | Done when | Status |
|---|---|---|---|---|
| E1 **Gate** | Support channel and hours | Founder | The channel is chosen and published ([docs/14](../14_landing_and_onboarding_plan.md) §11 Q10; legal D17). Hours match on-call: Mon to Fri, 08:00 to 18:00 WAT ([docs/11g §4.2](../11g_runbooks_and_operational_readiness.md#42-on-call-rota-ops-7-replaces-the-grafana-irm-plan-in-rb-05-for-now)) | Open |
| E2 | Ticket system | Founder | Tickets have references. A break-glass grant needs a ticket reference (`apps/api/src/cloudoptics/support/routes.py:65`) | Open |
| E3 | Break-glass runbook up to date | Engineering | [RB-16](../11g_runbooks_and_operational_readiness.md#rb-16-break-glass-access-adm-6) still says the tool "is being built" (`docs/11g_runbooks_and_operational_readiness.md:583`). It is built (`apps/api/src/cloudoptics/support/`). The runbook describes how staff use it | Open |
| E4 | Answers for common questions | PM | Ready answers exist for connecting AWS, data differences and the exchange-rate basis ([docs/11g §3.3](../11g_runbooks_and_operational_readiness.md#33-operational-readiness-checklist-before-beta-end-of-s6), "Support" row) | Open |
| E5 | Requests about data and accounts | Founder | Staff know the steps for deletion requests ([RB-14](../11g_runbooks_and_operational_readiness.md#rb-14-data-deletion-requests-adm-7)), MFA lockout ([RB-17](../11g_runbooks_and_operational_readiness.md#rb-17-mfa-lockout)) and a person's data request | Partly (RB-14 and RB-17 written) |

## F. Rollback plan

| # | What went wrong | What we do | Owner | Reference |
|---|---|---|---|---|
| RL1 | A bad release with no new migration | Roll back on App Platform to the last good deployment, then revert on `main` | Engineering | [RB-08](../11g_runbooks_and_operational_readiness.md#rb-08-deploy-and-rollback) |
| RL2 | A bad release with a migration | Do not roll back the app. Migrations are expand-only, so revert the code and roll forward | Engineering | [RB-08](../11g_runbooks_and_operational_readiness.md#rb-08-deploy-and-rollback) |
| RL3 | A feature misbehaves | Turn its switch off (§D.2) and apply. API switches need a redeploy, which takes minutes. `SITE_*` switches are build-time, so the site is rebuilt | Engineering | [RB-09](../11g_runbooks_and_operational_readiness.md#rb-09-staging-setup-what-it-changes-and-rotates), `infra/digitalocean/app.yaml:153-158` |
| RL4 | Billing misbehaves | Turn off new paid sign-ups. Keep the webhook endpoint up, so payments already started complete. Refund by hand from the vendor console. Tell the affected customers | Founder, Engineering | Runbook missing (§H) |
| RL5 | A template change breaks connections | The previous published version stays available, and customers are never forced to update | Engineering | [docs/11f](../11f_quality_testing_and_release_strategy.md) §2.4, [published/README.md](../../infra/cloudformation/published/README.md) |
| RL6 | Data lost or corrupted | Restore to a new cluster, then re-apply deletions made after the restore point | Founder, Engineering | [RB-11](../11g_runbooks_and_operational_readiness.md#rb-11-database-restore-and-disaster-recovery) |
| RL7 | Launch-week trouble too big to fix forward | The founder decides to pause sign-ups (switch off billing and the sign-up link) and tells partners within 1 hour for P1 | Founder | [RB-10](../11g_runbooks_and_operational_readiness.md#rb-10-incident-response-staging-practical) |

**Rollback triggers in launch week:** any P1 ([RB-05](../11g_runbooks_and_operational_readiness.md#rb-05--on-call-escalation-flow)); a payment charged without a plan, or the reverse; any sign of cross-workspace data. The founder decides; the on-call primary carries it out.

## G. Communications plan

| When | Audience | Message | Channel | Owner |
|---|---|---|---|---|
| Launch minus 30 days | Design partners | The beta ends; paid plans start; the price and any launch discount ([docs/15_prd_v2.md](../15_prd_v2.md) §7). Legal D18 recommends 30 days' notice before changing terms or ending the beta | Email from the founder | Founder |
| Launch minus 14 days | Design partners | The final terms, privacy notice and DPA to read; how to sign the DPA | Email | Founder |
| Launch minus 7 days | Everyone | Security page updated with the pen-test attestation; status page live | Site | Founder, Engineering |
| Launch minus 1 day | Team | Go or no-go (§I) | Meeting | Founder |
| Launch day | Prospects in Nigeria | The launch announcement, with no third-party trackers or pixels (PRD principle 8) | Site, email, the founder's own channels | Founder |
| Launch plus 1 to 7 days | Design partners | Check-in on conversion and problems | Email or call | Founder |
| Launch plus 30 days | Founder | Design-partner conversion against the 4d gate (50% or more) | Private notes | Founder |
| Any incident | Affected customers | Within 1 hour for P1 and 4 hours for P2 ([RB-10](../11g_runbooks_and_operational_readiness.md#rb-10-incident-response-staging-practical)). For a personal-data breach: customers within the DPA's period (legal D11); the NDPC and the Information Commission within 72 hours (§B) | Email, status page | Founder |
| Template changes | Customers | What changed and why; never forced ([docs/11f](../11f_quality_testing_and_release_strategy.md) §2.4) | In-app and email | Engineering |

## H. Runbooks

### Runbooks that exist

All are in [docs/11g](../11g_runbooks_and_operational_readiness.md).

| Runbook | Use at launch for |
|---|---|
| [RB-05 On-call escalation](../11g_runbooks_and_operational_readiness.md#rb-05--on-call-escalation-flow), [RB-06 Security event](../11g_runbooks_and_operational_readiness.md#rb-06--security-event-summary) | Severity levels and the security-event steps |
| [RB-08 Deploy and rollback](../11g_runbooks_and_operational_readiness.md#rb-08-deploy-and-rollback) | §F |
| [RB-09 Staging setup](../11g_runbooks_and_operational_readiness.md#rb-09-staging-setup-what-it-changes-and-rotates) | Applying settings and switches |
| [RB-10 Incident response](../11g_runbooks_and_operational_readiness.md#rb-10-incident-response-staging-practical) | Any incident |
| [RB-11 Database restore and DR](../11g_runbooks_and_operational_readiness.md#rb-11-database-restore-and-disaster-recovery) | A10, RL6 |
| [RB-12 Worker stuck or backlog](../11g_runbooks_and_operational_readiness.md#rb-12-worker-stuck-or-backlog) | Slow bills, digests, exports |
| [RB-13 Rate limiting and abuse](../11g_runbooks_and_operational_readiness.md#rb-13-rate-limiting-and-abuse) | Abuse at launch |
| [RB-14 Data deletion requests](../11g_runbooks_and_operational_readiness.md#rb-14-data-deletion-requests-adm-7) | E5 |
| [RB-15 Exports](../11g_runbooks_and_operational_readiness.md#rb-15-exports) | Support |
| [RB-16 Break-glass access](../11g_runbooks_and_operational_readiness.md#rb-16-break-glass-access-adm-6) | Out of date (E3) |
| [RB-17 MFA lockout](../11g_runbooks_and_operational_readiness.md#rb-17-mfa-lockout) | Support |
| [RB-18 Secret rotation](../11g_runbooks_and_operational_readiness.md#rb-18-secret-rotation-staging) | A5, A6 |
| [RB-19 Security-audit follow-ups](../11g_runbooks_and_operational_readiness.md#rb-19-security-audit-follow-ups) | A2, A3, A7, A8 |
| [RB-20 KMS and Roles Anywhere](../11g_runbooks_and_operational_readiness.md#rb-20-secrets-under-kms-and-broker-credentials-from-roles-anywhere-adr-007) | A4, D.2 steps 2 and 3 |
| [RB-24 Load and soak](../11g_runbooks_and_operational_readiness.md#rb-24-load-test-at-3x-volume-and-the-24-hour-soak-on-staging-owner-action-adr-028) | AV7 |
| [Template publishing](../../infra/cloudformation/published/README.md) | D.2 steps 7 and 8 |

RB-01 to RB-07 describe the planned DOKS production design, not what runs today (`docs/11g_runbooks_and_operational_readiness.md:11`). This list uses RB-05 and RB-06 only for their severity levels and security-event steps.

### Runbooks that are missing

Write these before launch. Each follows the RB format: trigger, impact, diagnose, mitigate, resolve, communicate, follow-up.

1. **Production deploy and rollback.** RB-08 is for staging, and production does not exist yet (§0).
2. **Payments:** failed payment, webhook failure and replay, refund, dispute, a vendor outage, and matching payments to plans (§D, RL4).
3. **Personal-data breach notification:** who decides, the NDPC and Information Commission steps and forms, customer notice templates, and the breach record (B9, B16). RB-06 is only a summary.
4. **Status page and customer communications**, including the message templates in §G.
5. **Support desk:** triage, hours, ticket references, hand-over to on-call (E1, E2).
6. **Sign-in outage** (WorkOS down or the API key refused). [RB-17](../11g_runbooks_and_operational_readiness.md#rb-17-mfa-lockout) covers lockouts only.
7. **Email delivery failure** (Postmark). Listed in RB-07, not written.
8. **Exchange-rate feed failure, or stale rates.** Listed in RB-07, not written.
9. **Region outage and DR for production.** Listed in RB-07; RB-11 accepts the risk for staging only.
10. **Staff joiner and leaver:** access to GitHub, DigitalOcean, AWS, WorkOS, Postmark and the staff list ([soc2-readiness-gap.md](soc2-readiness-gap.md) CC6.2).
11. **Report wording by Anthropic:** how to switch it off, rotate the key and handle a spend-limit alert (only if D.2 step 10 is used).
12. **End of a customer contract:** returning data, then deleting it (legal D22 and "Before approval" item 6 in [decisions-for-pm.md](../legal/decisions-for-pm.md)).
13. **Key-person cover:** what a named second person does if the founder cannot be reached ([soc2-readiness-gap.md](soc2-readiness-gap.md) CC9.1).

## I. Go or no-go

**When:** launch minus 1 day. **Who decides:** the founder. **Who attends:** everyone named as an owner above.

**Go only if:**

- every **Gate** item is Done;
- every other item is Done, or accepted in writing with a date;
- no P1 or P2 incident is open;
- the restore test and the pen-test retest have passed and their records are kept privately.

## J. Founder decisions this list needs

| # | Decision | Recommendation |
|---|---|---|
| L1 | Production hosting (0.1) | A second App Platform app built from the same spec. It is the platform already run and tested; DOKS can follow when scale needs it |
| L2 | Backup retention and second region (A11) | Add the weekly second-region copy before production data arrives |
| L3 | WAF and security headers (A12) | Put a WAF that can set response headers in front of production before launch |
| L4 | NDPC registration and the cross-border DPIA (B4, B6) | Ask a Nigerian lawyer now. The DPIA must be filed before processing starts, so it is on the critical path |
| L5 | Payment order (D.2 step 9) | Paystack first, for the Nigeria launch |
| L6 | Report wording at launch (D.2 step 10) | Off at launch unless pilot clients need it |
| L7 | Support channel (E1) | Choose and publish it before the 30-day notice to partners |

## Sources

Read 25 Dec 2026 unless stated otherwise. The internal sources are linked where they are used.

1. Nigeria Data Protection Act 2023 (Act No. 37), Official Gazette No. 119 Vol. 110, 1 Jul 2023: https://ncc.gov.ng/media/801/view. Sections 28, 32, 40, 41 to 43 and 44 were read. The official NDPC copy is listed in [docs/legal/sources.md](../legal/sources.md).
2. NDPC, General Application and Implementation Directive 2025 (NDPC/NDP ACT-GAID/01/2025, issued 20 Mar 2025): https://ndpc.gov.ng/wp-content/uploads/2025/07/NDP-ACT-GAID-2025-MARCH-20TH.pdf. Articles 7, 8(2), 9, 10, 27, 28 and 30, and Schedule 7, were read. In force 19 Sep 2025, per the NDPC Annual Report 2025: https://ndpc.gov.ng/wp-content/uploads/2026/06/NDPC-Annual-Report-2025-1.pdf
3. ICO, data protection fee: https://ico.org.uk/for-organisations/data-protection-fee/data-protection-fee/
4. ICO, "A brief guide to international transfers" (15 Jan 2026): https://ico.org.uk/for-organisations/uk-gdpr-guidance-and-resources/international-transfers/a-brief-guide-to-international-transfers/
5. ICO news, "New data protection complaints law now in force" (23 Jun 2026): https://ico.org.uk/about-the-ico/media-centre/news-and-blogs/2026/06/new-data-protection-complaints-law-now-in-force/
6. ICO, "Personal data breaches: a guide" (updated 20 Aug 2025): https://ico.org.uk/for-organisations/report-a-breach/personal-data-breach/personal-data-breaches-a-guide/
7. ICO, "Contracts and liabilities between controllers and processors": https://ico.org.uk/for-organisations/uk-gdpr-guidance-and-resources/accountability-and-governance/contracts-and-liabilities-between-controllers-and-processors-multi/what-needs-to-be-included-in-the-contract/, and "Right to be informed": https://ico.org.uk/for-organisations/uk-gdpr-guidance-and-resources/individual-rights/individual-rights/right-to-be-informed/

ico.org.uk refused automated reads, so pages 3 to 7 were read at the same paths on the ICO's mirror host, cy.ico.org.uk. The GOV.UK commencement guidance for the Data (Use and Access) Act 2025 (updated 18 Dec 2026, https://www.gov.uk/guidance/data-use-and-access-act-2025-plans-for-commencement) says the ICO's functions moved to the Information Commission from 30 Sep 2026. This list uses that name.
