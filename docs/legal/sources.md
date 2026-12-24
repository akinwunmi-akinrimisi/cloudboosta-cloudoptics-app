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
| NDPC General Application and Implementation Directive 2025 (NDPC/NDP ACT-GAID/01/2025, issued 20 Mar 2025) | https://ndpc.gov.ng/wp-content/uploads/2025/07/NDP-ACT-GAID-2025-MARCH-20TH.pdf | Art 8(2) "operating in Nigeria", Art 19 cookies and tracking tools, Art 27(3) notice contents, Art 34(2)(a)-(t) DPA contents, Art 38 erasure, Art 45(2) and Schedule 5 transfers, Art 47(2) courts, Schedule 7 registration |
| NDPC resources page (where both PDFs are linked) | https://ndpc.gov.ng/resources/ | finding the official copies |

### How the Nigerian texts were read

The web reader could not extract text from either PDF. On 24 Dec 2026 both files were downloaded from the NDPC addresses above and converted to text with `pdftotext` 4.00 (Xpdf). No unofficial copy was used. The files were:

| File | Bytes | SHA-256 |
|---|---|---|
| Nigeria_Data_Protection_Act_2023.pdf | 658,393 | `5bfb22cf7b344e92ecca9b80decf73db694a0d1000c4f42188f46e047d8df075` |
| NDP-ACT-GAID-2025-MARCH-20TH.pdf | 1,830,615 | `e4359e90c9a11cd772f9605c797d6f36af000c58a27bfba251fa37a89824cc5a` |

Each citation the pages or decisions use, as read in those files:

| Citation | What the text says (our summary) | Used in |
|---|---|---|
| NDPA s.24(1)(d) | personal data kept no longer than necessary | R1 |
| NDPA s.25(1)(a), (1)(b)(i), (1)(b)(v) | lawful bases: consent; contract; legitimate interests | privacy notice, C2 |
| NDPA s.27(1)(a)-(d) | before collecting, tell the person who we are and how to reach us, the lawful basis and purposes, the recipients, their rights | privacy notice, D1, D4, D15 |
| NDPA s.29(1)(a)-(e), s.29(2) | a processor (or one engaging another) must comply, assist, secure the data, give information, and tell the controller when it engages a new processor; by written agreement | DPA, D8, D16 |
| NDPA s.31(1), (2), (5), (6) | a parent's or guardian's consent is needed **to rely on consent** for a child; age checks; regulations for services children of 13 and over ask for; nothing overrides the Child's Right Act | D13 |
| NDPA s.32(1) | a data controller of major importance designates a DPO | D5 |
| NDPA s.34(1)(d) | the right to erasure | R1, R5 |
| NDPA s.39(1) | security measures | DPA |
| NDPA s.40(1)-(3) | a processor tells the controller of a breach; the controller tells the Commission within 72 hours and, for high risk, the people affected immediately | D11 |
| NDPA s.41(1)(a)-(b), s.41(2) | transfers need adequate protection (law, binding corporate rules, contractual clauses, code or certification) or a s.43 condition; record the basis and the adequacy | D12, DPA |
| NDPA s.42 | what makes protection adequate | D12 |
| NDPA s.43(1)(a)-(c) | transfers without adequacy: consent, contract with the data subject, their sole benefit | D12 |
| NDPA s.44(1) | a data controller or processor of major importance registers within six months of becoming one | D7 |
| NDPA s.46(1) | complaints to the Commission | privacy notice |
| NDPA s.65 | "child" takes its meaning from the Child's Right Act No. 26, 2003; "data controller or data processor of major importance" | D7, D13 |
| GAID Art 8(2) | "operating in Nigeria" includes targeting a data subject in Nigeria, without being based there | D7 |
| GAID Art 19(2), (5), (6), (8) | cookies need consent except necessary ones; tracking tools that work like cookies follow the same rules | C8 |
| GAID Art 27(3)(a), (i), (j) | the notice names the controller, a contact for prompt internal remediation, and the right to complain to the NDPC | D1, D4 |
| GAID Art 34(1), 34(2)(a)-(t) | a processor relies on a DPA (s.29(2)); its contents, including parties (b), addresses (c), tenure (o), indemnity (q), insurance (r), force majeure (s) | DPA, D1-D3, D19-D21 |
| GAID Art 38(1) | when a person can have their data erased | R1 |
| GAID Art 45(1)-(2), Schedule 5 | Part VIII of the Act governs transfers; until the NDPC issues an instrument, Schedule 5 guides adequacy and the other grounds | D12 |
| GAID Art 47(2) | a data subject may seek redress at the closest Federal or State High Court | D9 |
| GAID Schedule 7 para 1(1)(a), (c) | designated as of major importance: more than 200 data subjects in six months, or listed sectors (including communication and e-commerce) | D7 |

Not settled by these texts, and marked **to be verified by a Nigerian lawyer** in decisions-for-pm.md: the age in the Child's Right Act 2003 (not read), whether the Schedule 7 sector list applies to us, whether any NDPC-approved clauses or adequacy list cover the UK or the US, and how Art 19(8) treats cookieless counting. The round-0 draft cited "GAID Art 27(h)", "Art 34(b)" and "Art 34(c)"; the correct references are Art 27(3)(i)-(j), Art 34(2)(b) and Art 34(2)(c), and they are fixed.

## Accessibility and the build

| Text | URL | Used for |
|---|---|---|
| WCAG 2.2 (W3C Recommendation, 12 Dec 2024) | https://www.w3.org/TR/WCAG22/ | 1.3.1, 1.3.2, 1.4.3, 1.4.10, 2.4.1, 2.4.2, 2.4.4, 2.4.6, 2.4.11 read; the fetched copy stopped before 3.1.1, 3.2.3, 3.2.6 and 4.1.2, which are applied from the same Recommendation |
| Astro: environment variables | https://docs.astro.build/en/guides/environment-variables/ | build-time variables; `process.env` in the config |
| Astro: integration API (`injectRoute`) | https://docs.astro.build/en/reference/integrations-reference/ | adding the pages only when the switch is on |
| DigitalOcean App Platform: environment variables (last verified 6 Nov 2026) | https://docs.digitalocean.com/products/app-platform/how-to/use-environment-variables/ | BUILD_TIME values reach a Dockerfile build as build arguments, declared with `ARG` |
| Docker: build context and `.dockerignore` (read 24 Dec 2026; no date on the page) | https://docs.docker.com/build/concepts/context/ | the client reads `.dockerignore` from the root of the context; a `<Dockerfile>.dockerignore` next to the Dockerfile takes precedence; `**` and `!` patterns. Our builds use the repository root, so the ignore file is at the root |
| Vite: shared options, `define` (read 24 Dec 2026) | https://vite.dev/config/shared-options.html#define | "defined as globals during dev and statically replaced during build"; the value must be JSON-serialisable. The integration passes the resolved switches to src/config.ts this way (declared there with `declare const`) |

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
