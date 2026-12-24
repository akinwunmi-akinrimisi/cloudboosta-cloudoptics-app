# Legal pages: decisions for the PM

Stage 3a of the PRD v2 (docs/15_prd_v2.md §8). The privacy notice, terms of service, data processing agreement (DPA) and sub-processor list are drafts at `/privacy`, `/terms`, `/dpa` and `/subprocessors`. They are built only when `SITE_LEGAL_PAGES=on` (ADR-025). This list holds every blank in them and every choice the draft makes. Each comes with a recommended default and the source that drives it.

**Written by a privacy engineer, not a lawyer.** The texts follow the official sources in [sources.md](sources.md). A lawyer should review anything marked "lawyer", and ideally the whole set before the first paying customer. Every Nigerian section and article cited here was checked against the official NDPC copies (sources.md, "How the Nigerian texts were read"); the points still marked **to be verified by a Nigerian lawyer** are listed at the end.

## How to approve

1. Read the four pages with `SITE_LEGAL_PAGES=on`. Each page carries a yellow "Draft — not yet in force" banner and is hidden from search engines. Every blank is highlighted and shows its id and the recommended default.
2. Decide each row below. Write the wording that should appear in the page into `value` in `apps/site/src/data/legal.json` (it replaces the highlighted blank as is). For example: `"D11": { …, "value": "without undue delay and within 48 hours of becoming aware" }`.
3. Do the engineering follow-ups that your retention choices need (see "Before approval: code that must change first").
4. In `infra/digitalocean/app.yaml`, set `SITE_LEGAL_PAGES` to `"on"` to publish the drafts. When the text is final, set `SITE_LEGAL_APPROVED` to `"on"` as well. Both are BUILD_TIME settings of the `site` component. Then run Staging setup. While any value is still `null`, an approved build fails and names the missing ids.

## Blanks (fill in `legal.json`)

| Id | Decision | Recommended default | Why / source | Appears on |
|---|---|---|---|---|
| D1 | Legal name of the company that runs Cloudoptics | The exact name on the Companies House register | UK GDPR Art 13(1)(a), 14(1)(a); NDPA s.27(1)(a); GAID Art 27(3)(a) and 34(2)(b) | all four pages |
| D2 | Registered office address | The registered office address | UK GDPR Art 13(1)(a); GAID Art 34(2)(c) | privacy, terms, DPA |
| D3 | Company number and register | The Companies House number and its jurisdiction | Identifies the contracting party (UK GDPR Art 28(3); GAID Art 34(2)(b)) | privacy, terms, DPA |
| D4 | Email for privacy questions, requests and complaints | A role address such as privacy@cloudboosta.com, read every working day | UK GDPR Art 13(1)(a); DPA 2018 s.164A (we must make complaints easy, e.g. an electronic form, and acknowledge within 30 days); NDPA s.27(1)(a); GAID Art 27(3)(i) (a contact for prompt internal remediation) and (j) (the right to complain to the NDPC) | privacy, terms, DPA |
| D5 | DPO or privacy lead | A named privacy lead. No statutory DPO is needed today: no large-scale monitoring and no special-category data (UK GDPR Art 37(1)). Nigeria needs a DPO only once we are a data controller of major importance (NDPA s.32, see D7) | UK GDPR Art 37(1); NDPA s.32 | privacy |
| D6 | Information Commission registration (data protection fee) | Pay the fee and show the number | Data Protection (Charges and Information) Regulations 2018. The ICO's own guidance pages couldn't be read (bot protection); check whether an exemption applies | privacy |
| D7 | Nigeria: data controller of major importance? NDPC registration | Not yet. Register before we process data of more than 200 people in Nigeria in six months | NDPA s.44(1) (register within six months of becoming one) and s.65; GAID Art 8(2) ("operating in Nigeria" includes targeting people in Nigeria) and Schedule 7 para 1(1)(a) (more than 200 data subjects in six months). Schedule 7 para 1(1)(c) also designates organisations in listed sectors, including communication and e-commerce: whether that catches a cloud-cost service is **to be verified by a Nigerian lawyer**. Our launch markets include Nigeria (claims.json) | privacy, DPA |
| D8 | Governing law | The law of England and Wales | Commercial choice; lawyer | terms, DPA |
| D9 | Courts | The courts of England and Wales, without removing anyone's right to complain to a regulator or go to their own courts | GAID Art 47(2): a data subject in Nigeria may always go to the nearest Federal or State High Court | terms, DPA |
| D10 | Liability cap | Fees paid in the 12 months before the claim, with a fixed minimum while the beta is free. **Lawyer** to set the amount | Commercial and legal choice. A cap of the fees paid is £0 during a free beta, which may not survive the reasonableness test (UCTA 1977, not read here) | terms, DPA |
| D11 | Breach notice to customers | Without undue delay and within 48 hours of becoming aware | The customer must tell the regulator within 72 hours (UK GDPR Art 33(1); NDPA s.40(2)). docs/10 A7 planned 72 hours for us, which leaves the customer no time. Anthropic gives us 48 hours | DPA |
| D12 | Transfer basis for data of people in Nigeria | The vendors' standard contractual clauses (NDPA s.41(1)(a)), each recorded under s.41(2). Contract necessity (s.43(1)(b)) as a fallback for account and email data. **Nigerian lawyer** to confirm whether the NDPC has approved clauses we can use (GAID Art 45, Schedule 5) | NDPA s.41-43; GAID Art 45 and Schedule 5. Couldn't check whether the UK or the US is on any NDPC adequacy list | privacy, DPA |
| D13 | Minimum age | 18 | A business service. NDPA s.31(1) needs a parent's or guardian's consent only where a controller relies on consent for a child's data, and we rely on none (C2); s.31(5) leaves services that children of 13 and over ask for to future NDPC regulations. s.65 takes the meaning of "child" from the Child's Right Act 2003; that it means under 18 is **to be verified by a Nigerian lawyer** (that Act was not read). UK GDPR Art 8(1) uses 13 for consent-based online services | privacy, terms |
| D14 | Governing language | English | Commercial choice | terms |
| D15 | Date in force | The date you approve and publish | UK GDPR Art 13 and NDPA s.27 (information at collection); version control for the DPA | all four pages |
| D16 | Notice before a new sub-processor | 30 days, with a right to object | UK GDPR Art 28(2) and (4); NDPA s.29(1)(e) (a processor tells the controller when it engages a new processor) and s.29(2) (a written agreement). Vendors give us: DigitalOcean 30 days, AWS 30, Anthropic 15, WorkOS 14, Postmark 7. A promise of 30 days to customers means objecting to a WorkOS, Anthropic or Postmark change ourselves inside their shorter windows | sub-processors, DPA |
| D17 | Support contact | The channel chosen for docs/14 §11 Q10 | docs/14 §11 Q10 (open); WCAG 2.2 SC 3.2.6 | terms |
| D18 | Notice before changing the terms or ending the beta | 30 days by email to workspace admins, unless the law needs a change sooner | Commercial choice; fairness | terms |
| D19 | Indemnity under the DPA | Each party covers losses from its own breach of data protection law, within the cap (D10). **Lawyer** | GAID Art 34(2)(q) | DPA |
| D20 | Insurance | Name the cyber or professional indemnity cover held, or say there is none yet | GAID Art 34(2)(r) | DPA |
| D21 | Force majeure | Neither party liable for delays from events outside its reasonable control; security and breach-notice duties continue | GAID Art 34(2)(s); UK GDPR Art 32-33 duties cannot pause | DPA |
| D22 | Return window when the agreement ends | 30 days after the agreement ends to ask for the data back; we make the export before anything is deleted, then delete | UK GDPR Art 28(3)(g): at the end the processor deletes **or returns** the data, as the controller chooses. WorkOS gives us the same 30-day export window. Today admins can export at any time (files kept 7 days), but only a workspace admin can start a deletion: see "Before approval" | DPA |

## Retention periods (PRD §10 Q6 is open)

The "today" column is what the code does now, checked by `apps/site/tests/legal-pages.test.mjs` against each file. A recommendation marked **needs a job** cannot go live until the code does it.

| Id | Data | Today in the code | Recommended | Why / source |
|---|---|---|---|---|
| R1 | Workspace data after an admin asks to delete the workspace | Deleted 7 days after the request (`tenant_deletion_grace_days`, 1-21 allowed), checked every 15 minutes; audit log and deletion records kept | 7 days, then deleted; gone from backups 7 days later (DigitalOcean daily backups, kept 7 days) | UK GDPR Art 5(1)(e), 17, 28(3)(g); NDPA s.24(1)(d), s.34(1)(d); GAID Art 38 |
| R2 | A connection's data after disconnect and deletion request | Deleted at the next check (within 15 minutes) | As today; gone from backups within 7 days | UK GDPR Art 28(3)(g) |
| R3 | Cost and resource data in use | Kept while the workspace exists; metrics 40 days; last 3 application maps; exports 7 days | While the workspace exists (the customer decides and can delete). docs/09 §2.4 plans 25 months for cost history: choose that only if a purge job is built | UK GDPR Art 28(3)(g); docs/09 §2.4 |
| R4 | Audit log (IP addresses, browser, before/after values) | Never deleted, even after the workspace is deleted (`KEPT` in privacy/deletion.py; ADR-015 says the purge is not built) | 12 months, then deleted. **Needs a job** (a scheduled purge). We keep the log for security and accountability (ADR-015), not because a law requires it: no law we read sets a period. docs/09 §2.4 plans 12 months online and 3 years archived; the archive has no legal requirement behind it, so keep it only if you have a security reason | UK GDPR Art 5(1)(c), (e); ADR-015 |
| R5 | A person's account (`app_user`) | Never deleted; no code path exists | Deleted 30 days after the person leaves their last workspace or asks. **Needs building**; until then the notice says "ask us and we will delete it" | UK GDPR Art 5(1)(e), 17; NDPA s.34(1)(d) |
| R6 | Anonymous site-visit counts | Deleted after 400 days | As today | UK GDPR Art 5(1)(e); PECR Sch A1 para 5 |
| R7 | Rate-limit counters (unsalted SHA-256 of the IP address, a /64 for IPv6, or of the sign-in ID) | Rows older than 10 minutes are deleted only when one of the later requests runs the clean-up (about 1 in 100). When traffic stops, old rows stay until it resumes | 10 minutes. **Needs a job**: a scheduled purge, so the period holds without traffic. The hash is unsalted, so an IPv4 address can be recovered and the rows are personal data; a separate package will move it to an HMAC with a rotating key | UK GDPR Art 5(1)(c), (e); platform/ratelimit.py |
| R8 | Our email log (recipients, subject) | Kept while the workspace exists | 90 days (docs/09 §2.4). **Needs a job** | UK GDPR Art 5(1)(e) |
| R9 | Email copies at Postmark | Postmark default 45 days; our account's setting couldn't be checked | The shortest the plan allows (7 days with Postmark's retention add-on) | Postmark EU privacy page |
| R10 | Server logs at DigitalOcean (may show IPs; the API runs uvicorn with its access log) | Couldn't confirm: we found no DigitalOcean statement on how long it keeps runtime logs | Confirm with DigitalOcean and state it; turn off access logs we do not read | UK GDPR Art 5(1)(e) |
| R11 | Invitations (workspace members; cloud admins asked to connect an account) | Links expire after 7 days; rows kept until the workspace (or, for a connect invitation, its connection) is deleted | 30 days after expiry or use. **Needs a job** | UK GDPR Art 5(1)(e), Art 14 (the cloud admin did not give us their email) |
| R12 | Sign-up source (first-touch campaign) | Deleted with the workspace; a `signup_completed` row with only a user id is never deleted | 13 months, then totals only. **Needs a job** | UK GDPR Art 5(1)(e); migration 0038 |

## Choices the draft makes (confirm or change)

| Id | Choice in the draft | Why |
|---|---|---|
| C1 | We are the **processor** for data read from customers' cloud accounts and reports made from it; the **controller** for accounts, sign-in, invitations, audit log, emails, support access, site visits, sign-up source and server logs | docs/10 A7.1; UK GDPR Art 28 |
| C2 | Lawful bases: contract for accounts and service emails; legitimate interests for the audit log, support access, rate limiting, server logs, site visits, sign-up source and cloud-admin invitations. No consent-based processing, and the privacy notice says so, so UK GDPR Art 13(2)(c) (withdrawing consent) does not apply | UK GDPR Art 6(1)(b), (f); NDPA s.25(1)(b)(i), (v). "Recognised legitimate interests" (Art 6(1)(ea), DUAA 2025) were not used |
| C3 | Business customers only; consumers are not our customers | PRD v2 (B2B) |
| C4 | Recommendations are advice; the implementation service needs its own written agreement | PRD v2 §10 risks |
| C5 | Free beta, "as it is", no availability promise | claims.json pricing; beta |
| C6 | Anthropic is listed now, marked "off unless a workspace admin turns it on" | PRD ARC AC9: listed before the first pilot report |
| C7 | Google Cloud and Azure appear as "not offered": not listed as sub-processors | AWS only until the pilot works (PR #189) |
| C8 | No cookie banner: the site sets no cookies. The theme choice in local storage is treated as a stored preference under PECR Schedule A1 para 6. The app's sign-in token in local storage is strictly necessary (para 4). Visit counting uses the statistical-purposes exemption (para 5) and stops when the browser sends Do Not Track or Global Privacy Control | PECR reg 6 and Schedule A1 (in force 5 Feb 2026). **Nigeria**: GAID Art 19(2) asks for consent to cookies other than necessary ones (19(5)-(6)), and Art 19(8) applies the same rules to tracking tools that work like cookies. The theme preference is only saved when the visitor clicks the toggle. Whether that, and the cookieless visit count, need consent is **to be verified by a Nigerian lawyer** |
| C9 | Customers may audit once a year with 30 days' notice (sooner after a breach or if a regulator requires) | UK GDPR Art 28(3)(h); common practice |
| C10 | We pass requests about customer cloud data to the customer rather than answering them | UK GDPR Art 28(3)(e) |
| C11 | Drafts are hidden from search engines (noindex) and left out of the sitemap until approved | ADR-025 |

## Before approval: code that must change first

These are outside this PR (no app code changes in stage 3a). Each needs its own task:

1. Scheduled purge jobs for the audit log (R4), rate-limit counters (R7), the email log (R8), invitations (R11) and sign-up records (R12), at whatever periods you choose. The rate-limit hash is to move to an HMAC with a rotating key in a separate package.
2. Deleting a person's account (R5). Today `app_user` rows are never deleted.
3. Sign-up does not show or record acceptance of the terms. Add a link and a recorded acceptance (version and time) before the terms are in force.
4. Confirm the Postmark account's retention setting and DPA version (R9), and DigitalOcean's runtime log retention (R10).
5. The WorkOS refresh token sits in the browser's local storage because there is no custom WorkOS auth domain yet (apps/web/src/app/AuthGate.tsx). A custom domain would let it move to a secure cookie.
6. A way for us to start a workspace's deletion when the agreement ends and no admin asks (D22). Today only a workspace admin can (`AdminAccess` on `POST /deletion`), and an export made for a customer who can no longer sign in is a manual step.
7. Report wording (Anthropic) is off everywhere until `NARRATIVE_ENABLED` and the API key are set (owner action O11). Before switching it on, confirm Anthropic's retention for the model in use (see "Contradictions" in sources.md).

## Where the docs disagree with the code

- PRD ARC AC9 says resource names are sent to Anthropic when an admin opts in to real names. The code never sends names: it restores them locally after the text comes back (costmap/report/narrative.py). The pages describe the code.
- docs/14 §8.7 lists PostHog, Sentry, Grafana Cloud and GitHub as sub-processors. None of PostHog, Sentry or Grafana is in the code; GitHub receives no customer data. The pages list what the code uses.
- docs/09 §2.4 plans retention periods the code does not implement (audit log, notifications, cost history), and 30-day backups where DigitalOcean keeps 7 (docs/11g RB-11).
- docs/10 A7 plans a 72-hour breach notice to customers; that leaves customers no time for their own 72-hour deadline (D11).
- The /security page said visit counting never records the IP address, and the docstring of analytics/site.py said the address is "never stored". The visit records hold none, but the beacon's rate limit keeps an unsalted hash of it, which can be reversed for IPv4. Both are corrected in this PR, and the privacy notice says so.
- ADR-015 and privacy/deletion.py call the audit log a legal record. No law we read requires keeping it for a set period; the pages say it is kept for security and accountability.
- The round-0 draft said old rate-limit counters "are deleted" after 10 minutes. The clean-up runs on about 1 in 100 requests (`_CLEANUP_SHARE`), so counters can stay while traffic stops. The pages now say so (R7).
- The brief asked that the GitHub Pages workflow not publish the drafts. That workflow (`.github/workflows/pages.yml`) publishes only the app's demo, never `apps/site`; the site is published by App Platform from `apps/site/Dockerfile`, where both switches default to off.

## Still to be verified by a Nigerian lawyer

Every NDPA 2023 section and GAID 2025 article cited above was read in the official NDPC copies (sources.md). These points are not settled by those texts:

1. D13: the age at which a person stops being a "child" (NDPA s.65 points to the Child's Right Act 2003, which we did not read).
2. D7: whether GAID Schedule 7 para 1(1)(c), the sector list, makes us a data controller of major importance before the 200-person threshold.
3. D12: whether the NDPC has approved contractual clauses or an adequacy list covering the UK or the US (GAID Art 45(2) and Schedule 5 describe how the NDPC evaluates countries; we found no list).
4. C8: whether GAID Art 19(8) treats the cookieless visit count or the stored theme choice as a tracking tool that needs consent.
