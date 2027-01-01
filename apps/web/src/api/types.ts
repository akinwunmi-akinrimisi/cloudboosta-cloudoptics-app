// Mirrors the API's camelCase JSON (docs/09 §3). Generated OpenAPI types replace these
// once the contract stabilises (ADR-005).
import type { RateBasis, RateView, ViewCurrency } from '../lib/currency'
import type { Shown } from '../lib/money'
import type { ShowItem } from '../lib/shownStore'
import type {
  AnswersInput,
  ConnectionGroups,
  GroupAction,
  GroupAnswers,
  GroupCreate,
  GroupDetail,
  GroupEdit,
  ApplicationCosts,
  Diagram,
  MapAccess,
  MapCosts,
  MapCoverage,
  MapRefresh,
  MapSettings,
  MapSettingsSaved,
  MapUpdate,
  SplitData,
  SplitInput,
  SplitSaved,
} from './costmap'
import type { DayRate, DeployApi, PillarLine, SourceLine, WaId } from './deploy'
import type { PartnerApi } from './partners'
import type { RateDeskApi } from './rates'

export type Role = 'admin' | 'member' | 'viewer'

/** A Cloudoptics staff member's active break-glass grant: read-only until `expiresAt`. */
export interface SupportSession {
  grantId: string
  expiresAt: string
}

export interface Membership {
  tenantId: string
  tenantName: string
  role: Role
  /** Set for a workspace staff reads under support access (role viewer). */
  support?: SupportSession | null
}

export interface Me {
  id: string
  email: string
  displayName: string | null
  /** The currency this person reads every amount in (PRD v2 CUR AC1-AC3); USD to start with. */
  currency: ViewCurrency
  /** The basis picked for the paid-in currency (FXT AC3); null: the default (rate paid once entered). */
  fxBasis?: RateBasis | null
  memberships: Membership[]
  /** Cloudoptics staff (platform admins): the support access tool is shown. */
  staff?: boolean
}

/** One month's rate paid (FXT AC2): local currency per 1 USD, from the bank or card statement. */
export interface RatePaid {
  month: string
  currency: string
  /** Local per 1 USD, six places, as the API sent it (a decimal string, never a float). */
  rate: string
  /** Who entered it (null once they have left the workspace) and when. */
  enteredBy: string | null
  enteredAt: string
}

export interface RatesPaid {
  /** The currency the workspace's bills are paid in. */
  currency: string
  canEdit: boolean
  months: RatePaid[]
}

/** A month's official average in the paid-in currency, next to the rate an admin types (review r2 item 6). */
export interface OfficialAverage {
  month: string
  currency: string
  /** Local per 1 USD, six places; null when no day of the month has an official rate. */
  rate: string | null
}

/** The API's code for a rate paid more than 50% from the month's official average (409): confirm to save it. */
export const RATE_FAR = 'rate_far_from_official'

export type SupportGrantStatus = 'active' | 'ended' | 'expired'

/** Staff break-glass access to one workspace (internal tool, /staff). */
export interface SupportGrant {
  id: string
  tenantId: string
  tenantName: string
  staffEmail: string
  staffName: string | null
  justification: string
  ticketRef: string
  createdAt: string
  expiresAt: string
  endedAt: string | null
  endedByEmail: string | null
  status: SupportGrantStatus
  /** Requests made under the grant (each one is recorded). */
  requests: number
}

export interface SupportGrantRequest {
  tenantId: string
  justification: string
  /** The support ticket (required, docs/11b §7.4). */
  ticketRef: string
  /** 15 to 120 minutes; 60 by default. */
  durationMinutes: number
}

export interface Tenant {
  id: string
  name: string
  countryCode: string
  /** The currency the workspace's bills are paid in (CUR AC9); not what anyone reads. */
  paidInCurrency: string
  timeZone: string
  mfaRequired: boolean
  status: string
  createdAt: string
  role: Role
  /** S5b deployment advice is on for this workspace; every S5b screen needs it (plan PR 10a review I3). */
  deployAdvice?: boolean
  /**
   * The team day rate (plan Task 20); both null when none is set, and there is no default. Left
   * out by an API that does not have it yet, so the screen shows nothing of it.
   */
  engineerDayCost?: DayRate['engineerDayCost']
  engineerDayCurrency?: DayRate['engineerDayCurrency']
  /** The report's wording by Claude is on for this workspace (plan Task 26; admin setting). */
  narrativeEnabled?: boolean
  /** Real resource names are put back into the report's wording after it is checked (X2). */
  narrativeRealNames?: boolean
  /** The budget guardrail check is on for this deployment (PRD v2 GRD, ADR-026); the Overview needs it. */
  guardrailCheck?: boolean
  /** The data-location map and region planner are on for this deployment (PRD v2 LOC, ADR-035). */
  dataLocation?: boolean
  /** Jira issues from recommendations are on for this deployment (PRD v2 4b-JIRA, ADR-033). */
  jiraIssues?: boolean
  /** The founder weekly review replaces the weekly digest for this deployment (PRD v2 REV, ADR-038). */
  weeklyReview?: boolean
  /** Plans and billing are on for this deployment (PRD v2 4a, ADR-032); Settings shows the page only then. */
  billing?: boolean
}

// --- Plans and billing (PRD v2 4a, ADR-032; apps/api/src/cloudoptics/billing/routes.py) ---

export type Plan = 'free' | 'starter' | 'growth' | 'scale'
export type PaidPlan = Exclude<Plan, 'free'>
export type BillingCurrency = 'USD' | 'GBP' | 'NGN'
export type BillingInterval = 'month' | 'year'

/** A flat price: a decimal string in the currency's minor unit, formatted only. */
export interface PlanPrice {
  amount: string
  currency: BillingCurrency
  interval: BillingInterval
  /** The design partners' launch price. */
  partner: boolean
}

/**
 * Why a plan cannot be chosen now: the plan you have (or the one running to the end of its paid
 * period), the workspace is being deleted, an invoice is unpaid, the plan is set to end, a change
 * is waiting to start or being made, below your spend band, or no price in this currency.
 */
export type PlanUnavailable =
  | 'current'
  | 'deleting'
  | 'past_due'
  | 'ending'
  | 'change_scheduled'
  | 'change_pending'
  | 'below_band'
  | 'no_price'

export interface PlanOffer {
  plan: Plan
  /** Feature keys (billing/catalogue.py FEATURES). */
  features: string[]
  prices: PlanPrice[]
  /** Why it cannot be chosen now (the API refuses it): see `PlanUnavailable`. */
  unavailable: PlanUnavailable | null
}

export interface Billing {
  plan: Plan
  /** The plan whose features apply now (a downgraded or canceled plan is kept to the end of the paid period). */
  effectivePlan: Plan
  status: 'free' | 'trialing' | 'active' | 'past_due' | 'canceled'
  provider: 'stripe' | 'paystack' | null
  currency: BillingCurrency
  interval: BillingInterval | null
  periodEnd: string | null
  cancelAtPeriodEnd: boolean
  keptPlan: Plan | null
  keptUntil: string | null
  pastDueUntil: string | null
  scheduledChange: { plan: PaidPlan; startsAt: string | null } | null
  designPartner: boolean
  designPartnerUntil: string | null
  nairaPriceLockedUntil: string | null
  /** A Paystack plan change is being made (its calls to Paystack have not finished). */
  changePending: boolean
  checkoutOpen: boolean
  /** The average of the last three full months of AWS spend, in US dollars (a decimal string). */
  band: { averageUsd: string; months: number; plan: Plan; over: boolean; appliesFrom: string | null }
  /** `cloudAccounts` null: no limit. */
  limits: { cloudAccounts: number | null; cloudAccountsUsed: number }
  plans: PlanOffer[]
  /** The prices are examples (test mode): the real ones are not set yet. */
  placeholderPrices: boolean
}

export interface Invoice {
  provider: 'stripe' | 'paystack'
  ref: string
  number: string | null
  status: 'draft' | 'open' | 'paid' | 'uncollectible' | 'void' | 'failed'
  currency: BillingCurrency
  amountDue: string
  amountPaid: string
  periodStart: string | null
  periodEnd: string | null
  issuedAt: string
}

/** The provider's hosted checkout page: the browser goes there to pay. */
/** What a plan change will do, shown for the admin to confirm before it is made (WCAG 2.2 SC 3.3.4). */
export interface PlanPreview {
  plan: PaidPlan
  upgrade: boolean
  /** `now`: charged now and applied once paid (a Stripe upgrade); `period_end`: nothing now, the new plan from `startsAt`. */
  when: 'now' | 'period_end'
  /** Charged now: Stripe's own invoice preview (a decimal string). */
  amountDue: string
  /** The new plan's price per interval (a decimal string). */
  newAmount: string
  currency: BillingCurrency
  /** Sent back with the change, so the charge is the amount shown. */
  prorationDate: number | null
  startsAt: string | null
}

export interface CheckoutStart {
  checkoutId: string
  url: string
}

export type CheckStatus = 'ok' | 'warning' | 'error' | 'skipped'

export interface PermissionCheck {
  id: string
  label: string
  status: CheckStatus
  message: string
  hint: string | null
}

/** The cloud a connection, account or finding belongs to. Only AWS is live today. */
export type Provider = 'aws' | 'gcp' | 'azure' | 'digitalocean'

export type ConnectionStatus = 'pending' | 'validating' | 'healthy' | 'degraded' | 'failed' | 'disconnected'

export interface Connection {
  id: string
  awsAccountId: string
  /** The cloud provider; absent from older payloads, which are all AWS. */
  provider?: Provider
  accountType: 'management' | 'standalone'
  roleArn: string
  status: ConnectionStatus
  createCurExport: boolean
  curBucket: string | null
  curPrefix: string | null
  curExportArn: string | null
  permissionChecks: PermissionCheck[]
  lastError: Record<string, string> | null
  lastValidatedAt: string | null
  createdAt: string
  /** ``cloudoptics-access`` once on the single stack; the older billing stack's name before. */
  stackName: string
  /** The single stack's version as last reported; null while on the older stacks. */
  stackVersion: string | null
  /** ``oauth``: a DigitalOcean sign-in (Reconnect, not Replace token). Absent from older payloads. */
  credentialType?: 'static' | 'oauth'
  /** The application map (ADR-023); absent from older payloads, which read as 'off'. */
  mapAccess?: MapAccess
}

/** Whether "Connect DigitalOcean" (sign in) is set up; without it only the token paste is offered. */
export interface DigitalOceanOAuthConfig {
  enabled: boolean
}

/** A Jira Cloud site (PRD v2 4b-JIRA, ADR-033). `id` is Atlassian's cloud ID. */
export interface JiraSite {
  id: string
  name: string
  url: string
}

/** GET /v1/tenants/{t}/integrations/jira: whether issues can be created, and where they go. */
export interface JiraStatus {
  /** False until the Atlassian app's client ID and secret are set on this Cloudoptics. */
  configured: boolean
  status: 'not_connected' | 'connected' | 'reconnect'
  site: JiraSite | null
  sites: JiraSite[]
  project: { id: string; key: string; name: string } | null
  issueType: { id: string; name: string } | null
  ready: boolean
  connectedAt: string | null
  /** The admin whose Atlassian sign-in is used, while they are a member. */
  connectedBy: string | null
  /** The sign-in or the last renewal: Atlassian ends a grant unused for 90 days. */
  lastUsedAt: string | null
  /** Atlassian refused the last renewal without saying the grant is gone: still connected (the
   *  tokens are kept), but an admin is asked to connect Jira again. */
  accessRefused: boolean
}

/** A recommendation's Jira issue: one per recommendation and site. */
export interface JiraIssueLink {
  id: string
  recommendationId: string
  siteUrl: string
  status: 'queued' | 'sending' | 'created' | 'failed'
  issueKey: string | null
  issueUrl: string | null
  /** jira_refused, unconfirmed, reconnect, rate_limited, unavailable, site_changed, not_connected,
   *  not_prepared, bad_description */
  errorCode: string | null
  requestedAt: string
  createdAt: string | null
}

export type JiraMethod = 'GET' | 'POST' | 'PUT' | 'DELETE'

/** Jira (behind the workspace's `jiraIssues` flag). Admins connect; members create issues. The nine
 *  calls live in the lazy Jira chunk (pages/jira/api.ts); this one reaches only the Jira routes:
 *  /v1/tenants/{t}/integrations/jira… and /v1/tenants/{t}/recommendations/{r}/jira-issue. */
export interface JiraApi {
  jiraCall<T>(method: JiraMethod, path: string, body?: unknown): Promise<T>
}

export const ACCESS_STACK_NAME = 'cloudoptics-access'

export interface ConnectionSetup {
  connection: Connection
  externalId: string
  /** Null until the templates are hosted in our S3 bucket (CloudFormation quick-create needs S3). */
  quickCreateUrl: string | null
  templateUrl: string
  templateDownloadUrl: string
  resourceTemplateUrl: string
  resourceTemplateDownloadUrl: string
  /** One-click CloudFormation link for the resource read-only stack; null like quickCreateUrl. */
  resourceQuickCreateUrl: string | null
  /** Management connections: one stack that rolls the role out to every member account (StackSet). */
  resourceStacksetQuickCreateUrl: string | null
  resourceStacksetDownloadUrl: string
  stackRegion: string
  principalArn: string
  /** One-click link to the single stack for this connection (move or set up again). */
  accessQuickCreateUrl: string | null
  accessTemplateUrl: string
  accessTemplateDownloadUrl: string
  callbackUrl: string
  connectionRef: string
  latestStackVersion: string
  /** True while on the older stacks, or when the single stack is older than the latest. */
  updateAvailable: boolean
  /** The update only adds optional things (split cost data, map scaling reads): nothing is lost by staying. */
  updateOptional?: boolean
  /** The server's sentence for an optional update. */
  updateNote?: string | null
  /** The optional update brings the split cost data switch (the page links to it). */
  updateAddsSplit?: boolean
  /** The stack's page in the AWS console (Update and Delete are there). */
  stackConsoleUrl: string
  /** AWS's Update stack page with the latest template already chosen. */
  stackUpdateUrl: string
}

/** A one-click link made before the AWS account is known; the stack reports the account. */
export interface ConnectionIntent {
  id: string
  status: 'waiting' | 'connected'
  connectionId: string | null
  /** Why the stack's report was refused (for example, the account is already connected). */
  error: string | null
  /** After this an unused link no longer connects an account (7 days after it was made). */
  expiresAt?: string | null
}

export interface IntentSetup {
  intent: ConnectionIntent
  /** Null when quick-create links are off: set the stack up by hand with the values below. */
  quickCreateUrl: string | null
  templateUrl: string
  templateDownloadUrl: string
  externalId: string
  principalArn: string
  resourceTemplateUrl: string
  callbackUrl: string
  connectionRef: string
  stackRegion: string
  /** The stack's TenantId parameter (a connect-invite page does not know its workspace otherwise). */
  tenantId?: string | null
}

/** Azure: what a connection reads, a list of subscriptions or a whole billing account. */
export type AzureScopeType = 'subscription' | 'billing_account'

export interface AzureConnection {
  id: string
  provider: 'azure'
  status: ConnectionStatus
  /** The Microsoft Entra directory (tenant) ID. */
  directoryId: string
  scopeType: AzureScopeType
  /** ARM scope, e.g. "/subscriptions/<id>" or "/providers/Microsoft.Billing/billingAccounts/<id>". */
  scope: string
  subscriptionIds: string[]
  billingAccountId: string | null
  storageAccount: string
  container: string
  exportPath: string
  permissionChecks: PermissionCheck[]
  lastError: Record<string, unknown> | null
  lastValidatedAt: string | null
  createdAt: string
}

export interface AzureConnectionCreate {
  directoryId: string
  scopeType: AzureScopeType
  /** Exactly one when scopeType is 'subscription'; optional subscriptions to scan for a billing account. */
  subscriptionIds: string[]
  billingAccountId: string | null
  storageAccount: string
  container: string
  /** Folder inside the container; '' for the top, no leading slash. */
  exportPath: string
}

/** What the person does in Azure: consent, role assignments and the FOCUS cost export. */
export interface AzureConnectionSetup {
  connection: AzureConnection
  /** Cloudoptics' multi-tenant app (client) ID. */
  clientId: string
  consentUrl: string
  /** The storage account tag that proves the account is the customer's, and its value. */
  ownershipTag: string
  ownershipCode: string
  /** Multi-line az CLI script that assigns the read-only roles and sets the tag. */
  roleAssignmentCommand: string
  portalRoleSteps: string[]
  exportPortalUrl: string
  exportSteps: string[]
}

/** "Connect Azure" (sign in with Microsoft): shown when the API has the app configured. */
export interface AzureSignInConfig {
  enabled: boolean
  /** The portal's "Deploy to Azure" link for the template (the other way, for admins). */
  deployUrl: string
  templateUrl: string
}

/** Back from Microsoft: what the signed-in user can pick. `session` is a random handle, never the token. */
export interface AzureSignInScopes {
  session: string
  directoryId: string
  subscriptions: { id: string; name: string; state: string }[]
  billingAccounts: { id: string; name: string; agreement: string; supported: boolean }[]
}

export interface AzureSignInPick {
  scopeType: AzureScopeType
  /** The subscription to connect, or (for a billing account) where the storage account goes. */
  subscriptionId: string
  billingAccountId?: string | null
}

export interface AzurePlanStep {
  id: string
  label: string
  /** The Azure resource ID it creates or changes. */
  target: string
}

/** Exactly what Create will make, shown before anything changes. */
export interface AzureSignInPlan {
  scope: string
  scopeType: AzureScopeType
  subscriptionId: string
  billingAccountId: string | null
  location: string
  principalId: string
  resourceGroup: string
  storageAccount: string
  container: string
  exportName: string
  steps: AzurePlanStep[]
  needs: string
  deployUrl: string
}

export interface AzureStepResult extends AzurePlanStep {
  status: 'pending' | 'running' | 'done' | 'failed'
  result: string | null
  at: string | null
}

export interface AzureSignInApplied {
  status: 'done' | 'failed'
  code: string | null
  message: string | null
  /** Every call made, in order: the log shown to the customer. */
  steps: AzureStepResult[]
  connection: AzureConnection | null
}

export interface ConnectionCreate {
  awsAccountId: string
  accountType: 'management' | 'standalone'
  createCurExport: boolean
}

/** Which BigQuery billing export a Google Cloud connection reads. */
export type GcpExportKind = 'focus_export' | 'focus_view'

/** POST /connections/gcp: where the customer's billing export lives. */
export interface GcpConnectionCreate {
  billingAccountId: string
  exportProjectId: string
  exportDatasetId: string
  exportTableId: string
  exportKind: GcpExportKind
  /** Runs (and pays for) the queries; empty: Cloudoptics' own project. */
  queryProjectId?: string | null
  datasetLocation?: string | null
}

export interface GcpSettings {
  billingAccountId: string
  exportProjectId: string
  exportDatasetId: string
  exportTableId: string
  exportKind: GcpExportKind
  /** The customer's own query project, or null: Cloudoptics runs (and pays for) the queries. */
  queryProjectId: string | null
  datasetLocation: string | null
}

export interface GcpCommand {
  /** 'dataset', 'jobs' or 'projects'. */
  id: string
  title: string
  command: string
  optional: boolean
}

/** Google Cloud console pages for the wizard's steps. */
export interface GcpLinks {
  billingExport: string
  dataset: string
  iamProject: string
  iamAny: string
}

export interface GcpRole {
  role: string
  title: string
}

/** The clicks that give Cloudoptics read access to the export (no commands needed). */
export interface GcpSetup {
  /** provider 'gcp'; awsAccountId holds the billing account ID, roleArn the service account. */
  connection: Connection
  settings: GcpSettings
  /** This connection's own Cloudoptics account ('' while Google Cloud is switched off). */
  serviceAccount: string
  links: GcpLinks
  /** Step 3's roles; BigQuery Job User only when the customer runs the queries. */
  roles: GcpRole[]
  customerPaysQueries: boolean
  /** The same steps as commands ("Prefer commands?"). */
  commands: GcpCommand[]
  /** False until Google Cloud connections are switched on for this environment. */
  enabled: boolean
}

export interface AuthConfig {
  mode: 'dev' | 'oidc'
  configured: boolean
  provider: 'workos' | 'oidc' | null
  issuer: string | null
  clientId: string | null
}

/** How a sign-in starts: on the sign-up screen, and with state to get back afterwards. */
export interface SignInOptions {
  signUp?: boolean
  state?: Record<string, unknown>
}

/** An external identity provider session (WorkOS AuthKit) the HTTP client can use. */
export interface AuthProvider {
  signedIn: boolean
  getToken(): Promise<string>
  signIn(options?: SignInOptions): Promise<void>
  signOut(): void
}

/** cur: the Cost and Usage Report; cost_explorer: provisional figures until it arrives. */
export type CostSource = 'cur' | 'cost_explorer'

/**
 * Month to date + dailyRunRate (the last runRateDays days of bills, before tax and monthly
 * charges) x the days left + monthlyCharges (once-a-month charges such as AWS Support not billed yet).
 */
export interface MonthEndForecast {
  amount: number
  method: 'run_rate'
  daysCovered: number
  daysInMonth: number
  runRateDays: number
  dailyRunRate: number
  monthlyCharges: number
}

/** USD forecasts; quote is today's rate for the workspace currency, which a scenario moves. */
export interface CostForecast {
  status: 'no_data' | 'ready'
  currency: string
  basis: 'official' | 'market' | 'paid'
  dataThrough: string | null
  quote: FxQuote | null
  monthEnd: { month: string; forecast: MonthEndForecast; low: number; high: number } | null
  /** The next three months: a bounded straight line through the last 90 days (run_rate under 28 days). */
  months: { month: string; amount: number; low: number; high: number; method: 'trend' | 'run_rate' }[]
  monthlyChargesUsd: number
  taxShare: number
  trendDays: number
  /**
   * Last month against the month before, each day at its own rate: change = usage + FX effect.
   * Local amounts are decimal strings rounded once by the API; rates are the months' averages
   * (words only).
   */
  decomposition: {
    month: string
    previousMonth: string
    usd: number
    previousUsd: number
    /** usd less previousUsd, a decimal string worked out by the API (never subtracted here). */
    changeUsd: string
    local: string | null
    previousLocal: string | null
    rate: string | null
    previousRate: string | null
    usageEffect: string | null
    fxEffect: string | null
  } | null
}

export interface CostContributor {
  serviceCode: string
  serviceName: string
  region: string | null
  usd: number
  previousUsd: number
  changeUsd: number
  /** null: nothing on the same days last month. */
  changePercent: number | null
  usageType: string | null
  usageTypeChangeUsd: number
  /** In USD; the page words it in the viewer's currency. */
  sentence: string
  /** The change, each day at its own rate, rounded once by the API (CUR AC7). */
  changeShown?: Shown | null
}

/** Month to date against the same days last month, by service and region (usage and purchases). */
export interface CostChanges {
  status: 'no_data' | 'ready'
  month: string | null
  current: { from: string; to: string } | null
  previous: { from: string; to: string } | null
  usd: number
  previousUsd: number
  changeUsd: number
  rises: CostContributor[]
  falls: CostContributor[]
  /** The period's spend and its change, each day at its own rate (CUR AC7). */
  usdShown?: Shown | null
  changeShown?: Shown | null
}

export interface CostSummary {
  /**
   * no_connection: nothing connected; waiting: connected, nothing loaded yet;
   * provisional: no Cost and Usage Report for the month yet, figures from Cost Explorer.
   */
  status: 'no_connection' | 'waiting' | 'provisional' | 'ready'
  source: CostSource | null
  /** The UTC month the totals cover, YYYY-MM. */
  month: string
  currency: 'USD'
  /** Last day (UTC) with cost data, YYYY-MM-DD. */
  dataThrough: string | null
  lastLoadAt: string | null
  lastLoadStatus: 'succeeded' | 'failed' | 'superseded' | null
  /** Amortised (effective) cost after credits, plus the invoiced (billed) view. */
  /** effectiveShown: the month so far as its reader reads it, each day at its own rate (CUR B2). */
  monthToDate: { effective: number; billed: number; credits: number; effectiveShown?: Shown | null } | null
  forecast: MonthEndForecast | null
  previousMonth: number | null
  previousMonthShown?: Shown | null
  /** The latest check of this or last month's totals against AWS Cost Explorer. */
  reconciliation?: {
    status: 'ok' | 'mismatch' | 'failed'
    month: string
    differencePct: number | null
    accountsMismatched: number
    checkedAt: string
  } | null
  /** current: this month so far; changing: an ended month AWS may still restate; final: the bill is final. */
  monthState?: MonthState
}

export type MonthState = 'current' | 'changing' | 'final'

/** A month with spend, newest first. report: its executive report is stored, or can be made as a draft. */
export interface CostMonth {
  month: string
  source: CostSource
  /** Amortised, after credits, with tax. */
  total: number
  dataThrough: string
  state: MonthState
  report: 'stored' | 'draft' | null
}

export interface CostMonths {
  currency: 'USD'
  months: CostMonth[]
}

/** One month of a reload: reloaded (stored again), unchanged (same figures), failed, or not_in_bucket. */
export interface PeriodReload {
  period: string
  outcome: 'reloaded' | 'unchanged' | 'failed' | 'not_in_bucket'
  version: string | null
  detail: string | null
}

/** A connection's latest reload of its bills. queued and running: still working; none: never reloaded. */
export interface ReloadStatus {
  connectionId: string
  status: 'none' | 'queued' | 'running' | 'skipped' | 'succeeded' | 'partial' | 'failed'
  /** YYYY-MM, or null for every month in the export. */
  period: string | null
  requestedAt: string | null
  finishedAt: string | null
  periods: PeriodReload[]
  error: string | null
  /** When another reload may start (one an hour per connection). */
  nextAllowedAt: string | null
  /** mapping_change: Cloudoptics reloaded, on its own, the months it read before a change in how it reads bills. */
  reason: 'requested' | 'mapping_change'
  /**
   * An automatic reload that failed or partly failed: how many more times Cloudoptics tries the failed months
   * on its own, a day apart (0: it stopped, and Reload bills is the way). Null otherwise.
   */
  triesLeft: number | null
  /**
   * An automatic reload that read no month because the months left wait for their next try: those months
   * (YYYY-MM; triesLeft counts their tries). Empty when nothing was left to reload.
   */
  held: string[]
}

export interface DailyCosts {
  source: CostSource | null
  currency: 'USD'
  /** Amortised cost after credits per UTC day, oldest first. */
  points: { date: string; amount: number }[]
}

export type CostDimension = 'service' | 'account' | 'region'

export interface CostBreakdown {
  source: CostSource | null
  month: string
  dimension: CostDimension
  currency: 'USD'
  /** This month's spend excluding tax. */
  total: number
  /**
   * The largest items, then one "N more" item with key "other". `shown`: the item as its reader
   * reads it, each day at its own rate, rounded once by the API (CUR AC7, review B2).
   */
  items: { key: string; label: string; amount: number; share: number; shown?: Shown | null }[]
  totalShown?: Shown | null
}

export interface FxQuote {
  currency: string
  /** Local currency units per 1 USD, a decimal string (six places). */
  rate: string
  rateDate: string
  basis: 'official' | 'market' | 'paid'
  /** manual: set by Cloudoptics staff; feed: reference feed (only when no staff rate exists); paid: the workspace's own. */
  source: 'manual' | 'feed' | 'paid'
  /** Carried forward from an earlier day, or from the feed. */
  estimated: boolean
}

/** POST /fx/show: the amounts asked for, in order, as the reader sees them. */
export interface ShowResult {
  currency: ViewCurrency
  basis: RateBasis
  amounts: Shown[]
  /** The rates' and the workspace's data version these amounts come from (review r2 item 10). */
  version: string
}

export interface CurrentRate {
  currency: string
  basis: 'official' | 'market' | 'paid'
  /** Null when no usable rate exists: show USD only. */
  quote: FxQuote | null
}

export interface ResourceScan {
  status: 'queued' | 'succeeded' | 'partial' | 'skipped'
  /**
   * The role check done at once, per account; `error` is the AWS error code. `rollout` says,
   * in plain words, how AWS's rollout of the role to a member account without access is going.
   */
  accounts: { awsAccountId: string; access: boolean; error: string | null; rollout?: string | null }[]
}

/** How far a running scan has got. The total is an estimate until every account's regions are known. */
export interface ScanProgress {
  regionsDone: number
  regionsTotal: number
}

/** A connection's latest resource scan. */
export interface LastScan {
  connectionId: string
  /**
   * `running`: still scanning, or queued for the scanner (`progress` is null until it starts).
   * `partial`: some accounts or regions could not be read (see `errors`).
   */
  status: 'running' | 'succeeded' | 'partial' | 'failed'
  startedAt: string
  finishedAt: string | null
  resources: number
  accounts: number
  accountsWithAccess: number
  regions: number
  /** "<account> <region>: <AWS error code>" for each part that could not be read. */
  errors: string[]
  progress?: ScanProgress | null
}

export interface InventorySummary {
  lastScanAt: string | null
  counts: { resourceType: string; count: number }[]
  scans: LastScan[]
}

export interface CloudAccount {
  connectionId: string
  awsAccountId: string
  /** The cloud provider; absent from older payloads, which are all AWS. */
  provider?: Provider
  name: string | null
  accountType: 'management' | 'member' | 'standalone'
  /** Status in the AWS Organization (ACTIVE, SUSPENDED, NOT_LISTED…); null if never discovered. */
  orgStatus: string | null
  orgSeenAt: string | null
  /** The resource read-only role is deployed in this account. */
  resourceAccess: boolean
  /** The Cost and Usage Report has costs for it this month or last. */
  hasCostData: boolean
}

export interface AccountList {
  /** Counts accounts still in the organization. */
  coverage: {
    accounts: number
    withCostData: number
    withResourceAccess: number
  }
  accounts: CloudAccount[]
}

export type RecommendationStatus =
  | 'new'
  | 'assigned'
  | 'in_progress'
  | 'done'
  | 'verified'
  | 'not_verified'
  | 'dismissed'
  | 'snoozed'
  | 'resolved_externally'
  | 'expired'

export interface RecommendationFix {
  /** AWS CLI commands, run in order. */
  steps: string[]
  rollback: string[]
  notes?: string
  /** Plain-language steps when the fix is not a few commands (for example a move to Arm). */
  checklist?: string[]
  alternative?: { title: string; monthlyCostUsd?: number; steps: string[] }
  /** The resource's page in the AWS console and the clicks there; shown first. */
  console?: { url: string; steps: string[] }
  /** R7: the schedule tag to add and the scheduler stack that acts on it. */
  schedule?: ScheduleFix
  /** R10: route tables that still send traffic to the NAT gateway (the customer changes them). */
  routes?: NatRoutesFix
}

export interface NatRouteTable {
  routeTableId: string
  vpcId: string | null
  /** IPv4 or IPv6 CIDRs, or prefix list IDs, routed to the gateway. */
  destinations: string[]
  subnetIds: string[]
  /** The VPC's main route table, which also serves subnets without their own. */
  main: boolean
  consoleUrl: string
  inspect: string
  replace: string[]
  delete: string[]
}

export interface NatRoutesFix {
  natGatewayId: string
  tables: NatRouteTable[]
}

/** R7 non-production schedule (PRD FR-ANA-07): one tag, read by a stack the customer deploys. */
export interface ScheduleFix {
  tagKey: string
  /** For example ``07:00-20:00;MO-FR;Africa/Lagos`` (RDS: spaces instead of ``;``). */
  tagValue: string
  start: string
  end: string
  days: string
  timeZone: string
  hoursOnPerWeek: number
  stackName: string
  /** The CloudFormation template to download. */
  templateUrl: string
  /** One-click stack creation, once the template is hosted in S3. */
  quickCreateUrl: string | null
  /** RDS starts a stopped database again by itself after 7 days. */
  rdsAutoStart: boolean
}

export interface UsageSeries {
  metric: string
  days: { day: string; average: number | null; maximum: number | null }[]
}

export interface Recommendation {
  id: string
  type: string
  ruleId: string
  accountId: string
  /** The cloud provider; absent from older payloads, which are all AWS. */
  provider?: Provider
  regionId: string
  resourceId: string
  title: string
  currentConfig: Record<string, unknown>
  recommendedConfig: Record<string, unknown>
  costNowUsdMonth: number
  costAfterUsdMonth: number
  savingsUsdMonth: number
  /** effective_rate: the workspace's own AWS rate; list_price: AWS on-demand list price. */
  savingsBasis: 'effective_rate' | 'list_price'
  effort: 'S' | 'M' | 'L'
  reversibility: 'reversible' | 'with_snapshot' | 'irreversible'
  restartRequired: boolean
  riskScore: number
  riskLevel: 'low' | 'medium' | 'high'
  riskFactors: { factor: string; points: number }[]
  confidence: 'high' | 'medium' | 'low'
  confidenceNotes: string[]
  priorityScore: number
  evidence: { kind: string; value: unknown; [key: string]: unknown }[]
  fix: RecommendationFix
  /** Set on an alternative to another recommendation for the same resource. */
  primaryOf: string | null
  status: RecommendationStatus
  /** The member it is assigned to, if any. */
  assigneeId: string | null
  firstDetectedAt: string
  lastEvaluatedAt: string
  /** When a member marked it done. */
  doneAt?: string | null
  /** When a scan confirmed the change (PRD US-5.2). */
  verifiedAt?: string | null
  /** When the change happened, as near as the scans and the done date tell. */
  changedAt?: string | null
  verification?: RecommendationVerification | null
  /** Normalised to 30 days; null until 7 days of bills after the change are in. */
  realisedSavingsUsdMonth?: number | null
  /** cur: from the resource's own costs in the bills; estimate: the bills do not show it. */
  realisedBasis?: 'cur' | 'estimate' | null
  realisedAt?: string | null
}

export interface RecommendationVerification {
  /** What the last check saw, for example volume_deleted or instance_type_changed. */
  check: string
  outcome: 'implemented' | 'gone' | 'not_implemented'
  checkedAt: string
  /** The saving credited until the bills measure it. */
  estimateUsdMonth?: number
  measurement?: {
    beforeDays: number
    afterDays: number
    beforeUsdDay: number | null
    afterUsdDay: number | null
    measuredAt: string
  }
}

export interface RecommendationSummary {
  openCount: number
  savingsUsdMonth: number
  byRule: { ruleId: string; count: number; savingsUsdMonth: number }[]
  lastEvaluatedAt: string | null
  verifiedCount?: number
  /** Marked done, waiting for a scan to confirm it. */
  awaitingVerificationCount?: number
  /** Marked done, but the change was not seen 72 hours later. */
  notVerifiedCount?: number
  /** Realised savings a month measured from the bills, once per resource. */
  realisedSavingsUsdMonth?: number
  /** Verified, but not measured from the bills (yet): the estimate. */
  estimatedRealisedUsdMonth?: number
}

export interface RecommendationQuery {
  status?: 'open' | 'all'
  alternatives?: boolean
}

/** A status change, an assignment (null unassigns) or both. */
export type RecommendationChange = {
  status?: 'new' | 'in_progress' | 'done' | 'dismissed'
  reason?: string
  assigneeId?: string | null
}
export type StatusChange = RecommendationChange

export interface RecommendationEvent {
  id: string
  /** A status change without an actor was made by Cloudoptics (a verification check). */
  kind: 'status_changed' | 'assigned' | 'commented' | 'savings_measured'
  actorId: string | null
  actorName: string | null
  fromStatus: RecommendationStatus | null
  toStatus: RecommendationStatus | null
  assigneeId: string | null
  assigneeName: string | null
  body: string | null
  createdAt: string
}

export interface Member {
  userId: string
  email: string
  displayName: string | null
  role: Role
  joinedAt: string
}

/** `no_rate`: a local-currency budget with no usable exchange rate yet; `no_data`: no bills this month. */
export type BudgetStatus = 'on_track' | 'at_risk' | 'over' | 'no_data' | 'no_rate'

export interface BudgetScope {
  type: 'tenant' | 'accounts'
  accounts: string[]
}

export interface BudgetThresholdInput {
  kind: 'actual' | 'forecast'
  percent: number
}

export interface BudgetInput {
  name: string
  scope: BudgetScope
  amount: number
  currency: string
  thresholds: BudgetThresholdInput[]
  recipients: { users: string[]; emails: string[] }
}

/** A monthly budget and how this month is going: amounts in its currency, with the USD they come from. */
export interface Budget extends BudgetInput {
  id: string
  isActive: boolean
  createdAt: string
  status: BudgetStatus
  period: string
  dataThrough: string | null
  /** Budget currency per USD; null when there is no usable rate. */
  rate: number | null
  /**
   * What `rate` is (review r2 item 5): the workspace's default basis for the budget's currency, the
   * rate paid once entered (a month without one: the market rate, estimated). Null without a rate.
   */
  rateBasis?: RateBasis | null
  rateEstimated?: boolean
  /**
   * `rate`'s basis in words, with why it is estimated (review r3): "the official rate (estimated: no
   * rate paid for December 2026 and no recent market rate)". Shown as sent. Null without a rate.
   */
  rateWords?: string | null
  amountUsd: number | null
  actual: number | null
  actualUsd: number
  forecast: number | null
  forecastUsd: number | null
  actualPercent: number | null
  forecastPercent: number | null
  thresholds: (BudgetThresholdInput & { crossed: boolean; alerted: boolean })[]
}

export type AnomalyStatus = 'open' | 'investigating' | 'expected' | 'resolved'

export interface AnomalyContributor {
  usageType: string
  region: string | null
  actualUsd: number
  expectedUsd: number
  impactUsd: number
}

/** A day's spend for one account and service well above its same-weekday baseline (USD). */
export interface Anomaly {
  id: string
  date: string
  accountId: string
  /** The cloud provider; absent from older payloads, which are all AWS. */
  provider?: Provider
  accountName: string
  serviceCode: string
  serviceName: string
  actualUsd: number
  expectedUsd: number
  impactUsd: number
  /** Null when nothing was expected (new spend). */
  deviationPercent: number | null
  contributors: AnomalyContributor[]
  status: AnomalyStatus
  /** Stored as expected because the same scope was marked expected in the week before. */
  suppressed: boolean
  note: string | null
  statusChangedAt: string | null
  statusChangedBy: string | null
  detectedAt: string
  alerted: boolean
}

export interface AnomalyDetail extends Anomaly {
  /** Four weeks before the anomaly and up to a week after; expected/upper null without history. */
  series: { date: string; actual: number; expected: number | null; upper: number | null }[]
}

export interface AlertSettings {
  anomalyMinImpact: number
  anomalyMinImpactCurrency: string
  anomalyMinPercent: number
  anomalyEmails: string[]
}

export interface AlertSettingsView {
  settings: AlertSettings
  /** The minimum in USD used now; null when the workspace currency has no rate (USD default applies). */
  minImpactUsd: number | null
  defaults: AlertSettings
}

/** Emails a member can turn off. */
export interface NotificationChoices {
  weeklyDigest: boolean
  anomalyAlert: boolean
  monthlyReport: boolean
  /** Savings Plans and Reserved Instances ending in 60, 30 and 15 days. */
  commitmentExpiry: boolean
  /** Admins: the credits running out in 90, 30 and 7 days. */
  creditsAlert: boolean
}

/** A month's executive report: stored figures do not change once made. Money in USD, local where a rate exists. */
export interface MonthlyReport {
  month: string
  workspace: string
  /** The workspace's providers when the report was made; absent from older reports (AWS). */
  providers?: Provider[]
  currency: string
  generatedAt: string
  spend: {
    usd: number
    /** In the currency the bills are paid in: decimal strings, rounded once to its minor unit (review r2 item 11). */
    local: string | null
    /** Month average, local per USD, six places. */
    rate: string | null
    previousUsd: number
    previousLocal: string | null
    previousRate: string | null
    changeUsd: number
    changePercent: number | null
    /** Local change split into usage and exchange-rate effects. */
    usageEffect: string | null
    fxEffect: string | null
    /** Credits applied (zero or negative). */
    creditsUsd: number
  }
  drivers: { serviceName: string; serviceCode?: string; usd: number; previousUsd: number; changeUsd: number }[]
  /** The biggest change by service and region against the same days of the month before. */
  whatChanged?: string | null
  /**
   * The report in USD, NGN and GBP, worked out when it was made (PRD v2 CUR AC4/AC7). Absent
   * from reports made before currency choice: those read in USD, with a note.
   */
  views?: Record<string, ReportCurrencyView>
  budgets: { name: string; currency: string; amount: number; status: string; actual: number | null; actualPercent: number | null }[]
  savings: {
    openCount: number
    openUsdMonth: number
    newCount: number
    doneCount: number
    doneUsdMonth: number
    /** Confirmed in AWS this month (absent from reports made before verification). */
    verifiedCount?: number
    realisedUsdMonth?: number
  }
  topRecommendations: { title: string; savingsUsdMonth: number; riskLevel: string; effort: string }[]
  anomalies: { count: number; impactUsd: number }
  accuracy: {
    dataThrough: string
    reconciliation: 'ok' | 'mismatch' | 'failed' | null
    differencePercent: number | null
    checkedAt: string | null
    note: string
  }
}

/**
 * `balance_outdated`: the bills show more credits applied since the balance than it held (enter it again).
 * `expiry_unknown`, in place of `ok`: a credit was entered without its expiry date, so the date may be earlier.
 */
export type CreditsStatus = 'no_credits' | 'no_balance' | 'ok' | 'ending_soon' | 'used_up' | 'balance_outdated' | 'expiry_unknown'

/** One credit as the AWS Billing console's Credits page lists it (no expiry date only in a balance entered before it was required). */
export interface CreditPart {
  amountUsd: number
  expiresOn: string | null
}

/** AWS credits runway in USD: burn is the 30-day average; remaining counts down from the entered balance. */
export interface CreditsRunway {
  status: CreditsStatus
  dataThrough: string | null
  appliedMonthUsd: number
  burnUsdDay: number
  burnDays: number
  /** What the bill becomes once credits run out (30-day month). */
  spendBeforeCreditsUsdMonth: number
  balance: {
    amountUsd: number
    asOf: string
    expiresOn: string | null
    note: string | null
    enteredBy: string | null
    enteredAt: string
    /** Each credit entered (one when entered as a total), soonest expiry first. */
    credits: CreditPart[]
  } | null
  usedSinceBalanceUsd: number | null
  remainingUsd: number | null
  /** Counted from today; 0 once used up. */
  daysLeft: number | null
  /** The last day the credits fully cover. */
  depletionDate: string | null
  /** The credits expire before they would run out. */
  expiresFirst: boolean
  daily: { date: string; amount: number }[]
  /** What expires unused at this rate (AWS does not refund expired credits). */
  expiringUnusedUsd: number
  /** This month's credits and those since the balance, each day at its own rate (CUR AC7). */
  appliedMonthShown?: Shown | null
  usedSinceBalanceShown?: Shown | null
  /** What is left, the burn and what expires unused look ahead: today's rate (CUR AC7). */
  remainingShown?: Shown | null
  burnShown?: Shown | null
  expiringUnusedShown?: Shown | null
  /** A credit has no expiry date: the run-out date may be earlier than `depletionDate`. */
  expiryUnknown: boolean
}

/** An open recommendation on the "cut before the cliff" list (PRD v2 CRD AC4). */
export interface CreditsCut {
  id: string
  title: string
  savingUsdMonth: number
  savingShown: Shown
  riskLevel: string
  effort: string
}

/**
 * The cliff (PRD v2 CRD AC3, AC4): the first full month without credits and its forecast bill
 * (no credits applied), at today's rate; from 90 days out, the biggest open savings (at most
 * five), else `cuts` is null.
 */
export interface CreditsCliff {
  status: CreditsStatus
  depletionDate: string | null
  daysLeft: number | null
  expiresFirst: boolean
  expiryUnknown: boolean
  month: string | null
  method: 'trend' | 'run_rate' | null
  billUsd: number | null
  billShown: Shown | null
  billLowShown: Shown | null
  billHighShown: Shown | null
  cuts: CreditsCut[] | null
  cutsTotalShown: Shown | null
  billAfterCutsShown: Shown | null
}

/** PRD v2 GRD (ADR-026): the budget guardrail check's states. `couldnt_check` is never shown as missing. */
export type GuardrailStatus = 'ok' | 'missing' | 'couldnt_check'
export type GuardrailReason =
  | 'alert'
  | 'action'
  | 'no_budget'
  | 'no_alert'
  | 'access_denied'
  | 'throttled'
  | 'template_too_old'
  | 'too_many_budgets'
  /** A member of an AWS Organization: a budget its management account set on it is not visible. */
  | 'budgets_elsewhere'
  /** The budgets were read, but not whether the account is an AWS Organization member. */
  | 'org_unreadable'
  /** Every alert or budget action found is on a budget AWS marks unhealthy (not being updated). */
  | 'budget_unhealthy'
  /** The budget list answered "not found", which AWS doesn't document as "no budgets". */
  | 'budget_list_not_found'
  /** A budget action of a type Cloudoptics doesn't know: it can't say whether it guards spending. */
  | 'action_type_unknown'
  | 'not_connected'
  /** No check stored yet for this connection. */
  | 'not_checked_yet'
  /** The last check is more than two days old (the check runs daily). */
  | 'stale'
  | 'error'

/**
 * Notes on an answer: `org_members` (a management account: budgets its member accounts set for
 * themselves are not visible from it), `forecast_alert` (the alert the answer rests on is a forecast
 * alert), and what the budget the answer rests on leaves out: `partial_filter` (a filter),
 * `partial_ai` (an AI cost budget: Amazon Bedrock, Kiro and AWS Quick only), `partial_metric` (a cost
 * measure Cloudoptics doesn't know to count the whole account), `partial_people` (spend of
 * chosen people or roles, maybe each with a limit), `partial_view` (a billing view other than the account's own).
 */
export type GuardrailCaveat =
  | 'org_members'
  | 'forecast_alert'
  | 'partial_filter'
  | 'partial_ai'
  | 'partial_metric'
  | 'partial_people'
  | 'partial_view'

/** The latest guardrail check of one AWS connection (GCP, Azure and DigitalOcean: Phase 7). */
export interface GuardrailCheck {
  connectionId: string
  provider: Provider
  accountId: string | null
  status: GuardrailStatus
  reason: GuardrailReason
  /** Cost and usage budgets read; null when the list could not be read. */
  budgetCount: number | null
  /**
   * A budget has a rising alert with a subscriber (an address or an SNS topic); null when the search
   * did not finish. Whether the address is verified or the topic subscription confirmed is not known.
   */
  alerting: boolean | null
  /**
   * A budget action that counts exists (on a healthy cost or usage budget, not only a Bedrock block);
   * null when not read (access template older than 2.4.0, or a failure), or when the only budget
   * actions found are of a type Cloudoptics doesn't know.
   */
  hasAction: boolean | null
  caveats: GuardrailCaveat[]
  /** Settings offers an update to this access (required or optional) that would let the check read budget actions. */
  updateAvailable: boolean
  /** Null when not checked yet. */
  checkedAt: string | null
  /** Null when not checked yet, or when the last check is stale. */
  statusSince: string | null
  /** The last answer from a complete read, kept through later failures. */
  lastVerdict: 'ok' | 'missing' | null
  lastVerdictAt: string | null
}

export interface Guardrails {
  /** False when the check is switched off for this deployment (CLOUDOPTICS_GUARDRAIL_CHECK). */
  enabled: boolean
  /** Missing first, then couldn't check, then ok. */
  checks: GuardrailCheck[]
}

/** An AWS Region or Local Zone, from AWS's own lists (ADR-035). */
export interface LocationPlace {
  code: string
  name: string
  country: string
  kind: 'region' | 'local_zone'
  /** A Local Zone's parent Region: its code, and its name as AWS lists it. */
  parent: string | null
  parentName: string | null
}

/** In Nigeria or Kenya, outside both, or no country (no Region on the bill, or one AWS doesn't list). */
export type DataWhere = 'inside' | 'outside' | 'couldnt_tell'

/** One stored-data service in one Region of one account, with the bill lines it came from. */
export interface DataLocationRow {
  accountId: string
  service: string
  kind: 'storage' | 'database' | 'logs' | 'stream' | 'recovery'
  regionId: string | null
  place: LocationPlace | null
  where: DataWhere
  /** The words shown: "In Nigeria", "In Kenya", "Outside Nigeria and Kenya" or "Couldn't tell". */
  flag: string
  firstDay: string
  lastDay: string
  billRows: number
  /** At most five. */
  usageTypes: string[]
  /** Null when the bill names no resource for these lines (never 0). */
  resources: number | null
  /** At most twenty. */
  resourceIds: string[]
}

/** A rule text. Not reviewed: not read yet, so no link, date or summary. */
export interface RuleText {
  key: string
  title: string
  publisher: string
  reviewed: boolean
  url: string | null
  readOn: string | null
  says: string | null
}

/** Storage and databases, then logs, streams and recovery. A group with no rows is left out. */
export interface DataGroup {
  key: 'stores' | 'logs_streams_recovery'
  label: string
  rows: DataLocationRow[]
}

/** PRD v2 LOC AC2, AC3: where the bill says the workspace's data is stored. */
export interface DataMap {
  notice: string
  firstDay: string | null
  lastDay: string | null
  /** Rows in Nigeria or Kenya, outside both, and couldn't tell (every group). */
  inside: number
  outside: number
  couldntTell: number
  groups: DataGroup[]
  rules: RuleText[]
}

export type ServiceStatus = 'here' | 'parent' | 'no' | 'couldnt_check'

/**
 * Lines counted together and the bill's list cost of them. `amount` is null when there are none, and
 * when any has no list cost on the bill (`unlistedLines`): no figure, never 0.
 */
export interface LinesCost {
  amount: Shown | null
  lines: number
  unlistedLines: number
}

/**
 * One location's month at list price over the lines it could price. All amounts null when it priced
 * none. `elsewhere`: priced lines priced at another location (Lagos: Africa (Cape Town)).
 */
/** A source a sentence of fact rests on, with the day it was read. */
export interface SourceRef {
  title: string
  url: string
  readOn: string
}

export interface PlannerLocation {
  place: LocationPlace
  /** Why it is compared: only what its sources say. */
  why: string
  whySources: SourceRef[]
  now: Shown | null
  estimated: Shown | null
  /** Estimated minus now, from the two shown figures: negative is cheaper. */
  difference: Shown | null
  pricedLines: number
  elsewhere: { place: LocationPlace; lines: number }[]
  couldntPrice: LinesCost
}

export interface PlannerService {
  family: string
  label: string
  cells: { location: string; status: ServiceStatus; text: string; note: string }[]
}

export interface PlannerEstimate {
  location: string
  amount: Shown | null
  /** Why there is no amount. */
  reason: string | null
  /** Where it was priced: the location, or Africa (Cape Town) for what the Lagos zone doesn't offer. */
  pricedIn: string | null
}

export interface PlannerLine {
  accountId: string
  service: string
  usageType: string
  regionId: string
  quantity: string | null
  /** The quantity's unit as the AWS Price List names it ("Hrs", "GB-Mo"), when the cache knows it. */
  unit: string | null
  now: Shown | null
  estimates: PlannerEstimate[]
}

/**
 * What the planner did about prices the cache didn't hold: nothing was missing, it asked for them,
 * a fetch was already waiting, they failed within the last hour, or they weren't asked for this time.
 */
export type PricesStatus = 'none' | 'asked' | 'waiting' | 'cooling_down' | 'not_asked'

/** PRD v2 6a: the workspace's usage at list price in Cape Town, the Lagos Local Zone and Europe. */
export interface RegionPlanner {
  notice: string
  basis: string
  firstDay: string | null
  lastDay: string | null
  locations: PlannerLocation[]
  services: PlannerService[]
  lines: PlannerLine[]
  /** Lines past the costliest 50. */
  notCompared: LinesCost
  /** Lines with no Region (global services). */
  noRegion: LinesCost
  /** The API's sentence for the reader (null when nothing was missing). */
  prices: { status: PricesStatus; text: string | null }
}

/**
 * One total (`amountUsd`, `expiresOn`) or each credit with its own expiry (`credits`, 1 to 20). Every
 * expiry date is required. `asOf` defaults to the last day of last month: AWS's "Amount remaining" is
 * as of the last billing cycle.
 */
export interface CreditBalanceInput {
  amountUsd?: number
  asOf?: string
  expiresOn?: string
  credits?: { amountUsd: number; expiresOn: string }[]
  note?: string | null
}

/**
 * The report in one currency a person can read (CUR AC4, AC5, AC7), worked out by the API when
 * the report was made: every amount converted and rounded once (review B1), a period's amounts
 * each day at its own rate (B2). Rates are words only (the months' averages, today's).
 */
export interface ReportCurrencyView {
  currency: string
  basis: 'official' | 'market' | 'paid'
  estimated: boolean
  total: Shown
  previousTotal: Shown
  change: Shown
  usageEffect: string | null
  fxEffect: string | null
  rate: string | null
  previousRate: string | null
  /** The rate on the day the report was made: monthly savings use it. */
  latestRate: string | null
  latestDate: string | null
  creditsApplied: Shown
  anomaliesImpact: Shown
  openSavings: Shown
  doneSavings: Shown
  realisedSavings: Shown
  /** In the order of the report's drivers and top recommendations. */
  drivers: { usd: Shown; previous: Shown; change: Shown }[]
  topSavings: Shown[]
  whatChanged?: string | null
  credits?: string | null
}

export interface ReportList {
  reports: { month: string; generatedAt: string; spendUsd: number; spendLocal: string | null; currency: string }[]
  /** The last full month, shown as a draft until its report is made. */
  latestMonth: string
}

export interface NotificationPreferences {
  /** What this member gets: their own choice, else the workspace default. */
  mine: NotificationChoices
  defaults: NotificationChoices
}

export interface DigestPreview {
  weekStart: string
  weekEnd: string
  subject: string
  text: string
  html: string
}

/** PRD v2 REV (ADR-038): the founder weekly review as the email words it; every sentence is the API's. */
export interface WeeklyReview {
  weekStart: string
  weekEnd: string
  heading: string
  intro: string
  /** Spend, forecast, budget alerts, credits, and from 90 days out the cut list; `path` is the app page for more. */
  sections: { title: string; lines: string[]; path: '/costs' | '/overview' | '/recommendations'; link: string }[]
  actionsTitle: string
  actionsEmpty: string
  actions: ReviewAction[]
  wordsTitle: string
  words: { term: string; meaning: string }[]
  footer: string
  /** Admins and members mark actions and choose owners; viewers read. */
  canAct: boolean
}

export interface ReviewAction {
  id: string
  title: string
  saving: string
  risk: string
  owner: string
  assigneeId: string | null
  steps: string[]
  consoleUrl: string | null
  /** What happened since the week's review was made (`stateText` says it); `open` while it is to do. */
  state: 'open' | 'done' | 'not_relevant' | 'closed'
  stateText: string | null
}

export type ReviewMark = 'done' | 'not_relevant'

/** The page an email link opens (no sign-in). */
export interface ReviewLinkPage {
  state: 'ready' | 'done' | 'not_relevant' | 'used' | 'expired' | 'changed' | 'refused'
  heading: string
  message: string
  /** The button's words while the link can still be used. */
  button: string | null
}

export interface Invite {
  id: string
  email: string
  role: Role
  invitedByEmail: string | null
  createdAt: string
  expiresAt: string
  status: 'pending' | 'expired'
  /** Whether the invite email went out; null when listed later. */
  emailSent: boolean | null
}

/** "Send this to my cloud admin" (ADR-022): one cloud's connect step, sent by email. */
export type ConnectInviteStatus = 'sent' | 'opened' | 'connected' | 'expired' | 'revoked'

export interface ConnectInvite {
  id: string
  provider: Provider
  email: string
  status: ConnectInviteStatus
  invitedByEmail: string | null
  createdAt: string
  expiresAt: string
  openedAt: string | null
  connectedAt: string | null
  revokedAt: string | null
  connectionId: string | null
  /** Whether the email went out (false: Postmark is not set up or refused it). */
  emailSent: boolean
  /** The demo only: the admin's link, opened in this browser (nothing is emailed). */
  demoLink?: string
}

/** What the person holding the link sees: who asked, which cloud, and their connection. */
export interface ConnectInviteView {
  provider: Provider
  email: string
  status: ConnectInviteStatus
  requestedBy: { name: string | null; email: string | null }
  workspaceName: string
  expiresAt: string
  /** What the cloud admin grants, in one phrase. */
  grants: string
  /** Who can do it, in one phrase. */
  whoCan: string
  connection: Connection | null
}

/**
 * A connect-invite session: only that cloud's connect actions and Check access. Every
 * other API call is refused by the server (and by `scopedApi` in the browser).
 */
export interface InviteSessionApi {
  view(): Promise<ConnectInviteView>
  /** Check access on the connection this link set up; resolves when the check is done. */
  check(): Promise<Connection>
  createIntent(): Promise<IntentSetup>
  getIntent(intentId: string): Promise<ConnectionIntent>
  createGcpConnection(body: GcpConnectionCreate): Promise<GcpSetup>
  getGcpSetup(): Promise<GcpSetup>
  createAzureConnection(body: AzureConnectionCreate): Promise<AzureConnectionSetup>
  getAzureConnection(): Promise<AzureConnectionSetup>
  connectDigitalOcean(token: string): Promise<Connection>
  digitalOceanOAuth(): Promise<DigitalOceanOAuthConfig>
  startDigitalOceanOAuth(): Promise<{ authorizeUrl: string }>
  finishDigitalOceanOAuth(code: string, state: string): Promise<Connection>
}

export interface RuleSettings {
  disabledRules: string[]
  /** Resources with this tag key are left out of every rule. */
  ignoreTag: string
  idleCpuPercent: number
  idleDays: number
  /** R7: a tag value (under these keys) or name matching this pattern is non-production. */
  nonprodPattern: string
  nonprodTagKeys: string[]
  /** R7: weekday office hours, HH:MM in the workspace's time zone. */
  scheduleStart: string
  scheduleEnd: string
}

export interface RuleSettingsView {
  rules: string[]
  settings: RuleSettings
}

export interface TenantChange {
  name?: string
  /** Admin: the currency the bills are paid in (CUR AC9). */
  paidInCurrency?: string
  timeZone?: string
  /** Set both, or send null for both to clear (admin; used only to show payback). */
  engineerDayCost?: DayRate['engineerDayCost']
  engineerDayCurrency?: DayRate['engineerDayCurrency']
  /** Admin: the report's wording settings (plan Task 26). */
  narrativeEnabled?: boolean
  narrativeRealNames?: boolean
}

export type DeletionStatus = 'scheduled' | 'cancelled' | 'completed' | 'failed'

/** Rows per table before and after a deletion, each checked to be zero afterwards. */
export interface DeletionVerification {
  tables: Record<string, { before: number; after: number }>
  rowsDeleted: number
  verified: boolean
  /** Connection deletions: the AWS accounts whose data went. */
  accounts?: string[]
  unusedTagSetsDeleted?: number
  /** Workspace deletions: what is kept (the audit log). */
  kept?: Record<string, number>
}

/** A request to delete a disconnected connection's data, or the whole workspace. */
export interface DataDeletion {
  id: string
  kind: 'connection' | 'tenant'
  connectionId: string | null
  /** The AWS account ID or the workspace name. */
  targetLabel: string
  status: DeletionStatus
  requestedAt: string
  requestedByEmail: string | null
  scheduledFor: string
  cancelledAt: string | null
  completedAt: string | null
  verification: DeletionVerification | null
  error: string | null
}

/** The CloudFormation stacks a connection created in the customer's AWS account. */
export interface StackSteps {
  awsAccountId: string
  /** The cloud provider; absent from older payloads, which are all AWS. */
  provider?: Provider
  accountType: string
  stacks: string[]
}

/** What to remove in another cloud for one connection: steps, then commands to paste. */
export interface ProviderRemoval {
  provider: Provider
  /** "Google Cloud billing account …", "Azure subscription …", "DigitalOcean team …". */
  label: string
  steps: string[]
  commands: string[]
}

/** The workspace's scheduled deletion (null when none), what to delete in AWS, and what to
 * remove in the other clouds it connected. */
export interface TenantDeletion {
  deletion: DataDeletion | null
  stacks: StackSteps[]
  /** Absent from older API versions. */
  removals?: ProviderRemoval[]
  stacksConsoleUrl: string
  graceDays: number
}

export interface AuditEntry {
  id: number
  occurredAt: string
  actor: { type: 'user' | 'system' | 'staff'; email: string | null; name: string | null }
  action: string
  targetType: string | null
  targetId: string | null
  before: Record<string, unknown> | null
  after: Record<string, unknown> | null
  ip: string | null
}

export interface AuditPage {
  entries: AuditEntry[]
  /** Pass as ``before`` for the next (older) page; null on the last page. */
  nextBefore: number | null
  /** False if any entry was altered or removed (the hash chain does not verify). */
  verified: boolean
}

export type CommitmentKind = 'savings_plan' | 'ec2_reserved' | 'rds_reserved'

/** A Savings Plan or Reserved Instance, as the daily refresh last listed it. */
export interface Commitment {
  id: string
  connectionId: string
  kind: CommitmentKind
  commitmentId: string
  accountId: string | null
  /** The cloud provider; absent from older payloads, which are all AWS. */
  provider?: Provider
  regionId: string | null
  description: string
  planType: string | null
  termMonths: number | null
  paymentOption: string | null
  state: string | null
  quantity: number | null
  hourlyCommitmentUsd: number | null
  upfrontUsd: number | null
  startsAt: string | null
  endsAt: string | null
  /** Last 30 days, from Cost Explorer. */
  utilisationPct: number | null
  daysLeft: number | null
  /** False once it ended or the refresh stopped listing it. */
  current: boolean
  lastSeenAt: string
}

/** Cost Explorer's 30-day view per connection (payer). */
export interface PayerCoverage {
  connectionId: string
  savingsPlansCoveragePercent: number | null
  savingsPlansUtilisationPercent: number | null
  reservationsCoveragePercent: number | null
  reservationsUtilisationPercent: number | null
  fetchedAt: string
  errors: string[]
}

export interface CommitmentList {
  commitments: Commitment[]
  coverage: PayerCoverage[]
  expiryAlertDays: number[]
}

export type CommitmentPayment = 'no_upfront' | 'partial_upfront' | 'all_upfront'

/** One cell of the Savings Plan advisory matrix. Break-even in months; 0 = saves from the first hour. */
export interface CommitmentOption {
  source: 'ours' | 'aws'
  instrument: 'savings_plan' | 'reserved_instance'
  termYears: number
  payment: CommitmentPayment
  lookbackDays: number | null
  discountPercent: number
  hourlyCommitmentUsd: number
  coveredOnDemandHourlyUsd: number
  monthlySavingsUsd: number
  upfrontUsd: number
  monthlyRecurringUsd: number
  totalCommitmentUsd: number
  breakEvenMonths: number
  /** The discount is AWS's estimate for this account, not the typical one. */
  discountFromAws: boolean
}

export interface SavingsPlanAdvice {
  connectionId: string
  payerAccountId: string
  status: 'no_data' | 'not_enough_data' | 'no_purchase' | 'ok'
  dataThrough: string | null
  baseline: {
    days: number
    nettedUsdMonth: number
    averageHourlyUsd: number
    p10HourlyUsd: number
    p20HourlyUsd: number
    targetHourlyUsd: number
    bandLowHourlyUsd: number
    bandHighHourlyUsd: number
  }
  dailyEligible: { date: string; amount: number }[]
  options: CommitmentOption[]
  default: CommitmentOption | null
  ladder: { month: number; buyOn: string; buyHourlyUsd: number; totalHourlyUsd: number; sharePercent: number }[]
  /** In the workspace's currency, worked out and rounded once by the API: decimal strings. */
  fx: {
    currency: string
    rate: string
    rateDate: string
    estimated: boolean
    scenarios: { weakeningPercent: number; rate: string; monthlyLocal: string; upfrontLocal: string; totalLocal: string }[]
    /** The "try a move" slider's steps (-30% to +80%, every 5%): each a month's cost. */
    moves: { percent: number; monthlyLocal: string }[]
  } | null
  fxExposed: boolean
  currentCoveragePercent: number | null
  targetCoveragePercent: number | null
  utilisationPercent: number | null
  declineTolerancePercent: number | null
  awsFetchedAt: string | null
  awsErrors: string[]
}

export interface SavingsPlanAdvisory {
  advice: SavingsPlanAdvice[]
  returnWindowDays: number
  ladderFirstPercent: number
  ladderStepPercent: number
  fxStressPercent: number[]
}

export type ExportKind = 'costs' | 'recommendations' | 'anomalies' | 'budgets'
export type CostExportGroup = 'service' | 'account' | 'region' | 'usage_type' | 'tag'

/** What to export (PRD US-7.2): a cost table or a list, with the page's filters. */
export type ExportRequest =
  | {
      kind: 'costs'
      /** Inclusive dates (YYYY-MM-DD), at most 400 days apart. */
      start: string
      end: string
      granularity?: 'day' | 'month'
      groupBy?: CostExportGroup[]
      /** Needed when grouping by tag. */
      tagKey?: string | null
      accountId?: string | null
      includeTax?: boolean
    }
  | {
      kind: 'recommendations'
      status?: 'open' | 'all'
      ruleId?: string | null
      accountId?: string | null
      risk?: 'low' | 'medium' | 'high' | null
      alternatives?: boolean
    }
  | { kind: 'anomalies'; days?: number; status?: AnomalyStatus | null }
  | { kind: 'budgets' }

export type ExportStatus = 'queued' | 'running' | 'succeeded' | 'failed' | 'expired'

/** An export and its file (kept 7 days). Small exports are `succeeded` at once; large ones run on the worker. */
export interface ExportJob {
  id: string
  kind: ExportKind
  params: Record<string, unknown>
  status: ExportStatus
  progress: number
  rowCount: number | null
  fileName: string
  sizeBytes: number | null
  error: string | null
  createdAt: string
  startedAt: string | null
  finishedAt: string | null
  expiresAt: string
  downloadUrl: string | null
}

export interface Api extends DeployApi, PartnerApi, JiraApi, RateDeskApi {
  readonly mode: 'http' | 'demo'
  authConfig(): Promise<AuthConfig>
  isSignedIn(): boolean
  signIn(email: string, name?: string, options?: SignInOptions): Promise<void>
  signOut(): void
  me(): Promise<Me>
  /** Your currency (CUR AC3): saved on the server, so it follows you to every device. */
  updateMe(currency: ViewCurrency): Promise<Me>
  /** The basis this person reads the paid-in currency at (FXT AC3); null for the default. */
  setFxBasis(basis: RateBasis | null): Promise<Me>
  createTenant(body: { name: string; countryCode: string }): Promise<Tenant>
  getTenant(tenantId: string): Promise<Tenant>
  updateTenant(tenantId: string, change: TenantChange): Promise<Tenant>
  listMembers(tenantId: string): Promise<Member[]>
  listBudgets(tenantId: string): Promise<Budget[]>
  /** Members and admins. */
  createBudget(tenantId: string, body: BudgetInput): Promise<Budget>
  updateBudget(tenantId: string, id: string, change: Partial<BudgetInput> & { isActive?: boolean }): Promise<Budget>
  deleteBudget(tenantId: string, id: string): Promise<void>
  listAnomalies(tenantId: string, status?: AnomalyStatus): Promise<Anomaly[]>
  getAnomaly(tenantId: string, id: string): Promise<AnomalyDetail>
  /** Members and admins. Expected stops new anomalies for the same scope for a week. */
  updateAnomaly(tenantId: string, id: string, change: { status: AnomalyStatus; note?: string | null }): Promise<AnomalyDetail>
  getNotificationPreferences(tenantId: string): Promise<NotificationPreferences>
  saveMyNotifications(tenantId: string, change: Partial<NotificationChoices>): Promise<NotificationPreferences>
  /** Admins only: for members who have not chosen. */
  saveNotificationDefaults(tenantId: string, change: Partial<NotificationChoices>): Promise<NotificationPreferences>
  /** Last full week's digest as emailed; 404 when there are no bills for it. */
  digestPreview(tenantId: string): Promise<DigestPreview>
  /** PRD v2 REV (ADR-038): the last full week's review; 404 while the deployment has it off, or without bills. */
  weeklyReview(tenantId: string): Promise<WeeklyReview>
  /** Members and admins: Done or Not relevant from the review page; 409 once it is no longer open. */
  markReviewAction(tenantId: string, recommendationId: string, action: ReviewMark): Promise<void>
  /** An email link's page, with no sign-in: what it says. Changes nothing. */
  checkReviewLink(token: string): Promise<ReviewLinkPage>
  /** The link page's button: the change, once. */
  applyReviewLink(token: string): Promise<ReviewLinkPage>
  getCredits(tenantId: string): Promise<CreditsRunway>
  /** PRD v2 CRD: the first full month without credits and what to cut before it. Not on the Overview. */
  getCreditsCliff(tenantId: string): Promise<CreditsCliff>
  /** PRD v2 GRD: whether each AWS connection has a budget alert or budget action. Viewers and up. */
  getGuardrails(tenantId: string): Promise<Guardrails>
  /** PRD v2 LOC (ADR-035): 404 while the deployment has it off. Viewers and up. */
  getDataMap(tenantId: string): Promise<DataMap>
  getRegionPlanner(tenantId: string): Promise<RegionPlanner>
  /** Admins only: the balance from the AWS Billing console (Credits page). */
  setCreditBalance(tenantId: string, body: CreditBalanceInput): Promise<CreditsRunway>
  listReports(tenantId: string): Promise<ReportList>
  /** `stored: false`: worked out from today's data (made on the 3rd working day). 404 without bills. */
  getReport(tenantId: string, month: string): Promise<{ report: MonthlyReport; stored: boolean }>
  /** Admins only: make it again from today's data and email every recipient. */
  sendReport(tenantId: string, month: string): Promise<{ sentTo: number; heldBack?: number; report: MonthlyReport }>
  getReportSettings(tenantId: string): Promise<{ emails: string[] }>
  /** Any role. 429 after 10 exports in an hour. */
  createExport(tenantId: string, request: ExportRequest): Promise<ExportJob>
  getExport(tenantId: string, id: string): Promise<ExportJob>
  /** Your exports from the last 7 days, newest first. */
  listExports(tenantId: string): Promise<{ exports: ExportJob[] }>
  /** The CSV of a finished export (410 once expired). */
  downloadExport(tenantId: string, id: string): Promise<Blob>
  saveReportSettings(tenantId: string, emails: string[]): Promise<{ emails: string[] }>
  getAlertSettings(tenantId: string): Promise<AlertSettingsView>
  /** Admins only. */
  saveAlertSettings(tenantId: string, settings: AlertSettings): Promise<AlertSettingsView>
  /** Admins only. The invitee joins the first time they sign in with that email. */
  inviteMember(tenantId: string, email: string, role: Role): Promise<Invite>
  listInvites(tenantId: string): Promise<Invite[]>
  revokeInvite(tenantId: string, inviteId: string): Promise<void>
  changeRole(tenantId: string, userId: string, role: Role): Promise<void>
  removeMember(tenantId: string, userId: string): Promise<void>
  /** Admins only: email one cloud's connect step to the person who can do it. 429 after 10 a day. */
  sendConnectInvite(tenantId: string, email: string, provider: Provider): Promise<ConnectInvite>
  /** Admins only: newest first, with their status. */
  listConnectInvites(tenantId: string): Promise<ConnectInvite[]>
  revokeConnectInvite(tenantId: string, inviteId: string): Promise<void>
  /** Not signed in: the link from the email starts a narrow session (the previous one ends). */
  openConnectInvite(token: string): Promise<{ sessionToken: string; invite: ConnectInviteView }>
  /** The calls a connect-invite session may make. */
  inviteSession(sessionToken: string): InviteSessionApi
  listConnections(tenantId: string): Promise<Connection[]>
  /** The application map's state and last discovery, one entry per AWS connection (viewer and up). */
  mapCoverage(tenantId: string): Promise<MapCoverage[]>
  /** Admin: where to set EnableApplicationMap on the stack. Changes nothing until the stack does. */
  enableMap(tenantId: string, connectionId: string): Promise<MapUpdate>
  /** Member and up: queue discovery for every connection with the map on. */
  refreshMap(tenantId: string): Promise<MapRefresh>
  /** Viewer and up: suggested, confirmed and shared groups per AWS connection (`rejected`: those too). */
  listApplications(tenantId: string, options?: { rejected?: boolean }): Promise<ConnectionGroups[]>
  /** Viewer and up: one group with its resources, links, answers and what we couldn't see. */
  getApplication(tenantId: string, groupId: string): Promise<GroupDetail>
  /** Member and up: rename, add or take out resources, or mark changes as seen. 409 when `version` is stale. */
  editApplication(tenantId: string, groupId: string, body: GroupEdit): Promise<GroupDetail>
  /** Member and up: confirm or reject a suggestion, or restore a rejected or confirmed group to a suggestion. */
  decideApplication(tenantId: string, groupId: string, action: GroupAction, version: number): Promise<GroupDetail>
  /** Member and up: the others join this group (each other group is marked merged). */
  mergeApplications(
    tenantId: string,
    groupId: string,
    version: number,
    others: { id: string; version: number }[],
  ): Promise<GroupDetail>
  /** Member and up: a group made by hand, confirmed at once. */
  createApplication(tenantId: string, body: GroupCreate): Promise<GroupDetail>
  /** Member and up, confirmed groups only: the four questions. */
  saveAnswers(tenantId: string, groupId: string, body: AnswersInput): Promise<GroupAnswers>
  /** Viewer and up: each AWS connection's costs over the period, split by application. */
  listMapCosts(tenantId: string): Promise<MapCosts[]>
  /** Viewer and up: one application's cost, resource by resource, with how each is counted. */
  getApplicationCosts(tenantId: string, groupId: string): Promise<ApplicationCosts>
  /** Viewer and up: one application as a diagram: boxes, placed resources, links and costs (stage 4). */
  getApplicationDiagram(tenantId: string, groupId: string): Promise<Diagram>
  /** Member and up: a custom split of a shared resource, or back to the rule. 409 when `version` is stale. */
  putSplit(tenantId: string, connectionId: string, nodeId: string, body: SplitInput): Promise<SplitSaved>
  /** Viewer and up: AWS split cost data per connection (admins also get the stack fields). */
  getSplitData(tenantId: string): Promise<SplitData[]>
  /** Admin: read the export definition now (at most once per 10 minutes per connection). */
  checkSplitData(tenantId: string, connectionId: string): Promise<SplitData>
  mapSettings(tenantId: string): Promise<MapSettings>
  /** Admin: the tag keys grouping reads; each mapped connection is then regrouped by a job. */
  saveMapSettings(tenantId: string, body: MapSettings): Promise<MapSettingsSaved>
  createConnection(tenantId: string, body: ConnectionCreate): Promise<ConnectionSetup>
  /** `enableMap: true` makes the link also set EnableApplicationMap; leave it out for the default (off). */
  createIntent(tenantId: string, options?: { enableMap: true }): Promise<IntentSetup>
  getIntent(tenantId: string, intentId: string): Promise<ConnectionIntent>
  getSetup(tenantId: string, connectionId: string): Promise<ConnectionSetup>
  /** A Google Cloud connection: returns the commands that grant read access. */
  createGcpConnection(tenantId: string, body: GcpConnectionCreate): Promise<GcpSetup>
  getGcpSetup(tenantId: string, connectionId: string): Promise<GcpSetup>
  validateConnection(tenantId: string, connectionId: string): Promise<Connection>
  disconnectConnection(tenantId: string, connectionId: string): Promise<void>
  /** Admins only. Checks a DigitalOcean token (read-only, billing:read), then stores it encrypted; it is never returned. */
  connectDigitalOcean(tenantId: string, token: string): Promise<Connection>
  /** Admins only. The new token must read the same DigitalOcean team. */
  replaceDigitalOceanToken(tenantId: string, connectionId: string, token: string): Promise<Connection>
  /** Admins only. Whether signing in with DigitalOcean (OAuth) is available. */
  digitalOceanOAuth(tenantId: string): Promise<DigitalOceanOAuthConfig>
  /** Admins only. A one-time DigitalOcean sign-in link for this admin and workspace (10 minutes). */
  startDigitalOceanOAuth(tenantId: string): Promise<{ authorizeUrl: string }>
  /** Admins only. DigitalOcean sent the browser back: runs the access checks and stores the sign-in. */
  finishDigitalOceanOAuth(tenantId: string, code: string, state: string): Promise<Connection>
  /** Azure: creates the connection and returns the steps to run in Azure (409 if already connected). */
  createAzureConnection(tenantId: string, body: AzureConnectionCreate): Promise<AzureConnectionSetup>
  /** Azure, admins only. */
  getAzureConnection(tenantId: string, connectionId: string): Promise<AzureConnectionSetup>
  /** Azure, admins only, once disconnected: the same settings with a new ownership code (the steps in Azure again). */
  reconnectAzureConnection(tenantId: string, connectionId: string): Promise<AzureConnectionSetup>
  /** Azure, admins only: whether "Connect Azure" (sign in with Microsoft) is set up, and the Deploy to Azure link. */
  azureSignIn(tenantId: string): Promise<AzureSignInConfig>
  /** Azure, admins only: a one-time Microsoft sign-in link for this admin and workspace (10 minutes). */
  startAzureSignIn(tenantId: string): Promise<{ authorizeUrl: string }>
  /** Azure, admins only: Microsoft sent the browser back; lists what the user can pick. */
  finishAzureSignIn(tenantId: string, code: string, state: string): Promise<AzureSignInScopes>
  /** Azure, admins only: what Create will make. Changes nothing. */
  planAzureSignIn(tenantId: string, session: string, pick: AzureSignInPick): Promise<AzureSignInPlan>
  /** Azure, admins only: makes the plan with the user's sign-in (once), then the connection exists. */
  applyAzureSignIn(tenantId: string, session: string): Promise<AzureSignInApplied>
  /** Azure, admins only: the steps so far, while Create runs. */
  azureSignInProgress(tenantId: string, session: string): Promise<{ steps: AzureStepResult[] }>
  /** Azure: checks access now (a few seconds); 409 if disconnected. */
  validateAzureConnection(tenantId: string, connectionId: string): Promise<AzureConnection>
  /** Admins only, once disconnected: `confirm` is the connection's AWS account ID. */
  deleteConnectionData(tenantId: string, connectionId: string, confirm: string): Promise<DataDeletion>
  /** Admins only: every deletion request, newest first, with its verification. */
  listDeletions(tenantId: string): Promise<DataDeletion[]>
  /** Admins only: the workspace's scheduled deletion (if any) and the AWS stacks to delete. */
  getTenantDeletion(tenantId: string): Promise<TenantDeletion>
  /** Admins only: `confirmName` is the workspace name. Deleted after the grace period. */
  scheduleTenantDeletion(tenantId: string, confirmName: string): Promise<TenantDeletion>
  cancelTenantDeletion(tenantId: string): Promise<void>
  /** Look for the resource role now. `queued` means the worker scans within a minute or two. */
  scanResources(tenantId: string, connectionId: string): Promise<ResourceScan>
  /** What the scans found, and each connection's latest scan. */
  resourceSummary(tenantId: string): Promise<InventorySummary>
  /** month (YYYY-MM): an ended month instead of the current one. */
  costSummary(tenantId: string, month?: string | null): Promise<CostSummary>
  /** month: every day of that ended month instead of the last `days` days. */
  costDaily(tenantId: string, days?: number, month?: string | null): Promise<DailyCosts>
  costBreakdown(tenantId: string, dimension: CostDimension, limit?: number, month?: string | null): Promise<CostBreakdown>
  /** The months with cost data, newest first. */
  costMonths(tenantId: string): Promise<CostMonths>
  fxCurrent(tenantId: string): Promise<CurrentRate>
  /** Your currency's rates: every day from `from` to `to`, each month's, and today's (CUR AC6/AC7). */
  fxView(tenantId: string, range?: { from?: string; to?: string }): Promise<RateView>
  /** USD amounts in the reader's currency, converted and rounded once by the API (CUR B1). */
  showMoney(tenantId: string, items: ShowItem[]): Promise<ShowResult>
  /** The rates the workspace paid, newest month first (FXT AC2). */
  ratesPaid(tenantId: string): Promise<RatesPaid>
  /**
   * Admins: the month's rate paid (YYYY-MM), replacing an earlier entry. A rate more than 50% from
   * the month's official average is refused (409, `RATE_FAR`) unless `confirm` is set.
   */
  setRatePaid(tenantId: string, month: string, rate: string, confirm?: boolean): Promise<RatesPaid>
  /** The month's official average in the paid-in currency (review r2 item 6). */
  officialRate(tenantId: string, month: string): Promise<OfficialAverage>
  deleteRatePaid(tenantId: string, month: string): Promise<void>
  costForecast(tenantId: string): Promise<CostForecast>
  /** month: that whole ended month against the whole month before. */
  costChanges(tenantId: string, month?: string | null): Promise<CostChanges>
  /** Admins only: read the bills again from the export bucket (period YYYY-MM, or null for every month). Once an hour. */
  reloadBills(tenantId: string, connectionId: string, period: string | null): Promise<ReloadStatus>
  /** Admins only: the connection's latest reload. */
  reloadStatus(tenantId: string, connectionId: string): Promise<ReloadStatus>
  listAccounts(tenantId: string): Promise<AccountList>
  listRecommendations(tenantId: string, query?: RecommendationQuery): Promise<Recommendation[]>
  recommendationSummary(tenantId: string): Promise<RecommendationSummary>
  getRecommendation(tenantId: string, id: string): Promise<Recommendation>
  updateRecommendation(tenantId: string, id: string, change: RecommendationChange): Promise<Recommendation>
  updateRecommendations(tenantId: string, ids: string[], change: RecommendationChange): Promise<{ updated: number }>
  recommendationEvents(tenantId: string, id: string): Promise<RecommendationEvent[]>
  recommendationUsage(tenantId: string, id: string): Promise<UsageSeries[]>
  addComment(tenantId: string, id: string, body: string): Promise<RecommendationEvent[]>
  getRuleSettings(tenantId: string): Promise<RuleSettingsView>
  /** Saving re-runs the rules, so recommendations change straight away. */
  saveRuleSettings(tenantId: string, settings: RuleSettings): Promise<RuleSettingsView>
  auditLog(tenantId: string, before?: number): Promise<AuditPage>
  listCommitments(tenantId: string): Promise<CommitmentList>
  savingsPlanAdvisory(tenantId: string): Promise<SavingsPlanAdvisory>
  /** Admins only: read commitments and ask Cost Explorer again now (about USD 0.08 a connection). */
  refreshCommitments(tenantId: string): Promise<{ status: string; connections: number }>
  /** Staff only (platform admins with MFA): every grant, newest first. */
  listSupportGrants(): Promise<SupportGrant[]>
  /** Staff only: open read-only access to one workspace now; its admins are emailed. */
  requestSupportGrant(body: SupportGrantRequest): Promise<SupportGrant>
  /** Staff only: end an active grant now. */
  endSupportGrant(grantId: string): Promise<SupportGrant>
  /** Admins only, while billing is on (404 otherwise): the plan, prices in `currency`, band and limits. */
  getBilling(tenantId: string, currency?: BillingCurrency): Promise<Billing>
  /** Admins only: the server picks the price; the browser then goes to `url` to pay. */
  startCheckout(tenantId: string, choice: { plan: PaidPlan; currency: BillingCurrency; interval: BillingInterval }): Promise<CheckoutStart>
  /** Back from the hosted page: read the checkout now rather than wait for its webhook. */
  refreshCheckout(tenantId: string, checkoutId: string): Promise<Billing>
  /** Admins only: what a change will do, before it is made. Writes nothing. */
  previewChange(tenantId: string, plan: PaidPlan): Promise<PlanPreview>
  /** `prorationDate`: the preview's, so a Stripe upgrade charges what was shown. */
  changePlan(tenantId: string, plan: PaidPlan, prorationDate?: number | null): Promise<Billing>
  /** Ends the plan at the end of the period paid for. */
  cancelPlan(tenantId: string): Promise<Billing>
  /** Keeps a plan that was set to end. */
  resumePlan(tenantId: string): Promise<Billing>
  listInvoices(tenantId: string): Promise<Invoice[]>
}

export class ApiError extends Error {
  readonly status: number
  readonly fieldErrors: { field: string; message: string }[]
  /** Machine-readable problem code (docs/09 §3.4), e.g. 'mfa_required'. */
  readonly code: string | undefined
  /** Seconds to wait before trying again (``Retry-After`` on a 429 or a 503). */
  readonly retryAfter: number | undefined

  constructor(
    status: number,
    title: string,
    fieldErrors: { field: string; message: string }[] = [],
    code?: string,
    retryAfter?: number,
  ) {
    super(title)
    this.status = status
    this.fieldErrors = fieldErrors
    this.code = code
    this.retryAfter = retryAfter
  }
}

// --- Cost map 5b-MOVES: the architecture moves M1-M12 (ADR-023 §6, §9) ---------------------------
// GET /v1/tenants/{t}/map/applications/{g}/architecture-moves (viewers and up; 404 "Not available
// for this workspace." while the setting is off). Advice only: nothing applies a move. Written by
// apps/api/tests/test_arch_routes.py (capture __fixtures__/arch.moves.json) and
// test_arch_moves.py (one priced card, __fixtures__/arch.card.priced.json).

export type ArchMoveStatus = 'recommended' | 'needs_answers' | 'couldnt_check'
export type ArchMoneyBasis = 'recommendation' | 'bill' | 'price_list' | 'bill_and_price_list'

/** A month (730 hours) of saving, or of the cost resilience adds; low < high when a share is
 * not known (M1). USD decimal strings and the reader's amounts, converted by the API. lowUsd
 * (and lowShown) null: "up to" highUsd, the low end being under a cent (M9). */
export interface ArchMoney {
  direction: 'saves' | 'costs_more'
  lowUsd: string | null
  lowShown: Shown | null
  highUsd: string
  highShown: Shown | null
  basis: ArchMoneyBasis
}

/** One Price List rate a figure used, in USD as AWS lists it (never converted). */
export interface ArchPrice {
  name: string
  sku: string
  priceUsd: string
  unit: string
  version: string
  publicationDate: string
}

export interface ArchSubject {
  nodeId: string
  kind: string
  /** A name or a short id, never an ARN. */
  label: string
}

export interface ArchMoveCard {
  moveId: string
  title: string
  status: ArchMoveStatus
  reason: string | null
  subject: ArchSubject[]
  money: ArchMoney | null
  /** In the totals (a recommendation counts once). */
  counted: boolean
  confidence: 'low' | 'medium' | 'high'
  notes: string[]
  assumptions: string[]
  formula: string
  prices: ArchPrice[]
  /** The analysis recommendation whose saving this is (M2, M3, M6, M8, M10). */
  recommendationId: string | null
  ruleId: string | null
  pillars: PillarLine[]
  waIds: WaId[]
  steps: string[]
  iac: string | null
  rollback: string
  sources: SourceLine[]
}

export interface ArchMovesView {
  groupId: string
  snapshotId: string | null
  state: 'ready' | 'no_costs'
  /** The architecture moves' catalogue version (not S5b's moves version). */
  archVersion: string
  order: string[]
  /** Moves not in this release (M9). */
  deferred: string[]
  periodDays: number | null
  pricesPending: boolean
  /** What the moves could not cover ("We couldn't see all members…"); shown as written. */
  notes: string[]
  cards: ArchMoveCard[]
  /** Each total shown is the sum of the counted cards as shown, in every currency. */
  totals: {
    savesLowUsd: string
    savesLowShown: Shown | null
    savesHighUsd: string
    savesHighShown: Shown | null
    costsMoreUsd: string
    costsMoreShown: Shown | null
  }
}

/** HttpApi's message for an error body with neither a title nor a text detail. */
export const untitled = (status: number): string => `Request failed (${status})`

/** Shown when the API refuses a request because of its rate limits (429). */
export function rateLimitedMessage(seconds: number | undefined): string {
  const wait = seconds && seconds > 0 ? `in ${seconds} second${seconds === 1 ? '' : 's'}` : 'in a minute'
  return `Too many requests right now. Wait a moment and try again ${wait}.`
}

export function isRateLimited(error: unknown): error is ApiError {
  return error instanceof ApiError && error.status === 429
}

/** Shown when a workspace requires MFA and this session signed in without it. */
export const MFA_REQUIRED_MESSAGE =
  'This workspace requires multi-factor authentication. Turn on MFA (an authenticator app) in your account, then sign out and sign in again.'

export function isMfaRequired(error: unknown): boolean {
  return error instanceof ApiError && error.code === 'mfa_required'
}
