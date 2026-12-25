// Sample data for the staff screens of deployment advice (plan Task 35): the review queue, build
// requests and the acceptance page. Cloudoptics staff only; the workspaces are made up, and the demo
// remembers decisions so the screens can be tried. Nothing here is a price list.

import type {
  Acceptance,
  Decided,
  Range,
  ReviewDecision,
  ReviewDetail,
  ReviewOption,
  ReviewStatus,
  ReviewSummary,
  StaffBuildRequest,
} from './deploy'
import { BUILD_REQUEST_NOT_FOUND } from './deploy'
import { ApiError } from './types'

const r = (p10: number, p50: number, p90: number): Range => ({ p10: p10.toFixed(2), p50: p50.toFixed(2), p90: p90.toFixed(2) })

/** What the demo remembers about staff decisions. */
export interface DemoStaffState {
  reviews: Record<string, { status: 'approved' | 'rejected'; note: string | null; decidedAt: string }>
  builds: Record<string, 'open' | 'contacted' | 'closed'>
  /** When the demo's staff marked a request contacted or closed (0096); optional, so a demo
   *  saved before it still loads. */
  buildTimes?: Record<string, { contactedAt?: string; closedAt?: string }>
}

export const emptyStaffState = (): DemoStaffState => ({ reviews: {}, builds: {} })

// The API's words (apps/api costmap/report/copy.py, PR #192): a decided review, a missing note.
const REVIEW_DECIDED = 'This review has already been decided or replaced.'
const REVIEW_NOTE_NEEDED = 'A rejection needs a note.'
// A status change BUILD_MOVES refuses (copy.py BUILD_REQUEST_STATUS; the capture's 409 bodies).
const BUILD_REQUEST_STATUS = (status: string) => `This request is already ${status}.`
/** The status changes the API allows (review_routes BUILD_MOVES). */
const BUILD_MOVES = new Set(['open>contacted', 'open>closed', 'contacted>closed'])

interface DemoReview {
  row: ReviewSummary
  status: ReviewStatus
  detail: Omit<ReviewDetail, keyof ReviewSummary | 'status' | 'decidedByEmail' | 'decidedAt' | 'note'>
  decided?: { email: string; at: string; note: string | null }
}

const GATE = { status: 'passed' as const, epsPct: '2.1', message: 'Our model of how this application runs today is within 2.1% of its bill.' }

const option = (o: Partial<ReviewOption> & Pick<ReviewOption, 'optionId'>): ReviewOption => ({
  variant: null,
  status: 'recommended',
  listMonthUsd: null,
  effectiveMonthUsd: null,
  saving: null,
  oneOff: null,
  effortDays: null,
  confidence: null,
  beforeYouMove: [],
  ...o,
})

const REVIEWS: DemoReview[] = [
  {
    row: {
      reviewId: 'rv-orders-m26',
      workspaceName: 'Kola Pay',
      applicationName: 'Orders',
      workloadId: 'w-orders-fn',
      workloadLabel: 'orders-api',
      optionId: 'ecs_fargate',
      optionTitle: 'ECS on Fargate',
      variant: null,
      itemId: 'ecs_fargate',
      createdAt: '2026-12-19T05:12:00Z',
    },
    status: 'pending',
    detail: {
      reportId: 'rep-orders',
      current: true,
      gate: GATE,
      option: option({
        optionId: 'ecs_fargate',
        listMonthUsd: '82.00',
        effectiveMonthUsd: '72.00',
        saving: r(25, 48, 70),
        oneOff: r(400, 700, 1100),
        effortDays: ['4', '7', '12'],
        confidence: 'medium',
        beforeYouMove: ['Check that every client still reaches the service at its new address.'],
      }),
      profile: { busyShare: 0.62, zeroHourShare: 0, latencyAvgS: 0.21, trendMonthPct: 0.025, days: 19 },
      facts: {
        'F-gate-eps': '2.1%',
        'F-cost-function-1': '$120.00',
        'F-answer-replaceable': 'yes',
        'F-breakeven-function-1-ecs_fargate': { state: 'crossings', crossings: [{ text: '3.1 times today’s traffic', timesToday: '3.1' }] },
      },
      narrative: {
        summary:
          'Our model of how this application runs today differs from its bill by 2.1% [F-gate-eps]. For function 1, we recommend moving to ECS on Fargate [P-function-1-ecs_fargate].',
        'why:P-function-1-ecs_fargate':
          'We recommend moving function 1 to ECS on Fargate [P-function-1-ecs_fargate]. This could save likely $48.00, between $25.00 and $70.00 a month [P-function-1-ecs_fargate].',
      },
    },
  },
  {
    row: {
      reviewId: 'rv-storefront-m25',
      workspaceName: 'Lagos Grocers',
      applicationName: 'Storefront',
      workloadId: 'w-storefront-web',
      workloadLabel: 'storefront-web',
      optionId: 'lambda_event',
      optionTitle: 'Lambda behind the load balancer',
      variant: 'arm64',
      itemId: 'lambda_event/arm64',
      createdAt: '2026-12-18T06:40:00Z',
    },
    status: 'pending',
    detail: {
      reportId: 'rep-storefront',
      current: true,
      gate: GATE,
      option: option({
        optionId: 'lambda_event',
        variant: 'arm64',
        listMonthUsd: '310.00',
        effectiveMonthUsd: '290.00',
        saving: r(60, 95, 130),
        oneOff: r(900, 1400, 2200),
        effortDays: ['6', '10', '18'],
        confidence: 'low',
      }),
      profile: null,
      facts: { 'F-gate-eps': '2.1%', 'F-cost-web-service-1': '$385.00' },
      narrative: {},
    },
  },
  {
    row: {
      reviewId: 'rv-shop-m24',
      workspaceName: 'Kola Pay',
      applicationName: 'shop-prod',
      workloadId: 'w-shop-web',
      workloadLabel: 'shop-web',
      optionId: 'ecs_fargate',
      optionTitle: 'ECS on Fargate',
      variant: null,
      itemId: 'ecs_fargate',
      createdAt: '2026-12-17T05:10:00Z',
    },
    status: 'approved',
    detail: {
      reportId: 'rep-shop',
      current: true,
      gate: GATE,
      option: option({ optionId: 'ecs_fargate', listMonthUsd: '640.00', effectiveMonthUsd: '545.00', saving: r(110, 180, 240), confidence: 'medium' }),
      profile: null,
      facts: { 'F-gate-eps': '2.1%' },
      narrative: {},
    },
    decided: { email: 'reviewer@example.com', at: '2026-12-17T11:30:00Z', note: null },
  },
]

function find(reviewId: string): DemoReview {
  const review = REVIEWS.find((x) => x.row.reviewId === reviewId)
  if (!review) throw new ApiError(404, 'Review not found')
  return review
}

function reviewStatus(review: DemoReview, staff: DemoStaffState): ReviewStatus {
  return staff.reviews[review.row.reviewId]?.status ?? review.status
}

export function demoReviews(status: ReviewStatus, staff: DemoStaffState): ReviewSummary[] {
  return REVIEWS.filter((x) => reviewStatus(x, staff) === status).map((x) => ({ ...x.row }))
}

export function demoReview(reviewId: string, staff: DemoStaffState): ReviewDetail {
  const review = find(reviewId)
  const mine = staff.reviews[reviewId]
  const decided = mine ? { email: 'you@example.com', at: mine.decidedAt, note: mine.note } : review.decided
  return {
    ...review.row,
    ...review.detail,
    status: reviewStatus(review, staff),
    decidedByEmail: decided?.email ?? null,
    decidedAt: decided?.at ?? null,
    note: decided?.note ?? null,
  }
}

/** Records a decision as the API does: approved, or rejected with a note; 409 once decided. */
export function demoDecideReview(reviewId: string, body: ReviewDecision, staff: DemoStaffState): Decided {
  const review = find(reviewId)
  if (reviewStatus(review, staff) !== 'pending' || !review.detail.current) throw new ApiError(409, REVIEW_DECIDED)
  const note = (body.note ?? '').trim()
  if (body.decision === 'rejected' && note === '') {
    throw new ApiError(422, 'Request validation failed', [{ field: 'note', message: REVIEW_NOTE_NEEDED }])
  }
  const decidedAt = new Date().toISOString()
  staff.reviews[reviewId] = { status: body.decision, note: note || null, decidedAt }
  return { reviewId, status: body.decision, decidedAt }
}

const STAFF_BUILDS: StaffBuildRequest[] = [
  {
    id: 'br-0001',
    workspaceName: 'Kola Pay',
    applicationName: 'shop-prod',
    groupId: 'demo-kola-shop',
    workloadId: 'w-shop-web',
    workloadLabel: 'shop-web',
    itemId: 'ecs_fargate',
    kind: 'option',
    itemTitle: 'ECS on Fargate',
    status: 'open',
    requestedAt: '2026-12-20T10:02:00Z',
    requestedByEmail: 'tolu@kolapay.example',
    changed: false,
    changedAt: null,
    contactedAt: null,
    closedAt: null,
    closedByEmail: null,
  },
  {
    id: 'br-0002',
    workspaceName: 'Lagos Grocers',
    applicationName: 'Storefront',
    groupId: 'demo-grocers-storefront',
    workloadId: 'w-storefront-web',
    workloadLabel: 'storefront-web',
    itemId: 'lambda_event',
    kind: 'option',
    itemTitle: 'Lambda behind the load balancer',
    status: 'contacted',
    requestedAt: '2026-12-14T15:30:00Z',
    // The asker has left the workspace: no one to name.
    requestedByEmail: null,
    // A later report withdrew it: the request stays and staff see the badge.
    changed: true,
    changedAt: '2026-12-18T06:00:00Z',
    contactedAt: '2026-12-15T11:00:00Z',
    closedAt: null,
    closedByEmail: null,
  },
  {
    id: 'br-0003',
    workspaceName: 'Kola Pay',
    applicationName: 'reports',
    groupId: 'demo-kola-reports',
    workloadId: 'w-legacy-site',
    workloadLabel: 'legacy-site',
    itemId: 'ecs_express_mode',
    kind: 'option',
    itemTitle: 'ECS Express Mode',
    status: 'closed',
    requestedAt: '2026-12-02T09:15:00Z',
    requestedByEmail: 'tolu@kolapay.example',
    changed: false,
    changedAt: null,
    // Contacted, then closed (0096 records when, and who closed it).
    contactedAt: '2026-12-03T10:00:00Z',
    closedAt: '2026-12-05T16:20:00Z',
    closedByEmail: 'reviewer@example.com',
  },
]

const withStatus = (b: StaffBuildRequest, staff: DemoStaffState): StaffBuildRequest => {
  const mine = staff.buildTimes?.[b.id]
  return {
    ...b,
    status: staff.builds[b.id] ?? b.status,
    contactedAt: mine?.contactedAt ?? b.contactedAt,
    closedAt: mine?.closedAt ?? b.closedAt,
    // The demo's own staff close as you@example.com, as they decide reviews.
    closedByEmail: mine?.closedAt ? 'you@example.com' : b.closedByEmail,
  }
}

/** The working list, as #199 sends it without a status: open and contacted, not closed. */
export function demoStaffBuilds(staff: DemoStaffState): StaffBuildRequest[] {
  return STAFF_BUILDS.map((b) => withStatus(b, staff)).filter((b) => b.status !== 'closed')
}

/** One request by id, closed ones too (the email's link), or the API's 404 for an unknown id. */
export function demoStaffBuild(id: string, staff: DemoStaffState): StaffBuildRequest {
  const b = STAFF_BUILDS.find((x) => x.id === id)
  if (!b) throw new ApiError(404, BUILD_REQUEST_NOT_FOUND)
  return withStatus(b, staff)
}

export function demoSetBuildStatus(id: string, status: 'contacted' | 'closed', staff: DemoStaffState): void {
  // The API's own 404 for the status change too (review_routes raises it on GET and PATCH).
  const b = STAFF_BUILDS.find((x) => x.id === id)
  if (!b) throw new ApiError(404, BUILD_REQUEST_NOT_FOUND)
  const was = withStatus(b, staff)
  // As the API: a closed request stays closed and a contacted one can only be closed (409).
  if (!BUILD_MOVES.has(`${was.status}>${status}`)) throw new ApiError(409, BUILD_REQUEST_STATUS(was.status))
  // As the API (0096): the change records when. The moves allowed only ever set a time still
  // empty, so a time once set, the sample's own included, is never overwritten.
  staff.builds[id] = status
  const times = ((staff.buildTimes ??= {})[id] ??= {})
  times[status === 'contacted' ? 'contactedAt' : 'closedAt'] = new Date().toISOString()
}

export function demoAcceptance(): Acceptance {
  return {
    judgeA: { confirmed: 6, judged: 4, within: 4, status: 'not_yet_passed' },
    roundtrip: [
      { pair: 'asg_to_fargate', move: 'M24', option: 'ecs_fargate', passed: true, errorShare: '0.071', runAt: '2027-01-11T06:00:00Z' },
      { pair: 'asg_to_lambda', move: 'M25', option: 'lambda_event', passed: null, errorShare: null, runAt: '2027-01-11T06:00:00Z' },
    ],
    backtest: {
      reported: 3,
      notEnoughHistory: 2,
      notComparable: 1,
      notComparableByReason: { no_complete_bill: 0, bill_incomplete: 0, map_older: 1, lines_not_mapped: 0, ecs_tasks: 0, ids_not_checked: 0 },
      other: 0,
      monthsBilled: 9,
      monthsBanded: 9,
      monthsInBand: 7,
      meanAbsError: '0.0412',
      stillHolds: 3,
      noLongerHolds: 0,
    },
    computeOptimizer: {
      compared: 5,
      comparedWorkloads: 3,
      agree: 4,
      byReason: { lookback: 1, sampling: 0, objective: 0, memory_blind: 0, co_excluded: 0, scaling_policy: 0, unexplained: 0 },
      notCheckable: { memory: 0, sampling: 0, lookback: 0 },
      skippedNotOptedIn: 1,
      unread: 2,
      unreadByReason: { no_access: 0, kind_not_read: 2, read_failed: 0, internal_error: 0, timeout: 0 },
    },
    judgeD: { ciUrl: 'https://github.com/akinwunmi-akinrimisi/cloudboosta-cloudoptics-app/actions/workflows/ci.yml?query=branch%3Amain' },
    priceChecks: [
      {
        optionId: 'lambda_managed_instances',
        region: 'af-south-1',
        runAt: '2026-12-21T05:00:00Z',
        reason: 'AWSLambda arm64: no_sku (no AWSLambda SKU in af-south-1 matches)',
      },
    ],
    effortReports: [
      { moveId: 'M14', estimate: { low: '0.5', likely: '1', high: '2' }, actualDays: '1.50' },
      { moveId: 'M18', estimate: { low: '0.5', likely: '0.5', high: '1' }, actualDays: '0.50' },
    ],
  }
}
