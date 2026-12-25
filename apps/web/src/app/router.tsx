import type { QueryClient } from '@tanstack/react-query'
import {
  createHashHistory,
  createRootRouteWithContext,
  createRoute,
  createRouter,
  lazyRouteComponent,
  Outlet,
  redirect,
  type RouterHistory,
} from '@tanstack/react-router'

import type { Api, Me } from '../api/types'
import { parseSignInSearch } from '../lib/attribution'
import { SignIn } from '../pages/SignIn'
import { isSection, type SettingsSection } from '../pages/SettingsNav'
import { Connections, Overview } from '../pages/Workspace'
import { AppShell } from './AppShell'
import { invitedSignIn } from './inviteSignIn'
import { routerBasepath } from './paths'

// Route-level code splitting (FR-UI-10 / NFR-PERF-03): sign-in, Overview and Connections are
// in the first download; every other page is its own chunk, fetched when its route loads (or
// on hover/focus of a link to it, defaultPreload 'intent').
const Onboarding = lazyRouteComponent(() => import('../pages/Onboarding'), 'Onboarding')
const ConnectInvitePage = lazyRouteComponent(() => import('../pages/ConnectInvite'), 'ConnectInvitePage')
const Costs = lazyRouteComponent(() => import('../pages/Costs'), 'Costs')
const Recommendations = lazyRouteComponent(() => import('../pages/Recommendations'), 'Recommendations')
const RecommendationDetail = lazyRouteComponent(() => import('../pages/Recommendations'), 'RecommendationDetail')
const Reports = lazyRouteComponent(() => import('../pages/Reports'), 'Reports')
const Settings = lazyRouteComponent(() => import('../pages/Settings'), 'Settings')
const Staff = lazyRouteComponent(() => import('../pages/Staff'), 'Staff')
const StaffReviews = lazyRouteComponent(() => import('../pages/staff/DeployReview'), 'DeployReviews')
const StaffReview = lazyRouteComponent(() => import('../pages/staff/DeployReview'), 'DeployReviewDetail')
const StaffBuildRequests = lazyRouteComponent(() => import('../pages/staff/BuildRequests'), 'BuildRequests')
const StaffAcceptance = lazyRouteComponent(() => import('../pages/staff/Acceptance'), 'Acceptance')
const StaffPartners = lazyRouteComponent(() => import('../pages/staff/Partners'), 'Partners')
const StaffPartner = lazyRouteComponent(() => import('../pages/staff/Partners'), 'PartnerPage')
const StaffRates = lazyRouteComponent(() => import('../pages/staff/Rates'), 'Rates')
const Anomalies = lazyRouteComponent(() => import('../pages/Anomalies'), 'Anomalies')
const Budgets = lazyRouteComponent(() => import('../pages/Budgets'), 'Budgets')
const Commitments = lazyRouteComponent(() => import('../pages/Commitments'), 'Commitments')
const Applications = lazyRouteComponent(() => import('../pages/Applications'), 'Applications')
const JiraCallback = lazyRouteComponent(() => import('../pages/jira/Jira'), 'JiraCallback')
const GroupReview = lazyRouteComponent(() => import('../pages/applications/GroupReview'), 'GroupReview')
const SplitData = lazyRouteComponent(() => import('../pages/applications/SplitData'), 'SplitData')
// The diagram page is its own chunk; the ELK worker it starts is fetched only from there.
const ApplicationDiagram = lazyRouteComponent(() => import('../pages/applications/ApplicationDiagram'), 'ApplicationDiagram')
const OptionDetail = lazyRouteComponent(() => import('../pages/applications/OptionDetail'), 'OptionDetail')
const DeployReport = lazyRouteComponent(() => import('../pages/applications/Report'), 'Report')
// PRD v2 LOC (ADR-035): off unless the deployment turns it on; the page sends anyone else to the Overview.
const DataLocation = lazyRouteComponent(() => import('../pages/location/Location'), 'DataLocation')
const WeeklyReview = lazyRouteComponent(() => import('../pages/WeeklyReview'), 'WeeklyReview')
const ReviewLink = lazyRouteComponent(() => import('../pages/WeeklyReview'), 'ReviewLink')
const Billing = lazyRouteComponent(() => import('../pages/billing/Billing'), 'Billing')

/** For routes whose component wraps a lazy page: load the page's chunk with the route. */
const preload = (page: { preload?: () => Promise<void> | undefined }) => async () => {
  await page.preload?.()
}

export interface RouterContext {
  api: Api
  queryClient: QueryClient
}

const root = createRootRouteWithContext<RouterContext>()({ component: Outlet })

async function loadMe({ api, queryClient }: RouterContext): Promise<Me> {
  if (!api.isSignedIn()) throw redirect({ to: '/sign-in' })
  try {
    return await queryClient.ensureQueryData({
      queryKey: ['me'],
      queryFn: () => api.me(),
    })
  } catch {
    api.signOut()
    throw redirect({ to: '/sign-in' })
  }
}

const signIn = createRoute({
  getParentRoute: () => root,
  path: '/sign-in',
  // "Start free" on the site: ?intent=signup, plus where the visitor came from (docs/14 §4.3).
  validateSearch: parseSignInSearch,
  component: SignIn,
})

const index = createRoute({
  getParentRoute: () => root,
  path: '/',
  beforeLoad: async ({ context }) => {
    const me = await loadMe(context)
    if (me.memberships.length) throw redirect({ to: '/overview' })
    throw redirect(me.staff ? { to: '/staff' } : { to: '/onboarding' })
  },
})

// Internal break-glass tool (ADM-6): Cloudoptics staff only, not in any navigation.
const staff = createRoute({
  getParentRoute: () => root,
  path: '/staff',
  beforeLoad: async ({ context }) => {
    const me = await loadMe(context)
    if (!me.staff) throw redirect({ to: '/' })
  },
  component: Staff,
})

// Staff pages for deployment advice (plan Task 35). Staff only (the API also refuses everyone
// else, and asks for MFA); the static demo opens them by URL with its sample data, for its E2E.
async function staffOnly({ context }: { context: RouterContext }) {
  const me = await loadMe(context)
  if (!me.staff && import.meta.env.VITE_API_MODE !== 'demo') throw redirect({ to: '/' })
}
const REVIEW_STATUSES = ['pending', 'approved', 'rejected', 'superseded'] as const
type ReviewFilter = (typeof REVIEW_STATUSES)[number]
const staffReviews = createRoute({
  getParentRoute: () => root,
  path: '/staff/reviews',
  validateSearch: (search: Record<string, unknown>): { status?: ReviewFilter } =>
    REVIEW_STATUSES.includes(search.status as ReviewFilter) ? { status: search.status as ReviewFilter } : {},
  beforeLoad: staffOnly,
  loader: preload(StaffReviews),
  component: function StaffReviewsRoute() {
    const { status } = staffReviews.useSearch()
    return <StaffReviews status={status ?? 'pending'} />
  },
})
const staffReview = createRoute({
  getParentRoute: () => root,
  path: '/staff/reviews/$reviewId',
  beforeLoad: staffOnly,
  loader: preload(StaffReview),
  component: function StaffReviewRoute() {
    const { reviewId } = staffReview.useParams()
    return <StaffReview reviewId={reviewId} />
  },
})
const staffBuildRequests = createRoute({
  getParentRoute: () => root,
  path: '/staff/build-requests',
  beforeLoad: staffOnly,
  component: StaffBuildRequests,
})
// The link in the "New build request" email (Task 28, S48): the list with that request marked.
const staffBuildRequest = createRoute({
  getParentRoute: () => root,
  path: '/staff/build-requests/$requestId',
  beforeLoad: staffOnly,
  loader: preload(StaffBuildRequests),
  component: function StaffBuildRequestRoute() {
    const { requestId } = staffBuildRequest.useParams()
    return <StaffBuildRequests requestId={requestId} />
  },
})
const staffAcceptance = createRoute({
  getParentRoute: () => root,
  path: '/staff/acceptance',
  beforeLoad: staffOnly,
  component: StaffAcceptance,
})
// The rate desk (ADR-010, PRD FR-FX-06): each currency's latest rate and its age.
const staffRates = createRoute({
  getParentRoute: () => root,
  path: '/staff/rates',
  beforeLoad: staffOnly,
  component: StaffRates,
})
// The design-partner programme (stage 3c, ADR-034).
const staffPartners = createRoute({
  getParentRoute: () => root,
  path: '/staff/partners',
  beforeLoad: staffOnly,
  component: StaffPartners,
})
const staffPartner = createRoute({
  getParentRoute: () => root,
  path: '/staff/partners/$workspaceId',
  beforeLoad: staffOnly,
  loader: preload(StaffPartner),
  component: function StaffPartnerRoute() {
    const { workspaceId } = staffPartner.useParams()
    return <StaffPartner workspaceId={workspaceId} />
  },
})

const onboarding = createRoute({
  getParentRoute: () => root,
  path: '/onboarding',
  validateSearch: (
    search: Record<string, unknown>,
  ): { step?: number; connection?: string; check?: string; new?: true } => ({
    ...(search.step === undefined ? {} : { step: Number(search.step) === 1 ? 1 : 0 }),
    ...(typeof search.connection === 'string' ? { connection: search.connection } : {}),
    ...(typeof search.check === 'string' ? { check: search.check } : {}),
    ...(search.new === true || search.new === 'true' || search.new === 1 ? { new: true as const } : {}),
  }),
  beforeLoad: async ({ context, search }) => {
    const me = await loadMe(context)
    const creating = !search.step && !search.connection && !search.check
    // With a workspace already, the create step opens only from "New workspace" (?new=true);
    // without one, there is nothing to connect yet.
    if (me.memberships.length && creating && !search.new) throw redirect({ to: '/overview' })
    if (!me.memberships.length && !creating) throw redirect({ to: '/onboarding' })
  },
  loader: preload(Onboarding),
  component: function OnboardingRoute() {
    const { step, connection, check } = onboarding.useSearch()
    return <Onboarding startAt={step ?? 0} connectionId={connection} checkId={check} />
  },
})

// Where DigitalOcean sends the browser back after "Connect DigitalOcean" (ADR-021). Must match
// the OAuth app's registered callback URL: <app URL>/connect/digitalocean/callback.
const doCallback = createRoute({
  getParentRoute: () => root,
  path: '/connect/digitalocean/callback',
  validateSearch: (search: Record<string, unknown>): { code?: string; state?: string; error?: string } => {
    // The address bar's own text first: the router reads an all-digit value as a number.
    const raw = new URLSearchParams(window.location.search)
    const pick = (name: string) => {
      const v = raw.get(name) ?? search[name]
      return typeof v === 'string' && v ? v : undefined
    }
    const out: { code?: string; state?: string; error?: string } = {}
    const code = pick('code')
    const state = pick('state')
    const error = pick('error')
    if (code) out.code = code
    if (state) out.state = state
    if (error) out.error = error
    return out
  },
  beforeLoad: async ({ context }) => {
    // Started from a "send to my cloud admin" link: no account, the invite's session.
    if (invitedSignIn()) return
    const me = await loadMe(context)
    if (!me.memberships.length) throw redirect({ to: '/onboarding' })
  },
  loader: async () => {
    await (invitedSignIn() ? ConnectInvitePage.preload?.() : Onboarding.preload?.())
  },
  component: function DigitalOceanCallbackRoute() {
    const search = doCallback.useSearch()
    if (invitedSignIn()) return <ConnectInvitePage token="session" signIn={search} />
    return <Onboarding signIn={search} />
  },
})

// The page a cloud admin opens from a "send to my cloud admin" email (ADR-022). Not signed in:
// the link's token opens a connect-invite session that reaches only that cloud's connect step.
const connectInvite = createRoute({
  getParentRoute: () => root,
  path: '/connect-invite/$token',
  loader: preload(ConnectInvitePage),
  component: function ConnectInviteRoute() {
    const { token } = connectInvite.useParams()
    return <ConnectInvitePage token={token} />
  },
})

// Where Microsoft sends the browser back after "Connect Azure" (ADR-020). Must be a Web
// redirect URI on the Entra app registration: <app URL>/connect/azure/callback.
const azureCallback = createRoute({
  getParentRoute: () => root,
  path: '/connect/azure/callback',
  validateSearch: (search: Record<string, unknown>): { code?: string; state?: string; error?: string } => {
    const raw = new URLSearchParams(window.location.search)
    const pick = (name: string) => {
      const v = raw.get(name) ?? search[name]
      return typeof v === 'string' && v ? v : undefined
    }
    const out: { code?: string; state?: string; error?: string } = {}
    const code = pick('code')
    const state = pick('state')
    const error = pick('error')
    if (code) out.code = code
    if (state) out.state = state
    if (error) out.error = error
    return out
  },
  beforeLoad: async ({ context }) => {
    const me = await loadMe(context)
    if (!me.memberships.length) throw redirect({ to: '/onboarding' })
  },
  loader: preload(Onboarding),
  component: function AzureCallbackRoute() {
    const search = azureCallback.useSearch()
    return <Onboarding azureSignIn={search} />
  },
})

// The page a "Mark as done" or "Not relevant" link in the weekly review email opens (ADR-038 §5).
// Not signed in: the link's secret is in the fragment, which no request carries; the page asks,
// and only its button changes anything.
const reviewLink = createRoute({
  getParentRoute: () => root,
  path: '/review/act',
  loader: preload(ReviewLink),
  component: ReviewLink,
})

const app = createRoute({
  getParentRoute: () => root,
  id: 'app',
  beforeLoad: async ({ context }) => {
    const me = await loadMe(context)
    if (!me.memberships.length) throw redirect(me.staff ? { to: '/staff' } : { to: '/onboarding' })
  },
  component: AppShell,
})

const overview = createRoute({
  getParentRoute: () => app,
  path: '/overview',
  component: Overview,
})
const connections = createRoute({
  getParentRoute: () => app,
  path: '/settings/connections',
  component: Connections,
})
const costs = createRoute({
  getParentRoute: () => app,
  path: '/costs',
  component: Costs,
})
// Where Atlassian sends the browser back after "Connect Jira" (4b-JIRA, ADR-033). Must match the
// Atlassian app's callback URL: <app URL>/settings/jira/callback.
const jiraCallback = createRoute({
  getParentRoute: () => app,
  path: '/settings/jira/callback',
  validateSearch: (search: Record<string, unknown>): { code?: string; state?: string; error?: string } => {
    const raw = new URLSearchParams(window.location.search)
    const pick = (name: string) => {
      const v = raw.get(name) ?? search[name]
      return typeof v === 'string' && v ? v : undefined
    }
    return { code: pick('code'), state: pick('state'), error: pick('error') }
  },
  component: function JiraCallbackRoute() {
    return <JiraCallback {...jiraCallback.useSearch()} />
  },
})
const recommendations = createRoute({
  getParentRoute: () => app,
  path: '/recommendations',
  component: Recommendations,
})
const recommendation = createRoute({
  getParentRoute: () => app,
  path: '/recommendations/$recommendationId',
  loader: preload(RecommendationDetail),
  component: function RecommendationRoute() {
    const { recommendationId } = recommendation.useParams()
    return <RecommendationDetail recommendationId={recommendationId} />
  },
})
const anomalies = createRoute({
  getParentRoute: () => app,
  path: '/anomalies',
  component: Anomalies,
})
const budgets = createRoute({ getParentRoute: () => app, path: '/budgets', component: Budgets })
const commitments = createRoute({ getParentRoute: () => app, path: '/commitments', component: Commitments })
const applications = createRoute({ getParentRoute: () => app, path: '/applications', component: Applications })
// Before /applications/$groupId so "split-data" is never read as a group id.
const applicationSplitData = createRoute({
  getParentRoute: () => app,
  path: '/applications/split-data',
  component: SplitData,
})
// Before /applications/$groupId (as split-data): "/diagram" is a page of its own.
const applicationDiagram = createRoute({
  getParentRoute: () => app,
  path: '/applications/$groupId/diagram',
  validateSearch: (search: Record<string, unknown>): { view?: 'table' } => (search.view === 'table' ? { view: 'table' } : {}),
  loader: preload(ApplicationDiagram),
  component: function ApplicationDiagramRoute() {
    const { groupId } = applicationDiagram.useParams()
    const { view } = applicationDiagram.useSearch()
    return <ApplicationDiagram groupId={groupId} view={view ?? 'diagram'} />
  },
})
// Deployment advice (plan Tasks 33 and 34): one option of "Other ways to run it", and the report.
const applicationOption = createRoute({
  getParentRoute: () => app,
  path: '/applications/$groupId/options/$workloadId/$optionId',
  validateSearch: (search: Record<string, unknown>): { variant?: string } =>
    typeof search.variant === 'string' && search.variant ? { variant: search.variant } : {},
  loader: preload(OptionDetail),
  component: function ApplicationOptionRoute() {
    const { groupId, workloadId, optionId } = applicationOption.useParams()
    const { variant } = applicationOption.useSearch()
    return <OptionDetail groupId={groupId} workloadId={workloadId} optionId={optionId} variant={variant ?? null} />
  },
})
const applicationReport = createRoute({
  getParentRoute: () => app,
  path: '/applications/$groupId/report',
  loader: preload(DeployReport),
  component: function ApplicationReportRoute() {
    const { groupId } = applicationReport.useParams()
    return <DeployReport groupId={groupId} />
  },
})
const applicationGroup = createRoute({
  getParentRoute: () => app,
  path: '/applications/$groupId',
  loader: preload(GroupReview),
  component: function ApplicationGroupRoute() {
    const { groupId } = applicationGroup.useParams()
    return <GroupReview groupId={groupId} />
  },
})
const reports = createRoute({
  getParentRoute: () => app,
  path: '/reports',
  validateSearch: (search: Record<string, unknown>): { month?: string } =>
    typeof search.month === 'string' && /^\d{4}-(0[1-9]|1[0-2])$/.test(search.month) ? { month: search.month } : {},
  loader: preload(Reports),
  component: function ReportsRoute() {
    const { month } = reports.useSearch()
    return <Reports month={month} />
  },
})
const dataLocation = createRoute({ getParentRoute: () => app, path: '/location', component: DataLocation })
const weeklyReview = createRoute({ getParentRoute: () => app, path: '/review', component: WeeklyReview })
const settings = createRoute({
  getParentRoute: () => app,
  path: '/settings',
  validateSearch: (search: Record<string, unknown>): { section?: SettingsSection } =>
    isSection(search.section) ? { section: search.section } : {},
  loader: preload(Settings),
  component: function SettingsRoute() {
    const { section } = settings.useSearch()
    return <Settings section={section} />
  },
})

/** Plans and billing (ADR-032). `checkout`: back from the payment provider's page. */
const billing = createRoute({
  getParentRoute: () => app,
  path: '/settings/billing',
  validateSearch: (search: Record<string, unknown>): { checkout?: string } =>
    typeof search.checkout === 'string' && /^[0-9a-f-]{36}$/i.test(search.checkout) ? { checkout: search.checkout } : {},
  loader: preload(Billing),
  component: function BillingRoute() {
    const { checkout } = billing.useSearch()
    return <Billing checkout={checkout} />
  },
})

const routeTree = root.addChildren([
  signIn,
  index,
  staff,
  staffReviews,
  staffReview,
  staffBuildRequests,
  staffBuildRequest,
  staffAcceptance,
  staffRates,
  staffPartners,
  staffPartner,
  onboarding,
  doCallback,
  connectInvite,
  reviewLink,
  azureCallback,
  app.addChildren([
    overview,
    connections,
    costs,
    recommendations,
    recommendation,
    jiraCallback,
    anomalies,
    budgets,
    commitments,
    applications,
    applicationSplitData,
    applicationDiagram,
    applicationOption,
    applicationReport,
    applicationGroup,
    reports,
    dataLocation,
    weeklyReview,
    settings,
    billing,
  ]),
])

export function createAppRouter(context: RouterContext, history?: RouterHistory) {
  return createRouter({
    routeTree,
    context,
    // GitHub Pages cannot rewrite deep links, so the static demo uses hash URLs.
    history: history ?? (import.meta.env.VITE_API_MODE === 'demo' ? createHashHistory() : undefined),
    // Staging serves the app under /app/ (VITE_BASE), next to the public site at / (SITE-13).
    basepath: routerBasepath(import.meta.env.VITE_API_MODE, import.meta.env.BASE_URL),
    defaultPreload: 'intent',
  })
}

declare module '@tanstack/react-router' {
  interface Register {
    router: ReturnType<typeof createAppRouter>
  }
}
