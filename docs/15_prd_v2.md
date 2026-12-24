# 15 — Product Requirements Document v2

Status: **approved by the founder, 15 Dec 2026; amended 17 Dec 2026 (deployment-model and architecture-change recommendations, in full, for the client pilot: ARC); stage 3d and ARC aligned on 20 Dec 2026 with the S5b implementation plan (pilot timing, Cloudboosta review gate, report wording), whose changes to ADR-024 are proposed in ADR-024 "Amendments (proposed, 20 Dec 2026)"; amended 24 Dec 2026: **AWS is the only cloud until the AWS pilot works**, and Google Cloud, Azure and DigitalOcean work moves to Phase 7 (after the pilot); every other stage is built now, each behind a setting that stays off until its exit gate or owner step (§11).** Replaces the scope sections (§2) of [06_mvp_prd.md](06_mvp_prd.md); PRD v1 stories, functional and non-functional requirements stay in force unless changed here. Review copy: https://claude.ai/artifact/AmfzP2D6hvB29h1LhLHX9c

## 1. What changed from PRD v1

- Four clouds (AWS, Google Cloud, Azure, DigitalOcean), not AWS only. **Changed 24 Dec 2026:** AWS only until the AWS pilot works; the other three return in Phase 7. Their connectors stay in the code and are shown as "Incoming feature", not offered to new customers.
- Currency is each viewer's choice of USD, NGN or GBP; **USD is the default**.
- Exchange-rate truth: the rate the customer's bank actually charged, next to official and market rates.
- Beta adds a guardrail check and a sharper credits countdown.
- After the beta: the application cost map (scoped architecture idea).
- Pricing: free under about $2,500 a month of cloud spend, then flat tiers; never a percentage of spend.
- Partner (reseller) console removed; individual customers only.
- Deployment-model and architecture-change recommendations (for example servers to containers or serverless), each with a plan and analysis, in full for the client pilot (stage 3d, ARC, all of ADR-024; added 17 Dec 2026).

## 2. Goals

| Goal | Measure | Target | Checked at |
|---|---|---|---|
| Easy to connect | Sign-up to first cloud connected | Median 15 minutes or less; 60% connect | Beta |
| Trusted advice | Actions taken on recommendations; "wrong or unsafe" dismissals | 35% or more actioned; 15% or fewer flagged wrong | Beta |
| Real savings | Savings identified and verified | 15% of spend found; 8 to 10% verified within 60 days | Beta |
| Accurate data | Totals versus each cloud's invoice (AWS until Phase 7) | Within 1% | Every release |
| Founders read it | Weekly review opened by a founder or finance person | 50% of workspaces weekly | Beta |
| People pay | Design partners converting to paid | 50% or more | Launch |
| Growth | Paying workspaces; monthly churn | 50 or more; under 3% a month | 6 months after launch |

## 3. Who it's for

| Person | Role in product | What they need first |
|---|---|---|
| Founder or CEO | Admin | Total, trend, guardrails, credits cliff, weekly review |
| CTO or engineering lead | Admin | Connect clouds, recommendations, application cost map |
| DevOps or platform engineer | Member | Recommendations with exact steps, spike alerts |
| Finance manager | Member or Viewer | Costs in naira at the rate paid, budgets, reports |
| Cloud admin (outside the team) | No account; one-time link | Connect one cloud from a link |
| Cloudoptics staff | Platform admin | Exchange rates, support, audit |

Customer: a startup of 5 to 100 people spending about $500 to $50,000 a month on AWS (Google Cloud, Azure or DigitalOcean from Phase 7), starting in Nigeria.

## 4. Principles

1. Read-only by default. 2. Plain language. 3. Every number traceable. 4. Honest about what we can't see. 5. No commands for the customer. 6. One workspace per company, sealed at the database. 7. Built from official docs, with dated sources in the ADR. 8. No third-party trackers.

## 5. Phases and stages

A phase is a release goal; a stage is a shippable slice with its own exit gate.

### Phase 0: Foundation (Done)

A secure multi-tenant base we can build on.

#### 0a · Tenancy, sign-in, roles — Done

- WorkOS sign-in, workspaces, Admin/Member/Viewer roles
- Row-level security forced on every tenant table
- Audit log

**Exit gate:** Tenant isolation tests pass in CI.

#### 0b · Platform and delivery — Done

- DigitalOcean App Platform: API, worker, migrate job, site, app, demo
- Signed images, staging deploys from CI
- First security audit: 17 findings, all fixed

**Exit gate:** Staging healthy; deploy is one merge.

### Phase 1: MVP core on AWS (Done)

A startup sees trustworthy AWS costs and safe savings.

#### 1a · See it — Done

- CloudFormation one-button connect
- Cost and usage files turned into the FOCUS format
- Cost overview, trends, forecast, CSV export
- Exchange rates set by staff, with history

**Exit gate:** Totals within 1% of the AWS invoice.

#### 1b · Cut it safely — Done

- Savings rules R1 to R8, R6b, R10 with risk scores
- Assign, track and verify savings
- Budgets, anomalies, credits runway, weekly digest, monthly report

**Exit gate:** All PRD v1 Increment 2 stories accepted.

### Phase 2: Four clouds, no commands (AWS parts done; the rest moved to Phase 7)

Any of the four clouds connects without the customer typing a command. Since 24 Dec 2026 only the AWS parts count before the pilot; the Google Cloud, Azure and DigitalOcean items still open here moved to Phase 7.

#### 2a · Provider-neutral core — Done

- Connections, labels and emails work for any cloud

**Exit gate:** No AWS-only wording left in shared screens.

#### 2b · Google Cloud, DigitalOcean, Azure connectors — Done

- Google Cloud: console clicks, one service account per connection
- DigitalOcean: sign in with DigitalOcean
- Azure: FOCUS export with ownership tag

**Exit gate:** Each connector checked against official docs, with dated sources in its ADR.

#### 2c · Frictionless connect — Done for AWS; the rest in Phase 7

- Send-to-your-cloud-admin link (#118, merged)
- Azure sign-in (#132, merged)
- Azure sign-in through the admin link (moved to 7a)
- Owner set-up: DigitalOcean and Google Cloud settings, Microsoft publisher verification (moved to 7a)

**Exit gate:** A non-technical founder connects AWS, or hands it off, in under 15 minutes on staging. The same test for the other three clouds is 7a's exit gate.

### Phase 3: Beta readiness (To do)

Safe and useful enough to put in front of 8 to 12 design partners.

#### 3a · Hardening — To do

- Second security audit, focused on the AWS connect and sign-in flows and everything built since the first audit (the Google Cloud, Azure and DigitalOcean connectors are audited again in 7a, before they are offered)
- Load test at 3 times expected volume, plus a 24-hour soak
- Operational readiness: runbooks, alerts, backups restored once
- Privacy notice, terms, data processing agreement, sub-processor list

**Exit gate:** No open high-severity findings; restore tested; legal pages live.

#### 3b · Beta features — To do

- Currency switch: USD, NGN, GBP, default USD (CUR)
- Exchange-rate truth (FXT)
- Guardrail check (GRD)
- Credits countdown, sharper (CRD)
- Founder weekly review (REV)

**Exit gate:** All ACs for CUR, FXT, GRD, CRD and REV pass.

#### 3c · Beta running — To do

- Recruit 8 to 12 startups, starting in Nigeria
- Ask the six design-partner questions
- Weekly feedback review; product analytics on activation and actions

**Exit gate:** At least 8 active partners; 60% connected within 15 minutes; answers to the six questions recorded.

#### 3d · Deployment-model and architecture-change recommendations — In progress

Added 17 Dec 2026. All of ADR-024 (stages S5b.1 to S5b.10), live for any client in the 8-week client pilot that starts in January 2027. Built alongside 3b. It sits on the application cost map stages already built (ADR-023 S1 to S4). It also builds, in their smallest form, the parts of 5b it needs (ADR-023 S5 and S6): the move-catalogue schema, the planner, report storage and the report page. The moves M1 to M12 and the report's current and optimised diagrams stay in 5b (ADR-024 proposed amendment X4).

- How each application runs today, from hourly and per-minute CloudWatch metrics and the bill ("How it runs")
- Tune what you have first: scaling settings, schedules, warm pools, Spot, Graviton, EKS extended support, Aurora storage type (M13 to M23)
- Other ways to run it: servers to containers (ECS on Fargate or Express Mode), servers to serverless (Lambda), Lambda to containers or Lambda Managed Instances, Fargate to ECS Managed Instances, ECS on EC2 to Fargate, App Runner to ECS Express Mode, static content to S3 and CloudFront, DynamoDB capacity mode (M24 to M36)
- Each with a plan and analysis: saving range (P10 to P90), effort, payback, break-even traffic, Well-Architected effects, checks before moving, rollback and migration steps with dated sources
- Two paths for every recommendation: advisory (the client's team builds it from our plan) or implementation ("Ask Cloudboosta to build this", a separate paid project)
- Cloudboosta review gate: every re-platform recommendation waits for approval by Cloudboosta's technical lead before the client sees its numbers ("Being checked by Cloudboosta", then "Reviewed by Cloudboosta")
- A report page with a print layout; Claude writes its summary and "why" paragraphs from our calculated results only, names hidden by default, with template text as the fallback (ADR-023 Q7 = A)
- "What we couldn't see" rows for deployment advice (ADR-024 §11)
- Daily drift check when traffic changes enough to change the advice
- Scaling-setting reads on the opt-in map role (template 2.3.0); the CloudWatch charge is shown before the first run

**When pilot clients see it** (from the S5b plan of 20 Dec 2026: build starts Mon 21 Dec 2026, assuming pilot week 1 starts Mon 11 Jan 2027; every date moves with that start):

| From | What the client sees |
|---|---|
| Before week 1 | Template 2.3.0 published; the opt-in dialog with the exact CloudWatch charge; first profiles (up to 365 days of hourly history read at once) |
| Mon 11 Jan (week 1) | "How it runs"; the team day rate |
| Tue 12 Jan | The two new application questions (can any copy be replaced at any moment; can users wait about a second after a quiet spell) |
| Mon 18 Jan (week 2) | "Tune what you have" with saving ranges; the report page; "What we couldn't see"; "Ask Cloudboosta to build this" |
| Tue 19 Jan | "Other ways to run it": re-platform recommendations, each shown only after Cloudboosta's review |
| Wed 20 Jan | Drift starts counting; the first "traffic has changed" notice is possible a week later (week 3) |
| Weeks 2 to 3 | First readings of judges (a2), (b) and (c); until (a2) passes, servers-to-Lambda and servers-to-Fargate moves are at most medium confidence |
| Weeks 3 to 8 | Weekly refresh and drift; effort reports from clients who build a move; judge (a) counts grow |

The plan's critical path ends Tue 19 Jan 2027, every part is merged by Thu 21 Jan, and three working days of buffer run to Tue 26 Jan. If the founder prefers everything on day 1, drift included, week 1 moves to Mon 25 Jan 2027 (open question in §10).

**Exit gate:** ADR-024 judges (a), (a2) and (d) as written: (d) passes in CI; (a2) passes on staging; (a) is reported as "not yet passed" until 20 applications are judged. With 3 to 5 pilot clients, (a) will most likely still read "not yet passed" at week 8, so the review gate stays on for the whole pilot.

### Phase 4: Paid launch (To do)

Startups pay, in naira or by card, and get value every week.

#### 4a · Plans and billing — To do

- Final prices per spend band
- Paystack (naira) and Stripe (USD, GBP)
- Plan limits, upgrade and downgrade, invoices

**Exit gate:** Paid sign-up works end to end in both payment methods.

#### 4b · Faster alerts and integrations — To do

- Early spike warning from usage metrics (ALR)
- Slack, Microsoft Teams, WhatsApp delivery (ALR)
- Jira ticket from a recommendation

**Exit gate:** A test spike reaches Slack within 30 minutes of the usage metric.

#### 4c · Depth — To do

- 8 to 10 more savings rules (S3, NAT and data transfer, Lambda, deeper RDS)
- Network charges view
- Card-limit warning (CLW)
- SAML single sign-on

**Exit gate:** New rules each tested against real or recorded bills.

#### 4d · Launch — To do

- Pen test by an outside firm
- SOC 2 readiness review
- Launch in Nigeria

**Exit gate:** At least 50% of design partners convert to paid.

### Phase 5: Application cost map (To do)

Cost per application, with proven moves scored on every Well-Architected pillar.

#### 5a · Map on AWS — Built (ADR-023 S1 to S4); exit gate measured in the pilot

- Opt-in metadata-only role
- Grouping by tags, stacks, projects, networks; customer confirms
- Four questions per application
- Cost per application, diagram with cost overlay

The DigitalOcean map moved to 7b (24 Dec 2026).

**Exit gate:** Partners confirm at least 80% of suggested groups without edits.

#### 5b · Proven moves — To do

- Fixed catalogue of architecture moves with savings, pillar scores, steps or code
- Deployment-model recommendations (ADR-024) are delivered earlier, in stage 3d, with the catalogue schema, planner and report page they need; the moves M1 to M12 and the report diagrams stay here
- "What we couldn't see" on every map

**Exit gate:** No move marked safe is reported as having caused an outage in the beta of this stage.

#### 5c · Map on Google Cloud and Azure — Moved to 7b (24 Dec 2026)

### Phase 6: Grow (To do)

Deeper value once customers trust us.

#### 6a · Location and region — To do

- Data-location map against CBN and Kenya rules (LOC)
- Region planner on AWS: Cape Town, Lagos Local Zone, Europe (naira-priced local clouds join in 7c)

**Exit gate:** Built now behind a setting that stays off; turned on only if design partners confirm the need (24 Dec 2026).

#### 6b · Action — To do

- Opt-in write role and one-click fixes
- Schedules for test environments
- Virtual tags and showback

**Exit gate:** Write role is separate, off by default, and every action is logged and reversible. It has its own security review and stays off for every customer until the outside pen test (4d) has covered it (24 Dec 2026).

#### 6c · Intelligence — To do

- Cost per customer or feature
- AI assistant that explains costs, grounded in the customer's data
- Code snapshot of the current setup

**Exit gate:** Answers cite the figures they use. The assistant sends only our calculated figures, with the same name labels and checker as the report wording (ARC AC9), and stays off until Anthropic is on the sub-processor list and in the privacy notice.

### Phase 7: Other clouds, after the AWS pilot (Not started)

Added 24 Dec 2026 (founder): AWS is the only focus until the AWS pilot works. Google Cloud, Azure and DigitalOcean come back here. The connectors built in 2b stay in the code and are shown as "Incoming feature"; no new customer can connect them before 7a passes.

**Entry gate:** the AWS pilot meets the exit gates of 3c and 3d, and the founder says go.

#### 7a · Connect the other clouds again — Not started

- Azure sign-in through the admin link (from 2c)
- Owner set-up: DigitalOcean and Google Cloud settings, Microsoft publisher verification (from 2c)
- Security review of the Google Cloud, Azure and DigitalOcean connect and sign-in flows
- Guardrail check, credits countdown and early spike warning for Google Cloud, Azure and DigitalOcean (GRD AC1, CRD AC2, ALR AC1)

**Exit gate:** A non-technical founder connects each cloud, or hands it off, in under 15 minutes on staging (the former 2c gate).

#### 7b · Map on DigitalOcean, Google Cloud and Azure — Not started

- DigitalOcean map (from 5a)
- Same map from Cloud Asset Inventory and Azure Resource Graph (from 5c)

**Exit gate:** Same gate as 5a on each cloud.

#### 7c · Local clouds — Not started

- Naira-priced local clouds in the region planner (from 6a)

**Exit gate:** Built only if design partners confirm the need.

## 6. Feature specs (new or changed in v2)

### CUR — Currency switch (stage 3b)

*As anyone in a workspace, I want to view every cost in US dollars, naira or pounds, so that I read the numbers in the currency I think in.*

- **AC1.** A switch in the app header offers USD, NGN and GBP. It is visible on every page that shows money.
- **AC2.** USD is the default for every new user, including users of existing workspaces after this ships.
- **AC3.** The choice is saved per user on the server and follows them across devices. Changing it does not affect anyone else.
- **AC4.** Every money value on screen, in charts, CSV exports and PDF reports follows the viewer's currency. Each export states its currency and rate basis in the header.
- **AC5.** Emails and alerts use each recipient's own choice.
- **AC6.** Converted values show the rate, its date and its basis (official, market or rate you paid) on hover or tap.
- **AC7.** Past costs use the rate for the cost date; forecasts and budgets use the latest rate (unchanged from PRD v1 FR-FX-03).
- **AC8.** Budgets are stored in the currency they were set in and shown converted for other viewers, with that noted.
- **AC9.** The workspace setting "display currency" is replaced by the per-user choice. Existing workspace values migrate as the "currency your bills are paid in" used by FXT.

### FXT — Exchange-rate truth (stage 3b)

*As a founder paying a dollar cloud bill from a naira account, I want to see the bill at the rate my bank actually charged, so that I know what the cloud really cost us.*

- **AC1.** Workspace admins set the currency their cloud bills are paid in (default NGN for Nigerian workspaces, else USD).
- **AC2.** For each month, an admin can enter the rate the bank or card charged, from the statement. It is stored with who entered it and when.
- **AC3.** Where a rate-paid exists, the NGN view offers three bases: rate paid, official and market. Rate paid is the default once entered.
- **AC4.** The month view shows the gap between the rate paid and the official rate in naira ("You paid ₦X more than the official rate").
- **AC5.** The existing usage-versus-currency split (PRD v1 FR-FX-05) uses the rate paid when present.
- **AC6.** The forecast shows next month at today's rate and at a stressed rate the user can set (default 15% weaker).
- **AC7.** Missing rate-paid months fall back to the staff-set market rate, marked "estimated".

### GRD — Guardrail check (stage 3b)

*As a founder, I want to know if nothing would stop a runaway bill, so that one mistake can't become a bill we can't pay.*

- **AC1.** On connect and daily, we check read-only whether the account has budgets and budget alerts: AWS Budgets (and budget actions). Google Cloud budgets, Azure budgets and DigitalOcean billing alerts follow in 7a.
- **AC2.** The permissions needed are confirmed against each provider's official docs before build and added to the read-only role only if they read settings, never data.
- **AC3.** A missing guardrail is the first item on the Overview, with a plain explanation and a step-by-step guide for that cloud.
- **AC4.** The guide states plainly what each provider's budget does and does not stop (for example, Google budgets do not cap spending).
- **AC5.** A guardrail found later clears the warning automatically.
- **AC6.** If we lack permission to check, we say "couldn't check" rather than "missing".

### CRD — Credits countdown (sharper) (stage 3b)

*As a founder on startup credits, I want to see when they run out and what the first real bill will be, so that the cliff doesn't surprise us.*

- **AC1.** Builds on the existing credits runway (PRD v1 US-2.4).
- **AC2.** Works for AWS credits where the bill shows them. Google Cloud and Azure credits (where the bill shows them) and DigitalOcean credits (where the API exposes them) follow in 7a.
- **AC3.** Shows days left, the run-out date and the first full month's bill after credits, in the viewer's currency.
- **AC4.** From 90 days out, the weekly review includes a "cut before the cliff" list: the top savings that bring the first real bill down.
- **AC5.** Alerts at 90, 30 and 7 days to workspace admins.

### REV — Founder weekly review (stage 3b)

*As a founder without a FinOps person, I want a 15-minute weekly review with five things to do, so that someone owns the bill.*

- **AC1.** Replaces the current weekly digest. Sent Monday morning, workspace time zone.
- **AC2.** One page: spend last week versus the week before, month-end forecast, guardrail status, credits status, and at most five actions.
- **AC3.** Each action has an owner (assignable), the saving, the risk and the exact steps.
- **AC4.** Each action can be marked done or "not relevant" from the email or the app; dismissed items feed recommendation ranking.
- **AC5.** Readable by someone non-technical; no item needs a term we don't explain.

### ALR — Early spike warning and channels (stage 4b)

*As an engineer, I want to hear about a cost spike within the hour, so that we stop it before the bill lands.*

- **AC1.** Reads usage metrics read-only (for example request and token counts, instance counts) for the services that spike most, starting with AI model APIs, compute and data transfer.
- **AC2.** Estimates cost per hour from the metric and current prices, marked as an estimate until the bill confirms it.
- **AC3.** Sends to email, Slack, Microsoft Teams and WhatsApp, chosen per workspace.
- **AC4.** States plainly that bills arrive late and this is an early estimate.
- **AC5.** Quiet hours and a per-day cap on messages.

### CLW — Card-limit warning (stage 4c)

*As a finance person, I want to know if the next cloud charge will go over our card's dollar limit, so that the payment doesn't fail.*

- **AC1.** An admin can enter the card's remaining dollar limit for the period and its reset date.
- **AC2.** We warn when the forecast charge is over the remaining limit, 7 days before the usual billing date.
- **AC3.** Links to each provider's local-currency payment options where they exist.

### MAP — Application cost map (stage 5a to 5c)

*As a CTO, I want to see each of our applications with what it costs and proven ways to run it cheaper, so that we cut cost without hurting reliability or security.*

- **AC1.** Opt-in second role that reads settings (metadata) only, never data in storage or databases. Billing-only stays the default.
- **AC2.** Groups resources by tags, deployment stacks, projects and network placement. The customer confirms every group. AI does not name or merge groups (founder decision F1, 16 Dec 2026, ADR-023 §10.4).
- **AC3.** Four questions per application: is it live, how long can it be down, how sensitive is its data, when is it busiest.
- **AC4.** Shows cost per application in the viewer's currency and a diagram with costs on it, exportable as PNG and draw.io.
- **AC5.** Suggests only moves from a fixed, reviewed catalogue. Each shows the saving, the effect on each of the six Well-Architected pillars, assumptions, confidence and steps or code.
- **AC6.** Includes moves that cost more where a live application lacks resilience.
- **AC7.** Every map lists "what we couldn't see" and how to let us see more.
- **AC8.** Never applies a change.

### ARC — Deployment-model and architecture-change recommendations (stage 3d)

*As a CTO, I want Cloudoptics to tell me when an application would cost less run another way, such as on containers or serverless, or with better scaling settings, with a plan I can follow, so that my team can make the change or ask Cloudboosta to make it.*

- **AC1.** Recommends only from a fixed, reviewed, versioned catalogue of deployment options and moves (ADR-024 §3, M13 to M36), with dated official sources and prices from AWS at run time.
- **AC2.** Each recommendation shows the saving as a range (P10 to P90), effort in engineer-days (our estimate), payback, the traffic at which it stops paying, the effect on each Well-Architected pillar, confidence, checks before moving, rollback and migration steps. Payback appears only once the team's day rate is entered; there is no default rate (ADR-024 Q11).
- **AC3.** Tuning what the application already uses is shown before re-platforming, and re-platform moves are compared with the tuned setup.
- **AC4.** Recommends a re-platform move only if Cloudoptics prices today's setup within 5% of the bill for that application. Otherwise it says it couldn't check.
- **AC5.** Never recommends a move that breaks a hard limit (for example the Lambda run-time limit) at today's traffic or at the break-even point. Re-platform moves need the four answers; some also need the two new ones (can any copy be replaced at any moment; can users wait about a second after a quiet spell).
- **AC6.** A daily drift check updates the advice when traffic changes, without flapping.
- **AC7.** During the pilot, a re-platform recommendation shows its numbers, plan, chart and wording only after Cloudboosta's technical lead approves it on a staff screen. Until then the client sees "Being checked by Cloudboosta", and after approval "Reviewed by Cloudboosta". The gate stays on until ADR-024 judges (a) and (a2) both pass. An approval holds through daily and weekly data refreshes. It needs renewing when the decision changes: a different option, a changed answer, a new catalogue version, a change of status, or a likely monthly saving that moves by more than 25% or $50 (whichever is larger), or whose low estimate crosses zero. Tune moves (M13 to M23) are not gated. Staff views are written to the workspace's audit log, and pilot agreements say that Cloudboosta staff see these figures. (Proposed: ADR-024 amendments X5 and X13, pending the founder's answer.)
- **AC8.** The client can ask Cloudboosta to build it ("Ask Cloudboosta to build this"). The request is recorded and listed for staff, and staff get an email that carries only a request number and a link, with no workspace, application, resource name or amount. If the recommendation changes after the request, the request stays and is marked as changed. Cloudoptics itself never applies a change (MAP AC8).
- **AC9.** Every number, choice and ranking comes from fixed calculations. Claude writes only the report's summary and "why" paragraphs, from the calculated results only (ADR-023 Q7 = A, 17 Dec 2026). A checker rejects any text whose figures, ids or names don't match those results exactly, and that section falls back to template text built from the same results. The same happens when the model refuses, runs out of room or times out. Resource names are replaced by generic labels such as "web service" or "database 1" before anything is sent, unless a workspace admin turns real names on (off by default). A workspace can also turn the written explanation off and get template text only. A recommendation still being checked by Cloudboosta is never described with numbers. The model that wrote each report is stored with it, and re-showing a report never calls the model again. Anthropic is on the sub-processor list and in the privacy notice before the first pilot report with this wording.
- **AC10.** Shows the customer's CloudWatch charge before the first run, keeps reads under a monthly limit an admin can raise, and lists what it couldn't see for deployment advice. Each row says how to let us see more, on "How it runs" and in the report, beside the map's own rows (MAP AC7). The rows: scaling settings, ECS schedules, Lambda Managed Instances limits and server start-up time (each needs template 2.3.0 with the map on); profiles paused for the month (raise the limit); parts of the application beyond the 50 we profile; Lambda memory, runtime and timeout (worked out from the bill); Kubernetes autoscaling; server memory use and ECS task sizes (CloudWatch agent or Container Insights, at extra AWS cost); largest request size and connection lifetimes (checked before moving); and the AWS Compute Optimizer second opinion (the customer turns it on).

### LOC — Data-location map (stage 6a)

*As a founder of a payments company, I want to see where our data is stored by country, so that we know where we stand with local rules.*

- **AC1.** Only built if design partners confirm the need (question 5).
- **AC2.** Lists storage and databases by region and country, flags those outside Nigeria or Kenya.
- **AC3.** Labelled as information, not legal advice; links to the rule texts once we've read them.

## 7. Plans and pricing

| Plan | Who | Includes |
|---|---|---|
| Free | Cloud spend under about $2,500 a month | One cloud account, cost views, guardrail check, credits countdown, weekly review, email alerts |
| Starter | Small band (to be set) | All supported clouds (AWS until Phase 7), unlimited accounts, all recommendations, exchange-rate truth, Slack and Teams, application cost map and deployment-model recommendations (founder decision 15 Dec 2026, ADR-024 Q17) |
| Growth | Middle band (to be set) | Everything in Starter plus early spike warning, WhatsApp, Jira |
| Scale | Top band (to be set) | Everything plus single sign-on, priority support, annual naira price lock |

Rules: spend bands use the 3-month average in USD; flat price per band, never a percentage of spend or savings; Paystack (NGN) or Stripe (USD, GBP); naira prices fixed 12 months on annual plans; going over a band never cuts features mid-month; design partners free during beta plus a launch discount. Prices are set in stage 4a. Implementation by Cloudboosta (architect and DevOps engineer building a recommended change) is a separate service, priced per project, not a plan feature (17 Dec 2026).

## 8. Quality bars

| Area | Requirement |
|---|---|
| Performance | Overview loads in under 2 seconds for 13 months of data at 3 times expected volume |
| Accuracy | Totals within 1% of each cloud's invoice; every converted value shows its rate |
| Security | Read-only roles from official docs; secrets encrypted; second audit before beta; outside pen test before launch |
| Isolation | Row-level security forced on every tenant table; cross-tenant tests in CI |
| Privacy | No third-party trackers; privacy notice, terms and data processing agreement before beta (new in v2) |
| Availability | 99.5% monthly for the app during beta; restore from backup tested once a quarter |
| Accessibility | WCAG 2.2 AA on the site and app |
| Usability | Every screen readable by a non-technical founder; at least 30% fewer words than v1 onboarding (achieved) |

## 9. Out of scope for v2

Partner or reseller console; any change to customer resources before the Phase 6 opt-in write role; AI-written whole architectures; carrying out migrations in the product (Cloudboosta's separate implementation service is done by people, with access the client grants for that project); requiring traffic logs or tracing; native mobile apps; currencies beyond USD, NGN and GBP in the switch; Kubernetes cost allocation beyond basic EKS visibility.

## 10. Risks and open questions

| Item | What we do about it | Owner |
|---|---|---|
| Guardrail check may need extra read permissions | Check each provider's docs before build; add only settings-read permissions | Engineering |
| Rate-paid entry is manual and may be skipped | Make it one field per month with a reminder; fall back to market rate, marked estimated | Product |
| CBN payment-data rule unverified | Read the circular itself before building LOC | Founder |
| Microsoft publisher verification needed for Azure sign-in | Partner Program enrolment in progress; needed only for 7a, after the AWS pilot | Founder |
| Wrong architecture moves could hurt reliability | Fixed reviewed catalogue, four questions, never apply changes, "advisory only" in terms | Product, legal |
| Architecture-change advice is checked against too few applications in the pilot to prove its accuracy (ADR-024 judge (a) needs 20) | Technical lead reviews each re-platform recommendation before the client sees it; price-today's-setup check per application; servers-to-Lambda and servers-to-Fargate moves capped at medium confidence until the staging round trip passes | Product, technical lead |
| All of ADR-024 in the pilot is a large build with owner steps on the critical path (template 2.3.0, real-account tests, staging round trip) | S5b plan with a critical path (ends Tue 19 Jan 2027), all parts merged by Thu 21 Jan, buffer to Tue 26 Jan; owner steps dated, the first by Wed 23 Dec 2026 | Founder, engineering |
| Report wording goes to a US sub-processor (Anthropic) | Only our calculated results are sent, names replaced by labels unless an admin opts in; Anthropic on the sub-processor list and in the privacy notice, retention terms recorded, a dedicated key with a monthly spend limit, before the first pilot report; until then every report uses template text | Project manager, founder |
| Pilot week 1 may start before "Tune what you have", re-platform advice and drift are ready | Start on Mon 11 Jan 2027 with "How it runs" and the rest from week 2, or move week 1 to Mon 25 Jan 2027 so everything is there on day 1 | Founder |
| Founder answers to the S5b questions: review gate scope, narrative model, how staff hear about build requests, pilot day 1, staging round-trip budget, profiling limits, worker size, where price lookups come from, pilot accounts for real-account tests, refusal fallback, re-approval thresholds | Listed with recommendations in the S5b plan; the ADR changes that depend on them are marked proposed in ADR-024. Some are needed by Wed 23 Dec 2026, the rest by Tue 12 Jan 2027 | Founder |
| Implementation work could break a client's production | Separate scoped project with written rollback and dual run; terms for the implementation service | Founder, project manager |
| Which spend bands and prices? | Answer from design-partner question 6 in stage 3c | Founder |
| Should KES, GHS or ZAR join the switch? | Revisit after Nigeria launch | Founder |

## 11. Decisions

| Date | Decision |
|---|---|
| 24 Dec 2026 | AWS is the only cloud until the AWS pilot works. Google Cloud, Azure and DigitalOcean items move to Phase 7; their connectors stay in the code as "Incoming feature". |
| 24 Dec 2026 | Every other stage is built now. Features that need an owner account or price (Paystack, Stripe, WhatsApp, Jira, single sign-on, prices per band) are built against each vendor's test mode with their setting off. The data-location map, the write role and one-click fixes, and the AI cost assistant are built with their setting off: the write role stays off until the outside pen test, and the data-location map until design partners confirm the need. |
| 17 Dec 2026 | Report text is written by Claude from the calculated results (ADR-023 Q7 = A); names hidden from the model by default; a checker rejects any mismatched figure. AI naming of groups stays off (F1). |
| 17 Dec 2026 | Two options per recommendation: advisory (client builds) or implementation (Cloudboosta builds, priced per project). |
| 17 Dec 2026 | Deployment-model and architecture-change recommendations are needed for the client pilot, in full (all ten stages of ADR-024): new stage 3d. |
| 15 Dec 2026 | Currency is a per-viewer choice of USD, NGN or GBP; USD is the default. |
| 15 Dec 2026 | Beta adds exchange-rate truth, credits countdown and guardrail check. |
| 15 Dec 2026 | Application cost map after the beta, scoped as in the review. |
| 15 Dec 2026 | Pricing: free under about $2,500 a month, flat tiers above, never a percentage of spend. |
| 15 Dec 2026 | Six design-partner questions approved. |
| Nov 2026 | Google Cloud, Azure and DigitalOcean now; individual customers only, no resellers. |
| Nov 2026 | Design Direction A for site and onboarding. |
