# ADR-035: Data-location map and region planner on AWS (PRD v2 stage 6a, LOC)

**Status:** Proposed 25 Dec 2026. Built and switched off (`data_location`, LOC AC1): it is turned on only if design partners confirm the need (design-partner question 5; founder, 24 Dec 2026). AWS only; naira-priced local clouds join in 7c and other providers in Phase 7.

## Context

PRD v2 stage 6a: "Data-location map against CBN and Kenya rules (LOC)" and "Region planner on AWS: Cape Town, Lagos Local Zone, Europe (naira-priced local clouds join in 7c)". LOC: "As a CTO in a regulated business, I want to see where my data lives and how that compares with local rules." AC1 "Only built if design partners confirm the need (question 5)." AC2 "Lists storage and databases by region and country, flags those outside Nigeria or Kenya." AC3 "Labelled as information, not legal advice; links to the rule texts once we've read them." The PRD's risk table says the CBN payment-data rule is unverified.

Principles that apply: say "couldn't tell" or "couldn't price", never guess or show 0 (PRD principle 4); money is `Decimal`, rounded once, half to even, on the server, in the reader's currency (PRD v2 CUR, ADR-010 and #195); nothing calls a customer's AWS account for this (the bill already holds what is needed); prices come from the shared Price List cache fetched from our own account (ADR-024 §3.2, FQ9 = a, X3), never a new price fetcher.

## Decision

### 1. Off by default (LOC AC1)

`Settings.data_location` (env `CLOUDOPTICS_DATA_LOCATION`) defaults to `False`, and `infra/digitalocean/app.yaml` does not set it (`test_location.py::test_loc_ac1_off_by_default_and_no_deployment_turns_it_on`). While off:

- `GET /v1/tenants/{t}/location/data-map` and `/planner` answer exactly like a route that does not exist (404 "Not Found" problem+json; only `instance` differs), after the membership check, so a non-member learns nothing either way. A router-level dependency does this: FastAPI runs router `dependencies` "for each request made to them ... The router dependencies are executed first" (FastAPI, Bigger Applications).
- `TenantOut.dataLocation` is `false`; the web shows no "Data location" link and `/location` sends the browser to the Overview without asking the API.
- The `location.prices` job does nothing.

The static demo shows the page (as it shows other off-by-default features, `deployAdvice` and `guardrailCheck`).

### 2. Where a Region or Local Zone is (`location/places.py`)

- **Regions:** code, name and Geography of the 34 Regions in the table "AWS Regions" ("The geography for a Region is the specific physical location of its infrastructure").
- **Local Zones:** a bill names a Local Zone by its network border group (ingestion maps the zone `af-south-1-los-1a` to `af-south-1-los-1`, `ingestion/focus.py`). The 43 network border groups (45 zones) of "List of Local Zones" in the Local Zones user guide, with their Geography; a US zone's country is the part after the last comma.
- **Lagos:** zone name `af-south-1-los-1a`, zone ID `afs1-los1-az1`, network border group `af-south-1-los-1`, parent Region `af-south-1`, Geography Nigeria (user guide, 25 Dec 2026).
- **Couldn't tell:** no Region on the line, `global`, a GovCloud or China Region, or a zone added later: no country, never a guess. Zones AWS lists only as announced (Nairobi `af-south-1-nbo-1a`, Johannesburg; Local Zones Locations page) are not in the user guide's list and are left out, so Kenya has no AWS location here.

### 3. The data-location map (LOC AC2, AC3; `location/datamap.py`)

- **Source:** the bill lines already ingested (`cost_daily`) over the last 30 days that have data, and the resource ids the bill names for them (`cost_resource_daily`). No AWS call. Read in the request's tenant-scoped transaction, so row-level security limits it to the workspace.
- **What counts as stored data:** S3, S3 Glacier, EFS, FSx, AWS Backup, RDS, DynamoDB, ElastiCache, Redshift, DocumentDB, Neptune, MemoryDB, OpenSearch, and EC2's EBS lines (usage type `EBS:*`). Compute and network lines are left out.
- **A row** is one service in one Region of one account, flagged inside Nigeria or Kenya, outside, or couldn't tell; outside first. Each row carries what it was read from: first and last day, the number of bill rows, up to 5 usage types, and the resources the bill names (a count, up to 20 ids; `null`, never 0, when the bill names none).
- **Information, not legal advice (AC3):** the page says "Information only, not legal advice: where your AWS bill says your data is stored, and the rule texts we have read. Ask a lawyer how the rules apply to you." A rule text is linked only after it was read from its official source; each carries its read date and one sentence of what it says. A text found but not read is listed as "Rule text not yet reviewed", with no link, date or summary (`catalog.RULES`, `routes.rules_out`).

Rule texts read on 25 Dec 2026, all from the publisher's own site:

| Rule | Source | What the page says it says |
|---|---|---|
| CBN circular PSS/DIR/PUB/CIR/001/004 (15 June 2026) | cbn.gov.ng (found through cbn.gov.ng/api/GetAllCirculars) | Paragraph 2: payments transaction data generated within Nigeria are stored and managed in Nigeria; full compliance effective January 1, 2027. |
| CBN FAQ on data localisation (updated 4 Nov 2026) | cbn.gov.ng | Question 7: backup environments, disaster recovery sites, archives and replicated databases should all be located within Nigeria. The FAQ says the circular prevails. |
| Nigeria Data Protection Act 2023 (Act No. 37), Part VIII ss. 41-43 | ndpc.gov.ng | Section 41: personal data is transferred out of Nigeria only with an adequate level of protection or under section 43, and the basis is recorded. |
| Kenya Data Protection Act 2019 (No. 24), Part VI ss. 48-50, as published | odpc.go.ke | Section 50: the Cabinet Secretary may prescribe processing that shall only be effected through a server or a data centre located in Kenya. |
| Kenya Data Protection (General) Regulations 2021 (LN 263), reg. 26 | odpc.go.ke | Regulation 26: processing for the listed strategic interests of the state (civil registration, elections, public finances, protected computer systems, basic education, primary and secondary health care) is done through a server and data centre in Kenya, or keeps at least one serving copy there. |

Not reviewed: the NDPA General Application and Implementation Directive 2025 (found on ndpc.gov.ng, not read), and any amendment to the Kenya Act after 2019.

### 4. The region planner (stage 6a; `location/planner.py`)

**Locations.** Africa (Cape Town) `af-south-1`, the Region nearest Nigeria and Kenya; the Lagos Local Zone `af-south-1-los-1`, the only AWS location in Nigeria; and Europe (Ireland) `eu-west-1`. Ireland is the Europe Region because, of the three compared (Ireland, London, Frankfurt), it lists the lowest S3 Standard prices (first tier 0.023 against 0.024 and 0.0245 USD per GB-month; Tier 1 requests 0.0000050 against 0.0000053 and 0.0000054 USD; Cape Town 0.0274 and 0.0000060; S3 offer files of 14 Dec 2026), needs no opt-in, and its Price List region indexes list every service checked, MemoryDB included. This follows SUS01-BP01 (shortlist Regions by compliance, features, cost and latency) and COST07-BP02 ("Starting with the highest costs by service and usage type, calculate the costs in other Regions").

**Method.** The bill's Usage lines over the last 30 days with data, grouped by account, service, Region and usage type; the 50 with the highest list cost are compared, the rest and the lines with no Region are counted and shown as "not compared". For each line and location:

- "now" is the line's own list cost (CUR 2.0 public on-demand cost, `list_cost_usd`). A line where any day lacks it (older exports) is "couldn't price", never 0. `sum()` skips nulls ("Computes the sum of the non-null input values", PostgreSQL 16 §9.21), so the query also counts rows with a list cost and a quantity and the planner drops a partial sum.
- "there" is the location's list price for the same usage type and quantity, from the shared Price List cache (`price_source.load_rate_card`), through every tier from zero (`RateCard.tiered`), so a free first tier is never the rate. At the line's own location, "there" is "now".
- A service a location does not offer is "not offered". A service the Lagos zone does not offer but its parent Region does runs in Africa (Cape Town) and is priced there ("Access Regional services", Local Zones features page). Availability comes from the Price List region indexes (25 Dec 2026) for the Regions and from the Local Zones features page for Lagos (EC2 T3, C5, R5, G4dn and M5; EBS gp2; ALB; ECS; EKS; VPC; and data transfer, which the Price List prices for the zone). A service code not in the sources read is "couldn't check".
- **Several products, one usage type.** EC2 lists one usage type (`BoxUsage:t3.medium`) for Linux, Windows, RHEL, SUSE, Ubuntu Pro and SQL Web. The products in the line's own Region whose single rate is the line's billed list rate are the ones it can be; each is found at the location by the attributes that tell products apart in either place (operating system, licence model, pre-installed software, operation). If every one the location lists costs the same there, that is the estimate; otherwise "AWS lists several prices for this and your bill doesn't say which". A product the location doesn't list is left out (it can't run there); none listed is "AWS lists no price for this here". Real case (fixture `price_list_location_6a.json`): Lagos lists Linux, Windows' infrastructure-only `:box` products and bring-your-own-licence Windows at 0.0624 USD an hour; Cape Town lists the first three at 0.0542 and no BYOL product, so a Linux line in Lagos is 0.0542 an hour in Cape Town.
- **Prices not cached.** The route makes no AWS call. A price the cache can't answer is "Price not fetched yet; we've asked for it", and the route queues `location.prices` (queue `costmap`, one queued job at a time, at most 100 refs a run, 15-minute deadline). The job fetches them with `price_source.refresh_prices` (our own account, paced under the Price List limits) and records the refs AWS lists no product for (`aws_price_miss`), exactly as `pricing.missing_refs` does; a miss is asked for again after 7 days. When the line's own Region rows are needed to tell products apart, those are asked for too.
- **Money.** `Decimal` throughout; each figure (now, there, difference, couldn't price, per line) is converted once at today's rate in the reader's currency and rounded once, half to even (`fx.shown.Shower.latest`, CUR AC7). The web lays out the decimal strings and never converts, adds or rounds.
- **No latency figure.** AWS publishes none for these routes, so none is shown.
- **List prices only.** Both sides are list prices before discounts, credits and commitments, as the price check (ADR-024 A1); the page says so.

### 5. Web

`/location` is its own lazy area (`vite.config.ts` `LAZY_AREAS.location`): 2.8 KB gzipped; the app's JS went from 281.9 KB to 284.9 KB (first load 177.0 to 177.3 KB), under the 300 KB budget. Tables have captions and `th scope` headers (WCAG 2.2 SC 1.3.1) and sit in a box that scrolls sideways itself, as WCAG 2.2 SC 1.4.10 allows for "data tables (not individual cells)"; the location summaries are cards that stack at 320 px. The demo answers both routes with data shaped exactly as the API's captures (`__fixtures__/location.*.json`, written by the API tests) and with the API's own words and rule texts (`api/location.test.ts`).

## Consequences

- No migration, no new table, no new AWS permission, no call to a customer account.
- The shared price cache grows with Cape Town, Lagos and Ireland rows for the usage types customers have, fetched only while the feature is on.
- A customer's data map is only as good as the bill: storage that never bills (free tier) does not show; a line without a Region is "couldn't tell".

## Alternatives considered

- **A new price fetcher, the Pricing Calculator or third-party price tables:** rejected (X3: one price source).
- **The data map from the inventory scan (`resource`):** it holds Regions too, but only for accounts scanned with the inventory role; every connected account has a bill. Can be added later as a second source.
- **London or Frankfurt for Europe:** higher S3 list prices in the comparison above; they can be added as extra locations without a schema change.
- **Latency from third-party measurements:** rejected; no official source.

## Where the docs, the PRD and the code disagree (25 Dec 2026)

1. **PRD risk row "CBN payment-data rule unverified":** now read. The CBN circular of 15 June 2026 requires Nigerian payments transaction data to be stored and managed in Nigeria, full compliance from **1 January 2027**, seven days from today, while LOC stays off until design partners confirm the need. Founder decision.
2. **CBN FAQ vs what AWS offers in Nigeria:** FAQ Q7 wants backups, disaster recovery sites and replicas in Nigeria, and Q19 says a primary database in Lagos cannot use a backup in the same city. AWS's only Nigerian location is the Lagos Local Zone, which offers neither S3 nor RDS (features page). Information for the founder, not advice.
3. **Kenya:** no AWS location is available in Kenya. The Locations page lists Nairobi (`af-south-1-nbo-1a`) as announced; the Local Zones user guide does not list it.
4. **AWS pages differ:** the Local Zones Locations page lists announced zones (Nairobi, Johannesburg); the user guide's list does not. The code follows the user guide.
5. **Code: `REGION_PREFIXES` lacked `LOS1`.** Every product in the Lagos EC2 offer file (version 20261224172308) has a `LOS1-` usage type; without the prefix a Lagos line never matched a price. Added, with a test.
6. **The price check assumes one product per usage type and filter;** EC2 lists Linux and Windows `:box` products at one rate. The planner's rule (§4) handles it without changing the price check.
7. **The Regional Product Services page** is not machine-readable; the Price List region indexes were read instead. They don't list MemoryDB for Cape Town, and CloudFront is global.
8. **Kenya Law's consolidated Act** (as amended) was not reachable (an automated-request wall); the Act was read as published in 2019 from odpc.go.ke. Founder action: confirm the current consolidated text.
9. **The rule summaries are ours.** AC3 asks to link texts once read; the one-line summaries should be checked by counsel before the page is turned on for customers.

## Sources (read 25 Dec 2026 unless stated)

- AWS Regions: https://docs.aws.amazon.com/global-infrastructure/latest/regions/aws-regions.html
- List of Local Zones: https://docs.aws.amazon.com/local-zones/latest/ug/available-local-zones.html
- Local Zones features: https://aws.amazon.com/about-aws/global-infrastructure/localzones/features/
- Local Zones locations: https://aws.amazon.com/about-aws/global-infrastructure/localzones/locations/
- Regional product services: https://aws.amazon.com/about-aws/global-infrastructure/regional-product-services/
- Price List bulk files and region indexes: https://pricing.us-east-1.amazonaws.com/offers/v1.0/aws/AmazonEC2/current/region_index.json (and each service's), EC2 `af-south-1-los-1` version 20261224172308, EC2 `af-south-1` current (24 Dec 2026), S3 `af-south-1`, `eu-west-1`, `eu-west-2`, `eu-central-1` (version 20261214230727)
- Price List Query API: https://docs.aws.amazon.com/awsaccountbilling/latest/aboutv2/using-price-list-query-api.html; GetProducts: https://docs.aws.amazon.com/aws-cost-management/latest/APIReference/API_pricing_GetProducts.html; Filter: https://docs.aws.amazon.com/aws-cost-management/latest/APIReference/API_pricing_Filter.html
- Well-Architected COST07-BP02: https://docs.aws.amazon.com/wellarchitected/latest/cost-optimization-pillar/cost_pricing_model_region_cost.html
- Well-Architected SUS01-BP01: https://docs.aws.amazon.com/wellarchitected/latest/sustainability-pillar/sus_sus_region_a2.html
- CBN circular PSS/DIR/PUB/CIR/001/004 and FAQ (updated 4 Nov 2026): https://www.cbn.gov.ng/Out/2026/CCD/ (links in `location/catalog.py`)
- Nigeria Data Protection Act 2023: https://ndpc.gov.ng/wp-content/uploads/2024/03/Nigeria_Data_Protection_Act_2023.pdf
- Kenya Data Protection Act 2019: https://www.odpc.go.ke/wp-content/uploads/2024/02/TheDataProtectionAct__No24of2019.pdf
- Kenya Data Protection (General) Regulations 2021: https://www.odpc.go.ke/wp-content/uploads/2024/03/THE-DATA-PROTECTION-GENERAL-REGULATIONS-2021-1.pdf
- PostgreSQL 16, row and array comparisons (`= ANY (array)`): https://www.postgresql.org/docs/16/functions-comparisons.html; aggregate functions (`count`, `sum` of non-null values): https://www.postgresql.org/docs/16/functions-aggregate.html
- SQLAlchemy 2.0 `text()` ("Bind parameters are specified by name, using the format `:name`"): https://docs.sqlalchemy.org/en/20/core/sqlelement.html
- FastAPI, router dependencies: https://fastapi.tiangolo.com/tutorial/bigger-applications/
- TanStack Router `Navigate` ("navigation will happen inside of a useEffect hook when successfully rendered"): https://tanstack.com/router/latest/docs/framework/react/api/router/navigateComponent
- WCAG 2.2, SC 1.3.1 and 1.4.10: https://www.w3.org/TR/WCAG22/
