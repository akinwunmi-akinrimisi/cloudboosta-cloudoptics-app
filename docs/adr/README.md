# Architecture Decision Records

Format: context, decision, consequences, alternatives. Source of truth for the decision log in docs/11a §10.

| ADR | Title | Status |
|---|---|---|
| [ADR-001](001-modular-monolith-with-separate-worker-processes.md) | Modular monolith with separate worker processes | Accepted |
| [ADR-002](002-python-3-12-and-fastapi-for-the-backend.md) | Python 3.12+ and FastAPI for the backend | Proposed |
| [ADR-003](003-procrastinate-postgresql-backed-job-queue.md) | Procrastinate (PostgreSQL-backed) job queue | Proposed |
| [ADR-004](004-postgresql-spaces-parquet-duckdb.md) | PostgreSQL, Spaces/Parquet and DuckDB; ClickHouse at a scale trigger | Proposed; only PostgreSQL built (Spaces/Parquet and DuckDB planned, not built, 31 Dec 2026) |
| [ADR-005](005-react-spa-vite-tanstack-tailwind-radix-echarts.md) | React SPA: Vite, TanStack, Tailwind, Radix, ECharts | Proposed; partly built (Zustand, Radix, TanStack Table, ECharts, openapi-fetch planned, not built, 31 Dec 2026) |
| [ADR-006](006-workos-authkit-for-authentication.md) | WorkOS AuthKit for authentication | Proposed — Sprint 0 spike vs Keycloak |
| [ADR-007](007-iam-roles-anywhere-private-ca-secrets.md) | IAM Roles Anywhere with AWS Private CA; Secrets Manager and KMS | Accepted for staging with the amendment of 19 Nov 2026 (self-managed CA, KMS envelope encryption) |
| [ADR-008](008-doks-helm-argo-cd-and-terraform.md) | DOKS, Helm, Argo CD and Terraform | Proposed; production hosting superseded by ADR-036 (image signing stands) |
| [ADR-009](009-grafana-cloud-sentry-and-posthog-for-observability.md) | Grafana Cloud, Sentry and PostHog for observability | Proposed; planned, not built (31 Dec 2026) |
| [ADR-010](010-exchange-rates-are-set-by-hand-by-cloudoptics-staff.md) | Exchange rates are set by hand by Cloudoptics staff | Decided 22 Oct 2026 |
| [ADR-011](011-static-egress-ips-from-lon1.md) | Static egress IPs from LON1 | Open — Sprint 0 verification |
| [ADR-012](012-github-first-hosting.md) | Host on GitHub first, move to DigitalOcean when proven | Decided 22 Oct 2026 |
| [ADR-013](013-digitalocean-app-platform-staging.md) | Staging on DigitalOcean App Platform, Kubernetes later | Decided 22 Oct 2026 |
| [ADR-014](014-no-slack-integration.md) | No Slack integration; email is the only notification channel | Decided 18 Nov 2026 |
| [ADR-015](015-data-deletion-keeps-the-audit-log.md) | Data deletion removes workspace data and keeps the audit log | Decided 19 Nov 2026 |
| [ADR-016](016-public-site-astro-static-and-path-split-hosting.md) | Public site as a static Astro app on the app's origin, no third-party scripts | Decided 19 Nov 2026 |
| [ADR-017](017-customer-companies-only-and-self-serve-sign-up.md) | Customer companies only, self-serve sign-up, one verified workspace per cloud account | Decided 19 Nov 2026 |
| [ADR-018](018-provider-neutral-core.md) | Provider-neutral core: provider on every fact table, neutral account IDs, native currency, provider plug-ins | Decided 19 Nov 2026 |
| [ADR-019](019-google-cloud-provider.md) | Google Cloud provider: Workload Identity Federation from the AWS broker, dataset-label ownership proof, FOCUS from BigQuery, Recommender | Decided 20 Nov 2026 |
| [ADR-020](020-azure-provider-and-certificate-credential.md) | Azure provider: multi-tenant Entra app with a rotated certificate credential, ownership tag, FOCUS export ingestion | Decided 20 Nov 2026 |
| [ADR-021](021-digitalocean-provider.md) | DigitalOcean provider: a customer-made read-only token, stored encrypted; invoices and month to date into the shared cost tables | Decided 20 Nov 2026 |
| [ADR-022](022-connect-invites-for-the-cloud-admin.md) | "Send this to my cloud admin": connect invites with a token-only guest session, role pre-checks | Decided 20 Nov 2026 |
| [ADR-023](023-aws-application-cost-map.md) | Application cost map on AWS: opt-in map role, provenance graph, confirmed groups, AWS-icon diagrams, move catalogue, reproducible architecture report | Accepted 15 Dec 2026 |
| [ADR-024](024-aws-deployment-model-recommendations.md) | Deployment-model recommendations on AWS: workload profile, deployment-option catalogue, cost models and break-even (cost-map stage S5b) | Accepted 15 Dec 2026 |
| [ADR-025](025-legal-pages-behind-build-switches.md) | Legal pages (privacy notice, terms, DPA, sub-processors) behind two build switches, with their facts checked against the code | Proposed 24 Dec 2026 |
| [ADR-026](026-aws-budget-guardrail-check.md) | Budget guardrail check on AWS (PRD v2 GRD): read-only AWS Budgets collector, fail-closed states, template 2.4.0 (unpublished), off by default | Accepted 24 Dec 2026 |
| [ADR-028](028-load-and-soak-testing.md) | Load and soak testing: a written workload model, 13 months of seeded bills, a CI performance gate on the Overview's SQL, owner-run staging tests | Proposed 24 Dec 2026 |
| [ADR-029](029-database-connection-budget.md) | Database connection budget: explicit pool sizes, the job queue opened once, /readyz on its own connection | Proposed 24 Dec 2026 |
| [ADR-030](030-credits-countdown.md) | Credits countdown, sharper (PRD v2 CRD): each credit with its expiry in AWS's order, the first full month's bill without credits, a cut-before-the-cliff list, alerts at 90, 30 and 7 days | Proposed 25 Dec 2026; built and live with no switch (#220) |
| [ADR-031](031-more-savings-rules-from-the-bill.md) | More savings rules from the bill (PRD v2 4c): S3 storage class, RDS io1/io2 to gp3, idle VPC endpoints; split with the cost map moves | Proposed 25 Dec 2026 |
| [ADR-032](032-plans-and-billing.md) | Plans and billing (PRD v2 4a): Stripe and Paystack in test mode, hosted checkout (SAQ A), a state machine fed by provider reads, plan limits, off by default | Proposed 25 Dec 2026 |
| [ADR-033](033-jira-issue-from-a-recommendation.md) | Jira issue from a recommendation: Atlassian OAuth 2.0 (3LO), tokens encrypted and rotated, one issue per recommendation through an outbox job | Proposed 25 Dec 2026 |
| [ADR-034](034-design-partner-analytics.md) | Design-partner analytics and the six questions: activation, "connected AWS within 15 minutes" and actions from existing rows; answers by question number, staff only | Proposed 25 Dec 2026 |
| [ADR-035](035-data-location-and-region-planner.md) | Data-location map and region planner on AWS (PRD v2 stage 6a, LOC): from the bill, places from AWS's own lists, the shared price cache, off by default | Proposed 25 Dec 2026 |
| [ADR-036](036-production-environment.md) | Production environment: a second App Platform app in its own DigitalOcean team and AWS account, promoted from staging by signed digest | Proposed 25 Dec 2026 |
| [ADR-038](038-founder-weekly-review.md) | Founder weekly review (PRD v2 REV): replaces the weekly digest behind a switch, a fixed ranking, "not relevant" lowers its kind, email links that ask before a POST | Proposed 30 Dec 2026 |
| [ADR-039](039-early-spike-warning.md) | Early spike warning from AWS usage metrics (PRD v2 ALR): Bedrock tokens, EC2 vCPUs and NAT gateway bytes read hourly within the accepted CloudWatch limit, estimated from stored list prices, judged on complete hours against the higher of two medians, emailed once per episode with quiet hours and a daily cap, off by default | Proposed 1 Jan 2027 |
