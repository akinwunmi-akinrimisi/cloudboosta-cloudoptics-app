# Legal pages: sources

The official texts behind the privacy notice, terms, DPA and sub-processor list (ADR-025, stage 3a of docs/15_prd_v2.md). Every page was read on **24 Dec 2026**. "Couldn't read" means we tried and the page did not load for us; it does not mean the page is wrong or missing.

## UK law (legislation.gov.uk, revised text)

The UK GDPR as amended by the Data (Use and Access) Act 2025 (DUAA). The regulator is now "the Commission" (the Information Commission) in the revised text.

| Text | URL | Used for |
|---|---|---|
| UK GDPR Art 5 (principles) | https://www.legislation.gov.uk/eur/2016/679/article/5 | storage limitation, data minimisation (retention table) |
| UK GDPR Art 6 (lawful bases) | https://www.legislation.gov.uk/eur/2016/679/article/6 | lawful bases in the privacy notice; Art 6(1)(ea) recognised legitimate interests, in force 19 Jun 2025 and 5 Feb 2026, not used |
| UK GDPR Art 8 (children) | https://www.legislation.gov.uk/eur/2016/679/article/8 | age 13 for consent-based online services (D13); paras 2A-2B added 29 Apr 2026 |
| UK GDPR Art 12 (transparent information) | https://www.legislation.gov.uk/eur/2016/679/article/12 | plain language; Art 12(3) now points to Art 12A for time limits |
| UK GDPR Art 12A | https://www.legislation.gov.uk/eur/2016/679/article/12A | **Couldn't read** (404). The notice keeps the one-month reply period; a lawyer should confirm it against Art 12A |
| UK GDPR Art 13 and 14 (information to give) | https://www.legislation.gov.uk/eur/2016/679/article/13 and /article/14 | the privacy notice's contents, including (2)(ca)/(da): the right to complain to us first |
| UK GDPR Art 17 (erasure) | https://www.legislation.gov.uk/eur/2016/679/article/17 | rights, retention |
| UK GDPR Art 21 (objection) | https://www.legislation.gov.uk/eur/2016/679/article/21 | the right to object to legitimate-interests processing |
| UK GDPR Art 28 (processors) | https://www.legislation.gov.uk/eur/2016/679/article/28 | the DPA's duties (3)(a)-(h), sub-processors (2) and (4) |
| UK GDPR Art 30 (records) | https://www.legislation.gov.uk/eur/2016/679/article/30 | the DPA's "details of processing" table |
| UK GDPR Art 32 (security) | https://www.legislation.gov.uk/eur/2016/679/article/32 | the DPA's security schedule |
| UK GDPR Art 33 (breach notice) | https://www.legislation.gov.uk/eur/2016/679/article/33 | 72 hours to the Commission; processor tells controller without undue delay (D11) |
| UK GDPR Art 37 (DPO) | https://www.legislation.gov.uk/eur/2016/679/article/37 | no statutory DPO needed (D5) |
| UK GDPR Chapter V (Arts 44A-49, transfers) | https://www.legislation.gov.uk/eur/2016/679/chapter/V | transfers: regulations (Art 45A), the data protection test (Art 45B), safeguards incl. standard clauses issued by the Commission (Art 46(2)(d)), derogations (Art 49) |
| DPA 2018 s.164A (complaints to controllers) | https://www.legislation.gov.uk/ukpga/2018/12/section/164A | complain to us first: an easy channel, acknowledge within 30 days, tell the outcome (in force 19 Jun 2026) |
| PECR reg 6 | https://www.legislation.gov.uk/uksi/2003/2426/regulation/6 | storage and access on the visitor's device |
| PECR Schedule A1 | https://www.legislation.gov.uk/uksi/2003/2426/schedule/A1 | exemptions: strictly necessary (para 4), statistical purposes (para 5), appearance preferences (para 6); in force 5 Feb 2026 (C8) |

## UK regulator (ico.org.uk)

| Text | URL | Result |
|---|---|---|
| Right to be informed | https://ico.org.uk/for-organisations/uk-gdpr-guidance-and-resources/individual-rights/individual-rights/right-to-be-informed/ | **Couldn't read**: the site answered 403 with a bot check, by WebFetch and by curl, and the archived copy was blocked. The notice follows Art 13 and 14 directly |
| Contracts and liabilities between controllers and processors | https://ico.org.uk/for-organisations/uk-gdpr-guidance-and-resources/accountability-and-governance/contracts-and-liabilities-between-controllers-and-processors-multi/ | **Couldn't read** (same). The DPA follows Art 28(3) directly |
| International data transfer agreement and guidance | https://ico.org.uk/for-organisations/uk-gdpr-guidance-and-resources/international-transfers/international-data-transfer-agreement-and-guidance | **Couldn't read** (same; the Welsh-language address gave 404). A web search summary says the IDTA and the UK Addendum to the EU standard contractual clauses (version B1.0) were laid under DPA 2018 s.119A and in force from 21 Mar 2022 |

## Nigeria

| Text | URL | Used for |
|---|---|---|
| Nigeria Data Protection Act 2023 (Act No. 37), official NDPC copy | https://ndpc.gov.ng/wp-content/uploads/2024/03/Nigeria_Data_Protection_Act_2023.pdf | s.24 principles, s.25 lawful bases, s.27 privacy notice, s.29 processors, s.31 children, s.32 DPO, s.34 rights, s.39 security, s.40 breaches, s.41-43 transfers, s.44 registration, s.46 complaints, s.65 definitions |
| NDPC General Application and Implementation Directive 2025 (NDPC/NDP ACT-GAID/01/2025, issued 20 Mar 2025) | https://ndpc.gov.ng/wp-content/uploads/2025/07/NDP-ACT-GAID-2025-MARCH-20TH.pdf | Art 8(2) "operating in Nigeria", Art 19 cookies, Art 27 notice, Art 33 breach contents, Art 34(2)(a)-(t) DPA contents, Art 38 erasure, Art 45 and Schedule 5 transfers, Art 47(2) courts, Schedule 7 registration tiers |
| NDPC resources page (where both PDFs are linked) | https://ndpc.gov.ng/resources/ | finding the official copies |

## Accessibility and the build

| Text | URL | Used for |
|---|---|---|
| WCAG 2.2 (W3C Recommendation, 12 Dec 2024) | https://www.w3.org/TR/WCAG22/ | 1.3.1, 1.3.2, 1.4.3, 1.4.10, 2.4.1, 2.4.2, 2.4.4, 2.4.6, 2.4.11 read; the fetched copy stopped before 3.1.1, 3.2.3, 3.2.6 and 4.1.2, which are applied from the same Recommendation |
| Astro: environment variables | https://docs.astro.build/en/guides/environment-variables/ | build-time variables; `process.env` in the config |
| Astro: integration API (`injectRoute`) | https://docs.astro.build/en/reference/integrations-reference/ | adding the pages only when the switch is on |
| DigitalOcean App Platform: environment variables (last verified 6 Nov 2026) | https://docs.digitalocean.com/products/app-platform/how-to/use-environment-variables/ | BUILD_TIME values reach a Dockerfile build as build arguments, declared with `ARG` |

## Vendors

| Vendor | Text | URL | What it says (summary) |
|---|---|---|---|
| DigitalOcean | Data Processing Agreement (updated 14 Oct 2026) | https://www.digitalocean.com/legal/data-processing-agreement | processor; EU-US DPF and UK Extension, fallback EU SCCs and UK Addendum; breach notice without undue delay; 30 days' notice of new sub-processors; deletion within 30 days of deactivation; data in the customer's chosen region "when available" |
| DigitalOcean | Sub-processors (10 Jun 2026) | https://www.digitalocean.com/trust/subprocessors | AWS (backups, infrastructure, US), Cloudflare (platform security, US), Traversal (support, US) |
| DigitalOcean | App Platform availability | https://docs.digitalocean.com/products/app-platform/details/availability/ | static sites in LON are served through the Cloudflare CDN |
| DigitalOcean | PostgreSQL restore from backups | https://docs.digitalocean.com/products/databases/postgresql/how-to/restore-from-backups/ | daily backups kept 7 days, point-in-time restore; backup location not stated |
| WorkOS | Data Processing Addendum (updated 16 Dec 2026) | https://workos.com/legal/dpa | processor; EU SCCs Modules 2/3 with the UK Addendum (Exhibit B); breach notice without undue delay; 14-day objection window; deletion within 30 days after a 30-day export window |
| WorkOS | Sub-processors | https://trust.workos.com/subprocessors | mostly US companies; no data-location commitment |
| WorkOS | AuthKit React SDK | https://workos.com/docs/sdks/authkit-react | documents the `devMode` option that apps/web uses; the code's own comment (AuthGate.tsx) says the refresh token is in local storage until there is a custom auth domain |
| Postmark | Data Processing Agreement (new version effective 17 Nov 2025; existing customers' version 3 May 2022) | https://postmarkapp.com/dpa | EU-US DPF with UK Extension; SCCs Module 2 with UK Addendum; Irish law; breach notice without undue delay; 7-day objection window |
| Postmark | EU privacy and sub-processors | https://postmarkapp.com/eu-privacy | hosted at Deft (near Chicago) and AWS, no EU servers planned; content and metadata kept 45 days; suppression list kept indefinitely |
| Anthropic | Commercial Terms (17 Jun 2025) | https://www.anthropic.com/legal/commercial-terms | no training on customer content; the DPA is incorporated |
| Anthropic | Data Processing Addendum (24 Feb 2025) | https://www.anthropic.com/legal/data-processing-addendum | processor; SCCs Modules 2/3 with UK Addendum B1.0; breach notice within 48 hours; 15-day objection window; deletion within 30 days |
| Anthropic | How long do you store my organization's data? (1 Jul 2026) | https://privacy.claude.com/en/articles/7996866-how-long-do-you-store-my-organization-s-data | API inputs and outputs deleted within 30 days; flagged content up to 2 years; safety scores up to 7 years |
| Anthropic | Where are your servers located? (15 Jun 2026) | https://privacy.claude.com/en/articles/7996890-where-are-your-servers-located-do-you-host-your-models-on-eu-servers | data stored in the US; requests may be processed in the US, Europe, Asia or Australia |
| Anthropic | API and data retention | https://platform.claude.com/docs/en/manage-claude/api-and-data-retention | content not retained by default, except for listed models (see Contradictions) |
| Anthropic | Sub-processors | https://www.anthropic.com/legal/subprocessors | **Couldn't read** (404); Anthropic now publishes the list through its Trust Center |
| AWS | Service Terms (4 Dec 2026), section 1.14 | https://aws.amazon.com/service-terms/ | the AWS DPA, EU SCCs and the AWS UK GDPR Addendum apply automatically |
| AWS | Sub-processors (14 Dec 2026) | https://aws.amazon.com/compliance/sub-processors/ | 30 days' notice of new sub-processors |

## Contradictions found

1. **Anthropic retention.** Its privacy center says API inputs and outputs are deleted within 30 days. Its platform docs say content is not retained by default, except for listed models (for example 30 days for Claude Opus 5.6). The server-side fallback the code enables may route a refused request to another model. The pages state the longer, 30-day period. Confirm before the wording is switched on (owner action O11).
2. **Names sent to Anthropic.** PRD ARC AC9 says names are sent when an admin opts in. The code never sends them (costmap/report/narrative.py). The pages follow the code.
3. **Sub-processor list.** docs/14 §8.7 names PostHog, Sentry and Grafana Cloud; the code uses none of them.
4. **Retention.** docs/09 §2.4 plans periods (audit log, notifications, cost history, 30-day backups) that the code does not implement; DigitalOcean keeps backups 7 days.
5. **Breach notice.** docs/10 A7 plans 72 hours to customers, the same as the customers' own deadline to the regulator (D11).
6. **Regulator's name.** UK law now says "the Information Commission"; the site and docs still say "the ICO". The privacy notice uses the new name and mentions the old one.
7. **DigitalOcean data location.** The DPA says data stays in the chosen region only "when available", and backup location is not stated. The pages say so.
8. **Postmark DPA version.** Two versions exist; which one our account accepted couldn't be checked.
