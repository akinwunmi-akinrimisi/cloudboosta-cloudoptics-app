import { readAttribution } from '../lib/attribution'
import type { RateBasis, RateView, ViewCurrency } from '../lib/currency'
import type { ShowItem } from '../lib/shownStore'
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
import {
  deployPath,
  type Acceptance,
  type BreakEvenView,
  type BuildRequest,
  type CloudWatchOptIn,
  type Decided,
  type DriftView,
  type MovesView,
  type OptionDetail,
  type OptionsView,
  type ProfileView,
  type ReportView,
  type ReviewDecision,
  type ReviewDetail,
  type ReviewStatus,
  type ReviewSummary,
  type StaffBuildRequest,
} from './deploy'
import { partnerPath, type PartnerAnswer, type PartnerDetail, type PartnerList, type PartnerRow } from './partners'
import { ratePath, type StaffRates } from './rates'
import type {
  AccountList,
  AlertSettings,
  Billing,
  BillingCurrency,
  BillingInterval,
  CheckoutStart,
  Invoice,
  PaidPlan,
  PlanPreview,
  AlertSettingsView,
  Anomaly,
  AnomalyDetail,
  AnomalyStatus,
  CommitmentList,
  SavingsPlanAdvisory,
  CreditBalanceInput,
  CreditsCliff,
  CreditsRunway,
  Guardrails,
  DataMap,
  RegionPlanner,
  DigestPreview,
  ReviewLinkPage,
  ReviewMark,
  WeeklyReview,
  ExportJob,
  ExportRequest,
  MonthlyReport,
  ReportList,
  NotificationChoices,
  NotificationPreferences,
  Api,
  AuditPage,
  AuthConfig,
  AuthProvider,
  AzureConnection,
  AzureConnectionCreate,
  AzureConnectionSetup,
  AzureSignInApplied,
  AzureSignInConfig,
  AzureSignInPick,
  AzureSignInPlan,
  AzureSignInScopes,
  AzureStepResult,
  SignInOptions,
  Connection,
  ConnectionCreate,
  ConnectionIntent,
  ConnectionSetup,
  ConnectInvite,
  ConnectInviteView,
  InviteSessionApi,
  Provider,
  GcpConnectionCreate,
  GcpSetup,
  IntentSetup,
  CostBreakdown,
  CostChanges,
  CostDimension,
  CostForecast,
  CostMonths,
  CostSummary,
  CurrentRate,
  ShowResult,
  DailyCosts,
  DataDeletion,
  DigitalOceanOAuthConfig,
  JiraMethod,
  Me,
  OfficialAverage,
  RatesPaid,
  InventorySummary,
  Invite,
  Budget,
  BudgetInput,
  Member,
  Recommendation,
  RecommendationChange,
  RecommendationEvent,
  RecommendationQuery,
  RecommendationSummary,
  RuleSettings,
  RuleSettingsView,
  TenantChange,
  UsageSeries,
  ReloadStatus,
  ResourceScan,
  Role,
  SupportGrant,
  SupportGrantRequest,
  Tenant,
  TenantDeletion,
} from './types'
import { ApiError, MFA_REQUIRED_MESSAGE, rateLimitedMessage, untitled } from './types'

// The only paths Api.jiraCall reaches (4b-JIRA): /v1/tenants/{t}/integrations/jira… and
// /v1/tenants/{t}/recommendations/{r}/jira-issue. No segment starts with "." or holds "%": no
// Jira id needs encoding.
const JIRA_PATH = /^\/v1\/tenants\/[^/.%][^/%]*\/(?:integrations\/jira(?:\/[^/.%][^/%]*)*|recommendations\/[^/.%][^/%]*\/jira-issue)$/

// A path fetch sends unchanged, and a Jira route. fetch parses the path as a URL (WHATWG URL),
// which can change it, so the path must parse back to exactly itself before it is matched;
// anything else is refused before it is sent.
function isJiraPath(path: string): boolean {
  if ([...path].some((c) => c === '\\' || c <= ' ' || c === '\u007f')) return false
  let url: URL
  try {
    // Any http(s) base parses a path the same way (and localhost names no outside service).
    url = new URL(path, 'http://localhost')
  } catch {
    return false
  }
  if (url.pathname + url.search !== path) return false
  return JIRA_PATH.test(url.pathname)
}

const TOKEN_KEY = 'co.token'
// lib/attribution's session key: forgotten once a workspace has been created with it.
const ATTRIBUTION_STORE = 'co.attribution'

// Talks to the Cloudoptics API. Signs in through WorkOS AuthKit when the API says so
// (/v1/auth/config, ADR-006); otherwise uses the development token endpoint.
export class HttpApi implements Api {
  readonly mode = 'http' as const
  private readonly baseUrl: string
  private provider: AuthProvider | null = null

  constructor(baseUrl: string) {
    this.baseUrl = baseUrl.replace(/\/$/, '')
  }

  authConfig(): Promise<AuthConfig> {
    return this.request('GET', '/v1/auth/config', undefined, false)
  }

  /** Use an identity provider session for tokens, sign-in and sign-out. */
  attachProvider(provider: AuthProvider | null): void {
    this.provider = provider
  }

  isSignedIn(): boolean {
    return this.provider ? this.provider.signedIn : read('session', TOKEN_KEY) !== null
  }

  async signIn(email: string, name?: string, options?: SignInOptions): Promise<void> {
    if (this.provider) return this.provider.signIn(options)
    const res = await this.request<{ accessToken: string }>('POST', '/v1/dev/token', { email, name }, false)
    write('session', TOKEN_KEY, res.accessToken)
  }

  signOut(): void {
    write('session', TOKEN_KEY, null)
    this.provider?.signOut()
  }

  me(): Promise<Me> {
    return this.request('GET', '/v1/me')
  }

  updateMe(currency: ViewCurrency): Promise<Me> {
    return this.request('PATCH', '/v1/me', { currency })
  }

  setFxBasis(basis: RateBasis | null): Promise<Me> {
    return this.request('PATCH', '/v1/me', { fxBasis: basis })
  }

  async createTenant(body: { name: string; countryCode: string }): Promise<Tenant> {
    // The campaign the visitor came with goes with their first workspace only (SITE-15). The
    // API ignores it when the browser sends Do Not Track or Global Privacy Control.
    const a = readAttribution()
    const attribution = Object.keys(a).length
      ? { source: a.utm_source, medium: a.utm_medium, campaign: a.utm_campaign, content: a.utm_content, term: a.utm_term, ref: a.ref, landingPath: a.landing }
      : undefined
    const tenant = await this.request<Tenant>('POST', '/v1/tenants', { ...body, attribution })
    write('session', ATTRIBUTION_STORE, null)
    return tenant
  }

  getTenant(tenantId: string): Promise<Tenant> {
    return this.request('GET', `/v1/tenants/${tenantId}`)
  }

  updateTenant(tenantId: string, change: TenantChange): Promise<Tenant> {
    return this.request('PATCH', `/v1/tenants/${tenantId}`, change)
  }

  listMembers(tenantId: string): Promise<Member[]> {
    return this.request('GET', `/v1/tenants/${tenantId}/members`)
  }

  listBudgets(tenantId: string): Promise<Budget[]> {
    return this.request('GET', `/v1/tenants/${tenantId}/budgets`)
  }

  createBudget(tenantId: string, body: BudgetInput): Promise<Budget> {
    return this.request('POST', `/v1/tenants/${tenantId}/budgets`, body)
  }

  updateBudget(tenantId: string, id: string, change: Partial<BudgetInput> & { isActive?: boolean }): Promise<Budget> {
    return this.request('PATCH', `/v1/tenants/${tenantId}/budgets/${id}`, change)
  }

  deleteBudget(tenantId: string, id: string): Promise<void> {
    return this.request('DELETE', `/v1/tenants/${tenantId}/budgets/${id}`)
  }

  listAnomalies(tenantId: string, status?: AnomalyStatus): Promise<Anomaly[]> {
    const query = status ? `?status=${status}` : ''
    return this.request('GET', `/v1/tenants/${tenantId}/anomalies${query}`)
  }

  getAnomaly(tenantId: string, id: string): Promise<AnomalyDetail> {
    return this.request('GET', `/v1/tenants/${tenantId}/anomalies/${id}`)
  }

  updateAnomaly(tenantId: string, id: string, change: { status: AnomalyStatus; note?: string | null }): Promise<AnomalyDetail> {
    return this.request('PATCH', `/v1/tenants/${tenantId}/anomalies/${id}`, change)
  }

  getNotificationPreferences(tenantId: string): Promise<NotificationPreferences> {
    return this.request('GET', `/v1/tenants/${tenantId}/notification-preferences`)
  }

  saveMyNotifications(tenantId: string, change: Partial<NotificationChoices>): Promise<NotificationPreferences> {
    return this.request('PUT', `/v1/tenants/${tenantId}/notification-preferences/me`, change)
  }

  saveNotificationDefaults(tenantId: string, change: Partial<NotificationChoices>): Promise<NotificationPreferences> {
    return this.request('PUT', `/v1/tenants/${tenantId}/notification-preferences/defaults`, change)
  }

  digestPreview(tenantId: string): Promise<DigestPreview> {
    return this.request('GET', `/v1/tenants/${tenantId}/digest/preview`)
  }

  weeklyReview(tenantId: string): Promise<WeeklyReview> {
    return this.request('GET', `/v1/tenants/${tenantId}/review`)
  }

  markReviewAction(tenantId: string, recommendationId: string, action: ReviewMark): Promise<void> {
    return this.request('POST', `/v1/tenants/${tenantId}/review/actions/${recommendationId}`, { action })
  }

  // The link's secret goes in the body, never in a URL, and with no sign-in (RFC 8058 §3.1).
  checkReviewLink(token: string): Promise<ReviewLinkPage> {
    return this.request('POST', '/v1/review-link/check', { token }, false)
  }

  applyReviewLink(token: string): Promise<ReviewLinkPage> {
    return this.request('POST', '/v1/review-link/use', { token }, false)
  }

  listCommitments(tenantId: string): Promise<CommitmentList> {
    return this.request('GET', `/v1/tenants/${tenantId}/commitments`)
  }

  savingsPlanAdvisory(tenantId: string): Promise<SavingsPlanAdvisory> {
    return this.request('GET', `/v1/tenants/${tenantId}/commitments/savings-plans`)
  }

  refreshCommitments(tenantId: string): Promise<{ status: string; connections: number }> {
    return this.request('POST', `/v1/tenants/${tenantId}/commitments/refresh`)
  }

  getCredits(tenantId: string): Promise<CreditsRunway> {
    return this.request('GET', `/v1/tenants/${tenantId}/costs/credits`)
  }

  getGuardrails(tenantId: string): Promise<Guardrails> {
    return this.request('GET', `/v1/tenants/${tenantId}/guardrails`)
  }

  getCreditsCliff(tenantId: string): Promise<CreditsCliff> {
    return this.request('GET', `/v1/tenants/${tenantId}/costs/credits/cliff`)
  }

  getDataMap(tenantId: string): Promise<DataMap> {
    return this.request('GET', `/v1/tenants/${tenantId}/location/data-map`)
  }

  getRegionPlanner(tenantId: string): Promise<RegionPlanner> {
    return this.request('GET', `/v1/tenants/${tenantId}/location/planner`)
  }

  setCreditBalance(tenantId: string, body: CreditBalanceInput): Promise<CreditsRunway> {
    return this.request('PUT', `/v1/tenants/${tenantId}/costs/credits/balance`, body)
  }

  listReports(tenantId: string): Promise<ReportList> {
    return this.request('GET', `/v1/tenants/${tenantId}/reports`)
  }

  getReport(tenantId: string, month: string): Promise<{ report: MonthlyReport; stored: boolean }> {
    return this.request('GET', `/v1/tenants/${tenantId}/reports/${month}`)
  }

  sendReport(tenantId: string, month: string): Promise<{ sentTo: number; heldBack: number; report: MonthlyReport }> {
    return this.request('POST', `/v1/tenants/${tenantId}/reports/${month}/send`)
  }

  createExport(tenantId: string, request: ExportRequest): Promise<ExportJob> {
    return this.request('POST', `/v1/tenants/${tenantId}/exports`, request)
  }

  getExport(tenantId: string, id: string): Promise<ExportJob> {
    return this.request('GET', `/v1/tenants/${tenantId}/exports/${id}`)
  }

  listExports(tenantId: string): Promise<{ exports: ExportJob[] }> {
    return this.request('GET', `/v1/tenants/${tenantId}/exports`)
  }

  async downloadExport(tenantId: string, id: string): Promise<Blob> {
    const res = await this.send('GET', `/v1/tenants/${tenantId}/exports/${id}/download`, undefined, true, 'text/csv')
    return res.blob()
  }

  getReportSettings(tenantId: string): Promise<{ emails: string[] }> {
    return this.request('GET', `/v1/tenants/${tenantId}/reports/settings`)
  }

  saveReportSettings(tenantId: string, emails: string[]): Promise<{ emails: string[] }> {
    return this.request('PUT', `/v1/tenants/${tenantId}/reports/settings`, { emails })
  }

  getAlertSettings(tenantId: string): Promise<AlertSettingsView> {
    return this.request('GET', `/v1/tenants/${tenantId}/alert-settings`)
  }

  saveAlertSettings(tenantId: string, settings: AlertSettings): Promise<AlertSettingsView> {
    return this.request('PUT', `/v1/tenants/${tenantId}/alert-settings`, settings)
  }

  inviteMember(tenantId: string, email: string, role: Role): Promise<Invite> {
    return this.request('POST', `/v1/tenants/${tenantId}/invites`, { email, role })
  }

  listInvites(tenantId: string): Promise<Invite[]> {
    return this.request('GET', `/v1/tenants/${tenantId}/invites`)
  }

  revokeInvite(tenantId: string, inviteId: string): Promise<void> {
    return this.request('DELETE', `/v1/tenants/${tenantId}/invites/${inviteId}`)
  }

  changeRole(tenantId: string, userId: string, role: Role): Promise<void> {
    return this.request('PATCH', `/v1/tenants/${tenantId}/members/${userId}`, { role })
  }

  removeMember(tenantId: string, userId: string): Promise<void> {
    return this.request('DELETE', `/v1/tenants/${tenantId}/members/${userId}`)
  }

  sendConnectInvite(tenantId: string, email: string, provider: Provider): Promise<ConnectInvite> {
    return this.request('POST', `/v1/tenants/${tenantId}/connect-invites`, { email, provider })
  }

  listConnectInvites(tenantId: string): Promise<ConnectInvite[]> {
    return this.request('GET', `/v1/tenants/${tenantId}/connect-invites`)
  }

  revokeConnectInvite(tenantId: string, inviteId: string): Promise<void> {
    return this.request('DELETE', `/v1/tenants/${tenantId}/connect-invites/${inviteId}`)
  }

  openConnectInvite(token: string): Promise<{ sessionToken: string; invite: ConnectInviteView }> {
    return this.request('POST', '/v1/connect-invite/open', { token }, false)
  }

  inviteSession(sessionToken: string): InviteSessionApi {
    const auth = `ConnectInvite ${sessionToken}`
    const base = '/v1/connect-invite/session'
    const call = <T>(method: string, path: string, body?: unknown) => this.request<T>(method, `${base}${path}`, body, auth)
    return {
      view: () => call('GET', ''),
      check: async () => {
        const result = await call<Connection | { status: 'validating' }>('POST', '/check')
        if ('id' in result) return result
        // Queued (staging and production): follow the session until the check is done.
        for (let i = 0; i < 30; i++) {
          await new Promise((r) => setTimeout(r, 2000))
          const view = await call<ConnectInviteView>('GET', '')
          if (view.connection && view.connection.status !== 'validating') return view.connection
        }
        throw new ApiError(504, 'Checking is taking longer than expected. Try again in a minute.')
      },
      createIntent: () => call('POST', '/aws/link'),
      getIntent: (id) => call('GET', `/aws/link/${id}`),
      createGcpConnection: (body) => call('POST', '/gcp', body),
      getGcpSetup: () => call('GET', '/gcp'),
      createAzureConnection: (body) => call('POST', '/azure', body),
      getAzureConnection: () => call('GET', '/azure'),
      connectDigitalOcean: (token) => call('POST', '/digitalocean', { token }),
      digitalOceanOAuth: () => call('GET', '/digitalocean/oauth'),
      startDigitalOceanOAuth: () => call('POST', '/digitalocean/oauth/start'),
      finishDigitalOceanOAuth: (code, state) => call('POST', '/digitalocean/oauth/callback', { code, state }),
    }
  }

  listConnections(tenantId: string): Promise<Connection[]> {
    return this.request('GET', `/v1/tenants/${tenantId}/connections`)
  }

  createConnection(tenantId: string, body: ConnectionCreate): Promise<ConnectionSetup> {
    return this.request('POST', `/v1/tenants/${tenantId}/connections`, body)
  }

  createIntent(tenantId: string, options?: { enableMap: true }): Promise<IntentSetup> {
    // No body unless the map is wanted: the default link is the one it always was.
    return this.request(
      'POST',
      `/v1/tenants/${tenantId}/connections/intents`,
      options?.enableMap ? { enableMap: true } : undefined,
    )
  }

  mapCoverage(tenantId: string): Promise<MapCoverage[]> {
    return this.request('GET', `/v1/tenants/${tenantId}/map/coverage`)
  }

  enableMap(tenantId: string, connectionId: string): Promise<MapUpdate> {
    return this.request('POST', `/v1/tenants/${tenantId}/connections/${connectionId}/map/enable`)
  }

  refreshMap(tenantId: string): Promise<MapRefresh> {
    return this.request('POST', `/v1/tenants/${tenantId}/map/refresh`)
  }

  listApplications(tenantId: string, options?: { rejected?: boolean }): Promise<ConnectionGroups[]> {
    const query = options?.rejected ? '?include=rejected' : ''
    return this.request('GET', `/v1/tenants/${tenantId}/map/applications${query}`)
  }

  getApplication(tenantId: string, groupId: string): Promise<GroupDetail> {
    return this.request('GET', `/v1/tenants/${tenantId}/map/applications/${groupId}`)
  }

  editApplication(tenantId: string, groupId: string, body: GroupEdit): Promise<GroupDetail> {
    return this.request('PATCH', `/v1/tenants/${tenantId}/map/applications/${groupId}`, body)
  }

  decideApplication(tenantId: string, groupId: string, action: GroupAction, version: number): Promise<GroupDetail> {
    return this.request('POST', `/v1/tenants/${tenantId}/map/applications/${groupId}/${action}`, { version })
  }

  mergeApplications(
    tenantId: string,
    groupId: string,
    version: number,
    others: { id: string; version: number }[],
  ): Promise<GroupDetail> {
    return this.request('POST', `/v1/tenants/${tenantId}/map/applications/${groupId}/merge`, { version, others })
  }

  createApplication(tenantId: string, body: GroupCreate): Promise<GroupDetail> {
    return this.request('POST', `/v1/tenants/${tenantId}/map/applications`, body)
  }

  saveAnswers(tenantId: string, groupId: string, body: AnswersInput): Promise<GroupAnswers> {
    return this.request('PUT', `/v1/tenants/${tenantId}/map/applications/${groupId}/answers`, body)
  }

  // --- Deployment advice (cost map S5b; every call answers 404 for a workspace without it) ---

  getProfile(tenantId: string, groupId: string): Promise<ProfileView> {
    return this.request('GET', deployPath.profile(tenantId, groupId))
  }

  getCloudWatch(tenantId: string, connectionId: string): Promise<CloudWatchOptIn> {
    return this.request('GET', deployPath.cloudwatch(tenantId, connectionId))
  }

  acceptCloudWatch(tenantId: string, connectionId: string): Promise<CloudWatchOptIn> {
    return this.request('POST', deployPath.cloudwatchAccept(tenantId, connectionId))
  }

  raiseCloudWatchLimit(tenantId: string, connectionId: string, capMetrics: number): Promise<CloudWatchOptIn> {
    return this.request('PUT', deployPath.cloudwatchLimit(tenantId, connectionId), { capMetrics })
  }

  getMoves(tenantId: string, groupId: string): Promise<MovesView> {
    return this.request('GET', deployPath.moves(tenantId, groupId))
  }

  markDone(tenantId: string, groupId: string, moveId: string, workloadId: string, done: boolean): Promise<void> {
    return this.request('POST', deployPath.done(tenantId, groupId, moveId), { workloadId, done })
  }

  getOptions(tenantId: string, groupId: string): Promise<OptionsView> {
    return this.request('GET', deployPath.options(tenantId, groupId))
  }

  getOptionDetail(tenantId: string, groupId: string, workloadId: string, optionId: string, variant: string | null): Promise<OptionDetail> {
    return this.request('GET', deployPath.optionDetail(tenantId, groupId, workloadId, optionId, variant))
  }

  getBreakEven(tenantId: string, groupId: string, workloadId: string, optionId: string, variant?: string | null): Promise<BreakEvenView> {
    return this.request('GET', deployPath.breakEven(tenantId, groupId, workloadId, optionId, variant))
  }

  getDeployReport(tenantId: string, groupId: string): Promise<ReportView> {
    return this.request('GET', deployPath.report(tenantId, groupId))
  }

  runDeployReport(tenantId: string, groupId: string): Promise<void> {
    return this.request('POST', deployPath.reportRun(tenantId, groupId))
  }

  requestBuild(tenantId: string, groupId: string, workloadId: string, itemId: string): Promise<BuildRequest> {
    return this.request('POST', deployPath.buildRequests(tenantId, groupId), { workloadId, itemId })
  }

  listBuildRequests(tenantId: string, groupId: string): Promise<BuildRequest[]> {
    return this.request('GET', deployPath.buildRequests(tenantId, groupId))
  }

  getDrift(tenantId: string, groupId: string): Promise<DriftView> {
    return this.request('GET', deployPath.drift(tenantId, groupId))
  }

  // Staff screens for deployment advice (platform admins with MFA; audited in each tenant's log).

  listDeployReviews(status: ReviewStatus): Promise<ReviewSummary[]> {
    return this.request('GET', deployPath.reviews(status))
  }

  getDeployReview(reviewId: string): Promise<ReviewDetail> {
    return this.request('GET', deployPath.review(reviewId))
  }

  decideDeployReview(reviewId: string, body: ReviewDecision): Promise<Decided> {
    return this.request('POST', deployPath.review(reviewId), body)
  }

  listStaffBuildRequests(): Promise<StaffBuildRequest[]> {
    return this.request('GET', deployPath.staffBuildRequests())
  }

  getStaffBuildRequest(requestId: string): Promise<StaffBuildRequest> {
    return this.request('GET', deployPath.staffBuildRequest(requestId))
  }

  setBuildRequestStatus(requestId: string, status: 'contacted' | 'closed'): Promise<void> {
    return this.request('PATCH', deployPath.staffBuildRequest(requestId), { status })
  }

  getAcceptance(): Promise<Acceptance> {
    return this.request('GET', deployPath.acceptance())
  }

  // The rate desk (ADR-010): staff with MFA. Each currency's latest manual rate and its age.
  listStaffRates(): Promise<StaffRates> {
    return this.request('GET', ratePath.staff())
  }

  // The design-partner programme (stage 3c, ADR-034): staff with MFA; audited in each workspace.

  listPartners(): Promise<PartnerList> {
    return this.request('GET', partnerPath.list())
  }

  addPartner(workspaceId: string): Promise<PartnerRow> {
    return this.request('POST', partnerPath.list(), { workspaceId })
  }

  getPartner(workspaceId: string): Promise<PartnerDetail> {
    return this.request('GET', partnerPath.one(workspaceId))
  }

  removePartner(workspaceId: string): Promise<void> {
    return this.request('DELETE', partnerPath.one(workspaceId))
  }

  saveAnswer(workspaceId: string, question: number, answer: string): Promise<PartnerAnswer> {
    return this.request('PUT', partnerPath.answer(workspaceId, question), { answer })
  }

  clearAnswer(workspaceId: string, question: number): Promise<void> {
    return this.request('DELETE', partnerPath.answer(workspaceId, question))
  }

  listMapCosts(tenantId: string): Promise<MapCosts[]> {
    return this.request('GET', `/v1/tenants/${tenantId}/map/costs`)
  }

  getApplicationCosts(tenantId: string, groupId: string): Promise<ApplicationCosts> {
    return this.request('GET', `/v1/tenants/${tenantId}/map/applications/${groupId}/costs`)
  }

  getApplicationDiagram(tenantId: string, groupId: string): Promise<Diagram> {
    return this.request('GET', `/v1/tenants/${tenantId}/map/applications/${groupId}/diagram`)
  }

  putSplit(tenantId: string, connectionId: string, nodeId: string, body: SplitInput): Promise<SplitSaved> {
    // Node ids can hold slashes and colons (an ALB's ARN): one encoded path segment.
    return this.request('PUT', `/v1/tenants/${tenantId}/map/splits/${connectionId}/${encodeURIComponent(nodeId)}`, body)
  }

  getSplitData(tenantId: string): Promise<SplitData[]> {
    return this.request('GET', `/v1/tenants/${tenantId}/map/split-data`)
  }

  checkSplitData(tenantId: string, connectionId: string): Promise<SplitData> {
    return this.request('POST', `/v1/tenants/${tenantId}/map/split-data/${connectionId}/check`)
  }

  mapSettings(tenantId: string): Promise<MapSettings> {
    return this.request('GET', `/v1/tenants/${tenantId}/map/settings`)
  }

  saveMapSettings(tenantId: string, body: MapSettings): Promise<MapSettingsSaved> {
    return this.request('PUT', `/v1/tenants/${tenantId}/map/settings`, body)
  }

  getIntent(tenantId: string, intentId: string): Promise<ConnectionIntent> {
    return this.request('GET', `/v1/tenants/${tenantId}/connections/intents/${intentId}`)
  }

  createAzureConnection(tenantId: string, body: AzureConnectionCreate): Promise<AzureConnectionSetup> {
    return this.request('POST', `/v1/tenants/${tenantId}/providers/azure/connections`, body)
  }

  getAzureConnection(tenantId: string, connectionId: string): Promise<AzureConnectionSetup> {
    return this.request('GET', `/v1/tenants/${tenantId}/providers/azure/connections/${connectionId}`)
  }

  reconnectAzureConnection(tenantId: string, connectionId: string): Promise<AzureConnectionSetup> {
    return this.request('POST', `/v1/tenants/${tenantId}/providers/azure/connections/${connectionId}/reconnect`)
  }

  validateAzureConnection(tenantId: string, connectionId: string): Promise<AzureConnection> {
    return this.request('POST', `/v1/tenants/${tenantId}/providers/azure/connections/${connectionId}/validate`)
  }
  azureSignIn(tenantId: string): Promise<AzureSignInConfig> {
    return this.request('GET', `/v1/tenants/${tenantId}/providers/azure/signin`)
  }

  startAzureSignIn(tenantId: string): Promise<{ authorizeUrl: string }> {
    return this.request('POST', `/v1/tenants/${tenantId}/providers/azure/signin/start`)
  }

  finishAzureSignIn(tenantId: string, code: string, state: string): Promise<AzureSignInScopes> {
    return this.request('POST', `/v1/tenants/${tenantId}/providers/azure/signin/callback`, { code, state })
  }

  planAzureSignIn(tenantId: string, session: string, pick: AzureSignInPick): Promise<AzureSignInPlan> {
    return this.request('POST', `/v1/tenants/${tenantId}/providers/azure/signin/plan`, { session, ...pick })
  }

  applyAzureSignIn(tenantId: string, session: string): Promise<AzureSignInApplied> {
    return this.request('POST', `/v1/tenants/${tenantId}/providers/azure/signin/apply`, { session })
  }

  azureSignInProgress(tenantId: string, session: string): Promise<{ steps: AzureStepResult[] }> {
    return this.request('POST', `/v1/tenants/${tenantId}/providers/azure/signin/progress`, { session })
  }


  getSetup(tenantId: string, connectionId: string): Promise<ConnectionSetup> {
    return this.request('GET', `/v1/tenants/${tenantId}/connections/${connectionId}/setup`)
  }

  createGcpConnection(tenantId: string, body: GcpConnectionCreate): Promise<GcpSetup> {
    return this.request('POST', `/v1/tenants/${tenantId}/connections/gcp`, body)
  }

  getGcpSetup(tenantId: string, connectionId: string): Promise<GcpSetup> {
    return this.request('GET', `/v1/tenants/${tenantId}/connections/gcp/${connectionId}`)
  }

  costSummary(tenantId: string, month?: string | null): Promise<CostSummary> {
    return this.request('GET', `/v1/tenants/${tenantId}/costs/summary${month ? `?month=${month}` : ''}`)
  }

  costDaily(tenantId: string, days = 30, month?: string | null): Promise<DailyCosts> {
    return this.request('GET', `/v1/tenants/${tenantId}/costs/daily?days=${days}${month ? `&month=${month}` : ''}`)
  }

  costBreakdown(tenantId: string, dimension: CostDimension, limit = 8, month?: string | null): Promise<CostBreakdown> {
    return this.request(
      'GET',
      `/v1/tenants/${tenantId}/costs/breakdown?dimension=${dimension}&limit=${limit}${month ? `&month=${month}` : ''}`,
    )
  }

  costMonths(tenantId: string): Promise<CostMonths> {
    return this.request('GET', `/v1/tenants/${tenantId}/costs/months`)
  }

  reloadBills(tenantId: string, connectionId: string, period: string | null): Promise<ReloadStatus> {
    return this.request('POST', `/v1/tenants/${tenantId}/connections/${connectionId}/reload`, { period })
  }

  reloadStatus(tenantId: string, connectionId: string): Promise<ReloadStatus> {
    return this.request('GET', `/v1/tenants/${tenantId}/connections/${connectionId}/reload`)
  }

  costForecast(tenantId: string): Promise<CostForecast> {
    return this.request('GET', `/v1/tenants/${tenantId}/costs/forecast`)
  }

  costChanges(tenantId: string, month?: string | null): Promise<CostChanges> {
    return this.request('GET', `/v1/tenants/${tenantId}/costs/changes${month ? `?month=${month}` : ''}`)
  }

  listRecommendations(tenantId: string, query: RecommendationQuery = {}): Promise<Recommendation[]> {
    const params = new URLSearchParams({ status: query.status ?? 'open' })
    if (query.alternatives) params.set('alternatives', 'true')
    return this.request('GET', `/v1/tenants/${tenantId}/recommendations?${params.toString()}`)
  }

  recommendationSummary(tenantId: string): Promise<RecommendationSummary> {
    return this.request('GET', `/v1/tenants/${tenantId}/recommendations/summary`)
  }

  getRecommendation(tenantId: string, id: string): Promise<Recommendation> {
    return this.request('GET', `/v1/tenants/${tenantId}/recommendations/${id}`)
  }

  updateRecommendation(tenantId: string, id: string, change: RecommendationChange): Promise<Recommendation> {
    return this.request('PATCH', `/v1/tenants/${tenantId}/recommendations/${id}`, change)
  }

  updateRecommendations(tenantId: string, ids: string[], change: RecommendationChange): Promise<{ updated: number }> {
    return this.request('POST', `/v1/tenants/${tenantId}/recommendations/bulk`, { ids, ...change })
  }

  recommendationEvents(tenantId: string, id: string): Promise<RecommendationEvent[]> {
    return this.request('GET', `/v1/tenants/${tenantId}/recommendations/${id}/events`)
  }

  recommendationUsage(tenantId: string, id: string): Promise<UsageSeries[]> {
    return this.request('GET', `/v1/tenants/${tenantId}/recommendations/${id}/usage`)
  }

  addComment(tenantId: string, id: string, body: string): Promise<RecommendationEvent[]> {
    return this.request('POST', `/v1/tenants/${tenantId}/recommendations/${id}/comments`, { body })
  }

  getRuleSettings(tenantId: string): Promise<RuleSettingsView> {
    return this.request('GET', `/v1/tenants/${tenantId}/rule-settings`)
  }

  saveRuleSettings(tenantId: string, settings: RuleSettings): Promise<RuleSettingsView> {
    return this.request('PUT', `/v1/tenants/${tenantId}/rule-settings`, settings)
  }

  auditLog(tenantId: string, before?: number): Promise<AuditPage> {
    const query = before === undefined ? '' : `?before=${before}`
    return this.request('GET', `/v1/tenants/${tenantId}/audit-log${query}`)
  }

  listAccounts(tenantId: string): Promise<AccountList> {
    return this.request('GET', `/v1/tenants/${tenantId}/accounts`)
  }

  fxCurrent(tenantId: string): Promise<CurrentRate> {
    return this.request('GET', `/v1/tenants/${tenantId}/fx/current`)
  }

  showMoney(tenantId: string, items: ShowItem[]): Promise<ShowResult> {
    return this.request('POST', `/v1/tenants/${tenantId}/fx/show`, { amounts: items })
  }

  fxView(tenantId: string, range: { from?: string; to?: string } = {}): Promise<RateView> {
    const q = new URLSearchParams()
    if (range.from) q.set('from', range.from)
    if (range.to) q.set('to', range.to)
    const qs = q.toString()
    return this.request('GET', `/v1/tenants/${tenantId}/fx/view${qs ? `?${qs}` : ''}`)
  }

  ratesPaid(tenantId: string): Promise<RatesPaid> {
    return this.request('GET', `/v1/tenants/${tenantId}/fx/paid`)
  }

  setRatePaid(tenantId: string, month: string, rate: string, confirm = false): Promise<RatesPaid> {
    return this.request('PUT', `/v1/tenants/${tenantId}/fx/paid/${encodeURIComponent(month)}`, { rate, confirm })
  }

  officialRate(tenantId: string, month: string): Promise<OfficialAverage> {
    return this.request('GET', `/v1/tenants/${tenantId}/fx/official/${encodeURIComponent(month)}`)
  }

  deleteRatePaid(tenantId: string, month: string): Promise<void> {
    return this.request('DELETE', `/v1/tenants/${tenantId}/fx/paid/${encodeURIComponent(month)}`)
  }

  connectDigitalOcean(tenantId: string, token: string): Promise<Connection> {
    return this.request('POST', `/v1/tenants/${tenantId}/connections/digitalocean`, { token })
  }

  replaceDigitalOceanToken(tenantId: string, connectionId: string, token: string): Promise<Connection> {
    return this.request('PUT', `/v1/tenants/${tenantId}/connections/${connectionId}/token`, { token })
  }

  digitalOceanOAuth(tenantId: string): Promise<DigitalOceanOAuthConfig> {
    return this.request('GET', `/v1/tenants/${tenantId}/connections/digitalocean/oauth`)
  }

  startDigitalOceanOAuth(tenantId: string): Promise<{ authorizeUrl: string }> {
    return this.request('POST', `/v1/tenants/${tenantId}/connections/digitalocean/oauth/start`)
  }

  finishDigitalOceanOAuth(tenantId: string, code: string, state: string): Promise<Connection> {
    return this.request('POST', `/v1/tenants/${tenantId}/connections/digitalocean/oauth/callback`, { code, state })
  }

  disconnectConnection(tenantId: string, connectionId: string): Promise<void> {
    return this.request('DELETE', `/v1/tenants/${tenantId}/connections/${connectionId}`)
  }

  jiraCall<T>(method: JiraMethod, path: string, body?: unknown): Promise<T> {
    if (!isJiraPath(path)) return Promise.reject(new Error('Not a Jira route.'))
    return this.request(method, path, body)
  }

  deleteConnectionData(tenantId: string, connectionId: string, confirm: string): Promise<DataDeletion> {
    return this.request('POST', `/v1/tenants/${tenantId}/connections/${connectionId}/delete-data`, { confirm })
  }

  listDeletions(tenantId: string): Promise<DataDeletion[]> {
    return this.request('GET', `/v1/tenants/${tenantId}/deletions`)
  }

  getTenantDeletion(tenantId: string): Promise<TenantDeletion> {
    return this.request('GET', `/v1/tenants/${tenantId}/deletion`)
  }

  scheduleTenantDeletion(tenantId: string, confirmName: string): Promise<TenantDeletion> {
    return this.request('POST', `/v1/tenants/${tenantId}/deletion`, { confirmName })
  }

  cancelTenantDeletion(tenantId: string): Promise<void> {
    return this.request('DELETE', `/v1/tenants/${tenantId}/deletion`)
  }

  listSupportGrants(): Promise<SupportGrant[]> {
    return this.request('GET', '/v1/admin/support-access')
  }

  requestSupportGrant(body: SupportGrantRequest): Promise<SupportGrant> {
    return this.request('POST', '/v1/admin/support-access', body)
  }

  endSupportGrant(grantId: string): Promise<SupportGrant> {
    return this.request('POST', `/v1/admin/support-access/${grantId}/end`)
  }

  getBilling(tenantId: string, currency?: BillingCurrency): Promise<Billing> {
    return this.request('GET', `/v1/tenants/${tenantId}/billing${currency ? `?currency=${currency}` : ''}`)
  }

  startCheckout(tenantId: string, choice: { plan: PaidPlan; currency: BillingCurrency; interval: BillingInterval }): Promise<CheckoutStart> {
    return this.request('POST', `/v1/tenants/${tenantId}/billing/checkout`, choice)
  }

  refreshCheckout(tenantId: string, checkoutId: string): Promise<Billing> {
    return this.request('POST', `/v1/tenants/${tenantId}/billing/checkout/${encodeURIComponent(checkoutId)}/refresh`)
  }

  previewChange(tenantId: string, plan: PaidPlan): Promise<PlanPreview> {
    return this.request('POST', `/v1/tenants/${tenantId}/billing/change/preview`, { plan })
  }

  changePlan(tenantId: string, plan: PaidPlan, prorationDate?: number | null): Promise<Billing> {
    return this.request('POST', `/v1/tenants/${tenantId}/billing/change`, prorationDate == null ? { plan } : { plan, prorationDate })
  }

  cancelPlan(tenantId: string): Promise<Billing> {
    return this.request('POST', `/v1/tenants/${tenantId}/billing/cancel`)
  }

  resumePlan(tenantId: string): Promise<Billing> {
    return this.request('POST', `/v1/tenants/${tenantId}/billing/resume`)
  }

  listInvoices(tenantId: string): Promise<Invoice[]> {
    return this.request('GET', `/v1/tenants/${tenantId}/billing/invoices`)
  }

  scanResources(tenantId: string, connectionId: string): Promise<ResourceScan> {
    return this.request('POST', `/v1/tenants/${tenantId}/connections/${connectionId}/scan`)
  }

  resourceSummary(tenantId: string): Promise<InventorySummary> {
    return this.request('GET', `/v1/tenants/${tenantId}/resources/summary`)
  }

  async validateConnection(tenantId: string, connectionId: string): Promise<Connection> {
    const path = `/v1/tenants/${tenantId}/connections/${connectionId}`
    const result = await this.request<Connection | { status: 'validating' }>('POST', `${path}/validate`)
    if ('id' in result) return result
    // Queued: poll until the worker finishes (staging/production).
    for (let i = 0; i < 30; i++) {
      await new Promise((r) => setTimeout(r, 2000))
      const conn = await this.request<Connection>('GET', path)
      if (conn.status !== 'validating') return conn
    }
    throw new ApiError(504, 'Validation is taking longer than expected. Check back in a minute.')
  }

  /** `auth`: the signed-in session (true), none (false), or this Authorization header. */
  private async request<T>(method: string, path: string, body?: unknown, auth: boolean | string = true): Promise<T> {
    const res = await this.send(method, path, body, auth)
    return (res.status === 204 ? undefined : await res.json()) as T
  }

  /** Sends a request with the session token; throws `ApiError` unless it succeeds. */
  private async send(
    method: string,
    path: string,
    body?: unknown,
    auth: boolean | string = true,
    accept = 'application/json',
  ): Promise<Response> {
    const headers: Record<string, string> = { accept }
    if (body !== undefined) headers['content-type'] = 'application/json'
    if (typeof auth === 'string') {
      headers.authorization = auth
    } else {
      const token = auth ? (this.provider ? await this.provider.getToken() : read('session', TOKEN_KEY)) : null
      if (token) headers.authorization = `Bearer ${token}`
    }
    let res: Response
    try {
      // The default cache mode lets the browser revalidate GETs with the API's ETags: a 304
      // reaches this code as a 200 with the cached body, so callers always get data.
      res = await fetch(`${this.baseUrl}${path}`, {
        method,
        headers,
        body: body === undefined ? undefined : JSON.stringify(body),
      })
    } catch {
      throw new ApiError(0, 'Cannot reach the Cloudoptics API. Check your connection and try again.')
    }
    if (!res.ok) {
      const problem = (await res.json().catch(() => ({}))) as {
        title?: string
        /** The S5b-off 404 is only `{"detail": "Not available for this workspace."}` (deploy_routes). */
        detail?: unknown
        code?: string
        errors?: { field: string; message: string }[]
      }
      // mfa_required: the session is valid but too weak for this workspace; keep it so the
      // app can explain what to do instead of bouncing to the sign-in page.
      if (res.status === 401 && problem.code === 'mfa_required') {
        throw new ApiError(401, MFA_REQUIRED_MESSAGE, [], problem.code)
      }
      if (res.status === 429) {
        const retryAfter = parseRetryAfter(res.headers.get('retry-after'))
        throw new ApiError(429, rateLimitedMessage(retryAfter), [], problem.code ?? 'rate_limited', retryAfter)
      }
      if (res.status === 401 && !this.provider && auth === true) this.signOut()
      const said = problem.title ?? (typeof problem.detail === 'string' ? problem.detail : undefined)
      // 503 busy (ADR-029 §4): the API says when to try again, as on a 429.
      const retryAfter = res.status === 503 ? parseRetryAfter(res.headers.get('retry-after')) : undefined
      throw new ApiError(res.status, said ?? untitled(res.status), problem.errors, problem.code, retryAfter)
    }
    return res
  }
}

/** ``Retry-After`` in seconds: a number of seconds or an HTTP date. */
export function parseRetryAfter(value: string | null, now = Date.now()): number | undefined {
  if (!value) return undefined
  const seconds = Number(value)
  if (Number.isFinite(seconds)) return Math.max(0, Math.ceil(seconds))
  const at = Date.parse(value)
  return Number.isNaN(at) ? undefined : Math.max(0, Math.ceil((at - now) / 1000))
}
