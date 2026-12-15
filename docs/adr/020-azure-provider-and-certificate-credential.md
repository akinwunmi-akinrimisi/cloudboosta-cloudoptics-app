# ADR-020: Azure provider: a multi-tenant Entra app with a rotated certificate credential

**Status:** Decided 20 Nov 2026 (multi-cloud plan Phase 2b; founder approved Azure 19 Nov 2026).
Amended 20 Nov 2026: "Connect Azure" by signing in (the founder approved the delegated sign-in
the same day; see the amendment below). Nothing has been created in Azure yet: the owner steps
below do that.

## Context

Azure is the second plug-in after AWS (ADR-018). Customers keep their bills in Cost Management;
the improved exports write a FOCUS file set (Parquet or CSV) to a Blob Storage container they
own every day (multi-cloud market research §4). Read-only access is an Entra app (service
principal) with Cost Management Reader and Reader on the scope and Storage Blob Data Reader on
the export container.

The rule for credentials is no long-lived secret on our side (docs/10 threat T2, docs/11b §1.2).
An Entra app proves who it is with a client secret, a certificate, or a federated identity
credential (an OIDC token from an issuer the app trusts). A client secret is ruled out. The
codebase assessment (§B) noted that a federated credential needs an OIDC issuer we control,
since DigitalOcean App Platform has none.

## Decision

### Credential: certificate on the Entra app (option a), rotated by Staging setup

| | (a) Certificate credential (chosen) | (b) Federated credential, our own OIDC issuer |
|---|---|---|
| Signing key | RSA key in App Platform's encrypted settings, at most 30 days old | AWS KMS asymmetric key, never leaves KMS |
| What we host | Nothing | `/.well-known/openid-configuration` and JWKS on the public site, always up |
| Depends on | Staging setup, as Roles Anywhere does | The AWS broker's credentials (Roles Anywhere, not live yet) for every Azure call, plus the site |
| If someone controls the static site | Nothing | They can publish their own key and get tokens in every customer's directory |
| Revoke | Remove the certificate from the app (Graph or portal): immediate | Remove the federated credential: immediate |
| Buildable now | Yes: standard Entra client assertion, `cryptography` already in the lockfile | Needs a KMS key, Roles Anywhere live, issuer pages and key-rollover handling first |

(a) is safe and buildable now. Its only secret is the certificate's private key, which is a
credential for at most `certificate_days` (default 30, as for Roles Anywhere), lives where the
Roles Anywhere key lives (an App Platform secret, masked in the workflow log), and yields only
1-hour tokens with read-only roles. (b) removes that key but makes the public site and the AWS
broker part of the Azure trust chain; tampering with the site's JWKS would give access to every
consenting customer. (b) stays the target for production (DOKS, ADR-008), where an issuer can run
inside the cluster; the code already has the seam for it.

How (a) works:

- **One multi-tenant app**, "Cloudoptics", in our own directory. Customers admin-consent to it
  (it asks for no Microsoft Graph application permission; only the default delegated
  `User.Read`, never used) and assign roles to its service principal.
- **Token per customer directory.** `providers/azure/credentials.py` signs a client assertion
  (RFC 7523 JWT, `PS256`, header `x5t#S256` = the certificate's SHA-256 thumbprint, `aud` = the
  directory's token endpoint, `exp` in 10 minutes) and asks
  `login.microsoftonline.com/<customer directory>/oauth2/v2.0/token` for a client-credentials
  token for Resource Manager or Storage. Tokens are cached until five minutes before expiry.
  Signing sits behind `AssertionSource`; option (b) would add a KMS signer there.
- **Rotation** (`infra/azure/entra_certificate.py`, Actions -> Staging setup with
  `azure_certificate=true`): the workflow's GitHub OIDC token signs a separate *deployer* app in
  to Graph (federated credential on this repository's environment: no Azure secret in GitHub);
  the deployer owns the Cloudoptics app and holds `Application.ReadWrite.OwnedBy`. Each run makes
  a new RSA key and self-signed certificate, keeps on the app only the new certificate and the one
  the running deployment uses (read from App Platform), and hands the new pair to
  `provision.py`. No CA is involved (Entra trusts the certificate itself), so nothing but the leaf
  key exists, as with the self-managed CA of the ADR-007 amendment.

### Proving a workspace owns the subscription

Every customer trusts the same app, so the app reaching a subscription does not prove that the
workspace asking is that customer's (AWS solves this with a per-connection External ID). Each
Azure connection gets an ownership code (`co-<24 hex>`, stored encrypted in
`cloud_connection.external_id_enc`; disconnecting clears it, as for every non-AWS secret, migration 0046, and connecting again issues a new one). The customer's script tags the export's storage account
`cloudoptics-verify=<code>`. Validation reads the tag on the storage account that the scope's own
FOCUS export writes to (found through Cost Management, not taken from the form). Until it
matches, the connection is `failed` and nothing is ingested, scanned or queried. Once it matches,
`account_verified_at` is set and the one-verified-workspace-per-account index (ADR-017) reserves
the subscription or billing account for that workspace.

### Connection model

- `cloud_connection` row: `provider = 'azure'`, `provider_account_id` = the subscription GUID or
  the billing account ID, `account_type` `standalone` (subscription) or `management` (billing
  account), `cur_bucket` = `<storage account>/<container>` and `cur_prefix` = the export folder
  (so the 6-hourly poll picks it up), `role_arn` = `''`, `stack_name` = `azure`.
- `azure_connection` (migration 0047, RLS FORCE): directory ID, scope type, billing account,
  subscriptions, storage account, container, folder, and what validation found (the storage
  account's ARM ID, the export's name). Deleted with the connection's data (`privacy/deletion.py`).
- A subscription connection covers one subscription (each has its own FOCUS export). A billing
  account covers what its bill names; it scans for resources only the listed subscriptions that
  its own bill names.
- API: `POST/GET /v1/tenants/{t}/providers/azure/connections[/{id}]` (admins; the set-up steps
  with the consent link, the Cloud Shell script and portal steps, the export steps) and
  `POST .../{id}/validate`. The generic list, detail, Check again and disconnect cover Azure rows.
  `GET /v1/azure/consent` is Entra's redirect after consent: a static "close this tab" page.

### Checks (`permission_checks`)

`consent`, `reader`, `cost_reader`, `export`, `ownership`, `blob_reader`, `export_data`, each with
an actionable message and hint. `failed` without consent or ownership, `degraded` when another
check errors, `healthy` otherwise (`export_data` is a warning until the first run).

### Bills (`azure-focus-1`)

- Each export run (`<folder>/<export>/<YYYYMMDD-YYYYMMDD>/<run id>/manifest.json` and its data
  files) is a version; the newest run of each month not yet loaded replaces the month in one
  transaction, through the same `ingest_batch` / `billing_file` bookkeeping as AWS. Re-runs never
  double costs; a run that fails a check is recorded and the previous one stays live.
- Columns are mapped onto the shared FOCUS table (`ingestion/focus.FOCUS_SCHEMA`) and the shared
  daily aggregator: `SubAccountId` (`/subscriptions/<guid>`) becomes the account, `ResourceId`
  and `RegionId` lower-cased, `x_SkuMeterCategory` the service code, `ChargeCategory` as is
  (`Credit` rows are credits; an unknown category counts as `Adjustment` with a warning).
- **Currency.** Amounts stay in the bill's currency (`billing_currency` and the native columns,
  migration 0043). USD is converted per day with Cloudoptics' own rate (`fx.service`, ADR-010).
  A day without one uses Microsoft's own rate from the export (`x_BilledCostInUsd`) with an `fx`
  warning; without either the month is blocked (`fx` error) until staff set a rate. One export
  with two currencies is blocked.
- Limits: the AWS period limits (bytes, rows), at most 2,000 data files and 2 MiB per manifest,
  data files only under the export folder.
- Ingestion is plain REST over httpx (Blob list and get, Bearer token). No Azure SDK was added:
  the lockfile is unchanged.

### Reconciliation and snapshot

After a run loads, the month's billed total per subscription, in the bill's currency, is
compared with Cost Management's `ActualCost` query for the same days (the shared 1% / 1-unit
rule; stored in `cost_reconciliation` in USD at the loaded rows' rate). Until this month's run
loads, one daily `MonthToDate` query by service fills `cost_snapshot_ce` (native and Microsoft's
USD). Both queries are free.

### Inventory, metrics, Advisor and rules

- Resource Graph: VMs (with power state), managed disks, public IPs, snapshots, as `resource`
  rows (`azure_vm`, `azure_disk`, `azure_public_ip`, `azure_snapshot`), each with its last 30 days
  of billed cost from the export (`monthlyCostUsd`).
- Advisor (Cost category) recommendations are attached to their resources; Azure Monitor
  `Percentage CPU` (hourly average and maximum, 14 days) for running VMs goes to
  `resource_metric` as `cpu` / `cpu_max`.
- Rules (`providers/azure/rules.py`, each with az CLI fix, rollback and risk notes): AZ1
  unattached disks, AZ2 unassociated public IPs, AZ3 VMs stopped but not deallocated, AZ4
  snapshots 90+ days old of deleted disks, AZ5 underused VMs (Advisor's resize, or CPU under the
  workspace's idle threshold). Priced from the bill (`effective_rate`) or from small list prices
  when the bill has no line (`list_price`, low confidence).

## Consequences

- The jobs, cost tables, budgets, anomalies, forecasts, recommendation workflow and data deletion
  carry Azure data unchanged. Fingerprints are `azure:<rule>:<subscription>:<region>:<ARM ID>`.
- The shared routes find the plug-in by the connection's cloud (added with Google Cloud, ADR-019):
  Check again, Scan now, Load now and Reload bills work for Azure in both job modes. Azure's
  reload answers with the shared `ReloadResult` (reloaded, failed or not in the export, per
  month).
- "Connect Azure" (sign-in) is for onboarding; the Connections page's Set up again still shows
  the manual steps for an Azure connection.
- Still AWS-only: the Connections page's Set up again (it opens the AWS stack), the connection alert email's wording, commitments and prices.
- Staging needs the owner steps below before an Azure customer can connect.

## Owner steps (nothing here has been applied)

In our own Entra directory (the one Cloudoptics' Microsoft account belongs to):

1. **Register the app.** Entra ID -> App registrations -> New: name `Cloudoptics`, *Accounts in
   any organizational directory (multitenant)*, redirect URI (Web)
   `https://cloudoptics.cloudboosta.com/api/v1/azure/consent`. Keep only the default delegated
   Microsoft Graph `User.Read`. Note the Application (client) ID and the Object ID. Set the
   publisher domain and logo (customers see them on the consent page).
2. **Register the deployer.** A second app, `cloudoptics-github-deployer` (single tenant). Under
   Certificates & secrets -> Federated credentials: GitHub Actions, organization/repository of
   this repo, entity *Environment* `github-pages`. API permissions: Microsoft Graph application
   permission `Application.ReadWrite.OwnedBy`, then Grant admin consent. Make its service principal
   an **owner** of the `Cloudoptics` app (Cloudoptics app -> Owners -> Add).
3. **GitHub variables** (environment `github-pages`, variables not secrets: IDs only):
   `AZURE_DIRECTORY_ID` (our directory), `AZURE_DEPLOYER_CLIENT_ID`, `AZURE_APP_CLIENT_ID`,
   `AZURE_APP_OBJECT_ID`.
4. **Issue the first certificate.** Actions -> Staging setup, `azure_certificate=true` (other
   inputs unchanged). It sets `CLOUDOPTICS_AZURE_CLIENT_ID`, `_CERTIFICATE` and `_PRIVATE_KEY`
   on the API and worker and deploys.
5. **Keep rotating** with the Roles Anywhere certificate: re-run before `certificate_days` runs
   out (every 3-4 weeks with the default 30). Revoking: remove the certificate under the app's
   Certificates & secrets.
6. **Test account.** An Azure subscription with real spend under an **Enterprise Agreement or a
   Microsoft Customer Agreement** (an MCA bought on the Azure website is enough). Pay-as-you-go
   (MOSP) subscriptions cannot create FOCUS exports (Microsoft: "Azure MOSP billing scopes and
   subscriptions don't support FOCUS datasets"), so they cannot be connected yet. Put it in a
   *separate*, customer-like directory, ideally billed in a non-USD currency to exercise the FX
   path, with a storage account, a container and a daily Cost and usage (FOCUS) export of
   month-to-date costs. Connect it on staging through the wizard (consent, the Cloud Shell script,
   the export, Check access) and compare the Overview with Cost analysis.

## Amendment (20 Nov 2026): "Connect Azure" by signing in

The manual path asks the customer for an admin-consent link, a Cloud Shell script and an export
built field by field in the portal. The main way is now one sign-in: **Connect Azure**, sign in
with Microsoft and approve, pick the subscription (or EA/MCA billing account), read the list of
what will be made, **Create**, watch each call, **Check access**. The manual path stays under
"Set it up yourself", with a **Deploy to Azure** template beside it.

### Flow (`providers/azure/signin.py`, `signin_routes.py`)

1. `POST /v1/tenants/{t}/providers/azure/signin/start` (admins): a state row in `oauth_state`
   (provider `azure`, the SHA-256 of a random state, the PKCE verifier encrypted and
   tenant-bound, 10 minutes, this user and workspace) and the URL
   `login.microsoftonline.com/organizations/oauth2/v2.0/authorize` with `client_id`,
   `response_type=code`, `redirect_uri`, `response_mode=query`,
   `scope=https://management.azure.com/user_impersonation`, `state`, `prompt=consent`,
   `code_challenge` and `code_challenge_method=S256`. That one delegated scope only: **no
   `offline_access` and no `openid`**, so Microsoft issues no refresh token and no ID token. The
   first consent creates our service principal in the customer's directory.
2. Microsoft redirects to `<app URL>/connect/azure/callback`. The page posts `code` and `state`
   to `/signin/callback`. The state is spent at once (committed before the exchange, so a failed
   exchange cannot be replayed); another user's or workspace's state is refused.
3. The code is redeemed at `/organizations/oauth2/v2.0/token` with `code_verifier` and our
   **certificate client assertion** (the credential above; no secret). The directory is the
   token's `tid`.
4. As the user: `GET /subscriptions` (2022-12-01) and `GET /providers/Microsoft.Billing/billingAccounts`
   (2024-04-01). The callback answers with the list and a random **session handle**.
5. `/signin/plan` checks the pick against what the sign-in can see, asks
   `connection_account_taken()` whether another workspace has it verified (ADR-017; a
   SECURITY DEFINER boolean, migration 0052), finds our service principal's object ID and
   returns the exact steps. Nothing changes in Azure.
6. `/signin/apply` takes the session (single use), runs each step and records it (`progress`
   while running; then `azure_connection.setup_log`, and the audit row `connection.created` or
   `connection.reconnected` with `method: sign_in` and each step's status; a failed run writes
   `connection.signin_failed`). `/signin/progress` lets the page show each call live. The
   connection then exists exactly as a manual one does, and **Check access** runs the existing
   validation with our app-only credential.

### Holding the token between requests: an encrypted, single-use, 15-minute row

| Option | Verdict |
|---|---|
| Process memory keyed by a nonce | Rejected. App Platform may run several API instances, so plan and apply can land on different ones, and a restart loses it: the customer would have to sign in again at random. |
| Everything in the callback | Not possible. Microsoft's sign-in has no step for picking a subscription, and the customer must see the plan before anything changes. |
| **Encrypted row (chosen)** | The callback stores the access token in `oauth_state.token_enc`, AES-GCM under the tenant-bound `Encryptor` (the KMS envelope where configured), with `expires_at` at most 15 minutes ahead and sooner if the token expires sooner. Any instance can read it; RLS and the user ID bind it to that admin and workspace; the browser holds only a random handle whose SHA-256 is the key. **Apply clears `token_enc` in its own committed transaction before its first call to Azure** (an `UPDATE ... RETURNING` from a locked `SELECT`), so a crash mid-apply leaves no token behind and a second apply finds nothing. Each request purges its workspace's expired tokens; a 5-minute job (`signin.purge`) calls `purge_signin_tokens()` for every workspace. |

The token is never logged (httpx logs URLs, not bodies or headers) and never in a response, an
exception, an audit row or a job payload: apply runs in the request, not on the worker.
`test_sign_in_plans_creates_and_costs_load` checks the token, its payload and the code against
every response, every log line at DEBUG and the audit log, sync runs, connection, Azure
connection and sign-in rows, and that no sign-in row holds a token after apply.

### What apply makes, each an idempotent call

For a subscription, in this order. Role assignments come first, so a user who cannot assign
roles is stopped before anything is created.

| Step | Call (api-version) |
|---|---|
| Reader, Cost Management Reader on the subscription | `PUT {scope}/providers/Microsoft.Authorization/roleAssignments/{guid}` (2022-04-01), `principalType: ServicePrincipal` |
| Allow exports | `POST /subscriptions/{s}/providers/Microsoft.CostManagementExports/register` (2021-04-01) |
| Resource group `cloudoptics` | `PUT /subscriptions/{s}/resourcegroups/cloudoptics` (2021-04-01) |
| Storage account `co` + 22 hex | `PUT .../storageAccounts/{name}` (2026-09-01): StorageV2, Standard_LRS, `supportsHttpsTrafficOnly`, `minimumTlsVersion: TLS1_2`, `allowBlobPublicAccess: false`; a 202 is followed through `Location` and `Retry-After` |
| Private container `cloudoptics` | `PUT .../blobServices/default/containers/cloudoptics` (2026-09-01), `publicAccess: None` |
| Storage Blob Data Reader on the container | role assignment as above |
| Ownership tag | `PATCH .../providers/Microsoft.Resources/tags/default` (2021-04-01), `operation: Merge` |
| Daily FOCUS export `cloudoptics-focus` | `GET`, then `PUT .../providers/Microsoft.CostManagement/exports/cloudoptics-focus` (2026-06-01): `FocusCost`, `MonthToDate`, `Daily`, `Parquet`/`snappy`, `partitionData: true`, `OverwritePreviousReport`, dataset `1.0r2`, schedule from tomorrow 00:00 UTC for 5 years; an update sends the existing `eTag` |
| Run once | `POST .../exports/cloudoptics-focus/run` (2026-06-01) |

Re-running is safe. The role assignment name is a UUIDv5 of scope, role and principal
(Microsoft's advice), so a re-run PUTs the same assignment, and one made by hand under another
name (409 `RoleAssignmentExists`) counts as done. The storage name is derived from the workspace
and subscription, so a re-run reuses the account. A connection already in the workspace keeps its
ownership code. A failed step stops the run with a plain message; signing in again and pressing
Create finishes the rest without making anything twice (tested with a 500 on the container step,
and with two full runs in a row).

For an **EA or MCA billing account**, the export is at the billing account scope and the
subscription the user picks holds the storage. The subscription roles are replaced by a billing
role, plus Reader on the storage account (validation reads the tag). EA:
`PUT /providers/Microsoft.Billing/billingAccounts/{id}/billingRoleAssignments/{guid}` (2024-04-01,
EnrollmentReader `24f8edb6-1668-4659-b5e2-40bb5f3a7d7e`; the user needs the enrollment writer
role). MCA: `POST .../billingAccounts/{id}/createBillingRoleAssignment` (2024-04-01, billing
account reader `50000000-aaaa-bbbb-cccc-100000000002`; the user needs billing account owner).
Pay-as-you-go (MOSP) billing accounts are listed as not supported (no FOCUS export).

### Rights and plain errors

The user needs **Owner**, or **Contributor plus User Access Administrator or Role Based Access
Control Administrator** (`Microsoft.Authorization/roleAssignments/write`), on the subscription;
the plan says so. A 403 on a role assignment answers "Your account can't assign roles on this
subscription. Ask an Owner, or send this to your admin."; on another write, "Your account can't
create resources in this subscription. Ask an Owner, or send this to your admin."; on an EA or
MCA billing role, who can give it. "Send this to your admin" opens Deploy to Azure with our
object ID to paste.

### Ownership

The user's own sign-in, with rights on that subscription, proves control. We still set the tag
with the connection's code, so the existing ownership check and the one-verified-workspace rule
(ADR-017) work unchanged. Plan and apply also refuse a subscription another workspace has
verified, before anything is made.

### Our service principal's object ID

Role assignments need our service principal's object ID in the customer's directory. It is the
`oid` claim of our own app-only token there ("the verified identity of the user or service
principal", access token claims reference). The first consent has only just created the
principal, so a consent error is retried twice. If the claim is missing, the plan says so and
points to "Set it up yourself". A wrong value can only make Azure refuse the assignment
(`PrincipalNotFound`); it cannot grant anything else.

### Deploy to Azure (`infra/azure/cloudoptics-access.json`)

A subscription-scope ARM template (`subscriptionDeploymentTemplate.json#`) with the same
resources: the resource group; a nested deployment with the storage account (tag included), the
private container and Storage Blob Data Reader on it; Reader and Cost Management Reader on the
subscription (all `principalType: ServicePrincipal`, deterministic `guid()` names); and the FOCUS
export. Parameters: `principalId` (our object ID, shown on the page) and `ownershipCode`. Its
description states two limits: the subscription needs `Microsoft.CostManagementExports`
registered (a template cannot register a provider), and the export is run once by hand.

It is served **raw from this public GitHub repository** (`azure_template_url`), not from the
public site or the AWS template bucket (`cfn/v1`). Microsoft's Deploy to Azure page documents
three hosts: a GitHub raw URL, an Azure Storage blob (public or SAS) and a public Azure Repos
item. Our own site or the S3 bucket would be undocumented, and the portal fetches the template
cross-origin from the browser, which neither is set up for. GitHub raw is documented and needs
nothing new; Azure Storage would need a storage account of ours.

### Settings and the button

`azure_client_id` and the certificate are reused; the button shows only when both are set
(`GET .../signin` gives `enabled`), otherwise the manual path is all there is.
`azure_signin_redirect_url` (default `<app URL>/connect/azure/callback`), `azure_signin_location`
(default `westeurope`), `azure_template_url`, and `azure_signin_authorize_url` (empty; the E2E
stack points it at its stand-in page). No new secret.

### Checked against Microsoft's documentation (20 Nov 2026): findings and contradictions

| Topic | The docs | What we do |
|---|---|---|
| Refresh tokens | Issued only when `offline_access` is requested | Not requested, so none is ever issued |
| "Consent on behalf of your organization" | Shown to Privileged Role Administrator and above, off by default; user consent alone already creates the service principal | Not required (our permission is the user's own access); ticking it only spares other users the prompt |
| Reading `oid` from an access token | The claims reference documents `oid` for service principals, but the auth code flow page warns "Don't attempt to validate or read tokens for any API you don't own" | Read only as a hint Azure re-checks; an unreadable token gives a plain error and the manual path. The alternative, a Graph lookup of our own service principal, would need a Graph permission |
| Tags | `PUT .../tags/default` (Create Or Update At Scope) **replaces every tag**; `PATCH` with `operation: Merge` adds | PATCH Merge, so the customer's other tags stay (the brief said PUT) |
| Export update | "Update operation requires latest eTag"; the schedule start "must be in future"; API callers "may need to register" `Microsoft.CostManagementExports` | GET first and send the eTag; start tomorrow; register first |
| EA billing roles | The EA how-to says api-version `2019-10-01-preview`; the stable `2024-04-01` reference has `PUT billingRoleAssignments/{name}`, "supported only for billing accounts with agreement type Enterprise Agreement" | Stable 2024-04-01 |
| MCA billing roles | `POST createBillingRoleAssignment` (2024-04-01), for MCA and MPA; may answer 202 | POST; a 202 is followed |
| New principal | Set `principalType: ServicePrincipal` (2022-04-01 is the first stable version) to avoid `PrincipalNotFound` from replication delay; role changes take up to 10 minutes | Done; Check access can be run again while a check catches up |
| Required roles | Role assignment needs `roleAssignments/write` (Owner, User Access Administrator, RBAC Administrator); exports need Owner or Contributor on a subscription | As the plan states |
| Pre-checking the user's rights | `Permissions - List` is documented for a resource group, which does not exist yet | No pre-check: the role assignments run first instead |
| Publisher verification | Since November 2020, with risk-based step-up consent on, users can't consent to most unverified multi-tenant apps registered after 8 Nov 2020; admins can limit user consent to verified publishers | **Pending**: customers in such tenants are blocked (an admin can still consent, or use Deploy to Azure) until the founder completes the Microsoft AI Cloud Partner Program enrolment |
| Deploy to Azure hosting | GitHub raw, Azure Storage, Azure Repos | GitHub raw (above) |

### Owner steps for the sign-in (nothing applied)

7. **Redirect URI.** Entra ID -> App registrations -> Cloudoptics -> Authentication -> Web ->
   add `https://cloudoptics.cloudboosta.com/app/connect/azure/callback` (for staging, the staging
   app URL + `/connect/azure/callback`). It must match exactly. Keep the existing consent redirect.
8. **Delegated permission.** API permissions -> Add a permission -> Azure Service Management ->
   Delegated permissions -> `user_impersonation` -> Add permissions. No admin consent is needed in
   our own directory; customers consent when they sign in.
9. **Publisher verification** (founder): enrol in the Microsoft AI Cloud Partner Program, add and
   verify `cloudboosta.com` in our Entra directory, set it as the app's publisher domain, then
   App registrations -> Cloudoptics -> Branding & properties -> add the verified Partner One ID.
   Until then, tenants that allow consent only to verified publishers block the sign-in.
10. Nothing else: the certificate from step 4 also signs the code redemption.

## Alternatives

- **Client secret.** Rejected: a long-lived shared secret.
- **Option (b), federated credential with our own issuer.** Deferred to production (above).
- **Azure SDK (`azure-identity`, `azure-storage-blob`).** Not needed: four REST calls and a JWT;
  adding them would pull a large dependency tree into the lockfile for no gain.
- **Ownership by the storage account named in the form.** Rejected: anyone could name another
  customer's account; the tag is checked on the account the scope's own export writes to.
- **One connection over several subscriptions without a billing account.** Each subscription's
  FOCUS export is separate; one connection per subscription keeps "one export, one connection".

## Checked against Microsoft's documentation (20 Nov 2026)

Every call was checked against the pages under Sources before the PR; where they disagreed with
what had been built from memory, the code now follows the docs:

| Built first | Documentation | Changed to |
|---|---|---|
| Exports list `2023-07-01-preview`, Query `2023-11-01` | Latest stable Cost Management version is `2026-06-01` (REST reference, specs repo) | `2026-06-01` for both |
| Resource Graph `2022-10-01`, Advisor `2023-01-01`, Storage `2023-05-01` | Latest stable: `2024-04-01`, `2026-10-01`, `2026-09-01` | Pinned to those (`client.API`) |
| No retry on throttling | ARM answers 429 with `Retry-After`; the Query API also sends `x-ms-ratelimit-microsoft.costmanagement-qpu-retry-after` (QPU quotas per tenant) | `_send` waits as told and retries 3 times (429 and 503) |
| Query `nextLink` posted with `api-version` added again | `nextLink` is a full URL with its own `api-version` and `$skiptoken`; a query can answer 204 | `nextLink` sent as given; 204 reads as no rows |
| Rows without a subscription blocked the month (`nulls` error) | Improved exports leave the subscription null for unused reservations, savings plans and rounding | Counted against the connection's own account; only a missing charge period blocks |
| `x_SkuMeterName` only | FOCUS 1.2 renames it `SkuMeter` (`x_SkuMeterName` deprecated) | Either column |
| Dates assumed with seconds | FOCUS 1.0 writes `2024-01-01T00:00Z`, 1.0r2 adds `:00` | Both parsed (test) |
| AADSTS code parsed from `error_description` only | Token errors carry `error_codes` | `error_codes[0]` first |
| Billing-account role "Billing account reader" | EA: an app gets **EnrollmentReader** only through the billing role assignments API; MCA: billing account **Reader** | Portal steps and script comments say so |
| `az storage account list --query` with a backtick literal | (JMESPath raw strings) | A quoted raw string |
| Monitor aggregation `Average,Maximum` | Examples use `average,maximum`; each metric has its own `errorCode` | Lower case; failed metrics skipped |
| Pay-as-you-go subscriptions as a test account | MOSP subscriptions don't support FOCUS exports | Owner step 6: EA or MCA |

Matched the docs as built: the client assertion (PS256, `x5t#S256`, `aud` = the token endpoint,
`iss` = `sub` = client ID, short `exp`), the token request, the admin consent URL and its
`admin_consent=True` / `error` redirects, the export folder layout
(`<directory>/<export>/<YYYYMMDD-YYYYMMDD>/<run id>/`) and `manifest.json` fields
(`runInfo.runId`, `startDate`, `submittedTime`, `blobs[].blobName`, `dataRowCount`), the
`FocusCost` export type and `deliveryInfo.destination` fields, Parquet/snappy and CSV/gzip, the
List Blobs XML and `NextMarker` paging, the Resource Graph `$skipToken` paging and `data`, the
Advisor `$filter=Category eq 'Cost'`, `resourceMetadata.resourceId` and `nextLink`,
`Percentage CPU`, the role names (Reader, Cost Management Reader, Storage Blob Data Reader), Graph
`PATCH /applications/{id}` with `Application.ReadWrite.OwnedBy` (it replaces the whole
`keyCredentials` collection), and the GitHub federated credential (issuer
`https://token.actions.githubusercontent.com`, subject `repo:<org>/<repo>:environment:<name>`,
audience `api://AzureADTokenExchange`). The fake Azure answers in these documented shapes.

Not documented, read defensively: Advisor's `extendedProperties` is an open object; the keys used
(`savingsAmount`, `annualSavingsAmount`, `savingsCurrency`, `targetSku`) are what Advisor returns
for the VM right-size type `e10b1381-5f0a-47ff-8c7b-37bd13d7c974`, and a missing key falls back to
the bill. Advisor's savings use retail prices (documented), so AZ5 prefers the bill's cost. The
FOCUS schema page does not state the form of `SubAccountId`; both `/subscriptions/<guid>` and a
bare GUID are read. An EA billing account can span directories (documented); the scan covers only
subscriptions in the consenting directory.

## Sources (all read 20 Nov 2026)

Connect Azure by signing in:

- Authorization code flow (parameters, `prompt=consent`, PKCE, certificate redemption, refresh token only with `offline_access`, the token-reading warning): https://learn.microsoft.com/en-us/entra/identity-platform/v2-oauth2-auth-code-flow
- Permissions and consent: https://learn.microsoft.com/en-us/entra/identity-platform/permissions-consent-overview
- Consent experience ("Consent on behalf of your organization", unverified publisher): https://learn.microsoft.com/en-us/entra/identity-platform/application-consent-experience
- Multitenant apps (`/organizations`, first consent creates the service principal, `prompt=consent`): https://learn.microsoft.com/en-us/entra/identity-platform/howto-convert-app-to-be-multi-tenant
- Access token claims (`oid`, `tid`, `idtyp`): https://learn.microsoft.com/en-us/entra/identity-platform/access-token-claims-reference
- Publisher verification: https://learn.microsoft.com/en-us/entra/identity-platform/publisher-verification-overview
- Role Assignments - Create (2022-04-01): https://learn.microsoft.com/en-us/rest/api/authorization/role-assignments/create?view=rest-authorization-2022-04-01
- Assign roles with the REST API (required roles, `principalType` for new principals): https://learn.microsoft.com/en-us/azure/role-based-access-control/role-assignments-rest
- Troubleshoot Azure RBAC (AuthorizationFailed, PrincipalNotFound, deterministic names, 10 minutes): https://learn.microsoft.com/en-us/azure/role-based-access-control/troubleshooting
- Built-in roles (IDs): https://learn.microsoft.com/en-us/azure/role-based-access-control/built-in-roles and https://learn.microsoft.com/en-us/azure/role-based-access-control/built-in-roles/management-and-governance
- Permissions - List For Resource Group (considered for a pre-check; the group must exist first): https://learn.microsoft.com/en-us/rest/api/authorization/permissions/list-for-resource-group?view=rest-authorization-2022-04-01
- Exports - Create Or Update (2026-06-01: eTag, FocusCost, future start, provider registration): https://learn.microsoft.com/en-us/rest/api/cost-management/exports/create-or-update?view=rest-cost-management-2026-06-01
- Exports - Execute (2026-06-01): https://learn.microsoft.com/en-us/rest/api/cost-management/exports/execute?view=rest-cost-management-2026-06-01
- Storage Accounts - Create (202, `Location`, defaults): https://learn.microsoft.com/en-us/rest/api/storagerp/storage-accounts/create?view=rest-storagerp-2025-08-01
- Blob Containers - Create (2026-09-01): https://learn.microsoft.com/en-us/rest/api/storagerp/blob-containers/create?view=rest-storagerp-2026-09-01
- Resource Groups - Create Or Update (2021-04-01): https://learn.microsoft.com/en-us/rest/api/resources/resource-groups/create-or-update
- Providers - Register (2021-04-01): https://learn.microsoft.com/en-us/rest/api/resources/providers/register
- Tags - Update At Scope (Merge versus Replace): https://learn.microsoft.com/en-us/rest/api/resources/tags/update-at-scope
- Subscriptions - List (2022-12-01): https://learn.microsoft.com/en-us/rest/api/resources/subscriptions/list
- Billing Accounts - List (2024-04-01, agreement types): https://learn.microsoft.com/en-us/rest/api/billing/billing-accounts/list?view=rest-billing-2024-04-01
- EA roles for service principals (EnrollmentReader, enrollment writer): https://learn.microsoft.com/en-us/azure/cost-management-billing/manage/assign-roles-azure-service-principals
- Billing Role Assignments - Create Or Update By Billing Account (EA, 2024-04-01): https://learn.microsoft.com/en-us/rest/api/billing/billing-role-assignments/create-or-update-by-billing-account?view=rest-billing-2024-04-01
- Billing Role Assignments - Create By Billing Account (MCA, 2024-04-01): https://learn.microsoft.com/en-us/rest/api/billing/billing-role-assignments/create-by-billing-account?view=rest-billing-2024-04-01
- MCA billing roles (role IDs, who may assign): https://learn.microsoft.com/en-us/azure/cost-management-billing/manage/understand-mca-roles
- Deploy to Azure button (documented hosts): https://learn.microsoft.com/en-us/azure/azure-resource-manager/templates/deploy-to-azure-button
- Subscription deployments (schema, nested resource group deployment, roles): https://learn.microsoft.com/en-us/azure/azure-resource-manager/templates/deploy-to-subscription
- Improved exports tutorial (FOCUS scopes, MOSP, roles, managed identity, Run now): https://learn.microsoft.com/en-us/azure/cost-management-billing/costs/tutorial-improved-exports

The manual path and the plug-in:

- Certificate credentials (assertion format): https://learn.microsoft.com/en-us/entra/identity-platform/certificate-credentials
- Client credentials flow, admin consent, token request and errors: https://learn.microsoft.com/en-us/entra/identity-platform/v2-oauth2-client-creds-grant-flow
- Federated identity credential for GitHub Actions: https://learn.microsoft.com/en-us/entra/workload-id/workload-identity-federation-create-trust
- Graph, update application (keyCredentials): https://learn.microsoft.com/en-us/graph/api/application-update?view=graph-rest-1.0
- Cost Management exports (layout, manifest, formats, FOCUS limits, MOSP): https://learn.microsoft.com/en-us/azure/cost-management-billing/costs/tutorial-improved-exports
- FOCUS dataset schema (1.0, 1.0r2, 1.2-preview): https://learn.microsoft.com/en-us/azure/cost-management-billing/dataset-schema/cost-usage-details-focus
- Exports - List (2026-06-01): https://learn.microsoft.com/en-us/rest/api/cost-management/exports/list
- Query example (2026-06-01): https://github.com/Azure/azure-rest-api-specs/blob/main/specification/cost-management/resource-manager/Microsoft.CostManagement/CostManagement/stable/2026-06-01/examples/SubscriptionQueryGrouping.json
- Query API QPU throttling headers: https://learn.microsoft.com/en-us/azure/cost-management-billing/costs/manage-automation
- Scopes and roles (RBAC, EA, MCA, individual): https://learn.microsoft.com/en-us/azure/cost-management-billing/costs/understand-work-scopes
- EA roles for service principals (EnrollmentReader): https://learn.microsoft.com/en-us/azure/cost-management-billing/manage/assign-roles-azure-service-principals
- Advisor, Recommendations - List (2026-10-01): https://learn.microsoft.com/en-us/rest/api/advisor/recommendations/list
- Advisor cost recommendations (type IDs): https://learn.microsoft.com/en-us/azure/advisor/advisor-reference-cost-recommendations
- Advisor VM right-size and shutdown criteria: https://learn.microsoft.com/en-us/azure/advisor/advisor-cost-recommendations
- Resource Graph, Resources (2024-04-01): https://learn.microsoft.com/en-us/rest/api/azureresourcegraph/resourcegraph/resources/resources
- Monitor, Metrics - List (2023-10-01): https://learn.microsoft.com/en-us/rest/api/monitor/metrics/list
- VM metrics (`Percentage CPU`): https://learn.microsoft.com/en-us/azure/azure-monitor/reference/supported-metrics/microsoft-compute-virtualmachines-metrics
- List Blobs (paging, Storage Blob Data Reader): https://learn.microsoft.com/en-us/rest/api/storageservices/list-blobs
- ARM throttling (429, Retry-After): https://learn.microsoft.com/en-us/azure/azure-resource-manager/management/request-limits-and-throttling
- Stable API versions: https://github.com/Azure/azure-rest-api-specs (specification/cost-management, advisor, resourcegraph, storage, billing, resources)

## References

Sources above; multi-cloud market research §4, codebase assessment §B, ADR-007 amendment, ADR-017, ADR-018.
