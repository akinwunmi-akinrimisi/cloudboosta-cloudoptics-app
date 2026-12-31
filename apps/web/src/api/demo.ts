import type { RateBasis, RateView, ViewCurrency, ViewQuote } from '../lib/currency'
import { formatRate, minorDigits, type Shown } from '../lib/money'
import type { ShowItem } from '../lib/shownStore'
import { divDec, type Dec } from '../lib/decimal'
import { percentChange } from '../lib/percent'
import { addDec, decText, demoShow, demoShowRanges, mulDec, parseDec, roundHalfEven, type DemoRateOn } from './demoMoney'
import { read, write } from '../lib/storage'
import type {
  AnswersInput,
  ApplicationCosts,
  Diagram,
  ConnectionGroups,
  GroupAction,
  GroupAnswers,
  GroupCreate,
  GroupDetail,
  GroupEdit,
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
import { demoApplicationCosts, demoMapCosts, demoPutSplit, demoSplitData } from './demoCosts'
import { demoDiagram } from './demoDiagram'
import {
  DEMO_MAP_SETTINGS,
  DEMO_MAP_UPDATE,
  type DemoGroups,
  demoAnswers,
  demoCoverage,
  demoCreate,
  demoDecide,
  demoDetail,
  demoEdit,
  demoGroups,
  demoList,
  demoMerge,
} from './demoCostmap'
import {
  type DemoDeployState,
  demoAppFor,
  demoBreakEven,
  demoBuildRequest,
  demoCloudWatch,
  demoMoves,
  demoOptionDetail,
  demoOptions,
  demoProfile,
  emptyDeployState,
} from './demoDeploy'
import {
  type DemoStaffState,
  demoAcceptance,
  demoDecideReview,
  demoReview,
  demoReviews,
  demoSetBuildStatus,
  demoStaffBuild,
  demoStaffBuilds,
  emptyStaffState,
} from './demoStaff'
import {
  type DemoPartnerState,
  demoAddPartner,
  demoClearAnswer,
  demoPartner,
  demoPartners,
  demoRemovePartner,
  demoSaveAnswer,
  emptyPartnerState,
} from './demoPartners'
import type { PartnerAnswer, PartnerDetail, PartnerList, PartnerRow } from './partners'
import { demoStaffRates } from './demoRates'
import type { StaffRates } from './rates'
import { breakEvenFor, driftFor, reportFor, withDetailParts } from './demoDeployScreens'
import type {
  Acceptance,
  BreakEvenView,
  BuildRequest,
  CloudWatchOptIn,
  Decided,
  DriftView,
  MovesView,
  OptionDetail,
  OptionsView,
  ProfileView,
  ReportView,
  ReviewDecision,
  ReviewDetail,
  ReviewStatus,
  ReviewSummary,
  StaffBuildRequest,
} from './deploy'
import type { Provider } from '../lib/providers'
import { connectionKind, connectionLabel, providerOf } from '../lib/providers'
import type {
  AccountList,
  AzureConnection,
  Billing,
  CheckoutStart,
  PlanPreview,
  Invoice,
  AzureConnectionCreate,
  AzureConnectionSetup,
  AzureSignInApplied,
  AzureSignInConfig,
  AzureSignInPick,
  AzureSignInPlan,
  AzureSignInScopes,
  AzureStepResult,
  AlertSettings,
  AlertSettingsView,
  Anomaly,
  AnomalyDetail,
  AnomalyStatus,
  CommitmentList,
  CreditBalanceInput,
  CreditsCliff,
  CreditsRunway,
  GuardrailCheck,
  Guardrails,
  DataMap,
  RegionPlanner,
  DigestPreview,
  DigitalOceanOAuthConfig,
  ExportJob,
  ExportRequest,
  MonthlyReport,
  ReportList,
  NotificationChoices,
  NotificationPreferences,
  Api,
  AuditEntry,
  Budget,
  BudgetInput,
  BudgetStatus,
  AuditPage,
  CloudAccount,
  AuthConfig,
  Connection,
  ConnectionCreate,
  ConnectionIntent,
  ConnectionSetup,
  ConnectInvite,
  ConnectInviteView,
  InviteSessionApi,
  GcpConnectionCreate,
  GcpSettings,
  GcpSetup,
  CostBreakdown,
  CostChanges,
  CostContributor,
  CostDimension,
  CostForecast,
  CostMonths,
  CostSummary,
  CurrentRate,
  ShowResult,
  DailyCosts,
  DataDeletion,
  DeletionVerification,
  IntentSetup,
  Me,
  OfficialAverage,
  RatesPaid,
  InventorySummary,
  Invite,
  LastScan,
  Member,
  MonthState,
  PeriodReload,
  PermissionCheck,
  ProviderRemoval,
  Recommendation,
  ReloadStatus,
  RecommendationChange,
  RecommendationEvent,
  RecommendationQuery,
  RecommendationStatus,
  RecommendationSummary,
  ResourceScan,
  Role,
  RuleSettings,
  RuleSettingsView,
  SavingsPlanAdvisory,
  StackSteps,
  SupportGrant,
  SupportGrantRequest,
  Tenant,
  TenantChange,
  TenantDeletion,
  UsageSeries,
  ReportCurrencyView,
} from './types'
import { ApiError, RATE_FAR } from './types'
import { demoAdvisory, demoCommitments, demoR8 } from './demoCommitments'
import { demoDataMap, demoPlanner } from './demoLocation'
import { demoCsv } from './demoExports'
import {
  DEMO_AZURE_CHECKS,
  DEMO_AZURE_SCOPES,
  demoAzureConnection,
  demoAzurePlan,
  demoAzureSetup,
  demoOwnershipCode,
} from './demoAzure'
import { GRANTS, WHO_CAN } from '../lib/handoff'

// In-browser stand-in for the API, used by the public GitHub Pages build. Nothing leaves
// the browser and no AWS call is made; state lives in this viewer's localStorage only.

// Jira (PRD v2 4b-JIRA) is not in the demo: no demo workspace has `jiraIssues`, so no screen asks.
const noJira = async (): Promise<never> => {
  throw new ApiError(404, 'Jira is not part of the demo.')
}
// Nor is the weekly review (PRD v2 REV): no demo workspace has `weeklyReview`.
const noReview = async (): Promise<never> => {
  throw new ApiError(404, 'The weekly review is not part of the demo.')
}

const KEY = 'co.demo.v1'
// Illustrative rates for the demo only; real rates are set by Cloudoptics staff (FR-FX-06).
const DEMO_RATES: Record<string, number> = {
  NGN: 1530.25,
  KES: 129.4,
  GHS: 15.5,
  ZAR: 18.1,
  EGP: 48.6,
  RWF: 1410,
  UGX: 3690,
  TZS: 2600,
  GBP: 0.79,
  EUR: 0.92,
}
const COUNTRY: Record<string, [string, string]> = {
  NG: ['NGN', 'Africa/Lagos'],
  KE: ['KES', 'Africa/Nairobi'],
  GH: ['GHS', 'Africa/Accra'],
  ZA: ['ZAR', 'Africa/Johannesburg'],
  EG: ['EGP', 'Africa/Cairo'],
  RW: ['RWF', 'Africa/Kigali'],
  UG: ['UGX', 'Africa/Kampala'],
  TZ: ['TZS', 'Africa/Dar_es_Salaam'],
  GB: ['GBP', 'Europe/London'],
}

type DemoInvite = ConnectInvite & { token: string; intentId: string | null }

interface State {
  me: Me | null
  tenants: Tenant[]
  connections: Record<string, Connection[]>
  externalIds: Record<string, string>
  /** tenantId:recommendationId -> status changed in the demo. */
  recommendationStatus: Record<string, RecommendationStatus>
  /** tenantId:recommendationId -> assignee and history in the demo. */
  recommendationAssignee?: Record<string, string | null>
  recommendationEvents?: Record<string, RecommendationEvent[]>
  /** tenantId:recommendationId -> when it was marked done in the demo (verified a few seconds later). */
  recommendationDoneAt?: Record<string, string>
  ruleSettings?: Record<string, RuleSettings>
  /** connectionId -> when the demo last "scanned" it. */
  scannedAt?: Record<string, string>
  /** connectionId -> when the demo's running scan started (it takes `scanMs`). */
  scanStartedAt?: Record<string, string>
  /** tenantId -> month (YYYY-MM) -> the rate the workspace paid, as an admin entered it (FXT AC2). */
  ratesPaid?: Record<string, Record<string, { currency: string; rate: string; enteredBy: string | null; enteredAt: string }>>
  /** Budgets per tenant, as entered; how the month is going is worked out on each read. */
  budgets?: Record<string, (BudgetInput & { id: string; isActive: boolean; createdAt: string })[]>
  /** tenantId:anomalyId -> status and note set in the demo. */
  anomalyStatus?: Record<string, { status: AnomalyStatus; note: string | null; at: string }>
  alertSettings?: Record<string, AlertSettings>
  /** tenantId -> this browser's choices, and tenantId -> workspace defaults. */
  notificationsMine?: Record<string, Partial<NotificationChoices>>
  notificationDefaults?: Record<string, Partial<NotificationChoices>>
  /** tenantId -> months whose report was "made" in the demo, and extra report addresses. */
  reportsMade?: Record<string, Record<string, string>>
  reportEmails?: Record<string, string[]>
  /** tenantId -> credit balances entered in the demo, newest last. */
  creditBalances?: Record<string, (CreditBalanceInput & { enteredAt: string; asOf: string })[]>
  /** Open invites per tenant. Nobody else signs in to the demo, so they stay pending. */
  invites?: Record<string, Invite[]>
  /** Connections whose accounts have the resource stack (after a demo scan). */
  resourceAccess?: Record<string, boolean>
  /** connectionId -> the demo's latest reload of its bills. */
  reloads?: Record<string, { requestedAt: string; period: string | null }>
  /** Deletion requests per tenant, newest first. A workspace deletion never comes due in the demo. */
  deletions?: Record<string, DataDeletion[]>
  /** "Send to my cloud admin" requests per tenant; the demo's link opens in this browser. */
  connectInvites?: Record<string, DemoInvite[]>
  /** One-click links waiting for the (simulated) stack to report back. */
  intents?: Record<string, { tenantId: string; createdAt: number; connectionId: string | null }>
  /** Google Cloud connections: where the export is, and the connection's own Cloudoptics account. */
  gcp?: Record<string, { settings: GcpSettings; serviceAccount?: string }>
  /** Azure connections' own settings (the Connections page lists them with the others). */
  azure?: Record<string, { tenantId: string; conn: AzureConnection; code: string }>
  /** connectionId -> the demo's application groups (made on first read). */
  mapGroups?: Record<string, DemoGroups>
  /** tenantId -> the map's tag keys. */
  mapSettings?: Record<string, MapSettings>
  /** Deployment advice: the CloudWatch opt-in, moves marked done and build requests. */
  deploy?: DemoDeployState
  /** Cloudboosta's staff screens in the demo: review decisions and build-request statuses. */
  deployStaff?: DemoStaffState
  /** The staff design-partner pages (stage 3c): what staff added, removed and wrote. */
  partners?: DemoPartnerState
  /** deletionId -> the deleted connection's provider (its audit entry names it, as the API's). */
  deletionProviders?: Record<string, Provider>
  /** "Connect DigitalOcean" sign-ins in progress: state -> the workspace that started it. */
  doSignIns?: Record<string, { tenantId: string }>
  /** "Connect Azure": states waiting for the callback, and sign-in sessions (never a token). */
  azureSignIns?: Record<string, { tenantId: string }>
  azureSessions?: Record<string, { tenantId: string; plan?: AzureSignInPlan; steps?: AzureStepResult[]; used?: boolean }>
  /** tenantId -> the sample's second AWS account, shown in the budget guardrail answer only. */
  guardrailSample?: Record<string, string>
}

const DEMO_GRACE_DAYS = 7

/** As the API (privacy.service.stacks_to_delete): what the setup created in the account. */
function demoStackSteps(conn: Connection): StackSteps {
  const stacks =
    conn.stackName === 'cloudoptics-access'
      ? ['cloudoptics-access']
      : [
          conn.stackName || 'cloudoptics-billing-access',
          'cloudoptics-resource-access',
          ...(conn.accountType === 'management' ? ['cloudoptics-resource-stackset'] : []),
        ]
  return { awsAccountId: conn.awsAccountId, accountType: conn.accountType, stacks }
}

/** Plausible row counts for a demo connection's data (none if it never worked). */
function demoConnectionVerification(conn: Connection): DeletionVerification {
  const worked = conn.lastValidatedAt !== null
  const n = (count: number) => (worked ? count : 0)
  const counts: Record<string, number> = {
    cloud_connection: 1,
    cloud_account: n(conn.accountType === 'management' ? 3 : 1),
    connection_intent: n(1),
    sync_run: n(42),
    ingest_batch: n(3),
    billing_file: n(6),
    cost_daily: n(2_940),
    cost_resource_daily: n(8_115),
    cost_snapshot_ce: n(3),
    cost_reconciliation: n(3),
    resource: n(57),
    resource_metric: n(1_368),
    commitment: n(2),
    commitment_snapshot: n(1),
    recommendation: n(12),
    recommendation_event: n(9),
    anomaly: n(2),
  }
  const tables = Object.fromEntries(Object.entries(counts).map(([name, before]) => [name, { before, after: 0 }]))
  const rowsDeleted = Object.values(counts).reduce((a, b) => a + b, 0)
  return { tables, rowsDeleted, verified: true, accounts: [conn.awsAccountId], unusedTagSetsDeleted: n(4) }
}

/** The demo's ended months, newest first: last month matches its monthly report. */
const DEMO_MONTH_TOTALS = [1186.4, 1237.75, 1201.3]
const RELOAD_EVERY_MS = 3_600_000

/** As the API: final from the 6th of the month after. */
function demoMonthState(month: string): MonthState {
  const now = new Date()
  const current = now.toISOString().slice(0, 7)
  if (month >= current) return 'current'
  const next = new Date(Date.UTC(Number(month.slice(0, 4)), Number(month.slice(5, 7)), 6))
  return now.getTime() >= next.getTime() ? 'final' : 'changing'
}

const empty = (): State => ({
  me: null,
  tenants: [],
  connections: {},
  externalIds: {},
  recommendationStatus: {},
})

const DEFAULT_ALERT_SETTINGS: AlertSettings = {
  anomalyMinImpact: 50,
  anomalyMinImpactCurrency: 'USD',
  anomalyMinPercent: 30,
  anomalyEmails: [],
}

type DemoAnomaly = Pick<
  Anomaly,
  'id' | 'accountId' | 'accountName' | 'serviceCode' | 'serviceName' | 'contributors' | 'status' | 'note'
> & { daysAgo: number; base: number; spike: number }

// Illustrative anomalies for the demo estate: a forgotten load test and a NAT data spike.
const DEMO_ANOMALIES: DemoAnomaly[] = [
  {
    id: 'demo-anomaly-1',
    daysAgo: 2,
    accountId: '333333333333',
    accountName: 'demo-dev',
    serviceCode: 'AmazonEC2',
    serviceName: 'Amazon Elastic Compute Cloud',
    base: 18.4,
    spike: 142.6,
    status: 'open',
    note: null,
    contributors: [
      { usageType: 'EU-BoxUsage:c5.4xlarge', region: 'eu-west-1', actualUsd: 97.92, expectedUsd: 0, impactUsd: 97.92 },
      { usageType: 'EU-EBS:VolumeUsage.gp3', region: 'eu-west-1', actualUsd: 21.6, expectedUsd: 4.1, impactUsd: 17.5 },
      { usageType: 'EU-DataTransfer-Regional-Bytes', region: 'eu-west-1', actualUsd: 9.2, expectedUsd: 0.4, impactUsd: 8.8 },
    ],
  },
  {
    id: 'demo-anomaly-2',
    daysAgo: 9,
    accountId: '111111111111',
    accountName: 'demo-prod',
    serviceCode: 'AmazonVPC',
    serviceName: 'Amazon Virtual Private Cloud',
    base: 6.2,
    spike: 71.5,
    status: 'investigating',
    note: 'Backup job copying to S3 through the NAT gateway?',
    contributors: [
      { usageType: 'AFS1-NatGateway-Bytes', region: 'af-south-1', actualUsd: 63.1, expectedUsd: 1.9, impactUsd: 61.2 },
      { usageType: 'AFS1-NatGateway-Hours', region: 'af-south-1', actualUsd: 4.4, expectedUsd: 4.3, impactUsd: 0.1 },
    ],
  },
]

const isoDaysAgo = (days: number): string => {
  const now = new Date()
  return new Date(Date.UTC(now.getUTCFullYear(), now.getUTCMonth(), now.getUTCDate()) - days * 86_400_000)
    .toISOString()
    .slice(0, 10)
}

const dayCount = (from: string, to: string): number => Math.round((Date.parse(`${to}T00:00:00Z`) - Date.parse(`${from}T00:00:00Z`)) / DAY_MS)
const addDays = (iso: string, days: number): string => new Date(Date.parse(`${iso}T00:00:00Z`) + days * DAY_MS).toISOString().slice(0, 10)
const addMonths = (first: string, n: number): string => {
  const d = new Date(`${first}T00:00:00Z`)
  return new Date(Date.UTC(d.getUTCFullYear(), d.getUTCMonth() + n, 1)).toISOString().slice(0, 10)
}
const monthDays = (first: string): number => dayCount(first, addMonths(first, 1))
const monthsBetween = (from: string, month: string): number =>
  (Number(month.slice(0, 4)) - Number(from.slice(0, 4))) * 12 + Number(month.slice(5, 7)) - Number(from.slice(5, 7))
/** The last day of the month `iso` falls in (an AWS credit covers its whole expiry month). */
const endOfMonth = (iso: string): string => addDays(addMonths(`${iso.slice(0, 8)}01`, 1), -1)

const OPEN: RecommendationStatus[] = ['new', 'assigned', 'in_progress']

type DemoRec = Pick<
  Recommendation,
  'id' | 'ruleId' | 'type' | 'accountId' | 'regionId' | 'resourceId' | 'title' | 'costNowUsdMonth' | 'costAfterUsdMonth'
> &
  Partial<Recommendation>

// Illustrative findings for the demo estate (same accounts and regions as the cost data).
const DEMO_RECS: DemoRec[] = [
  {
    id: 'demo-rec-1',
    ruleId: 'R1_unattached_ebs',
    type: 'delete_unattached_volume',
    accountId: '333333333333',
    regionId: 'eu-west-1',
    resourceId: 'vol-0a1b2c3d4e5f60718',
    title: 'Delete unattached gp2 volume build-cache (500 GiB)',
    costNowUsdMonth: 55,
    costAfterUsdMonth: 0,
    reversibility: 'with_snapshot',
    riskScore: 30,
    riskFactors: [{ factor: 'no_recent_snapshot', points: 30 }],
    evidence: [{ kind: 'state', value: 'available', sinceDays: 41 }],
    fix: {
      steps: [
        "aws ec2 create-snapshot --volume-id vol-0a1b2c3d4e5f60718 --description 'CloudOptics backup of vol-0a1b2c3d4e5f60718' --region eu-west-1",
        'aws ec2 wait snapshot-completed --filters Name=volume-id,Values=vol-0a1b2c3d4e5f60718 --region eu-west-1',
        'aws ec2 delete-volume --volume-id vol-0a1b2c3d4e5f60718 --region eu-west-1',
      ],
      rollback: [
        'aws ec2 create-volume --snapshot-id <snapshot-id> --availability-zone eu-west-1a --volume-type gp2 --region eu-west-1',
      ],
      notes: 'Keep the snapshot until you are sure the data is not needed.',
      console: {
        url: 'https://eu-west-1.console.aws.amazon.com/ec2/home?region=eu-west-1#VolumeDetails:volumeId=vol-0a1b2c3d4e5f60718',
        steps: [
          'Open the volume in the AWS console.',
          'Choose Actions, then Create snapshot, and wait until the snapshot shows Completed.',
          'Choose Actions, then Delete volume, and confirm.',
        ],
      },
    },
  },
  {
    id: 'demo-rec-2',
    ruleId: 'R3_gp2_gp3',
    type: 'modify_volume_gp3',
    accountId: '111111111111',
    regionId: 'eu-west-1',
    resourceId: 'vol-0f9e8d7c6b5a40312',
    title: 'Change volume db-data from gp2 to gp3 (1000 GiB)',
    costNowUsdMonth: 110,
    costAfterUsdMonth: 98.8,
    reversibility: 'reversible',
    riskScore: 25,
    riskFactors: [{ factor: 'production', points: 25 }],
    recommendedConfig: { volumeType: 'gp3', iops: 3000, throughput: 250 },
    evidence: [{ kind: 'volumeType', value: 'gp2', sizeGiB: 1000 }],
    fix: {
      steps: [
        'aws ec2 modify-volume --volume-id vol-0f9e8d7c6b5a40312 --volume-type gp3 --iops 3000 --throughput 250 --region eu-west-1',
      ],
      rollback: ['aws ec2 modify-volume --volume-id vol-0f9e8d7c6b5a40312 --volume-type gp2 --region eu-west-1'],
      notes: 'Online change, no restart. A volume can be modified once every 6 hours.',
    },
  },
  {
    id: 'demo-rec-3',
    ruleId: 'R2_idle_lb',
    type: 'delete_idle_load_balancer',
    accountId: '333333333333',
    regionId: 'af-south-1',
    resourceId: 'staging-old-alb',
    title: 'Delete idle application load balancer staging-old-alb (no healthy targets)',
    costNowUsdMonth: 21.39,
    costAfterUsdMonth: 0,
    riskScore: 0,
    riskFactors: [],
    confidenceNotes: ['hourly_charge_only_lcu_excluded'],
    evidence: [{ kind: 'idleDays', value: 19 }],
    fix: {
      steps: [
        'aws elbv2 delete-load-balancer --load-balancer-arn arn:aws:elasticloadbalancing:af-south-1:333333333333:loadbalancer/app/staging-old-alb/50dc6c495c0c9188 --region af-south-1',
      ],
      rollback: [],
      notes: 'Check DNS records and listeners pointing at it before deleting.',
    },
  },
  {
    id: 'demo-rec-4',
    ruleId: 'R1_old_snapshot',
    type: 'delete_old_snapshot',
    accountId: '111111111111',
    regionId: 'eu-west-1',
    resourceId: 'snap-07c1d2e3f4a5b6c7d',
    title: 'Delete 412-day-old snapshot snap-07c1d2e3f4a5b6c7d of a deleted volume',
    costNowUsdMonth: 10,
    costAfterUsdMonth: 0,
    riskScore: 55,
    riskFactors: [
      { factor: 'production', points: 25 },
      { factor: 'data_loss', points: 30 },
    ],
    confidence: 'medium',
    confidenceNotes: ['savings_upper_bound_incremental'],
    evidence: [{ kind: 'sourceVolume', value: 'vol-0123456789abcdef0', exists: false }],
    fix: {
      steps: ['aws ec2 delete-snapshot --snapshot-id snap-07c1d2e3f4a5b6c7d --region eu-west-1'],
      rollback: [],
      notes: 'Deleting a snapshot cannot be undone.',
      alternative: {
        title: 'Archive instead (about 75% cheaper, 90-day minimum)',
        monthlyCostUsd: 2.5,
        steps: [
          'aws ec2 modify-snapshot-tier --snapshot-id snap-07c1d2e3f4a5b6c7d --storage-tier archive --region eu-west-1',
        ],
      },
    },
  },
  {
    id: 'demo-rec-5',
    ruleId: 'R2_idle_eip',
    type: 'release_idle_ip',
    accountId: '333333333333',
    regionId: 'af-south-1',
    resourceId: 'eipalloc-0a1b2c3d4e5f6a7b8',
    title: 'Release idle Elastic IP 203.0.113.25 (not attached to anything)',
    costNowUsdMonth: 3.65,
    costAfterUsdMonth: 0,
    riskScore: 0,
    riskFactors: [],
    evidence: [{ kind: 'state', value: 'unassociated', sinceDays: 12 }],
    fix: {
      steps: ['aws ec2 release-address --allocation-id eipalloc-0a1b2c3d4e5f6a7b8 --region af-south-1'],
      rollback: [],
      notes: 'A released address cannot be got back; update DNS or allow-lists that use it first.',
    },
  },
  {
    id: 'demo-rec-8',
    ruleId: 'R10_idle_nat',
    type: 'delete_idle_nat_gateway',
    accountId: '333333333333',
    regionId: 'af-south-1',
    resourceId: 'nat-0d1e2f3a4b5c6d7e8',
    title: 'Delete idle NAT gateway nat-0d1e2f3a4b5c6d7e8 (no traffic in 30 days)',
    costNowUsdMonth: 43.8,
    costAfterUsdMonth: 0,
    reversibility: 'reversible',
    // Scanned with access template 2.0.4: no route table sends traffic to it.
    riskScore: 0,
    riskFactors: [],
    confidenceNotes: ['no_routes_to_it'],
    currentConfig: { hourlyUsd: 0.06, bytesProcessed: 0 },
    evidence: [
      { kind: 'natBytes', value: 0, days: 30 },
      { kind: 'natHours', value: 720, days: 30 },
      { kind: 'billedDays', value: 30, days: 30 },
      { kind: 'usageType', value: 'AFS1-NatGateway-Hours' },
      { kind: 'routeTables', value: 0 },
    ],
    fix: {
      steps: [
        'aws ec2 describe-nat-gateways --nat-gateway-ids nat-0d1e2f3a4b5c6d7e8 --region af-south-1 > nat-0d1e2f3a4b5c6d7e8.json',
        "aws ec2 describe-route-tables --filters Name=route.nat-gateway-id,Values=nat-0d1e2f3a4b5c6d7e8 --query 'RouteTables[].[RouteTableId,Routes[?NatGatewayId==`nat-0d1e2f3a4b5c6d7e8`].DestinationCidrBlock]' --region af-south-1",
        'aws ec2 delete-nat-gateway --nat-gateway-id nat-0d1e2f3a4b5c6d7e8 --region af-south-1',
      ],
      rollback: [
        "aws ec2 create-nat-gateway --subnet-id '<subnet-id>' --allocation-id '<allocation-id>' --region af-south-1",
      ],
      notes:
        "The first command saves the gateway's configuration to nat-0d1e2f3a4b5c6d7e8.json; take the subnet and Elastic IP allocation from it to recreate the gateway. Keep the Elastic IP if allow-lists use its address.",
      console: {
        url: 'https://af-south-1.console.aws.amazon.com/vpc/home?region=af-south-1#NatGatewayDetails:natGatewayId=nat-0d1e2f3a4b5c6d7e8',
        steps: [
          'Open the NAT gateway in the AWS console and note its subnet, Elastic IP allocation ID and tags.',
          "No route tables send traffic to it (from the last resource scan). To be sure nothing was added since, open Route tables and search for the gateway's ID.",
          'Back on the NAT gateway, choose Actions, then Delete NAT gateway, and confirm. Keep its Elastic IP, or release it if you will not recreate the gateway.',
        ],
      },
    },
  },
  {
    id: 'demo-rec-9',
    ruleId: 'R6b_extended_support',
    type: 'upgrade_extended_support',
    accountId: '111111111111',
    regionId: 'eu-west-1',
    resourceId: 'reports-db',
    title: 'Upgrade database reports-db off PostgreSQL 12 Extended Support',
    costNowUsdMonth: 288,
    costAfterUsdMonth: 0,
    effort: 'M',
    reversibility: 'with_snapshot',
    restartRequired: true,
    riskScore: 60,
    riskFactors: [
      { factor: 'production', points: 25 },
      { factor: 'version_upgrade', points: 35 },
    ],
    currentConfig: { service: 'rds', engine: 'postgres', version: '12', supportYears: 'Yr1-Yr2' },
    recommendedConfig: { action: 'upgrade', engineVersion: 'standard_support' },
    evidence: [
      { kind: 'extendedSupportUsd', value: 288, days: 30 },
      { kind: 'billedDays', value: 30, days: 30 },
      { kind: 'usageType', value: 'EU-ExtendedSupport:Yr1-Yr2:PostgreSQL12' },
    ],
    fix: {
      steps: [
        "aws rds describe-db-engine-versions --engine postgres --engine-version 12 --query 'DBEngineVersions[].ValidUpgradeTarget[].EngineVersion' --region eu-west-1",
        'aws rds create-db-snapshot --db-instance-identifier reports-db --db-snapshot-identifier reports-db-before-upgrade --region eu-west-1',
        'aws rds wait db-snapshot-available --db-snapshot-identifier reports-db-before-upgrade --region eu-west-1',
        "aws rds modify-db-instance --db-instance-identifier reports-db --engine-version '<target-version>' --allow-major-version-upgrade --apply-immediately --region eu-west-1",
      ],
      rollback: [
        'aws rds restore-db-instance-from-db-snapshot --db-instance-identifier reports-db-restored --db-snapshot-identifier reports-db-before-upgrade --region eu-west-1',
      ],
      notes:
        "Pick a target from the first command's list that is in standard support. Major upgrades take the database offline for a few minutes and cannot be undone in place: to go back, restore the snapshot to a new database and point the application at it. Upgrade any read replicas and check the parameter group for the new version.",
      console: {
        url: 'https://eu-west-1.console.aws.amazon.com/rds/home?region=eu-west-1#database:id=reports-db;is-cluster=false',
        steps: [
          'Open the database in the AWS console.',
          "Test the upgrade first: restore a recent snapshot to a new database, upgrade that copy and run your application's tests against it.",
          'Choose Actions, then Take snapshot, and wait until the snapshot shows Available.',
          'Choose Modify, set the engine version to one in standard support, choose Continue, then pick when to apply it and choose Modify.',
        ],
      },
    },
  },
]

const SCHEDULER_TEMPLATE =
  'https://raw.githubusercontent.com/akinwunmi-akinrimisi/cloudboosta-cloudoptics-app/main/infra/cloudformation/scheduler/cloudoptics-scheduler.yaml'

/** R7 (PRD FR-ANA-07): non-production resources running 24/7, scheduled in the workspace's time zone. */
function demoScheduleRecs(timeZone: string, settings: RuleSettings): DemoRec[] {
  const { scheduleStart: start, scheduleEnd: end } = settings
  const minutes = (hhmm: string) => Number(hhmm.slice(0, 2)) * 60 + Number(hhmm.slice(3, 5))
  const onWeek = (5 * (minutes(end) - minutes(start))) / 60
  const offMonth = ((168 - onWeek) * 730) / 168
  const city = timeZone.split('/').pop()?.replace(/_/g, ' ') ?? timeZone
  const window = `${start}-${end} weekdays, ${city} time`
  const schedule = (rds: boolean) => ({
    tagKey: 'cloudoptics:schedule',
    tagValue: [`${start}-${end}`, 'MO-FR', timeZone].join(rds ? ' ' : ';'),
    start,
    end,
    days: 'MO-FR',
    timeZone,
    hoursOnPerWeek: onWeek,
    stackName: 'cloudoptics-scheduler',
    templateUrl: SCHEDULER_TEMPLATE,
    quickCreateUrl: null,
    rdsAutoStart: rds,
  })
  const evidence = (by: string, hourly: number) => [
    { kind: 'nonProduction', value: by },
    { kind: 'runningHoursPercent', value: 100, days: 14 },
    { kind: 'scheduledHoursPerWeek', value: onWeek },
    { kind: 'hoursOffPerMonth', value: Math.round(offMonth * 10) / 10 },
    { kind: 'hourlyRateUsd', value: hourly },
  ]
  const deploy =
    'Once per account and region: deploy the cloudoptics-scheduler stack from the link above. It runs in your account; Cloudoptics stays read-only.'
  const server = schedule(false)
  const db = schedule(true)
  const ec2Hourly = 0.0528
  const rdsHourly = 0.088
  return [
    {
      id: 'demo-rec-6',
      ruleId: 'R7_schedule_ec2',
      type: 'schedule_instance',
      accountId: '333333333333',
      regionId: 'af-south-1',
      resourceId: 'i-0c4d5e6f7a8b9c0d1',
      title: `Run non-production server staging-api (t3.medium) only in office hours: ${window}`,
      costNowUsdMonth: Math.round(ec2Hourly * 730 * 100) / 100,
      costAfterUsdMonth: Math.round(ec2Hourly * (730 - offMonth) * 100) / 100,
      savingsBasis: 'list_price',
      effort: 'M',
      reversibility: 'reversible',
      restartRequired: true,
      riskScore: 15,
      riskFactors: [{ factor: 'stops_out_of_hours', points: 15 }],
      confidenceNotes: ['schedule_saves_compute_only'],
      recommendedConfig: { tagKey: server.tagKey, schedule: server.tagValue },
      evidence: evidence('tag Environment=staging', ec2Hourly),
      fix: {
        steps: [
          `aws ec2 create-tags --resources i-0c4d5e6f7a8b9c0d1 --tags '[{"Key": "cloudoptics:schedule", "Value": "${server.tagValue}"}]' --region af-south-1`,
        ],
        rollback: [
          'aws ec2 delete-tags --resources i-0c4d5e6f7a8b9c0d1 --tags Key=cloudoptics:schedule --region af-south-1',
          'aws ec2 start-instances --instance-ids i-0c4d5e6f7a8b9c0d1 --region af-south-1',
        ],
        schedule: server,
        notes:
          'The scheduler stops the server at the end of the day and starts it in the morning; its disks stay, so nothing on them is lost.',
        console: {
          url: 'https://af-south-1.console.aws.amazon.com/ec2/home?region=af-south-1#InstanceDetails:instanceId=i-0c4d5e6f7a8b9c0d1',
          steps: [
            deploy,
            'Open the server in the AWS console.',
            'Choose the Tags tab, then Manage tags, then Add new tag.',
            `Enter the key cloudoptics:schedule and the value ${server.tagValue}, then choose Save.`,
          ],
        },
      },
    },
    {
      id: 'demo-rec-7',
      ruleId: 'R7_schedule_rds',
      type: 'schedule_database',
      accountId: '333333333333',
      regionId: 'af-south-1',
      resourceId: 'qa-orders-db',
      title: `Run non-production database qa-orders-db (db.t3.medium) only in office hours: ${window}`,
      costNowUsdMonth: Math.round(rdsHourly * 730 * 100) / 100,
      costAfterUsdMonth: Math.round(rdsHourly * (730 - offMonth) * 100) / 100,
      savingsBasis: 'list_price',
      effort: 'M',
      reversibility: 'reversible',
      restartRequired: true,
      riskScore: 45,
      riskFactors: [
        { factor: 'stops_out_of_hours', points: 15 },
        { factor: 'environment_from_name', points: 20 },
        { factor: 'database_stops_daily', points: 10 },
      ],
      confidence: 'medium',
      confidenceNotes: ['storage_not_included', 'rds_restarts_after_7_days'],
      recommendedConfig: { tagKey: db.tagKey, schedule: db.tagValue },
      evidence: evidence('name qa-orders-db', rdsHourly),
      fix: {
        steps: [
          `aws rds add-tags-to-resource --resource-name arn:aws:rds:af-south-1:333333333333:db:qa-orders-db --tags '[{"Key": "cloudoptics:schedule", "Value": "${db.tagValue}"}]' --region af-south-1`,
        ],
        rollback: [
          'aws rds remove-tags-from-resource --resource-name arn:aws:rds:af-south-1:333333333333:db:qa-orders-db --tag-keys cloudoptics:schedule --region af-south-1',
          'aws rds start-db-instance --db-instance-identifier qa-orders-db --region af-south-1',
        ],
        schedule: db,
        notes:
          'A stopped database keeps its data and settings but cannot be reached until it starts again; its storage and backups are still charged.',
        console: {
          url: 'https://af-south-1.console.aws.amazon.com/rds/home?region=af-south-1#database:id=qa-orders-db;is-cluster=false',
          steps: [
            deploy,
            'Open the database in the AWS console.',
            'Choose the Tags tab, then Add tags.',
            `Enter the key cloudoptics:schedule and the value ${db.tagValue}, then choose Add.`,
          ],
        },
      },
    },
  ]
}

const DAY_MS = 86_400_000

// Already verified in the demo (PRD US-5.2): one measured from the bills, one still estimated.
const DEMO_VERIFIED: DemoRec[] = [
  {
    id: 'demo-rec-10',
    ruleId: 'R3_gp2_gp3',
    type: 'modify_volume_gp3',
    accountId: '222222222222',
    regionId: 'eu-west-1',
    resourceId: 'vol-0c4d5e6f7a8b9c0d1',
    title: 'Change volume analytics-scratch from gp2 to gp3 (800 GiB)',
    costNowUsdMonth: 88,
    costAfterUsdMonth: 70.4,
    reversibility: 'reversible',
    riskScore: 15,
    riskFactors: [{ factor: 'environment_unknown', points: 15 }],
    recommendedConfig: { volumeType: 'gp3', iops: 3000, throughput: 125 },
    evidence: [{ kind: 'volumeType', value: 'gp2', sizeGiB: 800 }],
    status: 'verified',
    doneAt: new Date(Date.now() - 24 * DAY_MS).toISOString(),
    changedAt: new Date(Date.now() - 24 * DAY_MS).toISOString(),
    verifiedAt: new Date(Date.now() - 24 * DAY_MS + 9 * 3_600_000).toISOString(),
    verification: {
      check: 'volume_type_gp3',
      outcome: 'implemented',
      checkedAt: new Date(Date.now() - 24 * DAY_MS + 9 * 3_600_000).toISOString(),
      estimateUsdMonth: 17.6,
      measurement: {
        beforeDays: 30,
        afterDays: 22,
        beforeUsdDay: 2.93,
        afterUsdDay: 2.35,
        measuredAt: new Date(Date.now() - DAY_MS).toISOString(),
      },
    },
    realisedSavingsUsdMonth: 17.4,
    realisedBasis: 'cur',
    realisedAt: new Date(Date.now() - 16 * DAY_MS).toISOString(),
    fix: {
      steps: [
        'aws ec2 modify-volume --volume-id vol-0c4d5e6f7a8b9c0d1 --volume-type gp3 --iops 3000 --throughput 125 --region eu-west-1',
      ],
      rollback: ['aws ec2 modify-volume --volume-id vol-0c4d5e6f7a8b9c0d1 --volume-type gp2 --region eu-west-1'],
    },
  },
  {
    id: 'demo-rec-11',
    ruleId: 'R2_idle_eip',
    type: 'release_idle_ip',
    accountId: '111111111111',
    regionId: 'eu-west-1',
    resourceId: 'eipalloc-0f1e2d3c4b5a69788',
    title: 'Release idle Elastic IP 198.51.100.7 (not attached to anything)',
    costNowUsdMonth: 3.65,
    costAfterUsdMonth: 0,
    evidence: [{ kind: 'state', value: 'unassociated', sinceDays: 30 }],
    status: 'verified',
    changedAt: new Date(Date.now() - 3 * DAY_MS).toISOString(),
    verifiedAt: new Date(Date.now() - 3 * DAY_MS + 5 * 3_600_000).toISOString(),
    verification: {
      check: 'address_released',
      outcome: 'implemented',
      checkedAt: new Date(Date.now() - 3 * DAY_MS + 5 * 3_600_000).toISOString(),
      estimateUsdMonth: 3.65,
    },
    realisedSavingsUsdMonth: null,
    realisedBasis: null,
    fix: { steps: ['aws ec2 release-address --allocation-id eipalloc-0f1e2d3c4b5a69788 --region eu-west-1'], rollback: [] },
  },
]

/** What the demo's verification "sees" for each rule once a recommendation is marked done. */
const DEMO_CHECKS: Record<string, string> = {
  R1_unattached_ebs: 'volume_deleted',
  R1_old_snapshot: 'snapshot_deleted',
  R2_idle_eip: 'address_released',
  R2_idle_lb: 'load_balancer_deleted',
  R3_gp2_gp3: 'volume_type_gp3',
}

/** Marked done in the demo: "verified" after this long, as if a scan had run. */
const DEMO_VERIFY_MS = 4000

function demoRecommendation(r: DemoRec, status: RecommendationStatus): Recommendation {
  const savings = Math.round((r.costNowUsdMonth - r.costAfterUsdMonth) * 100) / 100
  const riskScore = r.riskScore ?? 0
  const riskLevel = riskScore > 65 ? 'high' : riskScore >= 35 ? 'medium' : 'low'
  const confidence = r.confidence ?? 'high'
  return {
    provider: 'aws',
    currentConfig: {},
    recommendedConfig: { action: 'delete' },
    savingsUsdMonth: savings,
    savingsBasis: 'effective_rate',
    effort: 'S',
    reversibility: 'irreversible',
    restartRequired: false,
    riskFactors: [],
    confidenceNotes: [],
    evidence: [],
    primaryOf: null,
    firstDetectedAt: new Date(Date.now() - 6 * 86_400_000).toISOString(),
    lastEvaluatedAt: new Date(Date.now() - 3 * 3_600_000).toISOString(),
    ...r,
    riskScore,
    riskLevel,
    confidence,
    priorityScore:
      savings * { high: 1, medium: 0.7, low: 0.4 }[confidence] * { low: 1, medium: 0.6, high: 0.3 }[riskLevel],
    fix: r.fix ?? { steps: [], rollback: [] },
    status,
    assigneeId: null,
  }
}

const DEMO_RULES = [
  'R1_unattached_ebs',
  'R1_old_snapshot',
  'R2_idle_eip',
  'R2_idle_lb',
  'R3_gp2_gp3',
  'R4_idle_ec2',
  'R4_idle_rds',
  'R5_rightsize_ec2',
  'R6_newer_generation',
  'R6_graviton',
  'R7_schedule_ec2',
  'R7_schedule_rds',
  'R6b_extended_support',
  'R10_idle_nat',
  'R8_savings_plan',
]

const DEFAULT_RULE_SETTINGS: RuleSettings = {
  disabledRules: [],
  ignoreTag: 'cloudoptics:ignore',
  idleCpuPercent: 5,
  idleDays: 14,
  nonprodPattern: '(^|[^a-z0-9])(dev|development|test|testing|staging|stage|qa|sandbox|uat)([^a-z]|$)',
  nonprodTagKeys: ['env', 'environment', 'stage'],
  scheduleStart: '07:00',
  scheduleEnd: '20:00',
}

function load(): State {
  const raw = read('local', KEY)
  if (!raw) return empty()
  try {
    const state = { ...empty(), ...(JSON.parse(raw) as State) }
    // A session saved before currency choice (PRD v2 CUR): everyone starts on USD (AC2), and the
    // workspace's old display currency is what its bills are paid in (AC9).
    if (state.me && !state.me.currency) state.me.currency = 'USD'
    for (const t of state.tenants) {
      const old = t as Tenant & { displayCurrency?: string }
      if (!t.paidInCurrency) t.paidInCurrency = old.displayCurrency ?? 'USD'
    }
    return state
  } catch {
    return empty()
  }
}

/** Demo rates: one per currency, the same every day (a real workspace has staff-set daily rates). */
function demoRate(currency: string): number | null {
  return currency === 'USD' ? 1 : (DEMO_RATES[currency] ?? null)
}

/**
 * The API's 409 title for a rate paid that waits for confirming (apps/api fx/routes._far_title):
 * the rates as `formatRate` writes them, 2 to 6 places. Checked against the API's capture.
 */
export function rateFarTitle(currency: string, rate: string, month: string, average: string | null): string {
  const typed = `1 USD = ${currency} ${formatRate(decText(roundHalfEven(parseDec(rate), 6)))}`
  const name = new Date(`${month}-01T00:00:00Z`).toLocaleDateString('en-GB', { month: 'long', year: 'numeric', timeZone: 'UTC' })
  const check = 'Check the statement; if the rate is right, confirm it.'
  if (average === null) return `There is no official rate for ${name} to check ${typed} against. ${check}`
  return `${typed} is more than 50% away from ${name}'s official average of ${currency} ${formatRate(average)}. ${check}`
}

/** A demo rate as the API sends it: a decimal string, six places. */
function demoRateText(currency: string): string | null {
  const rate = demoRate(currency)
  return rate === null ? null : decText(roundHalfEven(parseDec(String(rate)), 6))
}

/** The demo's stand-in for a report's currency view (apps/api reporting/monthly.py). */
function demoReportView(
  currency: 'USD' | 'NGN' | 'GBP',
  lastDay: string,
  f: {
    usd: number
    previousUsd: number
    drivers: [number, number][]
    credits: number
    anomalies: number
    open: number
    done: number
    top: number[]
  },
): ReportCurrencyView {
  const rate = demoRateText(currency)
  // The month before at a rate 3% lower (a currency that weakened), six places as the API keeps it.
  const before = rate === null ? null : decText(roundHalfEven(mulDecText(rate, '0.97'), 6))
  const previousDay = `${lastDay.slice(0, 8)}01`
  const at = (usd: number, r: string | null, day = lastDay) =>
    demoShow([{ days: [[day, String(usd)]] }], currency, r, day)[0]!
  const latest = (usd: number) => demoShow([{ usd: String(usd) }], currency, rate, lastDay)[0]!
  const minus = (a: Shown, b: Shown): Shown => ({ ...a, amount: subText(a.amount, b.amount), rate: null })
  const total = at(f.usd, rate)
  const previousTotal = at(f.previousUsd, before, previousDay)
  const usage = currency === 'USD' || before === null ? null : at(f.usd - f.previousUsd, before).amount
  return {
    currency,
    basis: 'official',
    estimated: false,
    total,
    previousTotal,
    change: minus(total, previousTotal),
    usageEffect: usage,
    fxEffect: usage === null ? null : subText(subText(total.amount, previousTotal.amount), usage),
    rate,
    previousRate: before,
    latestRate: rate,
    latestDate: lastDay,
    creditsApplied: at(f.credits, rate),
    anomaliesImpact: at(f.anomalies, rate),
    openSavings: latest(f.open),
    doneSavings: latest(f.done),
    realisedSavings: latest(0),
    drivers: f.drivers.map(([now, then]) => {
      const a = at(now, rate)
      const b = at(then, before, previousDay)
      return { usd: a, previous: b, change: minus(a, b) }
    }),
    topSavings: f.top.map(latest),
  }
}

function mulDecText(a: string, b: string): ReturnType<typeof parseDec> {
  return mulDec(parseDec(a), parseDec(b))
}

/** a - b, both decimal strings rounded to the same minor unit: exact, nothing rounded. */
function subText(a: string, b: string): string {
  const neg = parseDec(b)
  return decText(addDec(parseDec(a), { units: -neg.units, scale: neg.scale }))
}

function isoDay(d: Date): string {
  return d.toISOString().slice(0, 10)
}

const delay = (ms: number) => new Promise((r) => setTimeout(r, ms))

function randomId(): string {
  return crypto.randomUUID()
}

/** What a working read-only DigitalOcean token shows on the Connections page. */
const DEMO_DO_CHECKS: PermissionCheck[] = [
  { id: 'account', label: 'Read the team', status: 'ok', message: 'Team Sample Team.', hint: null },
  { id: 'billing', label: 'Read the balance', status: 'ok', message: 'Works (billing:read).', hint: null },
  { id: 'invoices', label: 'Read invoices', status: 'ok', message: 'Works (billing:read).', hint: null },
  { id: 'droplets', label: 'List Droplets', status: 'ok', message: 'Works (droplet:read).', hint: null },
  {
    id: 'read_only',
    label: 'Token is read-only',
    status: 'ok',
    message: 'DigitalOcean refuses changes with this token.',
    hint: null,
  },
]

function externalId(): string {
  const bytes = crypto.getRandomValues(new Uint8Array(32))
  return btoa(String.fromCharCode(...bytes))
    .replace(/\+/g, '-')
    .replace(/\//g, '_')
    .replace(/=+$/, '')
}

/** A connection's own Cloudoptics account, as the API names them (providers/gcp/identity.py). */
function demoGcpAccount(): string {
  const hex = Array.from(crypto.getRandomValues(new Uint8Array(6)), (b) => b.toString(16).padStart(2, '0')).join('')
  return `co-${hex}@cloudoptics-demo.iam.gserviceaccount.com`
}
const GCP_ROLES: GcpSetup['roles'] = [
  { role: 'roles/compute.viewer', title: 'Compute Viewer' },
  { role: 'roles/monitoring.viewer', title: 'Monitoring Viewer' },
  { role: 'roles/recommender.computeViewer', title: 'Compute Recommender Viewer' },
  { role: 'roles/recommender.cloudsqlViewer', title: 'Cloud SQL Recommender Viewer' },
  { role: 'roles/cloudsql.viewer', title: 'Cloud SQL Viewer' },
]
const GCP_PROJECT = /^[a-z][a-z0-9-]{4,28}[a-z0-9]$/

/** The demo's checks of a Google Cloud connection: the same checks the API runs. */
function demoGcpChecks(s: GcpSettings): PermissionCheck[] {
  const ok = (id: string, label: string, message: string): PermissionCheck => ({ id, label, status: 'ok', message, hint: null })
  return [
    ok('federation', 'Sign in as your Cloudoptics account', 'Signed in.'),
    ok('dataset', 'Read the billing export dataset', `Dataset ${s.exportProjectId}.${s.exportDatasetId} is shared.`),
    ok('export_table', 'Find the FOCUS table', `${s.exportTableId} has FOCUS rows.`),
    ok(
      'query_jobs',
      'Run BigQuery queries',
      s.queryProjectId ? `Queries run in ${s.queryProjectId}, which pays for them.` : 'Queries run in Cloudoptics’ project, at our cost.',
    ),
    ok('billing_account', 'Match the billing account', `The export is billing account ${s.billingAccountId}.`),
    {
      id: 'projects',
      label: 'Read resources and recommendations',
      status: 'skipped',
      message: 'Checked once the first bill names your projects.',
      hint: null,
    },
  ]
}

/** The same commands the API returns (providers/gcp/connect.py). */
function demoGcpCommands(s: GcpSettings, serviceAccount: string): GcpSetup['commands'] {
  const member = `serviceAccount:${serviceAccount}`
  const location = s.datasetLocation ? ` --location=${s.datasetLocation}` : ''
  const grant = `GRANT \`roles/bigquery.dataViewer\` ON SCHEMA \`${s.exportProjectId}.${s.exportDatasetId}\` TO "${member}"`
  const roles = GCP_ROLES.map((r) => r.role).join(' ')
  return [
    {
      id: 'dataset',
      title: 'Share the dataset (and, for a view, each dataset it reads)',
      command: `bq query --nouse_legacy_sql${location} '${grant}'`,
      optional: false,
    },
    ...(s.queryProjectId
      ? [
          {
            id: 'jobs',
            title: `Let Cloudoptics run queries in ${s.queryProjectId} (billed to that project)`,
            command: `gcloud projects add-iam-policy-binding ${s.queryProjectId} --member=${member} --role=roles/bigquery.jobUser --condition=None`,
            optional: false,
          },
        ]
      : []),
    {
      id: 'projects',
      title: 'Optional: resources and recommendations (or once with gcloud organizations add-iam-policy-binding)',
      command: `for p in ${s.exportProjectId}; do for r in ${roles}; do gcloud projects add-iam-policy-binding "$p" --member=${member} --role="$r" --condition=None; done; done`,
      optional: true,
    },
  ]
}

export class DemoApi implements Api {
  readonly mode = 'demo' as const
  private state: State = load()
  private readonly latencyMs: number

  /** How long a demo resource scan runs, so the progress bar can be seen. */
  private readonly scanMs: number

  /** How long a demo reload of the bills runs (it shows as running until then). */
  private readonly reloadMs: number

  /** This session's exports (not kept across reloads): the file, and when a "large" one is ready. */
  private readonly exports = new Map<string, { tenantId: string; job: ExportJob; csv: string; startedAt: number; readyAt: number }>()

  constructor(latencyMs = 250) {
    this.latencyMs = latencyMs
    this.scanMs = latencyMs * 32
    this.reloadMs = latencyMs * 16
  }

  private save(): void {
    write('local', KEY, JSON.stringify(this.state))
  }

  private async tick(): Promise<void> {
    if (this.latencyMs) await delay(this.latencyMs)
  }

  private requireMe(): Me {
    if (!this.state.me) throw new ApiError(401, 'Authentication required')
    return this.state.me
  }

  private tenant(tenantId: string): Tenant {
    const t = this.state.tenants.find((x) => x.id === tenantId)
    if (!t) throw new ApiError(404, 'Workspace not found')
    return t
  }

  async authConfig(): Promise<AuthConfig> {
    return {
      mode: 'dev',
      configured: true,
      provider: null,
      issuer: null,
      clientId: null,
    }
  }

  isSignedIn(): boolean {
    return this.state.me !== null
  }

  async signIn(email: string, name?: string): Promise<void> {
    await this.tick()
    const existing = this.state.me
    this.state.me =
      existing && existing.email === email.toLowerCase()
        ? existing
        : {
            id: randomId(),
            email: email.toLowerCase(),
            displayName: name ?? null,
            currency: 'USD',
            memberships: [],
          }
    if (existing && existing.email !== email.toLowerCase()) {
      this.state = { ...empty(), me: this.state.me }
    }
    this.save()
  }

  signOut(): void {
    this.state = empty()
    this.save()
  }

  /**
   * The sample workspace the public site links to (SITE-14): signed in to "Kola Pay" with one
   * AWS account already connected and scanned, so /demo/ opens on the Overview in one click.
   * Does nothing if this browser already has a demo session (its own or the sample).
   */
  openSample(): void {
    if (this.state.me) return
    const now = new Date().toISOString()
    const [currency, timeZone] = COUNTRY.NG!
    const tenant: Tenant = {
      id: randomId(),
      name: 'Kola Pay',
      countryCode: 'NG',
      paidInCurrency: currency,
      timeZone,
      mfaRequired: false,
      status: 'active',
      createdAt: now,
      role: 'admin',
    }
    const account = '123456789012'
    const conn: Connection = {
      id: randomId(),
      provider: 'aws',
      awsAccountId: account,
      accountType: 'standalone',
      roleArn: `arn:aws:iam::${account}:role/CloudopticsBillingReadOnly`,
      status: 'healthy',
      createCurExport: true,
      curBucket: `cloudoptics-cur-${account}`,
      curPrefix: 'cloudoptics',
      curExportArn: `arn:aws:bcm-data-exports:us-east-1:${account}:export/cloudoptics-cur2-demo`,
      permissionChecks: [
        { id: 'assume_role', label: 'Assume the Cloudoptics role', status: 'ok', message: 'Role assumed.', hint: null },
        { id: 'cost_explorer', label: 'Read Cost Explorer', status: 'ok', message: 'Cost data readable.', hint: null },
        { id: 'cur_export', label: 'Find the CUR 2.0 export', status: 'ok', message: 'Found export cloudoptics-cur2.', hint: null },
        { id: 'cur_delivery', label: 'Read the export bucket', status: 'ok', message: 'Bills delivered.', hint: null },
        { id: 'organization', label: 'Check the account type', status: 'ok', message: 'Account type confirmed.', hint: null },
        { id: 'savings_plans', label: 'Read Savings Plans', status: 'ok', message: 'Savings Plans readable.', hint: null },
      ],
      lastError: null,
      lastValidatedAt: now,
      createdAt: now,
      stackName: 'cloudoptics-access',
      stackVersion: '2.1.0',
      // The sample shows the application map switched on, with a finished discovery.
      mapAccess: 'on',
    }
    this.state = {
      ...empty(),
      me: {
        id: randomId(),
        email: 'aisha@kolapay.example',
        displayName: 'Aisha (sample)',
        currency: 'USD',
        memberships: [{ tenantId: tenant.id, tenantName: tenant.name, role: 'admin' }],
      },
      tenants: [tenant],
      connections: { [tenant.id]: [conn] },
      externalIds: { [conn.id]: externalId() },
      resourceAccess: { [conn.id]: true },
      scannedAt: { [conn.id]: now },
      // The budget guardrail check (PRD v2 GRD) shows both answers: the account above has no
      // budget alert, and a second sample account has one. That account is in the guardrail
      // answer only, so no other page's figures change (review N4, ADR-026).
      guardrailSample: { [tenant.id]: '210987654321' },
    }
    this.save()
  }

  async me(): Promise<Me> {
    await this.tick()
    return structuredClone(this.requireMe())
  }

  async updateMe(currency: ViewCurrency): Promise<Me> {
    await this.tick()
    const me = this.requireMe()
    me.currency = currency
    this.save()
    return structuredClone(me)
  }

  async setFxBasis(basis: RateBasis | null): Promise<Me> {
    await this.tick()
    const me = this.requireMe()
    me.fxBasis = basis
    this.save()
    return structuredClone(me)
  }

  /** The demo's rates paid for a workspace, in the currency its bills are paid in (FXT AC2). */
  private paidRates(tenantId: string): Record<string, string> {
    const currency = this.tenant(tenantId).paidInCurrency
    const all = this.state.ratesPaid?.[tenantId] ?? {}
    return Object.fromEntries(Object.entries(all).filter(([, r]) => r.currency === currency).map(([m, r]) => [m, r.rate]))
  }

  async ratesPaid(tenantId: string): Promise<RatesPaid> {
    await this.tick()
    const tenant = this.tenant(tenantId)
    const role = this.requireMe().memberships.find((m) => m.tenantId === tenantId)?.role
    const all = this.state.ratesPaid?.[tenantId] ?? {}
    return {
      currency: tenant.paidInCurrency,
      canEdit: role === 'admin' && tenant.paidInCurrency !== 'USD',
      months: Object.entries(all)
        .filter(([, r]) => r.currency === tenant.paidInCurrency)
        .sort(([a], [b]) => b.localeCompare(a))
        .map(([month, r]) => ({ month, ...r })),
    }
  }

  async officialRate(tenantId: string, month: string): Promise<OfficialAverage> {
    await this.tick()
    const currency = this.tenant(tenantId).paidInCurrency
    // The demo's official rate is the same every day, so it is each month's average.
    return { month, currency, rate: currency === 'USD' ? null : demoRateText(currency) }
  }

  async setRatePaid(tenantId: string, month: string, rate: string, confirm = false): Promise<RatesPaid> {
    await this.tick()
    const tenant = this.tenant(tenantId)
    const me = this.requireMe()
    if (me.memberships.find((m) => m.tenantId === tenantId)?.role !== 'admin') throw new ApiError(403, 'Admins only')
    if (tenant.paidInCurrency === 'USD') {
      throw new ApiError(409, "This workspace's bills are paid in USD: there is no rate to enter.")
    }
    if (!/^\d{4}-(0[1-9]|1[0-2])$/.test(month) || month > new Date().toISOString().slice(0, 7)) {
      throw new ApiError(422, 'Request validation failed', [{ field: 'month', message: 'Choose a month that has started' }])
    }
    // A decimal string above zero, at most six places (the API's numeric(18, 6)).
    if (!/^\d{1,9}(\.\d{1,6})?$/.test(rate) || parseDec(rate).units <= 0n) {
      throw new ApiError(422, 'Request validation failed', [{ field: 'rate', message: 'Enter a rate above zero' }])
    }
    // More than 50% from the month's official average, either way, or no average to check it
    // against, waits for the admin to confirm it (apps/api fx/routes.set_rate_paid, review r2
    // item 6, r3): 2 x |rate - average| > average.
    const average = demoRateText(tenant.paidInCurrency)
    let unchecked = average === null
    if (average !== null) {
      const diff = addDec(parseDec(rate), mulDec(parseDec(average), parseDec('-1')))
      const twice = mulDec(diff, parseDec(diff.units < 0n ? '-2' : '2'))
      unchecked = addDec(twice, mulDec(parseDec(average), parseDec('-1'))).units > 0n
    }
    if (!confirm && unchecked) {
      throw new ApiError(409, rateFarTitle(tenant.paidInCurrency, rate, month, average), [], RATE_FAR)
    }
    const text = decText(roundHalfEven(parseDec(rate), 6))
    this.state.ratesPaid = { ...this.state.ratesPaid }
    this.state.ratesPaid[tenantId] = {
      ...this.state.ratesPaid[tenantId],
      [month]: { currency: tenant.paidInCurrency, rate: text, enteredBy: me.email, enteredAt: new Date().toISOString() },
    }
    this.save()
    return this.ratesPaid(tenantId)
  }

  async deleteRatePaid(tenantId: string, month: string): Promise<void> {
    await this.tick()
    this.tenant(tenantId)
    if (this.requireMe().memberships.find((m) => m.tenantId === tenantId)?.role !== 'admin') throw new ApiError(403, 'Admins only')
    const mine = this.state.ratesPaid?.[tenantId]
    if (!mine?.[month]) throw new ApiError(404, 'No rate paid for that month.')
    delete mine[month]
    this.save()
  }

  async createTenant(body: { name: string; countryCode: string }): Promise<Tenant> {
    await this.tick()
    const me = this.requireMe()
    const name = body.name.trim()
    if (!name) throw new ApiError(422, 'Request validation failed', [{ field: 'name', message: 'Enter a name' }])
    const [, tz] = COUNTRY[body.countryCode] ?? ['USD', 'UTC']
    const tenant: Tenant = {
      id: randomId(),
      name,
      countryCode: body.countryCode,
      // Bills are paid in NGN in Nigeria and in USD elsewhere until an admin says otherwise (FXT AC1).
      paidInCurrency: body.countryCode === 'NG' ? 'NGN' : 'USD',
      timeZone: tz,
      mfaRequired: false,
      status: 'active',
      createdAt: new Date().toISOString(),
      role: 'admin',
      deployAdvice: true,
      engineerDayCost: null,
      engineerDayCurrency: null,
      guardrailCheck: true,
      dataLocation: true,
    }
    this.state.tenants.push(tenant)
    me.memberships.push({
      tenantId: tenant.id,
      tenantName: name,
      role: 'admin',
    })
    this.save()
    return structuredClone(tenant)
  }

  async getTenant(tenantId: string): Promise<Tenant> {
    await this.tick()
    return structuredClone({ deployAdvice: true, engineerDayCost: null, engineerDayCurrency: null, narrativeEnabled: false, narrativeRealNames: false, guardrailCheck: true, dataLocation: true, ...this.tenant(tenantId) })
  }

  async updateTenant(tenantId: string, change: TenantChange): Promise<Tenant> {
    await this.tick()
    const tenant = this.tenant(tenantId)
    if ('engineerDayCost' in change || 'engineerDayCurrency' in change) {
      // The team day rate (plan Task 20): both or neither, a positive amount, no default.
      const { engineerDayCost: cost = null, engineerDayCurrency: currency = null } = change
      const problems: { field: string; message: string }[] = []
      if ((cost === null) !== (currency === null)) {
        problems.push({ field: 'engineerDayCost', message: 'Give an amount and a currency, or neither' })
      } else if (cost !== null && !(Number(cost) > 0)) {
        problems.push({ field: 'engineerDayCost', message: 'Enter an amount above zero' })
      }
      if (problems.length) throw new ApiError(422, 'Request validation failed', problems)
    }
    Object.assign(tenant, change)
    this.save()
    return structuredClone({ deployAdvice: true, engineerDayCost: null, engineerDayCurrency: null, narrativeEnabled: false, narrativeRealNames: false, guardrailCheck: true, dataLocation: true, ...tenant })
  }

  async listMembers(tenantId: string): Promise<Member[]> {
    const tenant = this.tenant(tenantId)
    const me = this.requireMe()
    return [{ userId: me.id, email: me.email, displayName: me.displayName, role: 'admin', joinedAt: tenant.createdAt }]
  }

  /** A budget with this month's spend from the demo bills (same figures as the Overview). */
  private async budgetView(tenantId: string, b: BudgetInput & { id: string; isActive: boolean; createdAt: string }): Promise<Budget> {
    const summary = await this.costSummary(tenantId)
    const total = summary.monthToDate?.effective ?? 0
    let actualUsd = total
    if (b.scope.type === 'accounts') {
      const byAccount = await this.costBreakdown(tenantId, 'account', 50)
      const part = byAccount.items.filter((i) => b.scope.accounts.includes(i.key)).reduce((s, i) => s + i.amount, 0)
      actualUsd = byAccount.total ? (total * part) / byAccount.total : 0
    }
    const forecastUsd = summary.forecast && total ? (summary.forecast.amount * actualUsd) / total : null
    // The budget's own currency at today's rate (CUR AC8), at the workspace's default basis for
    // it: the rate paid once entered (apps/api budgets.service.budget_rate, review r2 item 5).
    const { rate, basis: rateBasis, estimated: rateEstimated, words: rateWords } = this.budgetRate(tenantId, b.currency)
    // Money as the API rounds it (budgets.service, review r3): exact decimals, once, half to even, to
    // the currency's minor unit; a float read through its shortest form, as Decimal(str(x)).
    const dec = (n: number) => parseDec(String(n))
    const money = (d: Dec, currency: string) => Number(decText(roundHalfEven(d, minorDigits(currency))))
    const inBudget = (usd: number | null) => (rate && usd !== null ? money(mulDec(dec(usd), dec(rate)), b.currency) : null)
    const amountUsd = rate ? money(divDec(dec(b.amount), dec(rate)), 'USD') : null
    const hasData = summary.status === 'ready' || summary.status === 'provisional'
    const status: BudgetStatus =
      amountUsd === null ? 'no_rate' : !hasData ? 'no_data' : actualUsd >= amountUsd ? 'over' : (forecastUsd ?? 0) >= amountUsd ? 'at_risk' : 'on_track'
    // Python's round(x, 1): half to even on the float's exact value.
    const pct = (usd: number | null) =>
      usd === null || !amountUsd ? null : Number(decText(roundHalfEven(parseDec(((100 * usd) / amountUsd).toFixed(20)), 1)))
    return {
      ...structuredClone(b),
      status,
      period: `${new Date().toISOString().slice(0, 7)}-01`,
      dataThrough: summary.dataThrough,
      rate,
      rateBasis,
      rateEstimated,
      rateWords,
      amountUsd,
      actual: inBudget(actualUsd),
      actualUsd: money(dec(actualUsd), 'USD'),
      forecast: inBudget(forecastUsd),
      forecastUsd: forecastUsd === null ? null : money(dec(forecastUsd), 'USD'),
      actualPercent: pct(actualUsd),
      forecastPercent: pct(forecastUsd),
      thresholds: b.thresholds.map((t) => {
        const value = t.kind === 'actual' ? actualUsd : forecastUsd
        const crossed = amountUsd !== null && hasData && value !== null && value >= (amountUsd * t.percent) / 100
        return { ...t, crossed, alerted: crossed }
      }),
    }
  }

  /** Today's rate for a budget's currency at the workspace's default basis (a month without a rate paid: the market rate, estimated). */
  private budgetRate(
    tenantId: string,
    currency: string,
  ): { rate: number | null; basis: RateBasis | null; estimated: boolean; words: string | null } {
    const official = demoRate(currency)
    const paid = currency === this.tenant(tenantId).paidInCurrency && currency !== 'USD' ? this.paidRates(tenantId) : {}
    if (official === null) return { rate: null, basis: null, estimated: false, words: null }
    if (!Object.keys(paid).length) return { rate: official, basis: 'official', estimated: false, words: 'the official rate' }
    const now = new Date()
    const month = paid[now.toISOString().slice(0, 7)]
    if (month !== undefined) return { rate: Number(month), basis: 'paid', estimated: false, words: 'the rate you paid' }
    // The demo's market rate is 3% weaker than its official one (rateBook); words as budgets.service.checked_at.
    const name = now.toLocaleDateString('en-GB', { month: 'long', year: 'numeric', timeZone: 'UTC' })
    const words = `the market rate (estimated: no rate paid for ${name})`
    return { rate: Math.round(official * 1.03 * 1e6) / 1e6, basis: 'market', estimated: true, words }
  }

  async listBudgets(tenantId: string): Promise<Budget[]> {
    await this.tick()
    this.tenant(tenantId)
    return Promise.all((this.state.budgets?.[tenantId] ?? []).map((b) => this.budgetView(tenantId, b)))
  }

  private checkBudget(tenantId: string, body: Partial<BudgetInput>): void {
    const allowed = [...new Set(['USD', 'NGN', 'GBP', this.tenant(tenantId).paidInCurrency])]
    if (body.currency && !allowed.includes(body.currency)) {
      throw new ApiError(422, `A budget is in one of ${allowed.join(', ')}.`)
    }
    if (body.amount !== undefined && !(body.amount > 0)) throw new ApiError(422, 'The amount must be more than 0.')
    if (body.name !== undefined && !body.name.trim()) throw new ApiError(422, 'A budget needs a name.')
    if (body.scope?.type === 'accounts' && body.scope.accounts.length === 0) {
      throw new ApiError(422, 'Choose at least one account.')
    }
  }

  async createBudget(tenantId: string, body: BudgetInput): Promise<Budget> {
    await this.tick()
    this.checkBudget(tenantId, body)
    const stored = { ...structuredClone(body), name: body.name.trim(), id: randomId(), isActive: true, createdAt: new Date().toISOString() }
    ;((this.state.budgets ??= {})[tenantId] ??= []).push(stored)
    this.save()
    return this.budgetView(tenantId, stored)
  }

  async updateBudget(tenantId: string, id: string, change: Partial<BudgetInput> & { isActive?: boolean }): Promise<Budget> {
    await this.tick()
    this.checkBudget(tenantId, change)
    const stored = this.state.budgets?.[tenantId]?.find((b) => b.id === id)
    if (!stored) throw new ApiError(404, 'Budget not found')
    Object.assign(stored, structuredClone(change), change.name ? { name: change.name.trim() } : {})
    this.save()
    return this.budgetView(tenantId, stored)
  }

  async deleteBudget(tenantId: string, id: string): Promise<void> {
    await this.tick()
    const list = this.state.budgets?.[tenantId] ?? []
    if (!list.some((b) => b.id === id)) throw new ApiError(404, 'Budget not found')
    this.state.budgets![tenantId] = list.filter((b) => b.id !== id)
    this.save()
  }

  async inviteMember(tenantId: string, email: string, role: Role): Promise<Invite> {
    await this.tick()
    this.tenant(tenantId)
    const me = this.requireMe()
    const address = email.trim().toLowerCase()
    if (!/^[^@\s]+@[^@\s]+\.[^@\s]+$/.test(address)) {
      throw new ApiError(422, 'Request validation failed', [{ field: 'email', message: 'Enter an email address' }])
    }
    if (address === me.email) throw new ApiError(409, `${address} is already in this workspace`)
    const now = new Date()
    const invite: Invite = {
      id: randomId(),
      email: address,
      role,
      invitedByEmail: me.email,
      createdAt: now.toISOString(),
      expiresAt: new Date(now.getTime() + 7 * 86_400_000).toISOString(),
      status: 'pending',
      emailSent: false,
    }
    const invites = ((this.state.invites ??= {})[tenantId] ??= [])
    this.state.invites[tenantId] = [invite, ...invites.filter((i) => i.email !== address)]
    this.save()
    return structuredClone(invite)
  }

  async listInvites(tenantId: string): Promise<Invite[]> {
    await this.tick()
    this.tenant(tenantId)
    return structuredClone(this.state.invites?.[tenantId] ?? []).map((i) => ({ ...i, emailSent: null }))
  }

  async revokeInvite(tenantId: string, inviteId: string): Promise<void> {
    await this.tick()
    const invites = this.state.invites?.[tenantId] ?? []
    if (!invites.some((i) => i.id === inviteId)) throw new ApiError(404, 'Invite not found')
    ;(this.state.invites ??= {})[tenantId] = invites.filter((i) => i.id !== inviteId)
    this.save()
  }

  // The demo workspace has one member, its only admin.
  async changeRole(tenantId: string, userId: string, role: Role): Promise<void> {
    await this.tick()
    this.tenant(tenantId)
    if (userId === this.requireMe().id && role !== 'admin') {
      throw new ApiError(409, 'A workspace needs at least one admin. Make someone else admin first.')
    }
  }

  async removeMember(tenantId: string, userId: string): Promise<void> {
    await this.tick()
    this.tenant(tenantId)
    if (userId === this.requireMe().id) {
      throw new ApiError(409, 'A workspace needs at least one admin. Make someone else admin first.')
    }
    throw new ApiError(404, 'Member not found')
  }

  async sendConnectInvite(tenantId: string, email: string, provider: Provider): Promise<ConnectInvite> {
    await this.tick()
    const me = this.requireMe()
    this.tenant(tenantId)
    const address = email.trim().toLowerCase()
    if (!/^[^@\s]+@[^@\s]+\.[^@\s]+$/.test(address)) {
      throw new ApiError(422, 'Request validation failed', [{ field: 'email', message: 'Enter an email address.' }])
    }
    const all = ((this.state.connectInvites ??= {})[tenantId] ??= [])
    for (const old of all) {
      if (old.provider === provider && old.email === address && !old.connectedAt && !old.revokedAt) {
        old.revokedAt = new Date().toISOString()
        old.status = 'revoked'
      }
    }
    const now = new Date()
    const token = `demo${randomId().replace(/-/g, '')}`
    const invite: DemoInvite = {
      id: randomId(),
      provider,
      email: address,
      status: 'sent',
      invitedByEmail: me.email,
      createdAt: now.toISOString(),
      expiresAt: new Date(now.getTime() + 7 * DAY_MS).toISOString(),
      openedAt: null,
      connectedAt: null,
      revokedAt: null,
      connectionId: null,
      // Nothing leaves the browser: the demo shows the admin's link instead of emailing it.
      emailSent: false,
      demoLink: `#/connect-invite/${token}`,
      token,
      intentId: null,
    }
    all.unshift(invite)
    this.save()
    return publicInvite(invite)
  }

  /** As the API's settle: connected once its connection works, expired after 7 days. */
  private settleInvite(tenantId: string, i: DemoInvite): void {
    if (i.revokedAt || i.connectedAt) return
    if (!i.connectionId && i.intentId) i.connectionId = this.state.intents?.[i.intentId]?.connectionId ?? null
    const conn = (this.state.connections[tenantId] ?? []).find((c) => c.id === i.connectionId)
    if (conn && (conn.status === 'healthy' || conn.status === 'degraded')) {
      i.connectedAt = new Date().toISOString()
      i.status = 'connected'
    } else if (new Date(i.expiresAt).getTime() <= Date.now()) {
      i.status = 'expired'
    } else {
      i.status = i.openedAt ? 'opened' : 'sent'
    }
  }

  async listConnectInvites(tenantId: string): Promise<ConnectInvite[]> {
    await this.tick()
    this.tenant(tenantId)
    const all = this.state.connectInvites?.[tenantId] ?? []
    all.forEach((i) => this.settleInvite(tenantId, i))
    this.save()
    return all.map(publicInvite)
  }

  async revokeConnectInvite(tenantId: string, inviteId: string): Promise<void> {
    await this.tick()
    const invite = (this.state.connectInvites?.[tenantId] ?? []).find((i) => i.id === inviteId)
    if (!invite) throw new ApiError(404, 'Request not found')
    // As the API: a connected invite can be revoked too, which ends its session; the connection
    // stays, and so does its "connected" status.
    invite.revokedAt ??= new Date().toISOString()
    if (!invite.connectedAt) invite.status = 'revoked'
    this.save()
  }

  private findInvite(token: string): [string, DemoInvite] {
    for (const [tenantId, list] of Object.entries(this.state.connectInvites ?? {})) {
      const invite = list.find((i) => i.token === token)
      if (invite) return [tenantId, invite]
    }
    throw new ApiError(404, 'This link is not valid. Open the newest link from your email, or ask for a new one.')
  }

  private inviteView(tenantId: string, i: DemoInvite): ConnectInviteView {
    return {
      provider: i.provider,
      email: i.email,
      status: i.status,
      requestedBy: { name: this.state.me?.displayName ?? null, email: i.invitedByEmail },
      workspaceName: this.state.tenants.find((t) => t.id === tenantId)?.name ?? 'Your workspace',
      expiresAt: i.expiresAt,
      grants: GRANTS[i.provider],
      whoCan: WHO_CAN[i.provider],
      connection: structuredClone((this.state.connections[tenantId] ?? []).find((c) => c.id === i.connectionId) ?? null),
    }
  }

  async openConnectInvite(token: string): Promise<{ sessionToken: string; invite: ConnectInviteView }> {
    await this.tick()
    const [tenantId, invite] = this.findInvite(token)
    this.settleInvite(tenantId, invite)
    if (invite.revokedAt) throw new ApiError(410, 'This link was withdrawn. Ask the person who sent it for a new one.')
    if (invite.connectedAt) throw new ApiError(410, 'This link already connected an account. You can close this page.')
    if (invite.status === 'expired') throw new ApiError(410, 'This link has expired. Ask the person who sent it for a new one.')
    invite.openedAt ??= new Date().toISOString()
    invite.status = 'opened'
    this.save()
    return { sessionToken: token, invite: this.inviteView(tenantId, invite) }
  }

  /** The demo's session runs the demo's own connect steps for the invite's workspace. */
  inviteSession(sessionToken: string): InviteSessionApi {
    const current = () => {
      const [tenantId, invite] = this.findInvite(sessionToken)
      if (invite.revokedAt) throw new ApiError(410, 'This link was withdrawn. Ask the person who sent it for a new one.')
      return { tenantId, invite }
    }
    const link = (connectionId: string) => {
      current().invite.connectionId = connectionId
      this.save()
    }
    const own = () => {
      const { tenantId, invite } = current()
      if (!invite.connectionId) throw new ApiError(404, 'Nothing is connected through this link yet')
      return { tenantId, connectionId: invite.connectionId }
    }
    return {
      view: async () => {
        await this.tick()
        const { tenantId, invite } = current()
        this.settleInvite(tenantId, invite)
        this.save()
        return this.inviteView(tenantId, invite)
      },
      check: async () => {
        const { tenantId, connectionId } = own()
        const conn = await this.validateConnection(tenantId, connectionId)
        this.settleInvite(tenantId, current().invite)
        this.save()
        return conn
      },
      createIntent: async () => {
        const { tenantId, invite } = current()
        const setup = await this.createIntent(tenantId)
        invite.intentId = setup.intent.id
        this.save()
        return setup
      },
      getIntent: async (id) => {
        const intent = await this.getIntent(current().tenantId, id)
        if (intent.connectionId) link(intent.connectionId)
        return intent
      },
      createGcpConnection: async (body) => {
        const setup = await this.createGcpConnection(current().tenantId, body)
        link(setup.connection.id)
        return setup
      },
      getGcpSetup: () => {
        const { tenantId, connectionId } = own()
        return this.getGcpSetup(tenantId, connectionId)
      },
      createAzureConnection: async (body) => {
        const setup = await this.createAzureConnection(current().tenantId, body)
        link(setup.connection.id)
        return setup
      },
      getAzureConnection: () => {
        const { tenantId, connectionId } = own()
        return this.getAzureConnection(tenantId, connectionId)
      },
      connectDigitalOcean: async (token) => {
        const conn = await this.connectDigitalOcean(current().tenantId, token)
        link(conn.id)
        return conn
      },
      digitalOceanOAuth: () => this.digitalOceanOAuth(current().tenantId),
      startDigitalOceanOAuth: () => this.startDigitalOceanOAuth(current().tenantId),
      finishDigitalOceanOAuth: async (code, state) => {
        const conn = await this.finishDigitalOceanOAuth(current().tenantId, code, state)
        link(conn.id)
        return conn
      },
    }
  }

  async listConnections(tenantId: string): Promise<Connection[]> {
    await this.tick()
    this.tenant(tenantId)
    return structuredClone(this.state.connections[tenantId] ?? [])
  }

  async mapCoverage(tenantId: string): Promise<MapCoverage[]> {
    await this.tick()
    this.tenant(tenantId)
    return (this.state.connections[tenantId] ?? [])
      .filter((c) => providerOf(c.provider) === 'aws' && c.status !== 'disconnected')
      .map((c) => demoCoverage(c))
  }

  async enableMap(tenantId: string, connectionId: string): Promise<MapUpdate> {
    await this.tick()
    this.tenant(tenantId)
    const conn = (this.state.connections[tenantId] ?? []).find((c) => c.id === connectionId)
    if (!conn || providerOf(conn.provider) !== 'aws') throw new ApiError(404, 'Connection not found')
    // The real map turns on only when the stack and the role check say so; the demo has no AWS.
    if ((conn.mapAccess ?? 'off') === 'off' || conn.mapAccess === 'lost') {
      conn.mapAccess = 'requested'
      this.save()
    }
    return { ...DEMO_MAP_UPDATE }
  }

  async refreshMap(tenantId: string): Promise<MapRefresh> {
    await this.tick()
    this.tenant(tenantId)
    return { queued: (this.state.connections[tenantId] ?? []).filter((c) => c.mapAccess === 'on').length }
  }

  /** The AWS connections with the map on or lost, and each one's demo groups. */
  private mapped(tenantId: string): [Connection, DemoGroups][] {
    this.tenant(tenantId)
    const all = (this.state.mapGroups ??= {})
    return (this.state.connections[tenantId] ?? [])
      .filter((c) => providerOf(c.provider) === 'aws' && c.status !== 'disconnected')
      .filter((c) => c.mapAccess === 'on' || c.mapAccess === 'lost')
      .map((c) => [c, (all[c.id] ??= demoGroups(c.id))])
  }

  private estateOf(tenantId: string, groupId: string): DemoGroups {
    const found = this.mapped(tenantId).find(([, e]) => e.groups.some((g) => g.id === groupId))
    if (!found) throw new ApiError(404, 'Group not found')
    return found[1]
  }

  async listApplications(tenantId: string, options?: { rejected?: boolean }): Promise<ConnectionGroups[]> {
    await this.tick()
    const out = this.mapped(tenantId).map(([c, e]) => demoList(c.id, e, options?.rejected ?? false))
    this.save()
    return structuredClone(out)
  }

  async getApplication(tenantId: string, groupId: string): Promise<GroupDetail> {
    await this.tick()
    return structuredClone(demoDetail(this.estateOf(tenantId, groupId), groupId))
  }

  async editApplication(tenantId: string, groupId: string, body: GroupEdit): Promise<GroupDetail> {
    await this.tick()
    const out = demoEdit(this.estateOf(tenantId, groupId), groupId, body)
    this.save()
    return structuredClone(out)
  }

  async decideApplication(tenantId: string, groupId: string, action: GroupAction, version: number): Promise<GroupDetail> {
    await this.tick()
    const out = demoDecide(this.estateOf(tenantId, groupId), groupId, action, version)
    this.save()
    return structuredClone(out)
  }

  async mergeApplications(
    tenantId: string,
    groupId: string,
    version: number,
    others: { id: string; version: number }[],
  ): Promise<GroupDetail> {
    await this.tick()
    const out = demoMerge(this.estateOf(tenantId, groupId), groupId, version, others)
    this.save()
    return structuredClone(out)
  }

  async createApplication(tenantId: string, body: GroupCreate): Promise<GroupDetail> {
    await this.tick()
    const found = this.mapped(tenantId).find(([c]) => c.id === body.connectionId)
    if (!found) throw new ApiError(404, 'Connection not found')
    const out = demoCreate(found[1], body, crypto.randomUUID())
    this.save()
    return structuredClone(out)
  }

  async saveAnswers(tenantId: string, groupId: string, body: AnswersInput): Promise<GroupAnswers> {
    await this.tick()
    const out = demoAnswers(this.estateOf(tenantId, groupId), groupId, body)
    this.save()
    return structuredClone(out)
  }

  // --- Deployment advice (cost map S5b): sample applications, see demoDeploy.ts ---

  private get deploy(): DemoDeployState {
    return (this.state.deploy ??= emptyDeployState())
  }

  /** Which sample application a group is, and the workload the demo shows for it. */
  private deployApp(tenantId: string, groupId: string) {
    const group = this.estateOf(tenantId, groupId).groups.find((g) => g.id === groupId)!
    return demoAppFor(group.name)
  }

  async getProfile(tenantId: string, groupId: string): Promise<ProfileView> {
    await this.tick()
    const app = this.deployApp(tenantId, groupId)
    const connectionId = this.mapped(tenantId).find(([, e]) => e.groups.some((g) => g.id === groupId))![0].id
    const profile = demoProfile(app, this.deploy.cloudwatch[connectionId]?.capMetrics)
    return structuredClone(profile)
  }

  async getCloudWatch(tenantId: string, connectionId: string): Promise<CloudWatchOptIn> {
    await this.tick()
    if (!this.mapped(tenantId).some(([c]) => c.id === connectionId)) throw new ApiError(404, 'Connection not found')
    return demoCloudWatch(this.deploy.cloudwatch[connectionId])
  }

  async acceptCloudWatch(tenantId: string, connectionId: string): Promise<CloudWatchOptIn> {
    const before = await this.getCloudWatch(tenantId, connectionId)
    this.deploy.cloudwatch[connectionId] = { acceptedAt: new Date().toISOString(), capMetrics: before.capMetrics }
    this.save()
    return demoCloudWatch(this.deploy.cloudwatch[connectionId])
  }

  async raiseCloudWatchLimit(tenantId: string, connectionId: string, capMetrics: number): Promise<CloudWatchOptIn> {
    const before = await this.getCloudWatch(tenantId, connectionId)
    if (capMetrics < before.capMetrics) throw new ApiError(422, 'The limit can only be raised.')
    if (capMetrics > before.monthlyMetrics * 10) throw new ApiError(422, 'The limit can be at most ten times the planned monthly reads.')
    this.deploy.cloudwatch[connectionId] = { acceptedAt: before.acceptedAt, capMetrics }
    this.save()
    return demoCloudWatch(this.deploy.cloudwatch[connectionId])
  }

  async getMoves(tenantId: string, groupId: string): Promise<MovesView> {
    await this.tick()
    const app = this.deployApp(tenantId, groupId)
    const key = (moveId: string) => `${groupId}|${demoMoves(app, () => false, () => false).workloads[0]!.workloadId}|${moveId}`
    const asked = new Set((this.deploy.builds[groupId] ?? []).map((b) => b.itemId))
    return this.shownRanges(tenantId, structuredClone(demoMoves(app, (m) => this.deploy.done[key(m)] === true, (m) => asked.has(m))))
  }

  async markDone(tenantId: string, groupId: string, moveId: string, workloadId: string, done: boolean): Promise<void> {
    await this.tick()
    const view = demoMoves(this.deployApp(tenantId, groupId), () => false, () => false)
    const w = view.workloads.find((x) => x.workloadId === workloadId)
    if (!w || !w.moves.some((m) => m.moveId === moveId)) throw new ApiError(404, 'Move not found')
    this.deploy.done[`${groupId}|${workloadId}|${moveId}`] = done
    this.save()
  }

  async getOptions(tenantId: string, groupId: string): Promise<OptionsView> {
    await this.tick()
    return this.shownRanges(tenantId, structuredClone(demoOptions(this.deployApp(tenantId, groupId))))
  }

  /** The deployment advice's ranges and USD figures in the reader's currency and basis, as the API sends them. */
  private shownRanges<T>(tenantId: string, view: T): T {
    const book = this.rateBook(tenantId)
    return demoShowRanges(view, book.currency, book.on, isoDay(new Date()))
  }

  async getOptionDetail(tenantId: string, groupId: string, workloadId: string, optionId: string, variant: string | null): Promise<OptionDetail> {
    await this.tick()
    return this.shownRanges(tenantId, structuredClone(withDetailParts(demoOptionDetail(this.deployApp(tenantId, groupId), workloadId, optionId, variant))))
  }

  async getBreakEven(tenantId: string, groupId: string, workloadId: string, optionId: string, variant?: string | null): Promise<BreakEvenView> {
    await this.tick()
    // Answers 404 as the API does (a row held back by the review, or not there), then the PR 10b curves.
    demoBreakEven(this.deployApp(tenantId, groupId), workloadId, optionId, variant ?? null)
    return this.shownRanges(tenantId, structuredClone(breakEvenFor(optionId)))
  }

  async getDeployReport(tenantId: string, groupId: string): Promise<ReportView> {
    await this.tick()
    return structuredClone(reportFor(this.deployApp(tenantId, groupId)))
  }

  async runDeployReport(tenantId: string, groupId: string): Promise<void> {
    await this.tick()
    this.deployApp(tenantId, groupId)
  }

  async requestBuild(tenantId: string, groupId: string, workloadId: string, itemId: string): Promise<BuildRequest> {
    await this.tick()
    this.deployApp(tenantId, groupId)
    const list = (this.deploy.builds[groupId] ??= [])
    const existing = list.find((b) => b.itemId === itemId && b.workloadId === workloadId && b.status === 'open')
    if (existing) return structuredClone(existing)
    const made = demoBuildRequest(crypto.randomUUID(), workloadId, itemId)
    list.push(made)
    this.save()
    return structuredClone(made)
  }

  async listBuildRequests(tenantId: string, groupId: string): Promise<BuildRequest[]> {
    await this.tick()
    this.deployApp(tenantId, groupId)
    return structuredClone(this.deploy.builds[groupId] ?? [])
  }

  async getDrift(tenantId: string, groupId: string): Promise<DriftView> {
    await this.tick()
    return driftFor(this.deployApp(tenantId, groupId))
  }

  private get staffState(): DemoStaffState {
    return (this.state.deployStaff ??= emptyStaffState())
  }

  async listDeployReviews(status: ReviewStatus): Promise<ReviewSummary[]> {
    await this.tick()
    return structuredClone(demoReviews(status, this.staffState))
  }

  async getDeployReview(reviewId: string): Promise<ReviewDetail> {
    await this.tick()
    // Staff read the option in USD as billed, rounded once by the API (review_routes usd_shown).
    return demoShowRanges(structuredClone(demoReview(reviewId, this.staffState)), 'USD', null, isoDay(new Date()))
  }

  async decideDeployReview(reviewId: string, body: ReviewDecision): Promise<Decided> {
    await this.tick()
    const decided = demoDecideReview(reviewId, body, this.staffState)
    this.save()
    return decided
  }

  async listStaffBuildRequests(): Promise<StaffBuildRequest[]> {
    await this.tick()
    return structuredClone(demoStaffBuilds(this.staffState))
  }

  async getStaffBuildRequest(requestId: string): Promise<StaffBuildRequest> {
    await this.tick()
    return structuredClone(demoStaffBuild(requestId, this.staffState))
  }

  async setBuildRequestStatus(requestId: string, status: 'contacted' | 'closed'): Promise<void> {
    await this.tick()
    demoSetBuildStatus(requestId, status, this.staffState)
    this.save()
  }

  async getAcceptance(): Promise<Acceptance> {
    await this.tick()
    return demoAcceptance()
  }

  async listStaffRates(): Promise<StaffRates> {
    await this.tick()
    return demoStaffRates(new Date(), DEMO_RATES)
  }

  private get partnerState(): DemoPartnerState {
    return (this.state.partners ??= emptyPartnerState())
  }

  async listPartners(): Promise<PartnerList> {
    await this.tick()
    return structuredClone(demoPartners(this.partnerState))
  }

  async addPartner(workspaceId: string): Promise<PartnerRow> {
    await this.tick()
    const row = demoAddPartner(workspaceId, this.partnerState, this.state.tenants)
    this.save()
    return structuredClone(row)
  }

  async getPartner(workspaceId: string): Promise<PartnerDetail> {
    await this.tick()
    return structuredClone(demoPartner(workspaceId, this.partnerState))
  }

  async removePartner(workspaceId: string): Promise<void> {
    await this.tick()
    demoRemovePartner(workspaceId, this.partnerState)
    this.save()
  }

  async saveAnswer(workspaceId: string, question: number, answer: string): Promise<PartnerAnswer> {
    await this.tick()
    const saved = demoSaveAnswer(workspaceId, question, answer, this.partnerState)
    this.save()
    return saved
  }

  async clearAnswer(workspaceId: string, question: number): Promise<void> {
    await this.tick()
    demoClearAnswer(workspaceId, question, this.partnerState)
    this.save()
  }

  async listMapCosts(tenantId: string): Promise<MapCosts[]> {
    await this.tick()
    this.tenant(tenantId)
    const currency = this.requireMe().currency
    const rate = currency === 'USD' ? 1 : DEMO_RATES[currency]
    const out = this.mapped(tenantId).map(([c, e]) => demoMapCosts(c.id, e, currency, rate))
    this.save()
    return structuredClone(out)
  }

  async getApplicationCosts(tenantId: string, groupId: string): Promise<ApplicationCosts> {
    await this.tick()
    const currency = this.requireMe().currency
    const rate = currency === 'USD' ? 1 : DEMO_RATES[currency]
    return structuredClone(demoApplicationCosts(this.estateOf(tenantId, groupId), groupId, Date.now(), currency, rate))
  }

  async getApplicationDiagram(tenantId: string, groupId: string): Promise<Diagram> {
    await this.tick()
    this.tenant(tenantId)
    const currency = this.requireMe().currency
    const rate = currency === 'USD' ? 1 : DEMO_RATES[currency]
    const estate = this.estateOf(tenantId, groupId)
    const connectionId = this.mapped(tenantId).find(([, e]) => e === estate)![0].id
    return structuredClone(demoDiagram(connectionId, estate, groupId, currency, rate))
  }

  async putSplit(tenantId: string, connectionId: string, nodeId: string, body: SplitInput): Promise<SplitSaved> {
    await this.tick()
    const found = this.mapped(tenantId).find(([c]) => c.id === connectionId)
    if (!found) throw new ApiError(404, 'Connection not found')
    const out = demoPutSplit(found[1], nodeId, body)
    this.save()
    return structuredClone(out)
  }

  async getSplitData(tenantId: string): Promise<SplitData[]> {
    await this.tick()
    const base = `${import.meta.env.BASE_URL}cfn`
    // The demo user is the workspace's admin.
    return this.mapped(tenantId).map(([c]) => demoSplitData(c.id, true, c.stackVersion ?? null, base))
  }

  async checkSplitData(tenantId: string, connectionId: string): Promise<SplitData> {
    const found = (await this.getSplitData(tenantId)).find((s) => s.connectionId === connectionId)
    if (!found) throw new ApiError(404, 'Connection not found')
    // The demo has no AWS account to read: the export never has split data.
    return { ...found, export: 'off', checkedAt: new Date().toISOString() }
  }

  async mapSettings(tenantId: string): Promise<MapSettings> {
    await this.tick()
    this.tenant(tenantId)
    return structuredClone(this.state.mapSettings?.[tenantId] ?? DEMO_MAP_SETTINGS)
  }

  async saveMapSettings(tenantId: string, body: MapSettings): Promise<MapSettingsSaved> {
    await this.tick()
    this.tenant(tenantId)
    ;(this.state.mapSettings ??= {})[tenantId] = structuredClone(body)
    this.save()
    // The demo's groups are fixed sample data: nothing to regroup in the browser.
    const regrouping = (this.state.connections[tenantId] ?? []).filter(
      (c) => c.mapAccess === 'on' || c.mapAccess === 'lost',
    ).length
    return { ...structuredClone(body), regrouping }
  }

  async createConnection(tenantId: string, body: ConnectionCreate): Promise<ConnectionSetup> {
    await this.tick()
    this.tenant(tenantId)
    if (!/^\d{12}$/.test(body.awsAccountId)) {
      throw new ApiError(422, 'Request validation failed', [
        {
          field: 'awsAccountId',
          message: 'An AWS account ID has exactly 12 digits',
        },
      ])
    }
    const all = Object.values(this.state.connections).flat()
    const own = (this.state.connections[tenantId] ?? []).find((c) => c.awsAccountId === body.awsAccountId)
    if (own && own.status !== 'disconnected') {
      throw new ApiError(
        409,
        'This AWS account is already connected to this workspace. Use Set up again or Disconnect on the Connections page.',
      )
    }
    if (own) {
      // Reconnect: same connection, fresh External ID, back to pending.
      Object.assign(own, {
        accountType: body.accountType,
        createCurExport: body.createCurExport,
        status: 'pending',
        curBucket: null,
        curPrefix: null,
        curExportArn: null,
        permissionChecks: [],
        lastError: null,
        lastValidatedAt: null,
      })
      this.state.externalIds[own.id] = externalId()
      this.save()
      return this.setup(own)
    }
    if (all.some((c) => c.awsAccountId === body.awsAccountId && c.status !== 'disconnected')) {
      throw new ApiError(409, 'This AWS account is already connected to a Cloudoptics workspace.')
    }
    const conn: Connection = {
      id: randomId(),
      provider: 'aws',
      awsAccountId: body.awsAccountId,
      accountType: body.accountType,
      roleArn: `arn:aws:iam::${body.awsAccountId}:role/CloudopticsBillingReadOnly`,
      status: 'pending',
      createCurExport: body.createCurExport,
      curBucket: null,
      curPrefix: null,
      curExportArn: null,
      permissionChecks: [],
      lastError: null,
      lastValidatedAt: null,
      createdAt: new Date().toISOString(),
      stackName: 'cloudoptics-billing-access',
      stackVersion: null,
    }
    ;(this.state.connections[tenantId] ??= []).push(conn)
    this.state.externalIds[conn.id] = externalId()
    this.save()
    return this.setup(conn)
  }

  async createIntent(tenantId: string, _options?: { enableMap: true }): Promise<IntentSetup> {
    await this.tick()
    this.tenant(tenantId)
    const id = randomId()
    ;(this.state.intents ??= {})[id] = { tenantId, createdAt: Date.now(), connectionId: null }
    this.state.externalIds[id] = externalId()
    this.save()
    const base = `${import.meta.env.BASE_URL}cfn`
    return {
      intent: { id, status: 'waiting', connectionId: null, error: null, expiresAt: new Date(Date.now() + 7 * DAY_MS).toISOString() },
      // Staging and production offer the one-click AWS link, so the demo does too. There is no
      // S3-hosted template here, so the link opens the template itself (read-only) and the
      // stack "reports back" by itself after a few seconds.
      quickCreateUrl: `${base}/cloudoptics-access.yaml`,
      templateUrl: `${base}/cloudoptics-access.yaml`,
      templateDownloadUrl: `${base}/cloudoptics-access.yaml`,
      externalId: this.state.externalIds[id] ?? '',
      principalArn: 'arn:aws:iam::000000000000:role/CloudopticsBroker',
      resourceTemplateUrl: `${base}/resource-role.yaml`,
      callbackUrl: 'https://cloudoptics.example/api/v1/cfn/callback',
      connectionRef: `i:${id}`,
      stackRegion: 'us-east-1',
      tenantId,
    }
  }

  async getIntent(tenantId: string, intentId: string): Promise<ConnectionIntent> {
    await this.tick()
    const intent = this.state.intents?.[intentId]
    if (!intent || intent.tenantId !== tenantId) throw new ApiError(404, 'Link not found')
    if (!intent.connectionId && Date.now() - intent.createdAt >= this.latencyMs * 24) {
      const account = Array.from(crypto.getRandomValues(new Uint8Array(12)), (b) => b % 10).join('')
      const conn: Connection = {
        id: randomId(),
        provider: 'aws',
        awsAccountId: account,
        accountType: 'standalone',
        roleArn: `arn:aws:iam::${account}:role/CloudopticsBillingReadOnly`,
        status: 'pending',
        createCurExport: true,
        curBucket: null,
        curPrefix: null,
        curExportArn: null,
        permissionChecks: [],
        lastError: null,
        lastValidatedAt: null,
        createdAt: new Date().toISOString(),
        stackName: 'cloudoptics-access',
        // A stack made now is made from the latest template.
        stackVersion: '2.2.0',
      }
      ;(this.state.connections[tenantId] ??= []).push(conn)
      this.state.externalIds[conn.id] = this.state.externalIds[intentId] ?? externalId()
      ;(this.state.resourceAccess ??= {})[conn.id] = true
      intent.connectionId = conn.id
      this.save()
      await this.validateConnection(tenantId, conn.id)
    }
    return {
      id: intentId,
      status: intent.connectionId ? 'connected' : 'waiting',
      connectionId: intent.connectionId,
      error: null,
    }
  }

  /** The demo keeps no token: it checks the shape and adds a working DigitalOcean team. */
  async connectDigitalOcean(tenantId: string, token: string): Promise<Connection> {
    await delay(this.latencyMs * 4)
    this.tenant(tenantId)
    if (!/^(do[po]_v1_)?[a-f0-9]{64}$/.test(token)) {
      throw new ApiError(422, 'This does not look like a DigitalOcean token. Copy the whole token: it starts with dop_v1_.')
    }
    return this.addDigitalOceanTeam(tenantId, 'static')
  }

  jiraCall = noJira
  weeklyReview: Api['weeklyReview'] = noReview
  markReviewAction: Api['markReviewAction'] = noReview
  checkReviewLink: Api['checkReviewLink'] = noReview
  applyReviewLink: Api['applyReviewLink'] = noReview

  /** The demo signs in for you: DigitalOcean's consent page is skipped. */
  async digitalOceanOAuth(tenantId: string): Promise<DigitalOceanOAuthConfig> {
    await this.tick()
    this.tenant(tenantId)
    return { enabled: true }
  }

  /** Returns the callback page's address, as DigitalOcean would redirect to it after approval. */
  async startDigitalOceanOAuth(tenantId: string): Promise<{ authorizeUrl: string }> {
    await this.tick()
    this.tenant(tenantId)
    const state = `demo${randomId().replace(/-/g, '')}`
    ;(this.state.doSignIns ??= {})[state] = { tenantId }
    this.save()
    return { authorizeUrl: `#/connect/digitalocean/callback?code=demo&state=${state}` }
  }

  /** As the API: a state works once, in its own workspace; signing in again reconnects the team. */
  async finishDigitalOceanOAuth(tenantId: string, code: string, state: string): Promise<Connection> {
    await delay(this.latencyMs * 4)
    const pending = this.state.doSignIns?.[state]
    if (!code || pending?.tenantId !== tenantId) {
      throw new ApiError(400, 'This sign-in has expired or was already used. Click Connect DigitalOcean again.')
    }
    delete this.state.doSignIns?.[state]
    const existing = (this.state.connections[tenantId] ?? []).find(
      (c) => c.provider === 'digitalocean' && c.credentialType === 'oauth' && c.status !== 'disconnected',
    )
    if (existing) {
      existing.status = 'healthy'
      existing.permissionChecks = DEMO_DO_CHECKS.map((c) => ({ ...c }))
      existing.lastValidatedAt = new Date().toISOString()
      this.save()
      return structuredClone(existing)
    }
    return this.addDigitalOceanTeam(tenantId, 'oauth')
  }

  private addDigitalOceanTeam(tenantId: string, credentialType: 'static' | 'oauth'): Connection {
    const team = randomId()
    const conn: Connection = {
      id: randomId(),
      provider: 'digitalocean',
      awsAccountId: team,
      accountType: 'standalone',
      roleArn: '',
      status: 'healthy',
      createCurExport: false,
      curBucket: null,
      curPrefix: null,
      curExportArn: null,
      permissionChecks: DEMO_DO_CHECKS.map((c) => ({ ...c })),
      lastError: null,
      lastValidatedAt: new Date().toISOString(),
      createdAt: new Date().toISOString(),
      stackName: 'digitalocean-token',
      stackVersion: null,
      credentialType,
    }
    ;(this.state.connections[tenantId] ??= []).push(conn)
    this.save()
    return structuredClone(conn)
  }

  async replaceDigitalOceanToken(tenantId: string, connectionId: string, token: string): Promise<Connection> {
    await delay(this.latencyMs * 2)
    const conn = this.connection(tenantId, connectionId)
    if (!/^(do[po]_v1_)?[a-f0-9]{64}$/.test(token)) {
      throw new ApiError(422, 'This does not look like a DigitalOcean token. Copy the whole token: it starts with dop_v1_.')
    }
    conn.lastValidatedAt = new Date().toISOString()
    conn.credentialType = 'static'
    this.save()
    return structuredClone(conn)
  }

  async createAzureConnection(tenantId: string, body: AzureConnectionCreate): Promise<AzureConnectionSetup> {
    await this.tick()
    this.tenant(tenantId)
    const taken = Object.values(this.state.azure ?? {}).some(
      ({ tenantId: t, conn }) =>
        t === tenantId &&
        conn.status !== 'disconnected' &&
        (body.scopeType === 'billing_account'
          ? conn.billingAccountId === body.billingAccountId
          : conn.subscriptionIds.some((id) => body.subscriptionIds.includes(id))),
    )
    if (taken) throw new ApiError(409, 'This Azure subscription or billing account is already connected to this workspace.')
    const conn = demoAzureConnection(randomId(), body)
    const code = demoOwnershipCode()
    ;(this.state.azure ??= {})[conn.id] = { tenantId, conn, code }
    // As the API: the shared /connections list has every provider's connections.
    ;(this.state.connections[tenantId] ??= []).push({
      id: conn.id,
      provider: 'azure',
      awsAccountId: body.scopeType === 'billing_account' ? (body.billingAccountId ?? '') : (body.subscriptionIds[0] ?? ''),
      accountType: body.scopeType === 'billing_account' ? 'management' : 'standalone',
      roleArn: '',
      status: 'pending',
      createCurExport: false,
      curBucket: `${body.storageAccount}/${body.container}`,
      curPrefix: body.exportPath || null,
      curExportArn: null,
      permissionChecks: [],
      lastError: null,
      lastValidatedAt: null,
      createdAt: conn.createdAt,
      stackName: 'azure',
      stackVersion: null,
    })
    this.save()
    return demoAzureSetup(conn, code)
  }

  private azureConnection(tenantId: string, connectionId: string): { conn: AzureConnection; code: string } {
    const found = this.state.azure?.[connectionId]
    if (!found || found.tenantId !== tenantId) throw new ApiError(404, 'Connection not found')
    // The shared list is where Disconnect records the status.
    found.conn.status = this.connection(tenantId, connectionId).status
    return found
  }

  async getAzureConnection(tenantId: string, connectionId: string): Promise<AzureConnectionSetup> {
    await this.tick()
    const { conn, code } = this.azureConnection(tenantId, connectionId)
    if (conn.status === 'disconnected') {
      throw new ApiError(409, 'This connection is disconnected. Connect the subscription again to use it.')
    }
    return demoAzureSetup(conn, code)
  }

  /** As the API: the same settings, a new ownership code (disconnecting deleted the old one). */
  async reconnectAzureConnection(tenantId: string, connectionId: string): Promise<AzureConnectionSetup> {
    await this.tick()
    const found = this.azureConnection(tenantId, connectionId)
    if (found.conn.status !== 'disconnected') {
      throw new ApiError(409, 'This connection is still connected. Use Set up again to see its steps.')
    }
    found.code = demoOwnershipCode()
    const reset = { status: 'pending' as const, permissionChecks: [], lastError: null, lastValidatedAt: null }
    Object.assign(found.conn, reset)
    Object.assign(this.connection(tenantId, connectionId), { ...reset, permissionChecks: [] })
    this.save()
    return demoAzureSetup(found.conn, found.code)
  }

  /** The demo signs in for you: Microsoft's sign-in page is skipped. */
  async azureSignIn(tenantId: string): Promise<AzureSignInConfig> {
    await this.tick()
    this.tenant(tenantId)
    const templateUrl =
      'https://raw.githubusercontent.com/akinwunmi-akinrimisi/cloudboosta-cloudoptics-app/main/infra/azure/cloudoptics-access.json'
    return {
      enabled: true,
      templateUrl,
      deployUrl: `https://portal.azure.com/#create/Microsoft.Template/uri/${encodeURIComponent(templateUrl)}`,
    }
  }

  /** Returns the callback page's address, as Microsoft would redirect to it after approval. */
  async startAzureSignIn(tenantId: string): Promise<{ authorizeUrl: string }> {
    await this.tick()
    this.tenant(tenantId)
    const state = `demo${randomId().replace(/-/g, '')}`
    ;(this.state.azureSignIns ??= {})[state] = { tenantId }
    this.save()
    return { authorizeUrl: `#/connect/azure/callback?code=demo&state=${state}` }
  }

  async finishAzureSignIn(tenantId: string, code: string, state: string): Promise<AzureSignInScopes> {
    await delay(this.latencyMs * 2)
    const pending = this.state.azureSignIns?.[state]
    if (!code || pending?.tenantId !== tenantId) {
      throw new ApiError(400, 'This sign-in has expired or was already used. Click Connect Azure again.')
    }
    delete this.state.azureSignIns?.[state]
    const session = `demo${randomId().replace(/-/g, '')}`
    ;(this.state.azureSessions ??= {})[session] = { tenantId }
    this.save()
    return { session, directoryId: '8f1c2d3e-4b5a-4c6d-8e7f-901a2b3c4d5e', ...structuredClone(DEMO_AZURE_SCOPES) }
  }

  private azureSession(tenantId: string, session: string) {
    const found = this.state.azureSessions?.[session]
    if (!found || found.tenantId !== tenantId || found.used) {
      throw new ApiError(400, 'This sign-in has ended or was already used. Click Connect Azure and sign in again.')
    }
    return found
  }

  async planAzureSignIn(tenantId: string, session: string, pick: AzureSignInPick): Promise<AzureSignInPlan> {
    await delay(this.latencyMs * 2)
    const found = this.azureSession(tenantId, session)
    found.plan = demoAzurePlan(pick, (await this.azureSignIn(tenantId)).deployUrl)
    this.save()
    return structuredClone(found.plan)
  }

  /** As the API, step by step (the progress endpoint sees each one), then the connection. */
  async applyAzureSignIn(tenantId: string, session: string): Promise<AzureSignInApplied> {
    const found = this.azureSession(tenantId, session)
    const plan = found.plan
    if (!plan) throw new ApiError(400, 'This sign-in has ended or was already used. Click Connect Azure and sign in again.')
    found.used = true
    const steps: AzureStepResult[] = plan.steps.map((s) => ({ ...s, status: 'pending', result: null, at: null }))
    found.steps = steps
    for (const step of steps) {
      step.status = 'running'
      await delay(this.latencyMs)
      step.status = 'done'
      step.result = step.id.startsWith('role') ? 'created' : step.id === 'run' ? 'started' : 'created'
      step.at = new Date().toISOString()
    }
    const setup = await this.createAzureConnection(tenantId, {
      directoryId: '8f1c2d3e-4b5a-4c6d-8e7f-901a2b3c4d5e',
      scopeType: plan.scopeType,
      subscriptionIds: plan.scopeType === 'subscription' ? [plan.subscriptionId] : [],
      billingAccountId: plan.billingAccountId,
      storageAccount: plan.storageAccount,
      container: plan.container,
      exportPath: 'focus',
    })
    this.save()
    return { status: 'done', code: null, message: null, steps: structuredClone(steps), connection: setup.connection }
  }

  async azureSignInProgress(tenantId: string, session: string): Promise<{ steps: AzureStepResult[] }> {
    await this.tick()
    const found = this.state.azureSessions?.[session]
    if (!found || found.tenantId !== tenantId) return { steps: [] }
    return { steps: structuredClone(found.steps ?? []) }
  }

  async validateAzureConnection(tenantId: string, connectionId: string): Promise<AzureConnection> {
    await delay(this.latencyMs * 4)
    const { conn } = this.azureConnection(tenantId, connectionId)
    if (conn.status === 'disconnected') throw new ApiError(409, 'This connection is disconnected.')
    const checked = {
      status: 'healthy' as const,
      permissionChecks: structuredClone(DEMO_AZURE_CHECKS),
      lastError: null,
      lastValidatedAt: new Date().toISOString(),
    }
    Object.assign(conn, checked)
    Object.assign(this.connection(tenantId, connectionId), structuredClone(checked))
    this.save()
    return structuredClone(conn)
  }

  async disconnectConnection(tenantId: string, connectionId: string): Promise<void> {
    await this.tick()
    this.connection(tenantId, connectionId).status = 'disconnected'
    this.save()
  }

  private deletionList(tenantId: string): DataDeletion[] {
    this.state.deletions ??= {}
    return (this.state.deletions[tenantId] ??= [])
  }

  private newDeletion(kind: DataDeletion['kind'], label: string, connectionId: string | null): DataDeletion {
    const now = new Date().toISOString()
    return {
      id: randomId(),
      kind,
      connectionId,
      targetLabel: label,
      status: 'scheduled',
      requestedAt: now,
      requestedByEmail: this.requireMe().email,
      scheduledFor: now,
      cancelledAt: null,
      completedAt: null,
      verification: null,
      error: null,
    }
  }

  async deleteConnectionData(tenantId: string, connectionId: string, confirm: string): Promise<DataDeletion> {
    await this.tick()
    const conn = this.connection(tenantId, connectionId)
    const label = connectionLabel(conn)
    if (conn.status !== 'disconnected') {
      throw new ApiError(409, `Disconnect ${label} before deleting its data.`, [], 'connection_not_disconnected')
    }
    if (confirm.trim() !== conn.awsAccountId) {
      throw new ApiError(422, `Type the ${connectionKind(conn)} ID ${conn.awsAccountId} to confirm.`, [], 'confirmation_mismatch')
    }
    const deletion = this.newDeletion('connection', conn.awsAccountId, conn.id)
    ;(this.state.deletionProviders ??= {})[deletion.id] = conn.provider ?? 'aws'
    deletion.status = 'completed'
    deletion.completedAt = deletion.requestedAt
    deletion.verification = demoConnectionVerification(conn)
    this.deletionList(tenantId).unshift(deletion)
    this.state.connections[tenantId] = (this.state.connections[tenantId] ?? []).filter((c) => c.id !== conn.id)
    delete this.state.externalIds[conn.id]
    delete this.state.resourceAccess?.[conn.id]
    delete this.state.reloads?.[conn.id]
    this.save()
    return structuredClone(deletion)
  }

  async listDeletions(tenantId: string): Promise<DataDeletion[]> {
    await this.tick()
    this.tenant(tenantId)
    return structuredClone(this.deletionList(tenantId))
  }

  private tenantDeletionView(tenantId: string, deletion: DataDeletion | undefined): TenantDeletion {
    return {
      deletion: deletion ? structuredClone(deletion) : null,
      stacks: (this.state.connections[tenantId] ?? [])
        .filter((c) => (c.provider ?? 'aws') === 'aws')
        .map(demoStackSteps),
      removals: (this.state.connections[tenantId] ?? []).flatMap((c) => this.demoRemoval(c)),
      stacksConsoleUrl:
        'https://us-east-1.console.aws.amazon.com/cloudformation/home?region=us-east-1#/stacks?filteringText=cloudoptics',
      graceDays: DEMO_GRACE_DAYS,
    }
  }

  /** As the API (privacy/removal.py): what to remove in the other clouds. */
  private demoRemoval(c: Connection): ProviderRemoval[] {
    const label = connectionLabel(c)
    if (c.provider === 'gcp') {
      const s = this.state.gcp?.[c.id]?.settings
      if (!s) return []
      const sa = this.state.gcp?.[c.id]?.serviceAccount ?? 'your Cloudoptics account'
      return [
        {
          provider: 'gcp',
          label,
          steps: [
            `Cloudoptics deletes its account for this connection, ${sa}, so the access you gave it stops working at once. Nothing else to do.`,
            `Optional tidying: Google shows the old grants as deleted:serviceAccount:${sa} (on the dataset ${s.exportProjectId}.${s.exportDatasetId} and wherever you granted the viewer roles) and removes them within 60 days. You can remove them sooner in IAM and on the dataset's Share, Manage permissions page.`,
          ],
          commands: [],
        },
      ]
    }
    if (c.provider === 'azure') {
      const found = this.state.azure?.[c.id]
      if (!found) return []
      const a = found.conn
      return [
        {
          provider: 'azure',
          label,
          steps: [
            `In directory ${a.directoryId}, as an Owner or User Access Administrator, remove the role assignments of the Cloudoptics app (on the scope and on the storage account ${a.storageAccount} and its container ${a.container}).`,
            `Remove the tag cloudoptics-verify from the storage account ${a.storageAccount} (Tags in the portal, or the az tag command below).`,
            'Last, delete the Cloudoptics enterprise application (its service principal) from the directory: Microsoft Entra ID, Enterprise applications, Cloudoptics, Properties, Delete (or az ad sp delete below). This also withdraws the admin consent. Skip it if another Cloudoptics workspace still reads this directory.',
          ],
          commands: [
            "APP_ID='00000000-0000-4000-8000-00000000c0de'",
            `az role assignment delete --assignee "$APP_ID" --scope ${a.scope}`,
            `STORAGE_ID=$(az storage account list --query "[?name=='${a.storageAccount}'].id" -o tsv)`,
            `az role assignment delete --assignee "$APP_ID" --scope "$STORAGE_ID/blobServices/default/containers/${a.container}"`,
            'az role assignment delete --assignee "$APP_ID" --scope "$STORAGE_ID"',
            `az tag update --resource-id "$STORAGE_ID" --operation Delete --tags cloudoptics-verify=${found.code}`,
            'az ad sp delete --id "$APP_ID"',
          ],
        },
      ]
    }
    if (c.provider === 'digitalocean') {
      return [
        {
          provider: 'digitalocean',
          label,
          steps: [
            'Cloudoptics deletes its copy of the token. Revoke the token itself in DigitalOcean: API, Tokens (https://cloud.digitalocean.com/account/api/tokens), then Delete next to the read-only token you made for Cloudoptics.',
          ],
          commands: [],
        },
      ]
    }
    return []
  }

  async getTenantDeletion(tenantId: string): Promise<TenantDeletion> {
    await this.tick()
    this.tenant(tenantId)
    const open = this.deletionList(tenantId).find((d) => d.kind === 'tenant' && d.status === 'scheduled')
    return this.tenantDeletionView(tenantId, open)
  }

  async scheduleTenantDeletion(tenantId: string, confirmName: string): Promise<TenantDeletion> {
    await this.tick()
    const tenant = this.tenant(tenantId)
    if (confirmName.trim() !== tenant.name.trim()) {
      throw new ApiError(422, 'Type the workspace name exactly as shown to confirm.', [], 'confirmation_mismatch')
    }
    const list = this.deletionList(tenantId)
    if (list.some((d) => d.kind === 'tenant' && d.status === 'scheduled')) {
      throw new ApiError(409, 'This workspace is already scheduled for deletion.', [], 'deletion_already_scheduled')
    }
    const deletion = this.newDeletion('tenant', tenant.name, null)
    deletion.scheduledFor = new Date(Date.now() + DEMO_GRACE_DAYS * 86_400_000).toISOString()
    list.unshift(deletion)
    tenant.status = 'deleting'
    this.save()
    return this.tenantDeletionView(tenantId, deletion)
  }

  async cancelTenantDeletion(tenantId: string): Promise<void> {
    await this.tick()
    const tenant = this.tenant(tenantId)
    const open = this.deletionList(tenantId).find((d) => d.kind === 'tenant' && d.status === 'scheduled')
    if (!open) throw new ApiError(404, 'This workspace is not scheduled for deletion.', [], 'no_deletion_scheduled')
    open.status = 'cancelled'
    open.cancelledAt = new Date().toISOString()
    tenant.status = 'active'
    this.save()
  }

  async scanResources(tenantId: string, connectionId: string): Promise<ResourceScan> {
    await delay(this.latencyMs * 4)
    const conn = this.connection(tenantId, connectionId)
    if (conn.status !== 'healthy' && conn.status !== 'degraded') {
      throw new ApiError(409, 'Check the billing connection first: resources are scanned for working connections.')
    }
    // In the demo the stack is always found: the demo cannot see a real AWS account.
    ;(this.state.resourceAccess ??= {})[conn.id] = true
    // Like the real worker, the scan runs on after this returns; resourceSummary shows it.
    ;(this.state.scanStartedAt ??= {})[conn.id] = new Date().toISOString()
    this.save()
    const accounts = (await this.listAccounts(tenantId)).accounts.filter((a) => a.connectionId === conn.id)
    return {
      status: this.scanMs ? 'queued' : 'succeeded',
      accounts: accounts.map((a) => ({ awsAccountId: a.awsAccountId, access: true, error: null })),
    }
  }

  async reloadBills(tenantId: string, connectionId: string, period: string | null): Promise<ReloadStatus> {
    await this.tick()
    const conn = this.connection(tenantId, connectionId)
    // Only AWS reads a CUR bucket: the other clouds keep their export settings server-side.
    if ((conn.status !== 'healthy' && conn.status !== 'degraded') || (!conn.curBucket && (conn.provider ?? 'aws') === 'aws')) {
      throw new ApiError(409, 'Check the connection first: bills are reloaded for a working connection with an export.')
    }
    const last = this.state.reloads?.[connectionId]
    if (last && Date.now() - Date.parse(last.requestedAt) < RELOAD_EVERY_MS) {
      const next = new Date(Date.parse(last.requestedAt) + RELOAD_EVERY_MS)
      throw new ApiError(
        429,
        `Bills for this connection were reloaded less than an hour ago. Try again after ${next.toISOString().slice(11, 16)} UTC.`,
      )
    }
    ;(this.state.reloads ??= {})[connectionId] = { requestedAt: new Date().toISOString(), period }
    this.save()
    // Like the worker: queued now, the result a few seconds later (reloadStatus).
    const status = await this.reloadStatus(tenantId, connectionId)
    return this.reloadMs ? { ...status, status: 'queued' } : status
  }

  async reloadStatus(tenantId: string, connectionId: string): Promise<ReloadStatus> {
    await this.tick()
    this.connection(tenantId, connectionId)
    const none: ReloadStatus = {
      connectionId, status: 'none', period: null, requestedAt: null, finishedAt: null, periods: [], error: null, nextAllowedAt: null,
      reason: 'requested', triesLeft: null, held: [],
    }
    const last = this.state.reloads?.[connectionId]
    if (!last) return none
    const requested = Date.parse(last.requestedAt)
    const next = requested + RELOAD_EVERY_MS
    const base = {
      ...none,
      period: last.period,
      requestedAt: last.requestedAt,
      nextAllowedAt: Date.now() < next ? new Date(next).toISOString() : null,
    }
    if (Date.now() - requested < this.reloadMs) return { ...base, status: 'running' }
    // The demo bucket has the current month and the ended ones the Cost Explorer shows.
    const inBucket = [new Date().toISOString().slice(0, 7), ...this.pastMonths().map((m) => m.month)]
    const asked = last.period ? [last.period] : [...inBucket].reverse()
    const periods: PeriodReload[] = asked.map((month, i) =>
      inBucket.includes(month)
        ? {
            period: month,
            // The months loaded before resource costs existed get them; the rest read the same.
            outcome: i === 0 || last.period ? 'reloaded' : 'unchanged',
            version: `${month}-demo`,
            detail: null,
          }
        : { period: month, outcome: 'not_in_bucket', version: null, detail: null },
    )
    const good = periods.some((p) => p.outcome === 'reloaded' || p.outcome === 'unchanged')
    return {
      ...base,
      status: good ? 'succeeded' : 'failed',
      finishedAt: new Date(requested + this.reloadMs).toISOString(),
      periods,
    }
  }

  async resourceSummary(tenantId: string): Promise<InventorySummary> {
    await this.tick()
    const scans: LastScan[] = []
    for (const conn of this.state.connections[tenantId] ?? []) {
      const accounts = (await this.listAccounts(tenantId)).accounts.filter((a) => a.connectionId === conn.id)
      const started = this.state.scanStartedAt?.[conn.id]
      if (started) {
        const elapsed = Date.now() - Date.parse(started)
        if (elapsed < this.scanMs) {
          const total = 17 * accounts.length
          scans.push({
            connectionId: conn.id,
            status: 'running',
            startedAt: started,
            finishedAt: null,
            resources: 0,
            accounts: accounts.length,
            accountsWithAccess: 0,
            regions: 0,
            errors: [],
            progress: { regionsDone: Math.floor((total * elapsed) / this.scanMs), regionsTotal: total },
          })
          continue
        }
        ;(this.state.scannedAt ??= {})[conn.id] = new Date(Date.parse(started) + this.scanMs).toISOString()
        delete this.state.scanStartedAt?.[conn.id]
        this.save()
      }
      const at = this.state.scannedAt?.[conn.id]
      if (!at) continue
      scans.push({
        connectionId: conn.id,
        status: 'succeeded' as const,
        startedAt: at,
        finishedAt: at,
        resources: 12,
        accounts: accounts.length,
        accountsWithAccess: accounts.length,
        regions: 17 * accounts.length,
        errors: [],
      })
    }
    return { lastScanAt: scans[0]?.finishedAt ?? null, counts: [], scans }
  }

  async getSetup(tenantId: string, connectionId: string): Promise<ConnectionSetup> {
    await this.tick()
    return this.setup(this.connection(tenantId, connectionId))
  }

  async createGcpConnection(tenantId: string, body: GcpConnectionCreate): Promise<GcpSetup> {
    await this.tick()
    this.tenant(tenantId)
    const errors: { field: string; message: string }[] = []
    if (!/^[0-9A-F]{6}-[0-9A-F]{6}-[0-9A-F]{6}$/.test(body.billingAccountId)) {
      errors.push({ field: 'billingAccountId', message: 'A billing account ID looks like 012345-6789AB-CDEF01' })
    }
    if (!GCP_PROJECT.test(body.exportProjectId)) {
      errors.push({ field: 'exportProjectId', message: 'Enter a project ID, such as my-billing-project' })
    }
    if (body.queryProjectId && !GCP_PROJECT.test(body.queryProjectId)) {
      errors.push({ field: 'queryProjectId', message: 'Enter a project ID, such as my-billing-project' })
    }
    if (errors.length) throw new ApiError(422, 'Request validation failed', errors)
    const all = Object.values(this.state.connections).flat()
    if (all.some((c) => c.provider === 'gcp' && c.awsAccountId === body.billingAccountId && c.status !== 'disconnected')) {
      throw new ApiError(409, 'This billing account is already connected to a Cloudoptics workspace.')
    }
    const settings: GcpSettings = {
      billingAccountId: body.billingAccountId,
      exportProjectId: body.exportProjectId,
      exportDatasetId: body.exportDatasetId,
      exportTableId: body.exportTableId,
      exportKind: body.exportKind,
      queryProjectId: body.queryProjectId || null,
      datasetLocation: body.datasetLocation || null,
    }
    // Reconnecting a disconnected billing account reuses its connection, back to pending.
    const own = (this.state.connections[tenantId] ?? []).find(
      (c) => c.provider === 'gcp' && c.awsAccountId === body.billingAccountId,
    )
    const conn: Connection = own ?? {
      id: randomId(),
      provider: 'gcp',
      awsAccountId: body.billingAccountId,
      accountType: 'management',
      roleArn: '',
      status: 'pending',
      createCurExport: false,
      curBucket: null,
      curPrefix: null,
      curExportArn: null,
      permissionChecks: [],
      lastError: null,
      lastValidatedAt: null,
      createdAt: new Date().toISOString(),
      stackName: 'gcp',
      stackVersion: null,
    }
    if (own) Object.assign(own, { status: 'pending', permissionChecks: [], lastError: null, lastValidatedAt: null })
    else (this.state.connections[tenantId] ??= []).push(conn)
    // Each connection gets its own account; reconnecting makes a new one (the old is deleted).
    const serviceAccount = demoGcpAccount()
    conn.roleArn = serviceAccount
    ;(this.state.gcp ??= {})[conn.id] = { settings, serviceAccount }
    this.save()
    return this.gcpSetup(conn)
  }

  async getGcpSetup(tenantId: string, connectionId: string): Promise<GcpSetup> {
    await this.tick()
    return this.gcpSetup(this.connection(tenantId, connectionId))
  }

  private gcpSetup(conn: Connection): GcpSetup {
    const gcp = this.state.gcp?.[conn.id]
    if (conn.provider !== 'gcp' || !gcp) throw new ApiError(404, 'Connection not found')
    const s = gcp.settings
    const sa = (gcp.serviceAccount ??= demoGcpAccount())
    const p = encodeURIComponent(s.exportProjectId)
    const d = encodeURIComponent(s.exportDatasetId)
    return {
      connection: structuredClone(conn),
      settings: { ...s },
      serviceAccount: sa,
      links: {
        billingExport: 'https://console.cloud.google.com/billing/export',
        dataset: `https://console.cloud.google.com/bigquery?project=${p}&p=${p}&d=${d}&page=dataset`,
        iamProject: `https://console.cloud.google.com/iam-admin/iam?project=${p}`,
        iamAny: 'https://console.cloud.google.com/projectselector/iam-admin/iam?supportedpurview=project%2Cfolder%2CorganizationId',
      },
      roles: [...(s.queryProjectId ? [{ role: 'roles/bigquery.jobUser', title: 'BigQuery Job User' }] : []), ...GCP_ROLES],
      customerPaysQueries: Boolean(s.queryProjectId),
      commands: demoGcpCommands(s, sa),
      enabled: true,
    }
  }

  async validateConnection(tenantId: string, connectionId: string): Promise<Connection> {
    await delay(this.latencyMs * 4)
    const conn = this.connection(tenantId, connectionId)
    if (conn.provider === 'azure') {
      await this.validateAzureConnection(tenantId, connectionId)
      return structuredClone(this.connection(tenantId, connectionId))
    }
    if (conn.provider === 'digitalocean') {
      conn.status = 'healthy'
      conn.lastValidatedAt = new Date().toISOString()
      this.save()
      return structuredClone(conn)
    }
    const gcp = this.state.gcp?.[conn.id]
    if (conn.provider === 'gcp' && gcp) {
      Object.assign(conn, {
        status: 'healthy',
        permissionChecks: demoGcpChecks(gcp.settings),
        lastError: null,
        lastValidatedAt: new Date().toISOString(),
      })
      this.save()
      return structuredClone(conn)
    }
    const bucket = `cloudoptics-cur-${conn.awsAccountId}`
    const checks: PermissionCheck[] = [
      {
        id: 'assume_role',
        label: 'Assume the Cloudoptics role',
        status: 'ok',
        message: 'Role assumed.',
        hint: null,
      },
      {
        id: 'cost_explorer',
        label: 'Read Cost Explorer',
        status: 'ok',
        message: 'Cost data readable.',
        hint: null,
      },
      {
        id: 'cur_export',
        label: 'Find the CUR 2.0 export',
        status: 'ok',
        message: 'Found export cloudoptics-cur2.',
        hint: null,
      },
      {
        id: 'cur_delivery',
        label: 'Read the export bucket',
        status: 'warning',
        message: 'The export exists; its first delivery usually arrives within 24 hours.',
        hint: 'We will check again automatically.',
      },
      {
        id: 'organization',
        label: 'Check the account type',
        status: 'ok',
        message: 'Account type confirmed.',
        hint: null,
      },
      {
        id: 'savings_plans',
        label: 'Read Savings Plans',
        status: 'ok',
        message: 'Savings Plans readable.',
        hint: null,
      },
    ]
    Object.assign(conn, {
      status: 'healthy',
      permissionChecks: checks,
      curBucket: bucket,
      curPrefix: 'cloudoptics',
      curExportArn: `arn:aws:bcm-data-exports:us-east-1:${conn.awsAccountId}:export/cloudoptics-cur2-demo`,
      lastError: null,
      lastValidatedAt: new Date().toISOString(),
    })
    this.save()
    return structuredClone(conn)
  }

  /** The demo's ended months with bills, newest first (the last one matches its monthly report). */
  private pastMonths(): { month: string; total: number }[] {
    const now = new Date()
    return DEMO_MONTH_TOTALS.map((total, i) => ({
      month: new Date(Date.UTC(now.getUTCFullYear(), now.getUTCMonth() - 1 - i, 1)).toISOString().slice(0, 7),
      total,
    }))
  }

  /** An ended month the demo has bills for, or null for the current month. */
  private pastMonth(month: string | null | undefined): { month: string; total: number; index: number } | null {
    if (!month || month >= new Date().toISOString().slice(0, 7)) return null
    const index = this.pastMonths().findIndex((m) => m.month === month)
    return { month, total: index >= 0 ? this.pastMonths()[index]!.total : 0, index }
  }

  async costMonths(tenantId: string): Promise<CostMonths> {
    await this.tick()
    this.tenant(tenantId)
    if (!this.hasData(tenantId)) return { currency: 'USD', months: [] }
    const summary = await this.costSummary(tenantId)
    const made = this.state.reportsMade?.[tenantId] ?? {}
    const lastDay = (month: string) =>
      new Date(Date.UTC(Number(month.slice(0, 4)), Number(month.slice(5, 7)), 0)).toISOString().slice(0, 10)
    return {
      currency: 'USD',
      months: [
        {
          month: summary.month,
          source: 'cur',
          total: summary.monthToDate?.effective ?? 0,
          dataThrough: summary.dataThrough ?? lastDay(summary.month),
          state: 'current',
          report: null,
        },
        ...this.pastMonths().map(({ month, total }) => ({
          month,
          source: 'cur' as const,
          total,
          dataThrough: lastDay(month),
          state: demoMonthState(month),
          report: made[month] ? ('stored' as const) : ('draft' as const),
        })),
      ],
    }
  }

  async costSummary(tenantId: string, month?: string | null): Promise<CostSummary> {
    await this.tick()
    this.tenant(tenantId)
    const now = new Date()
    const current = now.toISOString().slice(0, 7)
    const connected = (this.state.connections[tenantId] ?? []).filter((c) => c.status !== 'disconnected')
    const past = this.pastMonth(month)
    const empty: CostSummary = {
      status: connected.length ? 'waiting' : 'no_connection',
      source: null,
      month: past?.month ?? current,
      currency: 'USD',
      dataThrough: null,
      lastLoadAt: null,
      lastLoadStatus: null,
      monthToDate: null,
      forecast: null,
      previousMonth: null,
      monthState: past ? demoMonthState(past.month) : 'current',
    }
    if (past) {
      if (!this.hasData(tenantId) || past.index < 0) return empty
      const before = this.pastMonths()[past.index + 1]?.total ?? null
      const lastDay = new Date(Date.UTC(Number(past.month.slice(0, 4)), Number(past.month.slice(5, 7)), 0))
      return {
        ...empty,
        status: 'ready',
        source: 'cur',
        dataThrough: lastDay.toISOString().slice(0, 10),
        lastLoadAt: now.toISOString(),
        lastLoadStatus: 'succeeded',
        monthToDate: {
          effective: past.total,
          billed: Math.round((past.total + 60) * 100) / 100,
          credits: -60,
          effectiveShown: this.shownSum(tenantId, past.total, lastDay.toISOString().slice(0, 10)),
        },
        previousMonth: before,
        previousMonthShown: before === null ? null : this.shownSum(tenantId, before, `${past.month}-01`),
      }
    }
    if (!this.hasData(tenantId)) return empty
    // Illustrative figures in the shape of tools/cur-fixture: about USD 41 a day.
    const days = Math.max(now.getUTCDate() - 1, 1)
    const daysInMonth = new Date(Date.UTC(now.getUTCFullYear(), now.getUTCMonth() + 1, 0)).getUTCDate()
    const daily = 41.26
    const through = new Date(Date.UTC(now.getUTCFullYear(), now.getUTCMonth(), days))
    return {
      ...empty,
      status: 'ready',
      source: 'cur',
      dataThrough: through.toISOString().slice(0, 10),
      lastLoadAt: now.toISOString(),
      lastLoadStatus: 'succeeded',
      monthToDate: {
        effective: daily * days,
        billed: daily * days,
        credits: -2 * days,
        effectiveShown: this.shownSum(tenantId, daily * days, through.toISOString().slice(0, 10)),
      },
      forecast: {
        amount: daily * daysInMonth,
        method: 'run_rate',
        daysCovered: days,
        daysInMonth,
        runRateDays: Math.min(days, 7),
        dailyRunRate: daily,
        // AWS Support (Developer) is billed on the 1st, so it is already in the month so far.
        monthlyCharges: 0,
      },
      previousMonth: DEMO_MONTH_TOTALS[0]!,
      previousMonthShown: this.shownSum(tenantId, DEMO_MONTH_TOTALS[0]!, `${current}-01`),
    }
  }

  async costDaily(tenantId: string, days = 30, month?: string | null): Promise<DailyCosts> {
    await this.tick()
    this.tenant(tenantId)
    if (!this.hasData(tenantId)) return { source: null, currency: 'USD', points: [] }
    const past = this.pastMonth(month)
    if (past) {
      if (past.index < 0) return { source: null, currency: 'USD', points: [] }
      // Every day of the month, the same weekly shape, scaled to the month's total.
      const year = Number(past.month.slice(0, 4))
      const m = Number(past.month.slice(5, 7)) - 1
      const count = new Date(Date.UTC(year, m + 1, 0)).getUTCDate()
      const shape = Array.from({ length: count }, (_, i) => {
        const weekday = new Date(Date.UTC(year, m, i + 1)).getUTCDay()
        return (weekday === 0 || weekday === 6 ? 31.4 : 45.2) + ((i * 7) % 5) * 0.9
      })
      const scale = past.total / shape.reduce((sum, v) => sum + v, 0)
      return {
        source: 'cur',
        currency: 'USD',
        points: shape.map((v, i) => ({
          date: new Date(Date.UTC(year, m, i + 1)).toISOString().slice(0, 10),
          amount: Math.round(v * scale * 100) / 100,
        })),
      }
    }
    const today = Date.UTC(new Date().getUTCFullYear(), new Date().getUTCMonth(), new Date().getUTCDate())
    const points = Array.from({ length: days }, (_, i) => {
      const day = new Date(today - (days - i) * 86_400_000)
      // Weekdays cost more than weekends, like a typical dev/test estate.
      const weekend = day.getUTCDay() === 0 || day.getUTCDay() === 6
      const amount = (weekend ? 31.4 : 45.2) + ((i * 7) % 5) * 0.9
      return {
        date: day.toISOString().slice(0, 10),
        amount: Math.round(amount * 100) / 100,
      }
    })
    return { source: 'cur', currency: 'USD', points }
  }

  /** The Overview's run rate for this month, then a gently rising trend, with the report's FX split. */
  async costForecast(tenantId: string): Promise<CostForecast> {
    const summary = await this.costSummary(tenantId)
    const rate = await this.fxCurrent(tenantId)
    const empty: CostForecast = {
      status: 'no_data', currency: rate.currency, basis: rate.basis, dataThrough: null, quote: rate.quote,
      monthEnd: null, months: [], monthlyChargesUsd: 0, taxShare: 0, trendDays: 0, decomposition: null,
    }
    if (!summary.forecast || !summary.dataThrough) return empty
    const round = (n: number) => Math.round(n * 100) / 100
    const f = summary.forecast
    const half = round(Math.sqrt(f.daysInMonth - f.daysCovered) * 1.645 * 6.2)
    const now = new Date()
    const months = [1, 2, 3].map((ahead) => {
      const first = new Date(Date.UTC(now.getUTCFullYear(), now.getUTCMonth() + ahead, 1))
      const days = new Date(Date.UTC(first.getUTCFullYear(), first.getUTCMonth() + 1, 0)).getUTCDate()
      const amount = round(41.26 * 1.015 ** ahead * days + 29)
      const width = round(amount * 0.05 * ahead)
      return { month: first.toISOString().slice(0, 7), amount, low: round(amount - width), high: round(amount + width), method: 'trend' as const }
    })
    const report = await this.demoReport(tenantId, this.lastFullMonth())
    const before = new Date(Date.UTC(now.getUTCFullYear(), now.getUTCMonth() - 2, 1)).toISOString().slice(0, 7)
    const s = report.spend
    return {
      ...empty,
      status: 'ready',
      dataThrough: summary.dataThrough,
      monthEnd: { month: summary.month, forecast: f, low: round(Math.max(f.amount - half, 0)), high: round(f.amount + half) },
      months,
      monthlyChargesUsd: 29,
      trendDays: 90,
      // The split in the viewer's currency (CUR AC3): the report keeps one view per currency.
      decomposition: {
        month: report.month,
        previousMonth: before,
        usd: s.usd,
        previousUsd: s.previousUsd,
        changeUsd: subText(s.usd.toFixed(2), s.previousUsd.toFixed(2)),
        ...(() => {
          // As the API: the report view's strings, converted and rounded once.
          const v = report.views?.[rate.currency]
          if (rate.currency === 'USD' || !v)
            return { local: null, previousLocal: null, rate: null, previousRate: null, usageEffect: null, fxEffect: null }
          return {
            local: v.total.amount,
            previousLocal: v.previousTotal.amount,
            rate: v.rate,
            previousRate: v.previousRate,
            usageEffect: v.usageEffect,
            fxEffect: v.fxEffect,
          }
        })(),
      },
    }
  }

  /** Month to date against the same days last month (an ended month: whole months), for the demo estate. */
  async costChanges(tenantId: string, month?: string | null): Promise<CostChanges> {
    await this.tick()
    this.tenant(tenantId)
    const empty: CostChanges = {
      status: 'no_data', month: null, current: null, previous: null, usd: 0, previousUsd: 0, changeUsd: 0, rises: [], falls: [],
    }
    if (!this.hasData(tenantId)) return empty
    const past = this.pastMonth(month)
    if (past && past.index < 0) return empty
    const summary = await this.costSummary(tenantId, past?.month)
    const to = summary.dataThrough ?? isoDaysAgo(1)
    const from = `${to.slice(0, 8)}01`
    const prev = new Date(Date.UTC(Number(to.slice(0, 4)), Number(to.slice(5, 7)) - 2, 1))
    const prevEnd = new Date(Date.UTC(prev.getUTCFullYear(), prev.getUTCMonth() + 1, 0)).getUTCDate()
    const prevMonth = prev.toISOString().slice(0, 8)
    const prevTo = `${prevMonth}${String(past ? prevEnd : Math.min(Number(to.slice(8, 10)), prevEnd)).padStart(2, '0')}`
    const share = Math.max(Number(to.slice(8, 10)), 1) / 30
    const item = (
      serviceCode: string, serviceName: string, region: string | null, usd: number, previousUsd: number, usageType: string,
    ): CostContributor => {
      const r = (n: number) => Math.round(n * share * 100) / 100
      const [cur, before] = [r(usd), r(previousUsd)]
      const change = Math.round((cur - before) * 100) / 100
      const pct = Math.round((1000 * change) / before) / 10
      const where = region ? `${serviceName} in ${region}` : serviceName
      return {
        serviceCode, serviceName, region, usd: cur, previousUsd: before, changeUsd: change, changePercent: pct,
        usageType, usageTypeChangeUsd: change,
        // This month's days less last month's, each day at its own rate, rounded once (CUR AC7).
        changeShown: this.shownDays(tenantId, [[prevTo, String(-before)], [to, String(cur)]]),
        sentence: `${where} ${change > 0 ? 'rose' : 'fell'} USD ${Math.abs(change).toFixed(2)} (${percentChange(pct, change !== 0)}) mainly due to ${usageType}.`,
      }
    }
    const rises = [
      item('AmazonEC2', 'Amazon Elastic Compute Cloud', 'eu-west-1', 512.4, 426.0, 'EU-BoxUsage:m5.xlarge'),
      item('AmazonRDS', 'Amazon Relational Database Service', 'af-south-1', 214.9, 183.7, 'AFS1-InstanceUsage:db.t3.medium'),
      item('AmazonCloudWatch', 'AmazonCloudWatch', null, 24.1, 18.0, 'CW:MetricMonitorUsage'),
    ]
    const falls = [
      item('AmazonS3', 'Amazon Simple Storage Service', 'eu-west-1', 88.3, 101.05, 'EU-TimedStorage-ByteHrs'),
      item('AWSELB', 'Elastic Load Balancing', 'eu-west-1', 61.7, 70.1, 'EU-LoadBalancerUsage'),
    ]
    const usd = Math.round(901.4 * share * 100) / 100
    const previousUsd = Math.round(798.85 * share * 100) / 100
    return {
      status: 'ready',
      month: to.slice(0, 7),
      current: { from, to },
      previous: { from: `${prevMonth}01`, to: prevTo },
      usd,
      previousUsd,
      changeUsd: Math.round((usd - previousUsd) * 100) / 100,
      rises,
      falls,
      usdShown: this.shownSum(tenantId, usd, to),
      changeShown: this.shownDays(tenantId, [[prevTo, String(-previousUsd)], [to, String(usd)]]),
    }
  }

  // The demo estate has fewer items than any limit, so ``limit`` changes nothing here.
  async costBreakdown(tenantId: string, dimension: CostDimension, _limit = 8, requested?: string | null): Promise<CostBreakdown> {
    await this.tick()
    this.tenant(tenantId)
    const past = this.pastMonth(requested)
    const month = past?.month ?? new Date().toISOString().slice(0, 7)
    if (!this.hasData(tenantId) || (past && past.index < 0))
      return {
        source: null,
        month,
        dimension,
        currency: 'USD',
        total: 0,
        items: [],
      }
    const rows: Record<CostDimension, [string, string, number][]> = {
      service: [
        ['AmazonEC2', 'Amazon Elastic Compute Cloud', 512.4],
        ['AmazonRDS', 'Amazon Relational Database Service', 214.9],
        ['AmazonS3', 'Amazon Simple Storage Service', 88.3],
        ['AWSELB', 'Elastic Load Balancing', 61.7],
        ['AmazonCloudWatch', 'AmazonCloudWatch', 24.1],
      ],
      account: [
        ['111111111111', 'demo-prod', 598.2],
        ['333333333333', 'demo-dev', 303.2],
      ],
      region: [
        ['eu-west-1', 'eu-west-1', 640.8],
        ['af-south-1', 'af-south-1', 236.5],
        ['global', 'Global', 24.1],
      ],
    }
    // An ended month: the same estate, scaled to the month's spend excluding tax (about 3%).
    const scale = past ? (past.total * 0.97) / rows[dimension].reduce((sum, [, , amount]) => sum + amount, 0) : 1
    if (scale !== 1) rows[dimension] = rows[dimension].map(([k, l, a]) => [k, l, Math.round(a * scale * 100) / 100])
    const total = rows[dimension].reduce((sum, [, , amount]) => sum + amount, 0)
    const lastDay = past ? `${month}-28` : isoDay(new Date())
    return {
      source: 'cur',
      month,
      dimension,
      currency: 'USD',
      total: Math.round(total * 100) / 100,
      items: rows[dimension].map(([key, label, amount]) => ({
        key,
        label,
        amount,
        share: Math.round((amount / total) * 10_000) / 10_000,
        shown: this.shownSum(tenantId, amount, lastDay),
      })),
      totalShown: this.shownSum(tenantId, Math.round(total * 100) / 100, lastDay),
    }
  }

  async fxCurrent(tenantId: string): Promise<CurrentRate> {
    // The viewer's own currency (CUR AC3) and basis (FXT AC3), today.
    const view = await this.fxView(tenantId, { from: isoDay(new Date()), to: isoDay(new Date()) })
    return {
      currency: view.currency,
      basis: view.basis,
      quote: view.latest ? { currency: view.currency, ...view.latest } : null,
    }
  }

  /**
   * The reader's rate book (apps/api fx/view.book_for): their currency, the basis they read at
   * (rate paid, official or market once a rate paid exists, FXT AC3) and each day's rate. A
   * month without a rate paid reads at the market rate, marked estimated (FXT AC7).
   */
  private rateBook(tenantId: string): { currency: ViewCurrency; basis: RateBasis; bases: RateBasis[]; on: DemoRateOn; paid: Record<string, string>; official: string | null } {
    const tenant = this.tenant(tenantId)
    const me = this.requireMe()
    const currency = me.currency
    const official = demoRateText(currency)
    // The demo's market rate is 3% weaker than its official one, kept to six places.
    const market = official === null ? null : decText(roundHalfEven(mulDec(parseDec(official), parseDec('1.03')), 6))
    const paid = currency === tenant.paidInCurrency && currency !== 'USD' ? this.paidRates(tenantId) : {}
    const bases: RateBasis[] = Object.keys(paid).length ? ['paid', 'official', 'market'] : ['official']
    const basis: RateBasis = me.fxBasis && bases.includes(me.fxBasis) ? me.fxBasis : bases[0]!
    const on: DemoRateOn = (day) => {
      if (basis === 'paid') {
        const month = day.slice(0, 7)
        const rate = paid[month]
        if (rate !== undefined) return { rate, rateDate: `${month}-01`, basis: 'paid', estimated: false }
        return market === null ? null : { rate: market, rateDate: day, basis: 'market', estimated: true }
      }
      const rate = basis === 'market' ? market : official
      return rate === null ? null : { rate, rateDate: day, basis, estimated: false }
    }
    return { currency, basis, bases, on, paid, official }
  }

  /** A month's (or a period's) USD total as the API shows it: day by day, rounded once. */
  private shownSum(tenantId: string, usd: number, lastDay: string): Shown {
    return this.shownDays(tenantId, [[lastDay, String(usd)]])
  }

  /** A sum over days as the API shows it: each day at its own rate, added, rounded once. */
  private shownDays(tenantId: string, days: [string, string][]): Shown {
    const book = this.rateBook(tenantId)
    return demoShow([{ days }], book.currency, book.on, days[days.length - 1]?.[0] ?? isoDay(new Date()))[0]!
  }

  async showMoney(tenantId: string, items: ShowItem[]): Promise<ShowResult> {
    await this.tick()
    const book = this.rateBook(tenantId)
    // The demo's official and market rates never change while it runs; a rate paid does (FXT
    // AC2), so the version names the basis and every rate paid.
    const paid = Object.entries(book.paid).sort(([a], [b]) => a.localeCompare(b)).map(([m, r]) => `${m}=${r}`)
    const version = `demo:${book.basis}:${paid.join(',')}`
    return { currency: book.currency, basis: book.basis, amounts: demoShow(items, book.currency, book.on, isoDay(new Date())), version }
  }

  async fxView(tenantId: string, range: { from?: string; to?: string } = {}): Promise<RateView> {
    await this.tick()
    const { currency, basis, bases, on, paid, official } = this.rateBook(tenantId)
    const today = isoDay(new Date())
    const quote = (day: string): ViewQuote | null => {
      const q = on(day)
      return q === null ? null : { ...q, source: q.basis === 'paid' ? 'paid' : 'manual' }
    }
    if (currency === 'USD') return { currency, basis: 'official', bases: ['official'], latest: quote(today), days: [], months: [], gaps: [] }
    const end = range.to ?? today
    const start = range.from ?? `${isoDay(new Date(Date.UTC(Number(end.slice(0, 4)) - 1, Number(end.slice(5, 7)) - 1, 1)))}`
    const days: RateView['days'] = []
    for (let d = new Date(`${start}T00:00:00Z`); isoDay(d) <= end; d = new Date(d.getTime() + 86_400_000)) {
      days.push({ date: isoDay(d), quote: quote(isoDay(d)) })
    }
    const months = [...new Set(days.map((d) => d.date.slice(0, 7)))].map((month) => {
      const inMonth = days.filter((d) => d.date.startsWith(month))
      const q = inMonth[0]!.quote
      return {
        month,
        from: inMonth[0]!.date,
        to: inMonth[inMonth.length - 1]!.date,
        rate: q?.rate ?? null,
        estimated: q?.estimated ?? false,
        basis: q?.basis ?? null,
        weighted: false,
      }
    })
    // FXT AC4: each month with a rate paid, its bill at that rate against the official rate.
    const totals = Object.fromEntries((await this.costMonths(tenantId)).months.map((m) => [m.month, m.total]))
    const gaps = Object.entries(paid)
      .filter(([month]) => months.some((m) => m.month === month))
      .map(([month, rate]) => {
        // The bill at the rate paid less the bill at each day's official rate (one rate in the
        // demo), unrounded, then rounded once to the minor unit (apps/api fx/view.paid_gaps).
        const usd = parseDec(String(totals[month] ?? 0))
        const gap = official === null ? null : mulDec(usd, addDec(parseDec(rate), mulDec(parseDec(official), parseDec('-1'))))
        return {
          month,
          paidRate: rate,
          officialRate: official,
          usd: decText(roundHalfEven(usd, 2)),
          gap: gap === null ? null : decText(roundHalfEven(gap, minorDigits(currency))),
          estimated: false,
        }
      })
    return { currency, basis, bases, latest: quote(today), days, months, gaps }
  }

  async listAccounts(tenantId: string): Promise<AccountList> {
    await this.tick()
    this.tenant(tenantId)
    const now = new Date().toISOString()
    const accounts: CloudAccount[] = []
    for (const c of this.state.connections[tenantId] ?? []) {
      if (c.status === 'disconnected' || c.status === 'pending') continue
      const usable = c.status === 'healthy' || c.status === 'degraded'
      const own: CloudAccount = {
        connectionId: c.id,
        provider: c.provider ?? 'aws',
        awsAccountId: c.awsAccountId,
        name: c.accountType === 'management' ? 'payer' : null,
        accountType: c.accountType,
        orgStatus: c.accountType === 'management' && usable ? 'ACTIVE' : null,
        orgSeenAt: c.accountType === 'management' && usable ? now : null,
        resourceAccess: usable && (this.state.resourceAccess?.[c.id] ?? false),
        hasCostData: usable,
      }
      accounts.push(own)
      if (c.accountType === 'management' && usable) {
        accounts.push(
          {
            ...own,
            awsAccountId: '111111111111',
            name: 'demo-prod',
            accountType: 'member',
          },
          {
            ...own,
            awsAccountId: '333333333333',
            name: 'demo-dev',
            accountType: 'member',
          },
          {
            ...own,
            awsAccountId: '444444444444',
            name: 'sandbox',
            accountType: 'member',
            hasCostData: false,
          },
        )
      }
    }
    const current = accounts.filter((a) => a.orgStatus !== 'NOT_LISTED')
    return {
      coverage: {
        accounts: current.length,
        withCostData: current.filter((a) => a.hasCostData).length,
        withResourceAccess: current.filter((a) => a.resourceAccess).length,
      },
      accounts,
    }
  }

  private recommendations(tenantId: string): Recommendation[] {
    this.tenant(tenantId)
    if (!this.hasData(tenantId)) return []
    const settings = this.ruleSettings(tenantId)
    const disabled = settings.disabledRules
    this.settleVerifications(tenantId)
    const payer = this.payer(tenantId)
    const base = [...DEMO_RECS, ...demoScheduleRecs(this.tenant(tenantId).timeZone, settings), ...DEMO_VERIFIED]
    const all = payer ? [...base, demoR8(this.advisory(tenantId, payer))] : base
    return all
      .filter((r) => !disabled.includes(r.ruleId) || r.status === 'verified')
      .map((r) => {
        const key = `${tenantId}:${r.id}`
        const status = this.state.recommendationStatus[key] ?? r.status ?? 'new'
        const rec = { ...demoRecommendation(r, status), assigneeId: this.state.recommendationAssignee?.[key] ?? null }
        const doneAt = this.state.recommendationDoneAt?.[key]
        if (!doneAt || (status !== 'done' && status !== 'verified') || r.status === 'verified') return rec
        const verifiedAt = new Date(Date.parse(doneAt) + DEMO_VERIFY_MS).toISOString()
        return {
          ...rec,
          doneAt,
          ...(status === 'verified'
            ? {
                verifiedAt,
                changedAt: doneAt,
                verification: {
                  check: DEMO_CHECKS[r.ruleId] ?? 'rule_no_longer_applies',
                  outcome: 'implemented' as const,
                  checkedAt: verifiedAt,
                  estimateUsdMonth: rec.savingsUsdMonth,
                },
                realisedSavingsUsdMonth: null,
                realisedBasis: null,
              }
            : {}),
        }
      })
  }

  /** The demo's stand-in for the verification job: done for a few seconds means verified. */
  private settleVerifications(tenantId: string): void {
    const prefix = `${tenantId}:`
    for (const [key, at] of Object.entries(this.state.recommendationDoneAt ?? {})) {
      if (!key.startsWith(prefix) || this.state.recommendationStatus[key] !== 'done') continue
      if (Date.now() - Date.parse(at) < DEMO_VERIFY_MS) continue
      this.state.recommendationStatus[key] = 'verified'
      const events = (this.state.recommendationEvents ??= {})
      events[key] = [
        ...(events[key] ?? []),
        {
          id: randomId(),
          createdAt: new Date(Date.parse(at) + DEMO_VERIFY_MS).toISOString(),
          actorId: null,
          actorName: null,
          kind: 'status_changed',
          fromStatus: 'done',
          toStatus: 'verified',
          assigneeId: null,
          assigneeName: null,
          body: 'Checked in AWS. The change is in place.',
        },
      ]
      this.save()
    }
  }

  private ruleSettings(tenantId: string): RuleSettings {
    // Settings saved before a field existed take its default.
    return { ...DEFAULT_RULE_SETTINGS, ...this.state.ruleSettings?.[tenantId] }
  }

  private addEvent(tenantId: string, id: string, event: Omit<RecommendationEvent, 'id' | 'createdAt' | 'actorId' | 'actorName'>): void {
    const me = this.requireMe()
    const key = `${tenantId}:${id}`
    const events = (this.state.recommendationEvents ??= {})
    events[key] = [
      ...(events[key] ?? []),
      { id: randomId(), createdAt: new Date().toISOString(), actorId: me.id, actorName: me.displayName ?? me.email, ...event },
    ]
  }

  async listRecommendations(tenantId: string, query: RecommendationQuery = {}): Promise<Recommendation[]> {
    await this.tick()
    return this.recommendations(tenantId)
      .filter((r) => query.status === 'all' || OPEN.includes(r.status))
      .sort((a, b) => b.priorityScore - a.priorityScore)
  }

  async recommendationSummary(tenantId: string): Promise<RecommendationSummary> {
    await this.tick()
    const open = this.recommendations(tenantId).filter((r) => OPEN.includes(r.status))
    const byRule = new Map<string, { ruleId: string; count: number; savingsUsdMonth: number }>()
    for (const r of open) {
      const row = byRule.get(r.ruleId) ?? {
        ruleId: r.ruleId,
        count: 0,
        savingsUsdMonth: 0,
      }
      row.count += 1
      row.savingsUsdMonth += r.savingsUsdMonth
      byRule.set(r.ruleId, row)
    }
    const all = this.recommendations(tenantId)
    const verified = all.filter((r) => r.status === 'verified')
    const round = (n: number) => Math.round(n * 100) / 100
    return {
      openCount: open.length,
      savingsUsdMonth: Math.round(open.reduce((sum, r) => sum + r.savingsUsdMonth, 0) * 100) / 100,
      byRule: [...byRule.values()].sort((a, b) => b.savingsUsdMonth - a.savingsUsdMonth),
      lastEvaluatedAt: open[0]?.lastEvaluatedAt ?? null,
      verifiedCount: verified.length,
      awaitingVerificationCount: all.filter((r) => r.status === 'done').length,
      notVerifiedCount: 0,
      realisedSavingsUsdMonth: round(
        verified.filter((r) => r.realisedBasis === 'cur').reduce((sum, r) => sum + (r.realisedSavingsUsdMonth ?? 0), 0),
      ),
      estimatedRealisedUsdMonth: round(
        verified
          .filter((r) => r.realisedBasis !== 'cur')
          .reduce((sum, r) => sum + (r.realisedSavingsUsdMonth ?? r.verification?.estimateUsdMonth ?? r.savingsUsdMonth), 0),
      ),
    }
  }

  async getRecommendation(tenantId: string, id: string): Promise<Recommendation> {
    await this.tick()
    const rec = this.recommendations(tenantId).find((r) => r.id === id)
    if (!rec) throw new ApiError(404, 'Recommendation not found')
    return rec
  }

  async updateRecommendation(tenantId: string, id: string, change: RecommendationChange): Promise<Recommendation> {
    if (change.status === 'dismissed' && !change.reason?.trim()) {
      throw new ApiError(422, 'A reason is required to dismiss a recommendation.')
    }
    const before = await this.getRecommendation(tenantId, id)
    const key = `${tenantId}:${id}`
    let status: RecommendationStatus | undefined = change.status
    if (change.assigneeId !== undefined && change.assigneeId !== before.assigneeId) {
      ;(this.state.recommendationAssignee ??= {})[key] = change.assigneeId
      const member = (await this.listMembers(tenantId)).find((m) => m.userId === change.assigneeId)
      this.addEvent(tenantId, id, {
        kind: 'assigned',
        fromStatus: null,
        toStatus: null,
        assigneeId: change.assigneeId,
        assigneeName: member ? (member.displayName ?? member.email) : null,
        body: null,
      })
      if (!status && change.assigneeId && before.status === 'new') status = 'assigned'
      if (!status && change.assigneeId === null && before.status === 'assigned') status = 'new'
    }
    if (status && status !== before.status) {
      this.state.recommendationStatus[key] = status
      const doneAt = (this.state.recommendationDoneAt ??= {})
      if (status === 'done') doneAt[key] = new Date().toISOString()
      else delete doneAt[key]
      this.addEvent(tenantId, id, {
        kind: 'status_changed',
        fromStatus: before.status,
        toStatus: status,
        assigneeId: null,
        assigneeName: null,
        body: change.reason ?? null,
      })
    }
    this.save()
    return this.getRecommendation(tenantId, id)
  }

  async updateRecommendations(tenantId: string, ids: string[], change: RecommendationChange): Promise<{ updated: number }> {
    let updated = 0
    for (const id of new Set(ids)) {
      try {
        await this.updateRecommendation(tenantId, id, change)
        updated += 1
      } catch (e) {
        if (!(e instanceof ApiError) || e.status !== 404) throw e
      }
    }
    return { updated }
  }

  async recommendationEvents(tenantId: string, id: string): Promise<RecommendationEvent[]> {
    await this.getRecommendation(tenantId, id)
    return structuredClone(this.state.recommendationEvents?.[`${tenantId}:${id}`] ?? [])
  }

  // Demo resources are volumes, addresses, load balancers and billing-only findings: no usage series.
  async recommendationUsage(tenantId: string, id: string): Promise<UsageSeries[]> {
    await this.getRecommendation(tenantId, id)
    return []
  }

  async addComment(tenantId: string, id: string, body: string): Promise<RecommendationEvent[]> {
    await this.getRecommendation(tenantId, id)
    this.addEvent(tenantId, id, {
      kind: 'commented',
      fromStatus: null,
      toStatus: null,
      assigneeId: null,
      assigneeName: null,
      body: body.trim(),
    })
    this.save()
    return this.recommendationEvents(tenantId, id)
  }

  private anomalyView(tenantId: string, a: DemoAnomaly): Anomaly {
    const stored = this.state.anomalyStatus?.[`${tenantId}:${a.id}`]
    const date = isoDaysAgo(a.daysAgo)
    const round = (n: number) => Math.round(n * 100) / 100
    return {
      id: a.id,
      provider: 'aws',
      date,
      accountId: a.accountId,
      accountName: a.accountName,
      serviceCode: a.serviceCode,
      serviceName: a.serviceName,
      actualUsd: a.spike,
      expectedUsd: a.base,
      impactUsd: round(a.spike - a.base),
      deviationPercent: Math.round((1000 * (a.spike - a.base)) / a.base) / 10,
      contributors: structuredClone(a.contributors),
      status: stored?.status ?? a.status,
      suppressed: false,
      note: stored ? stored.note : a.note,
      statusChangedAt: stored?.at ?? (a.status === 'open' ? null : `${isoDaysAgo(a.daysAgo - 1)}T09:12:00Z`),
      statusChangedBy: stored || a.status !== 'open' ? (this.state.me?.displayName ?? null) : null,
      detectedAt: `${isoDaysAgo(a.daysAgo - 1)}T07:40:00Z`,
      alerted: true,
    }
  }

  async listAnomalies(tenantId: string, status?: AnomalyStatus): Promise<Anomaly[]> {
    await this.tick()
    this.tenant(tenantId)
    if (!this.hasData(tenantId)) return []
    return DEMO_ANOMALIES.map((a) => this.anomalyView(tenantId, a)).filter((a) => !status || a.status === status)
  }

  async getAnomaly(tenantId: string, id: string): Promise<AnomalyDetail> {
    await this.tick()
    this.tenant(tenantId)
    const a = DEMO_ANOMALIES.find((x) => x.id === id)
    if (!a || !this.hasData(tenantId)) throw new ApiError(404, 'Anomaly not found')
    const series = Array.from({ length: 28 + Math.min(7, a.daysAgo) }, (_, i) => {
      const daysAgo = a.daysAgo + 27 - i
      const day = isoDaysAgo(daysAgo)
      const weekend = [0, 6].includes(new Date(`${day}T00:00:00Z`).getUTCDay())
      const expected = Math.round(a.base * (weekend ? 0.7 : 1) * 100) / 100
      const wobble = ((i * 7) % 5) * 0.04 * a.base
      const actual = daysAgo === a.daysAgo ? a.spike : Math.round((expected + wobble - 0.08 * a.base) * 100) / 100
      return { date: day, actual, expected, upper: Math.round(expected * 1.3 * 100) / 100 }
    })
    return { ...this.anomalyView(tenantId, a), series }
  }

  async updateAnomaly(
    tenantId: string,
    id: string,
    change: { status: AnomalyStatus; note?: string | null },
  ): Promise<AnomalyDetail> {
    this.tenant(tenantId)
    if (!DEMO_ANOMALIES.some((a) => a.id === id)) throw new ApiError(404, 'Anomaly not found')
    ;(this.state.anomalyStatus ??= {})[`${tenantId}:${id}`] = {
      status: change.status,
      note: change.note?.trim() || null,
      at: new Date().toISOString(),
    }
    this.save()
    return this.getAnomaly(tenantId, id)
  }

  async getNotificationPreferences(tenantId: string): Promise<NotificationPreferences> {
    await this.tick()
    this.tenant(tenantId)
    const defaults = {
      weeklyDigest: true,
      anomalyAlert: true,
      monthlyReport: true,
      commitmentExpiry: true,
      creditsAlert: true,
      ...this.state.notificationDefaults?.[tenantId],
    }
    return { mine: { ...defaults, ...this.state.notificationsMine?.[tenantId] }, defaults }
  }

  async saveMyNotifications(tenantId: string, change: Partial<NotificationChoices>): Promise<NotificationPreferences> {
    this.tenant(tenantId)
    const store = (this.state.notificationsMine ??= {})
    store[tenantId] = { ...store[tenantId], ...change }
    this.save()
    return this.getNotificationPreferences(tenantId)
  }

  async saveNotificationDefaults(tenantId: string, change: Partial<NotificationChoices>): Promise<NotificationPreferences> {
    this.tenant(tenantId)
    const store = (this.state.notificationDefaults ??= {})
    store[tenantId] = { ...store[tenantId], ...change }
    this.save()
    return this.getNotificationPreferences(tenantId)
  }

  /** A digest built from the demo's daily costs and recommendations, as the API words it. */
  async digestPreview(tenantId: string): Promise<DigestPreview> {
    const tenant = this.tenant(tenantId)
    if (!this.hasData(tenantId)) throw new ApiError(404, 'No bills for last week yet')
    const days = (await this.costDaily(tenantId, 21)).points
    const today = new Date(`${isoDaysAgo(0)}T00:00:00Z`)
    const weekStart = isoDaysAgo(((today.getUTCDay() + 6) % 7) + 7)
    const weekEnd = isoDaysAgo(((today.getUTCDay() + 6) % 7) + 1)
    const lastStart = isoDaysAgo(((today.getUTCDay() + 6) % 7) + 14)
    const sum = (from: string, to: string) => days.filter((p) => p.date >= from && p.date <= to).reduce((s, p) => s + p.amount, 0)
    const spend = sum(weekStart, weekEnd)
    const previous = sum(lastStart, isoDaysAgo(((today.getUTCDay() + 6) % 7) + 8))
    const usd = (n: number) => `USD ${n.toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`
    const pct = previous ? (100 * (spend - previous)) / previous : null
    const changed = Math.round((spend - previous) * 100) !== 0
    const recs = (await this.listRecommendations(tenantId)).filter((r) => OPEN.includes(r.status))
    const saving = recs.reduce((s, r) => s + r.savingsUsdMonth, 0)
    const sections: [string, string[]][] = [
      ['Spend', [`Spent ${usd(spend)}, against ${usd(previous)} the week before.`]],
      [
        'Recommendations',
        [
          `${recs.length} open, worth ${usd(saving)} a month.`,
          ...recs.slice(0, 5).map((r) => `${r.title}: ${usd(r.savingsUsdMonth)} a month, ${r.riskLevel} risk, effort ${r.effort}`),
        ],
      ],
      ['Anomalies', ['1 unusual day, USD 124.20 above normal.', '1 still open.']],
    ]
    const subject = `Your AWS week: ${usd(spend)} spent${pct === null ? '' : ` (${percentChange(pct, changed)} on the week before)`}`
    const esc = (t: string) => t.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
    const fmt = (iso: string) => new Date(`${iso}T00:00:00Z`).toLocaleDateString('en-GB', { day: '2-digit', month: 'short', timeZone: 'UTC' })
    const head = `${tenant.name}: ${fmt(weekStart)} to ${fmt(weekEnd)} ${weekEnd.slice(0, 4)}`
    const text = [head, '', ...sections.flatMap(([t, lines]) => [t, ...lines.map((l) => `- ${l}`), ''])].join('\n')
    const html =
      `<p><strong>${esc(head)}</strong></p>` +
      sections.map(([t, lines]) => `<h3>${esc(t)}</h3><ul>${lines.map((l) => `<li>${esc(l)}</li>`).join('')}</ul>`).join('')
    return { weekStart, weekEnd, subject, text, html }
  }

  private lastFullMonth(): string {
    const now = new Date()
    return new Date(Date.UTC(now.getUTCFullYear(), now.getUTCMonth() - 1, 1)).toISOString().slice(0, 7)
  }

  /** A report from the demo estate's figures (same services and accounts as the Overview). */
  private async demoReport(tenantId: string, month: string): Promise<MonthlyReport> {
    const tenant = this.tenant(tenantId)
    const recs = (await this.listRecommendations(tenantId)).filter((r) => OPEN.includes(r.status))
    // The legacy figures are in the currency the bills are paid in (CUR AC9).
    // Decimal strings, rounded once to the currency's minor unit (review r2 item 11).
    const rate = demoRateText(tenant.paidInCurrency)
    const usd = 1186.4
    const previousUsd = 1237.75
    const money = (d: ReturnType<typeof parseDec>) => decText(roundHalfEven(d, minorDigits(tenant.paidInCurrency)))
    const prevRate = rate === null ? null : decText(roundHalfEven(mulDecText(rate, '0.97'), 6))
    const local = rate === null ? null : money(mulDecText(String(usd), rate))
    const previousLocal = prevRate === null ? null : money(mulDecText(String(previousUsd), prevRate))
    const usage = prevRate === null ? null : money(mulDecText(subText(String(usd), String(previousUsd)), prevRate))
    const fx = rate === null || prevRate === null ? null : money(mulDecText(String(usd), subText(rate, prevRate)))
    const lastDay = new Date(Date.UTC(Number(month.slice(0, 4)), Number(month.slice(5, 7)), 0)).toISOString().slice(0, 10)
    const madeAt = this.state.reportsMade?.[tenantId]?.[month]
    return {
      month,
      workspace: tenant.name,
      currency: tenant.paidInCurrency,
      generatedAt: madeAt ?? new Date().toISOString(),
      spend: {
        usd,
        local,
        rate,
        previousUsd,
        previousLocal,
        previousRate: prevRate,
        changeUsd: Math.round((usd - previousUsd) * 100) / 100,
        changePercent: Math.round((1000 * (usd - previousUsd)) / previousUsd) / 10,
        usageEffect: usage,
        fxEffect: fx,
        creditsUsd: -25,
      },
      drivers: [
        { serviceName: 'Amazon Elastic Compute Cloud', usd: 612.3, previousUsd: 668.9, changeUsd: -56.6 },
        { serviceName: 'Amazon Virtual Private Cloud', usd: 88.1, previousUsd: 61.4, changeUsd: 26.7 },
        { serviceName: 'Amazon Relational Database Service', usd: 214.5, previousUsd: 230.2, changeUsd: -15.7 },
        { serviceName: 'Amazon Simple Storage Service', usd: 88.3, previousUsd: 81.0, changeUsd: 7.3 },
      ],
      whatChanged:
        'Amazon Elastic Compute Cloud in eu-west-1 fell USD 56.60 (-8%) mainly due to EU-BoxUsage:m5.xlarge.',
      budgets: (await this.listBudgets(tenantId)).map((b) => ({
        name: b.name,
        currency: b.currency,
        amount: b.amount,
        status: b.status,
        actual: b.actual,
        actualPercent: b.actualPercent,
      })),
      savings: {
        openCount: recs.length,
        openUsdMonth: Math.round(recs.reduce((t, r) => t + r.savingsUsdMonth, 0) * 100) / 100,
        newCount: 2,
        doneCount: 1,
        doneUsdMonth: 18.4,
      },
      topRecommendations: recs.slice(0, 5).map((r) => ({
        title: r.title,
        savingsUsdMonth: r.savingsUsdMonth,
        riskLevel: r.riskLevel,
        effort: r.effort,
      })),
      anomalies: { count: 2, impactUsd: 189.5 },
      accuracy: {
        dataThrough: lastDay,
        reconciliation: 'ok',
        differencePercent: 0.2,
        checkedAt: `${lastDay}T08:00:00Z`,
        note:
          `From the AWS bills (CUR 2.0), amortised, after credits, up to ${lastDay}. The bills agree with Cost Explorer (within 1%).`,
      },
      // The report in each currency a person can read (CUR AC4), as the API stores it: every
      // amount converted and rounded once (review B1); the month before at its own rate.
      views: Object.fromEntries(
        (['USD', 'NGN', 'GBP'] as const).map((c) => [
          c,
          demoReportView(c, lastDay, {
            usd,
            previousUsd,
            drivers: [
              [612.3, 668.9],
              [88.1, 61.4],
              [214.5, 230.2],
              [88.3, 81.0],
            ],
            credits: -25,
            anomalies: 189.5,
            open: Math.round(recs.reduce((t, r) => t + r.savingsUsdMonth, 0) * 100) / 100,
            done: 18.4,
            top: recs.slice(0, 5).map((r) => r.savingsUsdMonth),
          }),
        ]),
      ),
    }
  }

  /**
   * PRD v2 GRD: the first working AWS connection has no budget alert (so the Overview shows the
   * warning and the AWS guide); every other working one has a budget alert with a recipient; a
   * failed one couldn't be checked. Like the API, pending and validating ones are not listed.
   * The sample workspace adds its second account, with a budget alert, to this answer only.
   */
  /** The demo shows the data-location pages (off by default in deployments, LOC AC1). */
  async getDataMap(tenantId: string): Promise<DataMap> {
    await this.tick()
    this.tenant(tenantId)
    return demoDataMap(this.demoAwsAccount(tenantId), isoDay(new Date()))
  }

  async getRegionPlanner(tenantId: string): Promise<RegionPlanner> {
    await this.tick()
    this.tenant(tenantId)
    const currency = this.requireMe().currency
    return demoPlanner(this.demoAwsAccount(tenantId), currency, demoRateText(currency), isoDay(new Date()))
  }

  private demoAwsAccount(tenantId: string): string {
    const aws = (this.state.connections[tenantId] ?? []).find((c) => (c.provider ?? 'aws') === 'aws' && c.awsAccountId)
    return aws?.awsAccountId ?? '111122223333'
  }

  async getGuardrails(tenantId: string): Promise<Guardrails> {
    await this.tick()
    this.tenant(tenantId)
    const checkedAt = new Date(Date.now() - 3 * 3_600_000).toISOString()
    const aws = (this.state.connections[tenantId] ?? []).filter(
      (c) => (c.provider ?? 'aws') === 'aws' && ['healthy', 'degraded', 'failed'].includes(c.status),
    )
    const working = aws.filter((c) => c.status === 'healthy' || c.status === 'degraded')
    const checks: GuardrailCheck[] = aws.map((c) => {
      const base = {
        connectionId: c.id,
        provider: 'aws' as const,
        accountId: c.awsAccountId,
        updateAvailable: false,
        caveats: [],
      }
      if (!working.includes(c)) {
        return {
          ...base, status: 'couldnt_check', reason: 'not_connected', budgetCount: null, alerting: null,
          hasAction: null, checkedAt, statusSince: checkedAt, lastVerdict: null, lastVerdictAt: null,
        }
      }
      const missing = working.indexOf(c) === 0
      return {
        ...base,
        status: missing ? 'missing' : 'ok',
        reason: missing ? 'no_budget' : 'alert',
        budgetCount: missing ? 0 : 1,
        alerting: !missing,
        hasAction: null,
        checkedAt,
        statusSince: c.createdAt,
        lastVerdict: missing ? 'missing' : 'ok',
        lastVerdictAt: checkedAt,
      }
    })
    const sample = this.state.guardrailSample?.[tenantId]
    if (sample && checks.length > 0) {
      checks.push({
        connectionId: `sample-${sample}`,
        provider: 'aws',
        accountId: sample,
        updateAvailable: false,
        caveats: [],
        status: 'ok',
        reason: 'alert',
        budgetCount: 1,
        alerting: true,
        hasAction: null,
        checkedAt,
        statusSince: checkedAt,
        lastVerdict: 'ok',
        lastVerdictAt: checkedAt,
      })
    }
    const order = { missing: 0, couldnt_check: 1, ok: 2 } as const
    checks.sort((x, y) => order[x.status] - order[y.status])
    return { enabled: true, checks }
  }

  /**
   * The demo estate burns about USD 18 a day of Activate credits. As the API (credits/runout.py):
   * the days since the balance come off the soonest-expiring credit first; an AWS credit covers
   * its whole expiry month; the run-out date is the last day fully covered, days left count from
   * today; a balance the bills have overtaken (by more than USD 1 or 1%) is out of date. A credit kept
   * from before the expiry date was required has none: the date may be earlier, never `ok`.
   */
  async getCredits(tenantId: string): Promise<CreditsRunway> {
    await this.tick()
    this.tenant(tenantId)
    const empty: CreditsRunway = {
      status: 'no_credits', dataThrough: null, appliedMonthUsd: 0, burnUsdDay: 0, burnDays: 0,
      spendBeforeCreditsUsdMonth: 0, balance: null, usedSinceBalanceUsd: null, remainingUsd: null,
      daysLeft: null, depletionDate: null, expiresFirst: false, daily: [], expiringUnusedUsd: 0,
      expiryUnknown: false,
    }
    if (!this.hasData(tenantId)) return empty
    const last = isoDaysAgo(1)
    const daily = Array.from({ length: 30 }, (_, i) => ({ date: isoDaysAgo(30 - i), amount: Math.round((16 + ((i * 7) % 5)) * 100) / 100 }))
    const burn = Math.round((daily.reduce((t, d) => t + d.amount, 0) / 30) * 100) / 100
    const monthStart = `${last.slice(0, 8)}01`
    const applied = Math.round(daily.filter((d) => d.date >= monthStart).reduce((t, d) => t + d.amount, 0) * 100) / 100
    const entries = this.state.creditBalances?.[tenantId] ?? []
    const latest = entries[entries.length - 1]
    // As the API: credits applied day by day, each day at its own rate (demo: one rate).
    const daysOf = (from: string) =>
      this.shownDays(tenantId, daily.filter((d) => d.date >= from).map((d) => [d.date, String(d.amount)] as [string, string]))
    const base = {
      ...empty,
      dataThrough: last,
      appliedMonthUsd: applied,
      burnUsdDay: burn,
      burnDays: 30,
      spendBeforeCreditsUsdMonth: 1720.4,
      daily,
      appliedMonthShown: daysOf(monthStart),
      burnShown: this.shownLatest(burn),
    }
    if (!latest) return { ...base, status: 'no_balance' }
    const cents = (n: number) => Math.round(n * 100) / 100
    const parts = (latest.credits ?? [{ amountUsd: latest.amountUsd ?? 0, expiresOn: latest.expiresOn ?? null }])
      .map((c) => ({ amountUsd: cents(c.amountUsd), expiresOn: c.expiresOn ?? null }))
      .sort((a, b) => (a.expiresOn ?? '9999').localeCompare(b.expiresOn ?? '9999'))
    const total = cents(parts.reduce((t, c) => t + c.amountUsd, 0))
    const used = cents(daily.filter((d) => d.date > latest.asOf).reduce((t, d) => t + d.amount, 0))
    let owed = used
    const left = parts.map((c) => {
      const take = Math.min(c.amountUsd, owed)
      owed -= take
      return { amount: c.amountUsd - take, until: c.expiresOn && endOfMonth(c.expiresOn) }
    })
    const remaining = cents(Math.max(total - used, 0))
    const outdated = owed > Math.max(1, total / 100)
    const from = last > latest.asOf ? last : latest.asOf
    let t = 0
    let unused = 0
    let expiresFirst = false
    for (const c of left.filter((x) => x.amount > 0.005)) {
      const available = c.until ? dayCount(from, c.until) : Infinity
      if (available <= t) {
        unused += c.amount
        continue
      }
      if (t + c.amount / burn > available) {
        unused += c.amount - burn * (available - t)
        t = available
        expiresFirst = true
        continue
      }
      t += c.amount / burn
      expiresFirst = false
    }
    const depletion = remaining <= 0.005 ? last : addDays(from, Math.floor(t))
    const daysLeft = remaining <= 0.005 ? 0 : Math.max(dayCount(isoDaysAgo(0), depletion), 0)
    const unknown = parts.some((c) => !c.expiresOn)
    return {
      ...base,
      expiryUnknown: unknown,
      status: outdated
        ? 'balance_outdated'
        : remaining <= 0.005
          ? 'used_up'
          : daysLeft <= 90
            ? 'ending_soon'
            : unknown
              ? 'expiry_unknown'
              : 'ok',
      balance: {
        amountUsd: total,
        asOf: latest.asOf,
        expiresOn: parts[0]?.expiresOn ?? null,
        note: latest.note ?? null,
        enteredBy: this.state.me?.displayName ?? this.state.me?.email ?? null,
        enteredAt: latest.enteredAt,
        credits: parts,
      },
      usedSinceBalanceUsd: used,
      usedSinceBalanceShown: this.shownDays(tenantId, 
        daily.filter((d) => d.date > latest.asOf).map((d) => [d.date, String(d.amount)] as [string, string]),
      ),
      remainingUsd: remaining,
      remainingShown: this.shownLatest(remaining),
      daysLeft: outdated ? null : daysLeft,
      depletionDate: outdated ? null : depletion,
      expiresFirst: !outdated && remaining > 0.005 && expiresFirst,
      expiringUnusedUsd: outdated ? 0 : cents(unused),
      expiringUnusedShown: this.shownLatest(outdated ? 0 : cents(unused)),
    }
  }

  /** As the API's /costs/credits/cliff: the demo forecasts the spend before credits as a flat run rate. */
  async getCreditsCliff(tenantId: string): Promise<CreditsCliff> {
    const r = await this.getCredits(tenantId)
    const known = (r.status === 'ok' || r.status === 'ending_soon' || r.status === 'used_up') && r.depletionDate && r.dataThrough
    const after = known ? (r.depletionDate! > r.dataThrough! ? r.depletionDate! : r.dataThrough!) : null
    const month = after ? addMonths(`${after.slice(0, 8)}01`, 1) : null
    const ahead = month && r.dataThrough ? monthsBetween(r.dataThrough, month) : 0
    const bill = month ? Math.round((r.spendBeforeCreditsUsdMonth / 30) * monthDays(month) * 100) / 100 : null
    const width = bill === null ? 0 : Math.round(bill * Math.min(0.05 * ahead, 0.5) * 100) / 100
    const cuts =
      r.status === 'ending_soon'
        ? this.recommendations(tenantId)
            .filter((x) => OPEN.includes(x.status) && x.primaryOf === null && x.savingsUsdMonth > 0)
            .sort((a, b) => b.savingsUsdMonth - a.savingsUsdMonth || b.priorityScore - a.priorityScore)
            .slice(0, 5)
            .map((x) => ({
              id: x.id,
              title: x.title,
              savingUsdMonth: x.savingsUsdMonth,
              savingShown: this.shownLatest(x.savingsUsdMonth),
              riskLevel: x.riskLevel,
              effort: x.effort,
            }))
        : null
    const cut = cuts ? Math.round(cuts.reduce((t, x) => t + x.savingUsdMonth, 0) * 100) / 100 : 0
    return {
      status: r.status,
      depletionDate: r.depletionDate,
      daysLeft: r.daysLeft,
      expiresFirst: r.expiresFirst,
      expiryUnknown: r.expiryUnknown,
      month,
      method: bill === null ? null : 'run_rate',
      billUsd: bill,
      billShown: bill === null ? null : this.shownLatest(bill),
      billLowShown: bill === null ? null : this.shownLatest(Math.max(bill - width, 0)),
      billHighShown: bill === null ? null : this.shownLatest(bill + width),
      cuts,
      cutsTotalShown: cuts ? this.shownLatest(cut) : null,
      billAfterCutsShown: cuts?.length && bill !== null ? this.shownLatest(Math.max(bill - cut, 0)) : null,
    }
  }

  async setCreditBalance(tenantId: string, body: CreditBalanceInput): Promise<CreditsRunway> {
    this.tenant(tenantId)
    const today = isoDaysAgo(0)
    // As the API: AWS's "Amount remaining" is as of the last billing cycle, the last day of last month.
    const asOf = body.asOf || addDays(`${today.slice(0, 8)}01`, -1)
    const parts = body.credits ?? (body.amountUsd === undefined ? [] : [{ amountUsd: body.amountUsd, expiresOn: body.expiresOn ?? '' }])
    if ((body.amountUsd === undefined) === (body.credits === undefined)) throw new ApiError(422, 'Give either amountUsd or credits.')
    if (parts.length < 1 || parts.length > 20) throw new ApiError(422, 'Give 1 to 20 credits.')
    if (parts.some((c) => !c.expiresOn)) throw new ApiError(422, 'Give the date each credit expires.')
    if (parts.some((c) => !(c.amountUsd >= 0))) throw new ApiError(422, 'The balance cannot be negative.')
    if (asOf > today) throw new ApiError(422, 'The balance date cannot be in the future.')
    if (parts.some((c) => c.expiresOn && c.expiresOn < asOf)) throw new ApiError(422, 'Credits cannot expire before the balance date.')
    ;((this.state.creditBalances ??= {})[tenantId] ??= []).push({
      ...body,
      asOf,
      note: body.note?.trim() || null,
      enteredAt: new Date().toISOString(),
    })
    this.save()
    return this.getCredits(tenantId)
  }

  /** A future amount as the API shows it: today's rate, rounded once. */
  private shownLatest(usd: number): Shown {
    const currency = this.requireMe().currency
    return demoShow([{ usd: String(Math.round(usd * 100) / 100) }], currency, demoRateText(currency), isoDay(new Date()))[0]!
  }

  async listReports(tenantId: string): Promise<ReportList> {
    await this.tick()
    this.tenant(tenantId)
    const made = this.state.reportsMade?.[tenantId] ?? {}
    const reports = await Promise.all(
      Object.keys(made)
        .sort()
        .reverse()
        .map(async (month) => {
          const r = await this.demoReport(tenantId, month)
          return { month, generatedAt: made[month]!, spendUsd: r.spend.usd, spendLocal: r.spend.local, currency: r.currency }
        }),
    )
    return { reports, latestMonth: this.lastFullMonth() }
  }

  async getReport(tenantId: string, month: string): Promise<{ report: MonthlyReport; stored: boolean }> {
    await this.tick()
    this.tenant(tenantId)
    if (month >= new Date().toISOString().slice(0, 7)) throw new ApiError(422, 'A report covers a month that has ended.')
    if (!this.hasData(tenantId)) throw new ApiError(404, 'No bills for this month')
    return { report: await this.demoReport(tenantId, month), stored: Boolean(this.state.reportsMade?.[tenantId]?.[month]) }
  }

  async sendReport(tenantId: string, month: string): Promise<{ sentTo: number; report: MonthlyReport }> {
    await this.getReport(tenantId, month)
    ;((this.state.reportsMade ??= {})[tenantId] ??= {})[month] = new Date().toISOString()
    this.save()
    const prefs = await this.getNotificationPreferences(tenantId)
    const extra = this.state.reportEmails?.[tenantId] ?? []
    return { sentTo: (prefs.mine.monthlyReport ? 1 : 0) + extra.length, report: await this.demoReport(tenantId, month) }
  }

  async createExport(tenantId: string, request: ExportRequest): Promise<ExportJob> {
    await this.tick()
    this.tenant(tenantId)
    const recent = [...this.exports.values()].filter((e) => e.tenantId === tenantId && Date.now() - e.startedAt < 3_600_000)
    if (recent.length >= 10) throw new ApiError(429, 'You can make 10 exports an hour. Try again later.', [], 'rate_limited')
    const { csv, rows } = await demoCsv(this, tenantId, request)
    const now = Date.now()
    const { kind, ...params } = request
    const compact = (d: string) => d.replaceAll('-', '')
    const range = request.kind === 'costs' ? `${compact(request.start)}-${compact(request.end)}` : compact(new Date(now).toISOString().slice(0, 10))
    // Daily costs stand in for a large export: they "run on the worker" for a moment, with progress.
    const slow = kind === 'costs' && request.granularity === 'day'
    const job: ExportJob = {
      id: randomId(),
      kind,
      params,
      status: 'succeeded',
      progress: 100,
      rowCount: rows,
      fileName: `cloudoptics-${kind}-${range}.csv`,
      sizeBytes: new Blob([csv]).size,
      error: null,
      createdAt: new Date(now).toISOString(),
      startedAt: new Date(now).toISOString(),
      finishedAt: new Date(now).toISOString(),
      expiresAt: new Date(now + 7 * 86_400_000).toISOString(),
      downloadUrl: null,
    }
    const entry = { tenantId, job, csv, startedAt: now, readyAt: slow ? now + this.latencyMs * 8 : now }
    this.exports.set(job.id, entry)
    return this.exportView(entry)
  }

  private exportView(entry: { tenantId: string; job: ExportJob; startedAt: number; readyAt: number }): ExportJob {
    const { job, tenantId, startedAt, readyAt } = entry
    if (Date.now() >= readyAt) return { ...job, downloadUrl: `/v1/tenants/${tenantId}/exports/${job.id}/download` }
    const share = (Date.now() - startedAt) / (readyAt - startedAt)
    return { ...job, status: 'running', progress: 5 + Math.floor(90 * share), rowCount: null, finishedAt: null, sizeBytes: null }
  }

  private exportEntry(tenantId: string, id: string) {
    const entry = this.exports.get(id)
    if (!entry || entry.tenantId !== tenantId) throw new ApiError(404, 'Export not found')
    return entry
  }

  async getExport(tenantId: string, id: string): Promise<ExportJob> {
    await this.tick()
    return this.exportView(this.exportEntry(tenantId, id))
  }

  async listExports(tenantId: string): Promise<{ exports: ExportJob[] }> {
    await this.tick()
    this.tenant(tenantId)
    const mine = [...this.exports.values()].filter((e) => e.tenantId === tenantId).reverse()
    return { exports: mine.map((e) => this.exportView(e)) }
  }

  async downloadExport(tenantId: string, id: string): Promise<Blob> {
    await this.tick()
    const entry = this.exportEntry(tenantId, id)
    if (this.exportView(entry).status !== 'succeeded') throw new ApiError(409, 'This export is not ready')
    return new Blob([entry.csv], { type: 'text/csv;charset=utf-8' })
  }

  async getReportSettings(tenantId: string): Promise<{ emails: string[] }> {
    await this.tick()
    this.tenant(tenantId)
    return { emails: [...(this.state.reportEmails?.[tenantId] ?? [])] }
  }

  async saveReportSettings(tenantId: string, emails: string[]): Promise<{ emails: string[] }> {
    this.tenant(tenantId)
    const clean = [...new Set(emails.map((e) => e.trim().toLowerCase()).filter(Boolean))].sort()
    if (clean.some((e) => !/^[^@\s]+@[^@\s]+\.[^@\s]+$/.test(e))) throw new ApiError(422, 'Enter valid email addresses.')
    ;(this.state.reportEmails ??= {})[tenantId] = clean
    this.save()
    return { emails: clean }
  }

  async getAlertSettings(tenantId: string): Promise<AlertSettingsView> {
    await this.tick()
    this.tenant(tenantId)
    const settings = structuredClone(this.state.alertSettings?.[tenantId] ?? DEFAULT_ALERT_SETTINGS)
    const rate = demoRate(settings.anomalyMinImpactCurrency)
    return {
      settings,
      minImpactUsd: rate ? Math.round((settings.anomalyMinImpact / rate) * 100) / 100 : null,
      defaults: structuredClone(DEFAULT_ALERT_SETTINGS),
    }
  }

  async saveAlertSettings(tenantId: string, settings: AlertSettings): Promise<AlertSettingsView> {
    const allowed = [...new Set(['USD', 'NGN', 'GBP', this.tenant(tenantId).paidInCurrency])]
    if (!allowed.includes(settings.anomalyMinImpactCurrency))
      throw new ApiError(422, `The minimum is in one of ${allowed.join(', ')}.`)
    if (!(settings.anomalyMinImpact >= 1)) throw new ApiError(422, 'The minimum must be at least 1.')
    ;(this.state.alertSettings ??= {})[tenantId] = {
      ...structuredClone(settings),
      anomalyEmails: [...new Set(settings.anomalyEmails.map((e) => e.trim().toLowerCase()).filter(Boolean))].sort(),
    }
    this.save()
    return this.getAlertSettings(tenantId)
  }

  async getRuleSettings(tenantId: string): Promise<RuleSettingsView> {
    await this.tick()
    this.tenant(tenantId)
    return { rules: DEMO_RULES, settings: structuredClone(this.ruleSettings(tenantId)) }
  }

  async saveRuleSettings(tenantId: string, settings: RuleSettings): Promise<RuleSettingsView> {
    this.tenant(tenantId)
    ;(this.state.ruleSettings ??= {})[tenantId] = structuredClone(settings)
    this.save()
    return this.getRuleSettings(tenantId)
  }

  // The demo has no stored audit trail: it lists what this browser's state implies.
  async auditLog(tenantId: string): Promise<AuditPage> {
    await this.tick()
    const tenant = this.tenant(tenantId)
    const me = this.requireMe()
    const actor = { type: 'user' as const, email: me.email, name: me.displayName }
    const entries: Omit<AuditEntry, 'id'>[] = [
      {
        occurredAt: tenant.createdAt,
        actor,
        action: 'tenant.created',
        targetType: 'tenant',
        targetId: tenant.id,
        before: null,
        after: { name: tenant.name, countryCode: tenant.countryCode },
        ip: null,
      },
    ]
    for (const c of this.state.connections[tenantId] ?? []) {
      entries.push({
        occurredAt: c.createdAt,
        actor,
        action: 'connection.created',
        targetType: 'cloud_connection',
        targetId: c.id,
        before: null,
        after: { awsAccountId: c.awsAccountId, accountType: c.accountType },
        ip: null,
      })
      if (c.lastValidatedAt && c.status !== 'pending') {
        entries.push({
          occurredAt: c.lastValidatedAt,
          actor,
          action: 'connection.status_changed',
          targetType: 'cloud_connection',
          targetId: c.id,
          before: { status: 'pending' },
          after: { status: c.status },
          ip: null,
        })
      }
    }
    for (const d of this.state.deletions?.[tenantId] ?? []) {
      if (d.kind === 'connection') {
        entries.push({
          occurredAt: d.completedAt ?? d.requestedAt,
          actor,
          action: 'connection.data_deleted',
          targetType: 'cloud_connection',
          targetId: d.connectionId,
          before: null,
          after: { awsAccountId: d.targetLabel, provider: this.state.deletionProviders?.[d.id] ?? 'aws', ...d.verification },
          ip: null,
        })
        continue
      }
      entries.push({
        occurredAt: d.requestedAt,
        actor,
        action: 'tenant.deletion_scheduled',
        targetType: 'tenant',
        targetId: tenantId,
        before: { status: 'active' },
        after: { status: 'deleting', scheduledFor: d.scheduledFor },
        ip: null,
      })
      if (d.cancelledAt) {
        entries.push({
          occurredAt: d.cancelledAt,
          actor,
          action: 'tenant.deletion_cancelled',
          targetType: 'tenant',
          targetId: tenantId,
          before: { status: 'deleting' },
          after: { status: 'active' },
          ip: null,
        })
      }
    }
    entries.sort((a, b) => b.occurredAt.localeCompare(a.occurredAt))
    return { entries: entries.map((e, i) => ({ ...e, id: entries.length - i })), nextBefore: null, verified: true }
  }

  /** The first connection with data stands in as the payer. */
  private payer(tenantId: string): Connection | undefined {
    return (this.state.connections[tenantId] ?? []).find((c) => c.status === 'healthy' || c.status === 'degraded')
  }

  private advisory(tenantId: string, payer: Connection): SavingsPlanAdvisory {
    // Exposure is about the currency the bills are paid in (CUR AC9).
    const currency = this.tenant(tenantId).paidInCurrency
    const rate = demoRate(currency)
    return demoAdvisory(payer.awsAccountId, payer.id, currency, rate)
  }

  async listCommitments(tenantId: string): Promise<CommitmentList> {
    await this.tick()
    this.tenant(tenantId)
    const payer = this.payer(tenantId)
    return payer ? demoCommitments(payer.awsAccountId, payer.id) : { commitments: [], coverage: [], expiryAlertDays: [60, 30, 15] }
  }

  async savingsPlanAdvisory(tenantId: string): Promise<SavingsPlanAdvisory> {
    await this.tick()
    this.tenant(tenantId)
    const payer = this.payer(tenantId)
    if (!payer) return { advice: [], returnWindowDays: 7, ladderFirstPercent: 25, ladderStepPercent: 10, fxStressPercent: [20, 40] }
    return this.advisory(tenantId, payer)
  }

  async refreshCommitments(tenantId: string): Promise<{ status: string; connections: number }> {
    await this.tick()
    this.tenant(tenantId)
    const payer = this.payer(tenantId)
    return payer ? { status: 'succeeded', connections: 1 } : { status: 'skipped', connections: 0 }
  }

  // The staff support-access tool is internal: the demo has no staff and hides it.
  async listSupportGrants(): Promise<SupportGrant[]> {
    await this.tick()
    return []
  }

  async requestSupportGrant(_body: SupportGrantRequest): Promise<SupportGrant> {
    await this.tick()
    throw new ApiError(403, 'Support access is not available in the demo.')
  }

  async endSupportGrant(_grantId: string): Promise<SupportGrant> {
    await this.tick()
    throw new ApiError(403, 'Support access is not available in the demo.')
  }

  // Plans and billing (ADR-032) are off in the demo, as in a deployment without them: the
  // workspace has no `billing` flag, so Settings shows no billing page, and the API answers 404.
  private async billingOff(): Promise<never> {
    await this.tick()
    throw new ApiError(404, 'Not Found')
  }

  getBilling(_tenantId: string): Promise<Billing> {
    return this.billingOff()
  }

  startCheckout(_tenantId: string): Promise<CheckoutStart> {
    return this.billingOff()
  }

  refreshCheckout(_tenantId: string, _checkoutId: string): Promise<Billing> {
    return this.billingOff()
  }

  previewChange(_tenantId: string): Promise<PlanPreview> {
    return this.billingOff()
  }

  changePlan(_tenantId: string): Promise<Billing> {
    return this.billingOff()
  }

  cancelPlan(_tenantId: string): Promise<Billing> {
    return this.billingOff()
  }

  resumePlan(_tenantId: string): Promise<Billing> {
    return this.billingOff()
  }

  listInvoices(_tenantId: string): Promise<Invoice[]> {
    return this.billingOff()
  }

  private hasData(tenantId: string): boolean {
    return (this.state.connections[tenantId] ?? []).some((c) => c.status === 'healthy' || c.status === 'degraded')
  }

  private connection(tenantId: string, connectionId: string): Connection {
    this.tenant(tenantId)
    const conn = (this.state.connections[tenantId] ?? []).find((c) => c.id === connectionId)
    if (!conn) throw new ApiError(404, 'Connection not found')
    return conn
  }

  private setup(conn: Connection): ConnectionSetup {
    const base = `${import.meta.env.BASE_URL}cfn`
    return {
      connection: structuredClone(conn),
      externalId: this.state.externalIds[conn.id] ?? '',
      // The demo has no S3-hosted template. The single access stack gets a one-click link like
      // staging (it opens the template, read-only); the older per-stack links stay off.
      quickCreateUrl: null,
      templateUrl: `${base}/billing-role.yaml`,
      templateDownloadUrl: `${base}/billing-role.yaml`,
      resourceTemplateUrl: `${base}/resource-role.yaml`,
      resourceTemplateDownloadUrl: `${base}/resource-role.yaml`,
      resourceQuickCreateUrl: null,
      resourceStacksetQuickCreateUrl: null,
      resourceStacksetDownloadUrl: `${base}/resource-stackset.yaml`,
      stackRegion: 'us-east-1',
      principalArn: 'arn:aws:iam::000000000000:role/CloudopticsBroker',
      accessQuickCreateUrl: `${base}/cloudoptics-access.yaml`,
      accessTemplateUrl: `${base}/cloudoptics-access.yaml`,
      accessTemplateDownloadUrl: `${base}/cloudoptics-access.yaml`,
      callbackUrl: 'https://cloudoptics.example/api/v1/cfn/callback',
      connectionRef: `c:${conn.id}`,
      latestStackVersion: '2.3.0',
      // As the API with the split cost data offer on (the demo shows the opt-in) and 2.3.0
      // published: a 2.1.0 stack is offered the update as optional (it adds the split data); a
      // 2.2.0 stack is offered nothing, because 2.3.0 only adds the map's scaling reads, offered
      // when deployment advice is on.
      updateAvailable: conn.stackName !== 'cloudoptics-access' || conn.stackVersion !== '2.2.0',
      updateOptional: conn.stackName === 'cloudoptics-access' && conn.stackVersion === '2.1.0',
      updateNote:
        conn.stackName === 'cloudoptics-access' && conn.stackVersion === '2.1.0'
          ? 'This update is optional. It lets you add AWS split cost data (containers and NAT gateway traffic) to your bill export.'
          : null,
      updateAddsSplit: conn.stackName === 'cloudoptics-access' && conn.stackVersion === '2.1.0',
      stackConsoleUrl:
        'https://us-east-1.console.aws.amazon.com/cloudformation/home?region=us-east-1#/stacks/stackinfo?stackId=' +
        (conn.stackName ?? 'cloudoptics-billing-access'),
      stackUpdateUrl:
        'https://us-east-1.console.aws.amazon.com/cloudformation/home?region=us-east-1#/stacks/update/template?stackId=cloudoptics-access&templateURL=' +
        encodeURIComponent(`${base}/cloudoptics-access.yaml`),
    }
  }
}

/** A demo request as the API returns it: no token. */
function publicInvite(i: DemoInvite): ConnectInvite {
  const copy: Partial<DemoInvite> = structuredClone(i)
  delete copy.token
  delete copy.intentId
  return copy as ConnectInvite
}
