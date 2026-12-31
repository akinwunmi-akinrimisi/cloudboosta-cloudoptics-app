# ADR-036: Production environment: a second App Platform app in its own DigitalOcean team and AWS account, promoted from staging by signed digest

**Status:** Proposed 25 Dec 2026 (PROD-ENV). Founder decision of 25 Dec 2026: production is a second DigitalOcean App Platform app with its own managed PostgreSQL, not Kubernetes. This ADR supersedes the production-hosting part of [ADR-008](008-doks-helm-argo-cd-and-terraform.md) (its image-signing part stands and is built). Everything here is code and a runbook ([docs/11g RB-25](../11g_runbooks_and_operational_readiness.md#rb-25-production-environment-setup-promotion-rollback-adr-036)): nothing has been created. Each step that creates a resource or costs money is an owner step the founder approves.

## Context

Staging runs on App Platform with one managed PostgreSQL cluster ([ADR-013](013-digitalocean-app-platform-staging.md)). There is no production. The pilot is 8 to 12 workspaces ([ADR-029](029-database-connection-budget.md) sizes the database for them; PRD v2 stage 3d). The older production design ([ADR-008](008-doks-helm-argo-cd-and-terraform.md), docs/10 B1 and B6, docs/11g sections 1 to 3) was DOKS with Helm, Argo CD and Terraform at about $470 to $1,210 a month. That is far more than 8 to 12 workspaces need, and it is a stack nobody runs today.

Five facts shape the design:

1. **A DigitalOcean token sees its whole team.** Personal access tokens are scoped by resource type (apps, databases, ...), not by resource. A token that can deploy staging can delete production if both live in one team. Teams are free.
2. **Customers' roles trust one principal ARN.** The customer templates take `CloudopticsPrincipalArn` as a parameter and trust exactly it, with the customer's External ID (`infra/cloudformation/*.yaml`; a test checks every `Principal: {AWS: …}` in them is that parameter, with the `sts:ExternalId` condition). The environment that issues the stack fills the parameter. A broker in a shared AWS account could be changed by an admin of either environment.
3. **A GitHub environment secret only wins over a repository secret of the same name.** A production job that read a shared name such as `secrets.DIGITALOCEAN_TOKEN` could silently get another environment's value whenever production's was missing.
4. **App Platform cannot pin a static site to a commit.** Static sites build from a branch (`git.branch`); images can be pinned by `digest` (and then take no `tag`).
5. **GitHub's OIDC subject for this repository carries its IDs.** Repositories created after 15 July 2026 get GitHub's immutable subject format by default: `repo:<owner>@<owner id>/<repo>@<repo id>:environment:<name>`, so a renamed or re-created repository of the same name never matches. This repository uses it (`use_immutable_subject`, read from the GitHub API on 26 Dec 2026).

## Decision

### 1. Shape: staging's app, again, in its own team

| | Staging (unchanged) | Production |
|---|---|---|
| App spec | `infra/digitalocean/app.yaml` | `infra/digitalocean/app.production.yaml`: staging's spec with only these differences, enforced by `test_production_env.py`: name `cloudoptics-production`; the domain `__PUBLIC_HOST__` (no `zone`, see §6); every URL on that host; `CLOUDOPTICS_ENVIRONMENT=production`; images by `digest: __RELEASE_DIGEST__` (no tag); static sites from `__RELEASE_BRANCH__` |
| api, worker | `apps-s-1vcpu-1gb-fixed` × 1 each | the same |
| migrate | `apps-s-1vcpu-0.5gb`, PRE_DEPLOY job | the same: migrations run before the new api and worker start; a failure keeps the old version serving |
| Database | `cloudoptics-pg`, `db-s-1vcpu-1gb` (22 connections) | `cloudoptics-production-pg`, `db-s-1vcpu-2gb` (47 connections), storage autoscaling on (80 % full, +10 GiB), standby node optional (§5) |
| DigitalOcean team and project | staging's team, project `Cloudoptics` | a new team, project `Cloudoptics Production` (environment Production) |
| Deploys | every merge to main (Deploy staging) | by hand only, Deploy production, after approval (§3) |

`provision.py` takes `DEPLOY_ENVIRONMENT` (default `staging`, so every existing command and workflow behaves as before) and holds both environments' names in `ENVIRONMENTS`. Same sizes as staging on purpose: what staging proves is what production runs, and ADR-029's connection budget (a test) holds for both. The 2 GiB database is the one difference: ADR-029 §3 found that an old worker still running beside the new one during a deploy needs 26 connections, more than the 1 GiB node's 22. A test now checks production's budget against 47 with that overlap counted.

**No DigitalOcean connection pool (PgBouncer).** The app depends on session state a transaction-mode pool breaks: `jit=off` as a startup parameter, Procrastinate's `LISTEN`, and prepared statements (ADR-029 §6). The budget fits without one.

### 2. Isolation: nothing shared

| | Staging | Production | What stops a mix-up |
|---|---|---|---|
| DigitalOcean team, app, database | staging's team | its own team | `provision.py refuse_shared_team()`: any run (database, app, release, rollback, restore test) stops before changing anything if its token can see the other environment's app or cluster, anything named after them (such as its restore-test clusters) or a cluster with its tag. A list the token may not read (403) is a refusal too. Both directions are tested |
| AWS account | staging's | a new account (AWS multi-account guidance: separate production from non-production) | `bootstrap.py refuse_shared_account()`: stops if the account holds the other environment's broker role, or if it cannot tell (AccessDenied). Tested both ways |
| Broker role | `CloudopticsBroker` | `CloudopticsProductionBroker` | The API and worker refuse to start when `CLOUDOPTICS_CLOUDOPTICS_PRINCIPAL_ARN` is not their own environment's role (`settings.BROKER_ROLE_NAMES`, equal to `bootstrap.NAMES` by test) |
| KMS key | `alias/cloudoptics-staging-secrets` | `alias/cloudoptics-production-secrets`, `required` from day one | The key policy names only that account's broker role |
| Roles Anywhere | anchors `cloudoptics-staging-a/-b`, CN `cloudoptics-staging-broker` | `cloudoptics-production-a/-b`, CN `cloudoptics-production-broker` | Separate accounts; the trust policy pins anchors and CN |
| Template bucket | `cloudoptics-public-<staging account>` | `cloudoptics-public-<production account>` | Settings already refuse a template URL that is not this account's bucket |
| How CI reaches AWS | Staging setup, as today | **no key**: GitHub's OIDC token becomes `CloudopticsProductionDeployer` (`infra/aws/production-deployer.yaml`), which may do only what `bootstrap.py` does, on production's names, in production's own account; the account is the boundary. As a guard against mistakes, turning on a KMS key's rotation and changing a Roles Anywhere anchor or profile also need the resource's `env=production` tag (setting a key policy does not: KMS checks at `CreateKey` that the caller may set the new key's policy, before its tags apply), and `CreateKey` makes only a symmetric encryption key with key material from KMS. A test compares the policy statement by statement (actions, resources, conditions) and checks it covers every AWS call `bootstrap.py` makes | The role trusts one subject and one workflow: `<prefix>:environment:production`, where `<prefix>` is the repository's immutable subject prefix (fact 5), which the owner reads from the GitHub API when creating the stack (RB-25 step 3), and `job_workflow_ref` = Production setup on `main` (an AWS STS condition key) |
| GitHub environment `production` | `staging`, `github-pages` | its own, with required reviewers and `main` only (RB-25 step 6) | Only the four production jobs can run in it: Staging setup's `environment` input is a fixed list (`github-pages`, `staging`), and a test fails if any other job could name `production` |
| WorkOS | staging environment | production environment (separate users, organisations, keys) | Production setup checks the API key works; the runbook pairs it with the production client ID |
| Postmark | staging's server | a server named "Cloudoptics Production" | Production setup refuses a token whose server name lacks "production" |
| GitHub secrets | staging's existing names | environment `production` only, every name `PRODUCTION_*` | Tests: production jobs read only `PRODUCTION_*` names; no other job reads one |
| Data key, database passwords | staging's cluster | read from production's cluster at deploy | Never committed; the spec's secret values are placeholders (tested) |

**Customer roles trust only the matching environment's broker.** No template change is needed. Production's wizard fills `CloudopticsPrincipalArn` with production's broker (the setting is checked at start-up), so a stack made from production trusts `arn:aws:iam::<production account>:role/CloudopticsProductionBroker` and nothing else; staging's broker lives in another account under another name and cannot assume it. The External ID is per connection and lives in each environment's own database. One consequence: the customer roles have fixed names (`CloudopticsBillingReadOnly`, `CloudopticsResourceReadOnly`), so **one customer AWS account connects to one environment at a time**. The founder's own account, connected to staging today, must be disconnected there (stack deleted) before it connects to production.

### 3. Releases: promote what staging runs, by signed digest

- **Build stamp.** `container.yml` passes `CLOUDOPTICS_BUILD_SHA=${{ github.sha }}` into the image; `/healthz` returns it as `build` (only a 40-hex value; null otherwise).
- **The release must be on main.** Every commit production runs or checks out is an ancestor of `origin/main`, checked before anything of it is checked out or run.
- **The signature binds the workflow commit.** `scripts/production-release.sh` runs `cosign verify` with the signer `container.yml@refs/heads/main`, GitHub's OIDC issuer, and the certificate's repository (this one), trigger (`push`) and workflow SHA (the release commit). An image is accepted for a commit only if a push of that very commit built and signed it.
- **Deploy production** (`deploy-production.yml`, `workflow_dispatch` only, every job `if: github.ref == 'refs/heads/main'`, concurrency group `production` shared with Production setup and the production restore test):
  1. A job without secrets runs `production-release.sh`: the commit is what staging's `/api/healthz` reports (and the commit the operator typed, if any), on main, and the verification of `cloudoptics-api:sha-<commit>` gives the digest. The run summary shows commit and digest to the approver. There is no `digest` input: nobody can type one in.
  2. After approval (environment `production`), the deploy job checks that staging still runs the commit and verifies **the approved digest itself** again (`cloudoptics-api@<digest>`, the same claims), reads what production runs, and `scripts/production-compare.sh promote` refuses a release that is not newer (use rollback), that lacks a migration production has run, or that changes `infra/cloudformation/published/` (run Production setup instead, which uploads the templates before it deploys). It then creates the branch `production/<commit>` at the commit (never moved, kept for rollbacks), checks out the commit and applies **that commit's** spec with the image by digest. It waits for a deployment newer than the one live before, checks the live spec runs exactly that commit and digest, and smoke-tests the app's own address (masked in the public log): `/api/healthz` must report the commit, then readyz, sign-in config and the path layout.
- **Production setup** (`production-setup.yml`) has the same two jobs. The first, without secrets, shows the release: `release=staging` takes staging's, as above; `release=current` takes the commit production runs, which the operator gives (the last run's summary shows it), on main and signed for that commit. After approval, `release=staging` is verified again as above and, once production exists, compared like a promotion (`production-compare.sh setup`: not older, no lost migration; template changes are allowed because setup uploads them first). `release=current` must be what production runs, and production's own image must verify as a signed build of that commit; it is kept. The job then runs the release commit's `bootstrap.py` (as the deployer role), then `check_broker.py` (the new credentials must become `CloudopticsProductionBroker` and make and open a tenant data key) before the app gets them, then `provision.py app`, wait and smoke test.
- **Production static-site branches are protected.** A repository ruleset on `production/**` allows creating a branch but not updating, deleting or force-pushing it (RB-25 step 6).
- Promotions are a person's decision, not a merge's: approvals come from the `production` environment's required reviewers.
- The workflow steps and both scripts run in CI against fake tools and a real git history (`test_production_env.py`): each refusal above has a test that fails if the refusal goes.

#### A release that adds a required setting

Production runs the release commit's `provision.py`, and Deploy production's promote step passes no carried setting: it keeps what is on the app. So a release that adds a setting production refuses to start without (for example #200's `RATE_LIMIT_KEY`) reaches production through **Production setup with `release: staging`**, once `PRODUCTION_<NAME>` is in the `production` environment: the workflow (from `main`) passes and checks it, and the release's `provision.py` carries it. With `release: current` the old `provision.py` ignores it, and through Deploy production the new release fails to start (App Platform keeps the old deployment). CI fails unless production's API and worker settings, built from exactly what a first Production setup run supplies, pass `Settings()` and every public `require_*` method of `Settings` (`test_provision.py`; a check made elsewhere is not seen). Steps: RB-25, "A release that adds a required setting".

### 4. Rollback

`Deploy production` with `action=rollback` uses App Platform's own rollback (`POST /v2/apps/{id}/rollback`, `skip_pin: true` so the next promotion is not blocked). In DigitalOcean's words, rolling back "restores the app's code, configuration, and app spec, but does not affect database data". The call creates a new deployment (it starts in phase `PENDING_BUILD`); the workflow waits for it to be live and checks its spec runs the target's commit and digest. The target is the newest earlier deployment that ran another release and that App Platform's validate call accepts (it keeps the ten most recent successful deployments), or a deployment ID given by hand. **It refuses when the two releases differ in migrations** (`production-compare.sh rollback`): the old code may not run on the new schema; roll forward with a fix instead (RB-08). The image is the digest that release ran, verified when it was promoted; the rollback does not verify the signature again. Customer templates are not rolled back (the bucket keeps the newer ones; a warning says so).

### 5. Database safety

Daily backups with 7 days of point-in-time recovery are included (a restore always makes a new cluster). `Restore test` gains `target=production` (main only, production environment, production's team token, concurrency group `production` so it never overlaps a production change): restore the latest backup to a temporary cluster, check it, delete it. Trusted sources: the app only (`provision.py` sets it on every run). TLS is required by DigitalOcean.

**Standby node: the founder's call, off at the start.** A standby needs a plan with 2 GB of RAM or more (so 2 GiB qualifies), is promoted automatically when the primary fails, and bills as much as the primary. Without it, a node failure means the minutes it takes DigitalOcean to replace the node, and recovery to the last point in time. The pilot's data is re-fetchable from customers' AWS bills, so I recommend starting without and turning it on (`standby: on`, one Production setup run) before the first paying customer or once a pilot customer depends on the daily digest. Risk to check when creating the cluster: DigitalOcean's newer "Standard Edition" may differ for standby nodes on some accounts; the owner confirms in the console that "Add standby node" is offered.

### 6. Domain: options and recommendation (DNS is not changed by this PR)

The host is the GitHub variable `PRODUCTION_PUBLIC_HOST`; `provision.py` refuses staging's host for production, so the order below is enforced. The production host must be final **before the first pilot stack**: each customer stack holds `CallbackUrl` and template URLs on that host, and CloudFormation fails a stack's creation when the callback fails.

| Option | What | For | Against |
|---|---|---|---|
| **A (recommended)** | Production takes `cloudoptics.cloudboosta.com`; staging moves first to `staging.cloudoptics.cloudboosta.com` | Customers, links, email and the public site keep the name everyone already uses; staging gets an honest name | Moving staging touches (file:line on main, 25 Dec 2026): `infra/digitalocean/app.yaml:7,73,74,76,79,148`; `.github/workflows/staging-setup.yml:73`; `deploy-staging.yml:21,39`; `load-soak.yml:192`; `pages.yml:37,39`; `static-images.yml:39`; `apps/site/Dockerfile:6`; `apps/site/astro.config.mjs:11`; `apps/site/src/data/legal.json:389`; `apps/api/src/cloudoptics/providers/digitalocean/README.md:63-64`; `apps/api/tests/test_provision.py:145-146`. Outside the repo: WorkOS staging redirect URIs, the DNS record (zone `cloudboosta.com` in staging's DigitalOcean team), uptime checks (re-created by Staging setup), staging stacks already made (their callbacks only matter on update and delete, whose failures are ignored), links in old emails, signed-in sessions. App Platform may keep answering on the old domain for up to 24 hours, and DNS changes can take up to 72 hours to propagate |
| B | Production gets a new name (for example `app.cloudoptics.cloudboosta.com`); staging keeps its host | Nothing about staging changes | The public site and the name in circulation stay on staging; customers learn a second name; the marketing site must move or be served twice |
| C | Production starts on an interim host and takes the main name later | Fast to start | The worst: every pilot stack's `CallbackUrl` and every link must change later; avoid |

Recommendation: **A**, in this order (RB-25):

1. Step 1: staging moves to `staging.cloudoptics.cloudboosta.com` as its primary domain and **keeps `cloudoptics.cloudboosta.com` as an alias**, so the name in circulation keeps answering.
2. Just before step 8: drop the alias from staging's spec and run Staging setup. `provision.py` refuses production's host while staging's spec still claims it, as primary or alias (tested), so the order is enforced.
3. Step 8 creates production; step 9 removes any record App Platform left in the zone for the host, then adds production's CNAME. The main host is unanswered only between the alias's removal and the CNAME (minutes to hours), not for days.

The production record is a CNAME the owner adds in the `cloudboosta.com` zone (in staging's team, so App Platform in production's team cannot manage it: the spec has no `zone`).

### 7. Broker credentials: IAM Roles Anywhere, with the IAM user as fallback

Following ADR-007 (amendment of 19 Nov 2026), production starts with **Roles Anywhere**: no long-lived AWS key exists anywhere; the certificate (default 30 days, at most 90) is re-issued by each Production setup run, and the app warns 7 days before it expires. The IAM user is deleted in that mode. It has not yet been seen working on staging, which is why Production setup proves it (`check_broker.py`) before the app gets it; if it fails, nothing is deployed and `broker_credentials=iam-user` is the fallback (a rotated key, kept encrypted in the app's settings). Cost of the choice: a Production setup run at least monthly.

### 8. Alerts

The same App Platform alert rules as staging (in the spec), sent to `PRODUCTION_ALERT_EMAILS` (required for production). The two uptime checks are created only once the public host answers for production (until DNS points at it they would only report it down); the next Production setup run after the DNS step creates them.

### 9. Cost (list prices read 25 Dec 2026; sources below)

Cheapest safe start, monthly:

| Item | Size | $/month |
|---|---|---|
| `api` | `apps-s-1vcpu-1gb-fixed` × 1 | 10.00 |
| `worker` | `apps-s-1vcpu-1gb-fixed` × 1 (the size in `app.yaml` since 24 Dec 2026, not the $5 0.5 GB of ADR-013) | 10.00 |
| `migrate` | `apps-s-1vcpu-0.5gb`, about a minute per deploy | < 0.10 |
| `site`, `web`, `demo` | static, in an app with paid components (DigitalOcean's pricing page does not say whether these are billed; at worst $3 for the app) | 0 (at most 3.00) |
| PostgreSQL | `db-s-1vcpu-2gb`, 1 node, daily backups and 7-day PITR included | 30.45 ($0.04531/hour) |
| Storage autoscaling | +10 GiB steps at $0.215/GiB only past 80 % full; pilot data about 0.6 GB | 0 expected |
| Uptime | 2 checks, first free | 1.00 |
| KMS key | $1, plus $1 after each of its first two yearly rotations | 1.00 (year 1) |
| S3 templates, Roles Anywhere, STS | pennies; Roles Anywhere has no charge of its own | < 0.10 |
| Restore test | temporary 2 GiB cluster about an hour a month | about 0.05 |
| WorkOS production environment | AuthKit free to 1M monthly active users (billing details required) | 0 |
| Postmark production server | a second server on the same account (Basic: up to 5 servers, 10,000 emails) | 0 extra |
| GitHub environment, DigitalOcean team | free | 0 |
| **Total** | | **about $53** |
| Standby node (§5) | a second `db-s-1vcpu-2gb` node | **+30.45, about $83** |

Upgrade path, in order of need: (1) the standby (+$30.45); (2) two API instances: `apps-s-1vcpu-1gb` × 2 ($24 instead of $10; the fixed size runs one instance only), which ADR-029's budget allows on 47 connections (re-run the test); (3) a 4 GiB database ($60.90) if memory or CPU, not connections, runs out; (4) a larger worker with a higher concurrency, re-checked against the budget. At 8 to 12 workspaces, $53 is $4.40 to $6.60 a workspace; docs/10 B6 targets $5 at 100.

For comparison: the old DOKS estimate was $470 to $1,210 a month (docs/10 B6), and staging now costs about $36 to $39 (docs/11g §4.5, corrected for the 1 GB worker).

### 10. Founder approvals

1. This design (ADR-036) and the PR: no cost.
2. The domain option (§6; A recommended).
3. Monthly cost: about $53, or about $83 with the standby (at most $3 more if DigitalOcean bills the static components); the standby on or off at the start (§5; off recommended).
4. Broker credentials: Roles Anywhere (recommended) or the IAM user (§7).
5. Creating the production AWS account, DigitalOcean team, WorkOS production environment (billing details) and Postmark server (RB-25 steps 2 to 6).
6. Each Production setup, Deploy production and production restore test run (the environment's required reviewers).
7. Go-live: the legal pages switches (`SITE_LEGAL_PAGES`, `SITE_LEGAL_APPROVED` are `off` in both specs; ADR-025) are a go-live blocker to decide.
8. Reviewers of the `production` environment (RB-25 step 6): (a) two or more reviewers, with Prevent self-review on, so every run is approved by someone other than the person who started it; or (b) a single reviewer with Prevent self-review off, the reason recorded.
9. Confirm the repository rulesets of RB-25 step 0 (`main`) and step 6 (`production/**`) are in place.

## Consequences

- Production costs about $53 a month instead of $470 to $1,210; no Kubernetes to run.
- Staging and production cannot be mixed up by a wrong token, account or secret: each script refuses, the app refuses, and CI fails on a shared name or secret source.
- Production moves only by a person's approved promotion of an image that staging already runs and that cosign verifies; never on a merge.
- No canary or progressive rollout (docs/10 B3 step 13): App Platform replaces instances and keeps the old deployment when health checks fail. Rollback is App Platform's, minutes, not instant.
- Static sites build from a per-release branch `production/<commit>`; those branches must not be deleted while their deployments may be rolled back to.
- Production runs the release commit's spec, scripts and templates; a fix to `provision.py` on main reaches production with the next promotion.
- `bootstrap.py` prints the last four digits of the AWS account ID and masks the whole ID in the Actions log, in both environments.
- `provision.py` manages `CLOUDOPTICS_PLATFORM_ADMIN_EMAILS` as a secret, from `PLATFORM_ADMIN_EMAILS`, in both environments (Staging setup passes it since SETTINGS-CARRY). Every other setting a deployed app needs comes the same way, from a GitHub secret or variable of the environment, or from the spec (docs/11g RB-18); a setting typed into the DigitalOcean console that `provision.py` does not carry is removed by the next run, and the run's log names it. Feature switches that each environment turns on by itself are GitHub variables (`PRODUCTION_<NAME>` = `true` or `false`), so staging can be on while production stays off.
- A known limitation of Staging setup, unchanged here: its wait step follows the newest deployment, which can be the one already live. Production's workflows wait for a deployment newer than the one live before (`provision.py wait`).
- The customer roles trust one broker ARN, and the deployer one OIDC subject: a repository renamed or moved needs the deployer stack updated with its new subject prefix and name (RB-25 step 3), as GitHub's subject changes with it.

## Alternatives considered

- **DOKS with Helm and Argo CD (ADR-008).** Superseded: ten to twenty times the cost, and a stack to run for 8 to 12 workspaces.
- **Production in staging's DigitalOcean team.** Rejected: tokens cannot be limited to one app or database.
- **Production in staging's AWS account with a second role.** Rejected: an admin of one environment could change the other's broker, and the bucket and KMS administration would be shared.
- **Deploy production on every merge (like staging).** Rejected by the brief: production changes only by approval.
- **Images by tag (`sha-<commit>`).** Rejected: a tag can be moved; the digest cannot.
- **An IAM user with an access key for CI in production.** Rejected: GitHub's OIDC token needs no stored key.

## Sources (read 25 Dec 2026 unless dated otherwise)

Added in review round 1 (read 26 Dec 2026):

- GitHub, OpenID Connect reference (immutable subject format `repo:OWNER@OWNER-ID/REPO@REPO-ID:…`, default for repositories created after 15 July 2026; the environment in the subject; `job_workflow_ref`): https://docs.github.com/en/actions/reference/security/oidc
- GitHub changelog, 23 Apr 2026, "Immutable subject claims for GitHub Actions OIDC tokens": https://github.blog/changelog/2026-04-23-immutable-subject-claims-for-github-actions-oidc-tokens/
- GitHub REST API, OIDC (`GET /repos/{owner}/{repo}/actions/oidc/customization/sub` returns `use_default`, `use_immutable_subject` and `sub_claim_prefix`): https://docs.github.com/en/rest/actions/oidc
- AWS IAM, condition keys for OIDC federation, GitHub (`token.actions.githubusercontent.com:job_workflow_ref` and others, usable in a role trust policy): https://docs.aws.amazon.com/IAM/latest/UserGuide/reference_policies_iam-condition-keys.html#condition-keys-wif ; AWS STS service authorization reference: https://docs.aws.amazon.com/service-authorization/latest/reference/list_awssecuritytokenservice.html
- AWS service authorization reference, KMS (the `key` resource takes `aws:ResourceTag/${TagKey}`; PutKeyPolicy and EnableKeyRotation act on it): https://docs.aws.amazon.com/service-authorization/latest/reference/list_awskeymanagementservice.html ; IAM Roles Anywhere (the `trust-anchor` and `profile` resources take `aws:ResourceTag/${TagKey}`): https://docs.aws.amazon.com/service-authorization/latest/reference/list_awsidentityandaccessmanagementrolesanywhere.html
- AWS KMS, ABAC (tag and alias changes can take up to five minutes to affect authorization): https://docs.aws.amazon.com/kms/latest/developerguide/abac.html ; CreateKey (the key policy "must allow the calling principal to make a subsequent `PutKeyPolicy` request"): https://docs.aws.amazon.com/kms/latest/APIReference/API_CreateKey.html ; IAM policy examples, allow a user to create KMS keys (the caller can get `kms:PutKeyPolicy` from an IAM policy or the new key's policy): https://docs.aws.amazon.com/kms/latest/developerguide/customer-managed-policies.html#iam-policy-example-create-key
- Sigstore cosign verify (`--certificate-github-workflow-repository`, `-sha`, `-trigger`): https://github.com/sigstore/cosign/blob/main/doc/cosign_verify.md
- GitHub REST API, repository rulesets (`creation`, `update`, `deletion`, `non_fast_forward`, `pull_request` rules; `~DEFAULT_BRANCH`): https://docs.github.com/en/rest/repos/rules
- GitHub, managing environments ("Running a workflow that references an environment that does not exist will create an environment with the referenced name", without protection rules; Prevent self-review): https://docs.github.com/en/actions/how-tos/deploy/configure-and-manage-deployments/manage-environments
- DigitalOcean, manage deployments (rollback "restores the app's code, configuration, and app spec, but does not affect database data"; ten most recent successful deployments; last verified 25 Mar 2026): https://docs.digitalocean.com/products/app-platform/how-to/manage-deployments/ ; API, Rollback App ("A new deployment will be created to perform the rollback"; the example response's phase is `PENDING_BUILD`): https://docs.digitalocean.com/reference/api/reference/apps/
- DigitalOcean App Platform pricing (static sites: free for up to three static-only apps, $3 a month for each further app with static components; last verified 5 Nov 2026): https://docs.digitalocean.com/products/app-platform/details/pricing/

Read 25 Dec 2026:

- DigitalOcean App Platform pricing (last verified 5 Nov 2026): https://docs.digitalocean.com/products/app-platform/details/pricing/
- DigitalOcean Managed Databases pricing: https://www.digitalocean.com/pricing/managed-databases and https://docs.digitalocean.com/products/databases/postgresql/details/pricing/
- DigitalOcean PostgreSQL limits (22 connections at 1 GiB, 47 at 2 GiB): https://docs.digitalocean.com/products/databases/postgresql/details/limits/
- DigitalOcean standby nodes ("only supported for plans with 2 GB of RAM or more", up to two, automatic promotion): https://docs.digitalocean.com/products/databases/postgresql/how-to/add-standby-nodes/
- DigitalOcean storage autoscaling and resizing: https://docs.digitalocean.com/products/databases/postgresql/how-to/resize/
- DigitalOcean App Platform app spec (image `digest`, static site `git.branch`): https://docs.digitalocean.com/products/app-platform/reference/app-spec/
- DigitalOcean API, apps rollback and validate rollback: https://docs.digitalocean.com/reference/api/digitalocean/#tag/Apps
- DigitalOcean personal access token scopes: https://docs.digitalocean.com/reference/api/scopes/
- DigitalOcean Uptime pricing: https://docs.digitalocean.com/products/uptime/details/pricing/
- AWS KMS pricing ($1 a key a month; first and second rotation add $1 each; 20,000 requests free): https://aws.amazon.com/kms/pricing/
- AWS Service Authorization Reference, IAM Roles Anywhere (CreateProfile, UpdateProfile and EnableProfile need `iam:PassRole` to `rolesanywhere.amazonaws.com`): https://docs.aws.amazon.com/service-authorization/latest/reference/list_awsidentityandaccessmanagementrolesanywhere.html
- AWS multi-account strategy (separate production and non-production accounts): https://docs.aws.amazon.com/whitepapers/latest/organizing-your-aws-environment/organizing-your-aws-environment.html
- AWS confused deputy and External ID: https://docs.aws.amazon.com/IAM/latest/UserGuide/confused-deputy.html
- GitHub, OpenID Connect in AWS (provider `https://token.actions.githubusercontent.com`, audience `sts.amazonaws.com`, subject `repo:ORG/REPO:environment:NAME`, `id-token: write`): https://docs.github.com/en/actions/how-tos/secure-your-work/security-harden-deployments/oidc-in-aws
- GitHub, deployment environments (required reviewers, prevent self-review, branch policies, environment secrets after approval, environment secrets over repository secrets of the same name): https://docs.github.com/en/actions/reference/workflows-and-actions/deployments-and-environments
- Sigstore cosign keyless verification (`--certificate-identity`, `--certificate-oidc-issuer`): https://docs.sigstore.dev/cosign/verifying/verify/
- WorkOS, staging vs. production environments (API keys, organizations, users and webhooks scoped to one environment; a payment method activates production; production API keys are shown once): https://workos.com/docs/authkit/environments ; pricing (AuthKit free to 1M MAU): https://workos.com/pricing
- Postmark pricing (Basic $15 for 10,000 emails, up to 5 servers): https://postmarkapp.com/pricing
