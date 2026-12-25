// Deployment advice (cost map S5b, ADR-024): the types the API's Interfaces blocks name (plan
// Tasks 8, 20, 22, 27, 28, 37, 38), the calls, and `rangeTable`, the one place money ranges are
// rounded for display (standard S44).
//
// Until PR 3, 7, 8 and 9 merge there is no capture to copy: the types follow the plan's
// Interfaces blocks, and apps/web/src/api/demoDeploy.ts is the data the screens are built on.

import { formatMoney, type CurrencyMode, type FxRate } from '../lib/currency'
import { ApiError } from './types'

/** A decimal as the API sends it: a string, so no digit is lost. */
export type Decimal = string

/** P10, P50 and P90 of a money amount in USD (Task 13 `Range`). Always in this order (S44). */
export interface Range {
  p10: Decimal
  p50: Decimal
  p90: Decimal
}

/** Months to pay back; `null` means "doesn't pay back" and sorts after every number (Task 18). */
export interface PaybackRange {
  p10: Decimal | null
  p50: Decimal | null
  p90: Decimal | null
  shareNever?: Decimal
}

export type Confidence = 'high' | 'medium' | 'low'

// --- Profile and the CloudWatch opt-in (Task 8) -----------------------------------------------

/** Something we could not check, and how to let us see more (the API's own words). */
export interface DeployCouldntCheck {
  key: string
  item: string
  detail: string
  /** Where the customer can fix it. */
  fix: 'update_access' | 'answer_q5' | 'answer_q6' | 'raise_limit' | 'day_rate' | null
}

/** The features the screens show (allow-listed by the API; ADR-024 §2.4). Every one can be null. */
export interface ProfileFeatures {
  reqMonth: number | null
  /** Requests per minute: typical (median), busy (95th percentile), busiest minute. */
  rateP50M: number | null
  rateP95M: number | null
  rateMaxM: number | null
  /** 0 to 1: how much of the time it is busy (mean ÷ 99th percentile of concurrency). */
  busyShare: number | null
  peakToMeanH: number | null
  /** Hours with no traffic, and hours under a twentieth of the average, as 0 to 1. */
  zeroHourShare: number | null
  quietHourShare: number | null
  /** Monday 00:00 first: 168 hourly values, each the hour's traffic divided by the average. */
  weekly: number[] | null
  weekendRatio: number | null
}

export interface ScalingLine {
  label: string
  value: string
}

export interface WorkloadProfile {
  workloadId: string
  kind: string
  label: string
  features: ProfileFeatures
  couldntCheck: DeployCouldntCheck[]
  /** Date each part of the history was last read: keys "H" (hourly), "D" (daily), "F" (fine). */
  tierDates: Record<string, string>
  historyDays: number
  overLimit: boolean
  /** The scaling settings we read, as label and value (not in the Task 8 block: see PR 10a notes). */
  scaling?: ScalingLine[]
}

export interface CloudWatchMonth {
  monthUsd: Decimal | null
  metricsThisMonth: number
  capMetrics: number
  paused: boolean
}

export interface ProfileView {
  workloads: WorkloadProfile[]
  cloudwatch: CloudWatchMonth
}

export interface CloudWatchOptIn {
  accepted: boolean
  acceptedAt: string | null
  firstBuildMetrics: number
  monthlyMetrics: number
  capMetrics: number
  ratePer1000Usd: Decimal | null
  firstBuildUsd: Decimal | null
  monthUsd: Decimal | null
  priceDate: string | null
  /** Why the price could not be read, in the API's words; otherwise null. */
  couldntPrice: string | null
}

// --- Moves (Task 27) ---------------------------------------------------------------------------

export type GateStatus = 'passed' | 'failed' | 'not_judged'

export interface Gate {
  status: GateStatus
  epsPct: Decimal | null
  message: string
}

export type PillarEffect = 'better' | 'same' | 'worse'
export const PILLARS = [
  'Operational excellence',
  'Security',
  'Reliability',
  'Performance efficiency',
  'Cost optimisation',
  'Sustainability',
] as const

export interface PillarLine {
  pillar: string
  effect: PillarEffect
  reason: string
}

export interface WaId {
  id: string
  title: string
  url: string
}

export interface SourceLine {
  title: string
  url: string
  /** The date the page was read (ISO). */
  readOn: string
}

export type MoveStatus = 'recommended' | 'listed' | 'blocked' | 'couldnt_check' | 'couldnt_price'

export interface MoveCard {
  /** The plan item id a build request is keyed on: the move id. */
  itemId: string
  moveId: string
  title: string
  status: MoveStatus
  /** Why it is listed, blocked or could not be checked (the API's words). */
  reason: string | null
  /** For "couldn't check" and "blocked": where to fix it. */
  fix: DeployCouldntCheck['fix']
  saving: Range | null
  oneOff: Range | null
  payback: PaybackRange | null
  /** Our estimate, engineer-days: [low, likely, high]. */
  effortDays: [number, number, number] | null
  confidence: Confidence | null
  pillars: PillarLine[]
  waIds: WaId[]
  steps: string[]
  iac: string | null
  rollback: string[]
  sources: SourceLine[]
  beforeYouMove: string[]
  done: boolean
  requested: boolean
}

export interface MovesView {
  reportId: string
  createdAt: string
  gate: Gate
  workloads: { workloadId: string; label: string; moves: MoveCard[] }[]
  totals: { tuneSaving: Range; presentMonthUsd: Decimal; afterTune: Range } | null
}

// --- Options, break-even, report (Task 27) ----------------------------------------------------

export type OptionStatus = 'recommended' | 'listed' | 'blocked' | 'couldnt_check' | 'couldnt_price'

export interface OptionRow {
  /** The plan item id a build request and a review are keyed on: the option id, or `option/variant`. */
  itemId: string
  optionId: string
  title: string
  moveId: string | null
  variant: string | null
  status: OptionStatus
  /** "pending": being checked by Cloudboosta, so no number is sent; "approved": reviewed;
   *  "rejected": not recommended after Cloudboosta's review (no number; `reason` says so). */
  review: 'pending' | 'approved' | 'rejected' | null
  listMonthUsd: Decimal | null
  effectiveMonthUsd: Decimal | null
  saving: Range | null
  oneOff: Range | null
  payback: PaybackRange | null
  effortDays: [number, number, number] | null
  confidence: Confidence | null
  /**
   * Why, in the API's own sentence (`report/copy.py`), shown as text. After the daily drift check
   * (PR #193) a recommended row may carry "Traffic has changed; we're re-checking this
   * recommendation.", and a listed one why it waits (`keeps_current`, `saving_not_steady`) or was
   * withdrawn (`traffic_changed`).
   */
  reason: string | null
  beforeYouMove: string[]
}

export interface OptionsView {
  reportId: string
  gate: Gate
  workloads: { workloadId: string; label: string; tunedPresentMonthUsd: Decimal | null; options: OptionRow[] }[]
  known: { title: string; whyNot: string }[]
}

export interface VetoLine {
  vetoId: string
  outcome: string
  reason: string
}

export interface OptionDetail {
  row: OptionRow
  moveId: string | null
  pillars: PillarLine[]
  waIds: WaId[]
  steps: string[]
  iac: string | null
  rollback: string[]
  sources: SourceLine[]
  beforeYouMove: string[]
  vetoes: VetoLine[]
  stranded: { monthUsd: Decimal; totalUsd: Decimal } | null
  migration: { effortDays: [number, number, number]; dualRunDays: [number, number] } | null
}

export interface BreakEvenView {
  points: { k: number; present: Range; alt: Range }[]
  crossings: { k: number; altCheaperAbove: boolean }[]
  alwaysCheaper: 'alt' | 'present' | null
  vetoed: { kLo: number; kHi: number; vetoId: string; reason: string }[]
  today: number
  /** The last 12 weeks' traffic as multiples of today's; null until the API stores it. */
  range12w: [number, number] | null
  /** Traffic in six months at the measured trend, as a multiple of today's; null when unknown. */
  trend6m: number | null
}

/** One "What we couldn't see" row of a report. `key` is the row's stable key (ADR-024 §11), the
 *  same as the live `CouldntSee.key`, never a wording variant. A key can have two rows
 *  (ecs_schedules and its old-ARN line): match the live row by key and item text, then by key. */
export interface ReportCouldntSee {
  key: string
  item: string
}

/** What a label stands for when real names are off: `label` ("web service 1") is `name`. */
export interface LegendRow {
  label: string
  name: string
}

export interface ReportView {
  reportId: string
  createdAt: string
  sections: Record<'summary' | 'howItRuns' | 'tune' | 'otherWays' | 'couldntSee' | 'appendix', string>
  narrativeSource: Record<string, 'template' | 'llm'>
  modelId: string | null
  wordingNote: string | null
  /** `sections.couldntSee` as rows, each with its stable key. */
  couldntSee: ReportCouldntSee[]
  /** How to read a range. */
  rangeLegend: string
  /** Each label and the name it stands for; empty when real names are on. */
  legend: LegendRow[]
  diagramLink: string | null
}

// --- Build requests (Task 28) and drift (Task 37) ---------------------------------------------

export interface BuildRequest {
  id: string
  workloadId: string
  itemId: string
  status: 'open' | 'contacted' | 'closed'
  requestedAt: string
  /** The recommendation changed after the request: Cloudboosta will contact the customer. */
  changed: boolean
}

export interface DriftView {
  workloads: {
    workloadId: string
    /** The plan item id the check follows: the option id, or `option/variant` (PR #193). */
    optionId: string
    state: 'clear' | 'watching' | 'crossed'
    sinceDate: string
    /**
     * The last margin in percent, a decimal string already rounded by the API (half even, PR #193);
     * null while the recommendation is being checked by Cloudboosta (S47). Never re-rounded, and
     * the screens show no number from it (the badge says only that traffic changed).
     */
    marginPct: Decimal | null
  }[]
}

// --- Staff (Tasks 27, 28, 38): Cloudoptics staff with MFA; every read is in the tenant's audit log

export type ReviewStatus = 'pending' | 'approved' | 'rejected' | 'superseded'

/** One row of the review queue (`GET /v1/admin/costmap/reviews?status=`, oldest first). */
export interface ReviewSummary {
  reviewId: string
  workspaceName: string
  applicationName: string
  workloadId: string
  workloadLabel: string
  optionId: string
  optionTitle: string
  variant: string | null
  /** The plan item id (`report.pack.plan_item_id`), shared with build requests. */
  itemId: string
  createdAt: string
}

/** The option as the planner worked it out (staff see every number); the fields this page reads. */
export interface ReviewOption {
  optionId: string
  variant: string | null
  status: string
  listMonthUsd: Decimal | null
  effectiveMonthUsd: Decimal | null
  saving: Range | null
  oneOff: Range | null
  effortDays: [Decimal, Decimal, Decimal] | null
  confidence: string | null
  beforeYouMove: string[]
}

/**
 * One review (`GET /v1/admin/costmap/reviews/{id}`): the option, the workload's profile, the gate,
 * the customer pack's facts the wording may cite and the stored wording, as the customer will see
 * them once approved. `current` is false when the latest report no longer has this decision key:
 * a decision would be refused (409).
 */
export interface ReviewDetail extends ReviewSummary {
  status: ReviewStatus
  reportId: string | null
  current: boolean
  decidedByEmail: string | null
  decidedAt: string | null
  note: string | null
  gate: Gate
  option: ReviewOption | null
  /** The workload's latest measured profile (`map_profile.features`). */
  profile: Record<string, unknown> | null
  /** Fact id to value: a string, or a small object for a curve or a crossing. */
  facts: Record<string, unknown>
  /** Wording section id ("summary", "why:P-…") to its stored text. */
  narrative: Record<string, string>
}

export interface ReviewDecision {
  decision: 'approved' | 'rejected'
  /** Required, and not only spaces, for a rejection. */
  note: string | null
}

/** What `POST /v1/admin/costmap/reviews/{id}` answers. */
export interface Decided {
  reviewId: string
  status: 'approved' | 'rejected'
  decidedAt: string
}

/** A build request on the staff list (`GET /v1/admin/costmap/build-requests`, #199's
 *  review_routes `BuildRequestRow`, on main as 0297a64). */
export interface StaffBuildRequest {
  id: string
  workspaceName: string
  applicationName: string
  groupId: string
  workloadId: string
  workloadLabel: string
  itemId: string
  kind: 'option' | 'move'
  /** The catalogue's title, or the item id when the catalogue no longer has it. */
  itemTitle: string
  status: BuildRequest['status']
  requestedAt: string
  /** Who asked; null once that user is gone. */
  requestedByEmail: string | null
  changed: boolean
  changedAt: string | null
  /** When staff marked it contacted (migration 0096): null until then, on a request closed
   *  straight from open, and on one contacted before 0096 (not recorded). */
  contactedAt: string | null
  /** When staff closed it (0096): null while it isn't closed, and on one closed before 0096. */
  closedAt: string | null
  /** Who closed it, their sign-in email (0096; null as `closedAt`). Staff only: the customer's
   *  `BuildRequest` has none of these three. */
  closedByEmail: string | null
}

export type JudgeStatus = 'passed' | 'not_yet_passed' | 'failed'

/** `GET /v1/admin/costmap/acceptance` (Task 38, review_routes.Acceptance): counts only. */
export interface Acceptance {
  judgeA: { confirmed: number; judged: number; within: number; status: JudgeStatus }
  roundtrip: { pair: string; move: string | null; option: string | null; passed: boolean | null; errorShare: Decimal | null; runAt: string }[]
  backtest: {
    reported: number
    notEnoughHistory: number
    notComparable: number
    notComparableByReason: Record<string, number>
    other: number
    monthsBilled: number
    monthsBanded: number
    monthsInBand: number
    meanAbsError: Decimal | null
    stillHolds: number
    noLongerHolds: number
  }
  computeOptimizer: {
    compared: number
    comparedWorkloads: number
    agree: number
    byReason: Record<string, number>
    notCheckable: Record<string, number>
    skippedNotOptedIn: number
    unread: number
    unreadByReason: Record<string, number>
  }
  judgeD: { ciUrl: string }
  priceChecks: { optionId: string; region: string; runAt: string; reason: string }[]
  effortReports: { moveId: string; estimate: { low: Decimal; likely: Decimal; high: Decimal } | null; actualDays: Decimal }[]
}

// --- Questions 5 and 6 (Task 22) --------------------------------------------------------------

import type { GroupAnswers, YesNo } from './costmap'
export type { YesNo }

/** The answers as the API sends them once it has questions 5 and 6 (Task 22); the two are left out before. */
export type GroupAnswersDeploy = GroupAnswers & {
  /** Q-A5: can any running copy be replaced at any moment without losing data? */
  replaceable?: YesNo | null
  /** Q-A6: can users wait about a second on the first request after a quiet spell? */
  firstRequestDelay?: YesNo | null
}

// --- Team day rate (Task 20) ------------------------------------------------------------------

export const DAY_RATE_CURRENCIES = ['USD', 'NGN', 'GBP'] as const
export type DayRateCurrency = (typeof DAY_RATE_CURRENCIES)[number]

export interface DayRate {
  engineerDayCost: Decimal | null
  engineerDayCurrency: DayRateCurrency | null
}

// --- Calls ------------------------------------------------------------------------------------

/** The calls of plan Task 29. Every one answers 404 for a workspace without deployment advice. */
export interface DeployApi {
  getProfile(tenantId: string, groupId: string): Promise<ProfileView>
  getCloudWatch(tenantId: string, connectionId: string): Promise<CloudWatchOptIn>
  /** Admin: turn the reads on. Changes nothing in AWS. */
  acceptCloudWatch(tenantId: string, connectionId: string): Promise<CloudWatchOptIn>
  /** Admin: raise this month's read limit (never lower it). */
  raiseCloudWatchLimit(tenantId: string, connectionId: string, capMetrics: number): Promise<CloudWatchOptIn>
  getMoves(tenantId: string, groupId: string): Promise<MovesView>
  /** Member and up: records only, changes nothing in AWS. */
  markDone(tenantId: string, groupId: string, moveId: string, workloadId: string, done: boolean): Promise<void>
  getOptions(tenantId: string, groupId: string): Promise<OptionsView>
  getOptionDetail(tenantId: string, groupId: string, workloadId: string, optionId: string, variant: string | null): Promise<OptionDetail>
  getBreakEven(tenantId: string, groupId: string, workloadId: string, optionId: string, variant?: string | null): Promise<BreakEvenView>
  /** Named apart from the monthly `getReport`. */
  getDeployReport(tenantId: string, groupId: string): Promise<ReportView>
  runDeployReport(tenantId: string, groupId: string): Promise<void>
  requestBuild(tenantId: string, groupId: string, workloadId: string, itemId: string): Promise<BuildRequest>
  listBuildRequests(tenantId: string, groupId: string): Promise<BuildRequest[]>
  getDrift(tenantId: string, groupId: string): Promise<DriftView>
  // Staff only (platform admins with MFA).
  listDeployReviews(status: ReviewStatus): Promise<ReviewSummary[]>
  getDeployReview(reviewId: string): Promise<ReviewDetail>
  /** 409 when the review was already decided or its recommendation changed. */
  decideDeployReview(reviewId: string, body: ReviewDecision): Promise<Decided>
  listStaffBuildRequests(): Promise<StaffBuildRequest[]>
  /** One request by id, closed ones too (the email's link; review_routes `build_request_detail`).
   *  404 `BUILD_REQUEST_NOT_FOUND` once it is gone; 422 for an id that is not a request id. */
  getStaffBuildRequest(requestId: string): Promise<StaffBuildRequest>
  setBuildRequestStatus(requestId: string, status: 'contacted' | 'closed'): Promise<void>
  getAcceptance(): Promise<Acceptance>
}

/** The routes' path pieces, in one place so the demo and the HTTP client agree. */
export const deployPath = {
  profile: (t: string, g: string) => `/v1/tenants/${t}/map/applications/${g}/profile`,
  cloudwatch: (t: string, c: string) => `/v1/tenants/${t}/connections/${c}/map/cloudwatch`,
  cloudwatchAccept: (t: string, c: string) => `/v1/tenants/${t}/connections/${c}/map/cloudwatch/accept`,
  cloudwatchLimit: (t: string, c: string) => `/v1/tenants/${t}/connections/${c}/map/cloudwatch-limit`,
  moves: (t: string, g: string) => `/v1/tenants/${t}/map/applications/${g}/moves`,
  done: (t: string, g: string, m: string) => `/v1/tenants/${t}/map/applications/${g}/moves/${encodeURIComponent(m)}/done`,
  options: (t: string, g: string) => `/v1/tenants/${t}/map/applications/${g}/options`,
  optionDetail: (t: string, g: string, w: string, o: string, variant: string | null) =>
    `/v1/tenants/${t}/map/applications/${g}/options/${encodeURIComponent(w)}/${encodeURIComponent(o)}${variant ? `?variant=${encodeURIComponent(variant)}` : ''}`,
  breakEven: (t: string, g: string, w: string, o: string, variant?: string | null) =>
    `/v1/tenants/${t}/map/applications/${g}/options/${encodeURIComponent(w)}/${encodeURIComponent(o)}/break-even${variant ? `?variant=${encodeURIComponent(variant)}` : ''}`,
  report: (t: string, g: string) => `/v1/tenants/${t}/map/applications/${g}/report`,
  reportRun: (t: string, g: string) => `/v1/tenants/${t}/map/applications/${g}/report/run`,
  buildRequests: (t: string, g: string) => `/v1/tenants/${t}/map/applications/${g}/build-requests`,
  drift: (t: string, g: string) => `/v1/tenants/${t}/map/applications/${g}/drift`,
  reviews: (status: string) => `/v1/admin/costmap/reviews?status=${encodeURIComponent(status)}`,
  review: (id: string) => `/v1/admin/costmap/reviews/${encodeURIComponent(id)}`,
  staffBuildRequests: () => '/v1/admin/costmap/build-requests',
  staffBuildRequest: (id: string) => `/v1/admin/costmap/build-requests/${encodeURIComponent(id)}`,
  acceptance: () => '/v1/admin/costmap/acceptance',
}

/**
 * True when the API says this workspace does not have deployment advice (404 "Not available for
 * this workspace.") or the route does not exist yet. The screens then show nothing of it, so a
 * web deploy that comes before the API's, or a workspace that is not listed, never sees half a
 * feature.
 */
export function notAvailable(error: unknown): boolean {
  return error instanceof ApiError && error.status === 404
}

/** The 404 an application gets before its first report (PR #192 `REPORT_NOT_FOUND`): "Not available yet". */
export function reportNotYet(error: unknown): boolean {
  return error instanceof ApiError && error.status === 404 && error.message === 'Report not found'
}

/** The 404 for an application that is no longer in the cost map (PR #192 deploy_routes). */
export function groupGone(error: unknown): boolean {
  return error instanceof ApiError && error.status === 404 && error.message === 'Group not found'
}

/** The staff route's title for a request id it has no request for (review_routes
 *  `BUILD_REQUEST_NOT_FOUND`, read 24 Dec 2026): deleted with its workspace or application. */
export const BUILD_REQUEST_NOT_FOUND = 'Build request not found'

/** The 404 for a build request that no longer exists (not the 404 of deployment advice off). */
export function buildRequestGone(error: unknown): boolean {
  return error instanceof ApiError && error.status === 404 && error.message === BUILD_REQUEST_NOT_FOUND
}

/** The 404 every deployment route gives while deployment advice is off (PR #192 `NOT_AVAILABLE`). */
export function adviceOff(error: unknown): boolean {
  return error instanceof ApiError && error.status === 404 && error.message === 'Not available for this workspace.'
}

// --- Ranges for display (S44) -----------------------------------------------------------------

/** One displayed currency's whole minor units (cents, kobo). */
export interface MinorRange {
  currency: string
  /** True when the rate is an estimate from the feed (shown with "≈"). */
  approx: boolean
  p10: number
  p50: number
  p90: number
}

/** A range ready to show: one `MinorRange` per displayed currency (USD, local, or both). */
export interface DisplayRange {
  minor: MinorRange[]
}

export interface DisplayTable {
  rows: DisplayRange[]
  /** The API's total range for these rows, rounded once. Shown on its own line, never as a column total. */
  total: DisplayRange | null
}

/** A decimal's exact digits: "1.005000" is 1005000 × 10^-6. Numbers are read by their shortest text. */
function exactDecimal(x: Decimal | number): { m: bigint; s: number } | null {
  const match = /^([+-]?)(\d*)(?:\.(\d*))?(?:e([+-]?\d+))?$/i.exec(String(x).trim())
  if (!match || match[2]! + (match[3] ?? '') === '') return null
  let s = (match[3] ?? '').length - Number(match[4] ?? 0)
  let m = BigInt(match[2]! + (match[3] ?? ''))
  if (s < 0) {
    m *= 10n ** BigInt(-s)
    s = 0
  }
  return { m: match[1] === '-' ? -m : m, s }
}

/**
 * `amount × rate` in whole minor units (× 100), rounded half to even on the exact decimal digits:
 * never through a float, where 2.675 × 100 is 267.49999… ("$2.67"). Half to even is how the API
 * quantises (Python's Decimal default), so a figure reads the same on both sides.
 */
export function toMinor(amount: Decimal | number, rate: Decimal | number = 1): number {
  const a = exactDecimal(amount)
  const r = exactDecimal(rate)
  if (!a || !r) return Math.round(Number(amount) * Number(rate) * 100)
  const scaled = a.m * r.m * 100n
  const d = 10n ** BigInt(a.s + r.s)
  const abs = scaled < 0n ? -scaled : scaled
  let q = abs / d
  const twice = (abs % d) * 2n
  if (twice > d || (twice === d && q % 2n === 1n)) q += 1n
  if (q === 0n) return 0
  return Number(scaled < 0n ? -q : q)
}

function currencies(mode: CurrencyMode, fx: FxRate | null): { currency: string; rate: number; approx: boolean }[] {
  const usd = { currency: 'USD', rate: 1, approx: false }
  if (mode === 'usd' || fx === null) return [usd]
  const local = { currency: fx.currency, rate: fx.rate, approx: fx.estimated ?? false }
  return mode === 'local' ? [local] : [usd, local]
}

/**
 * Rounds ranges for display (S44, amendment X17, review I13).
 *
 * - Each row's low (P10), likely (P50) and high (P90) are rounded on their own, then low and high
 *   are held to the row's displayed likely amount, so low ≤ likely ≤ high after rounding.
 * - Nothing is shared out against a total and no column is added up: the median of the per-draw
 *   sums is not the sum of the medians, so a "total" row would be wrong or misleading.
 * - The total, when given, is the API's total range (worked out over every draw together), rounded
 *   once and held the same way. The screen shows it as its own line.
 *
 * `fx` is the rate the figures are shown at (units of local currency per US dollar); without it
 * every mode shows USD. Each displayed currency is rounded on its own.
 */
export function rangeTable(rows: Range[], total: Range | null, mode: CurrencyMode, fx: FxRate | null = null): DisplayTable {
  const shown = currencies(mode, fx)
  // Each of P10, P50 and P90 rounded alone, then low and high held to the displayed likely (S44).
  const one = (r: Range): DisplayRange => ({
    minor: shown.map((c) => {
      const p50 = toMinor(r.p50, c.rate)
      return { currency: c.currency, approx: c.approx, p10: Math.min(toMinor(r.p10, c.rate), p50), p50, p90: Math.max(toMinor(r.p90, c.rate), p50) }
    }),
  })
  return { rows: rows.map(one), total: total ? one(total) : null }
}

/** One amount in whole minor units as text: "$70.00", "≈₦112,917.50", or both joined by " · ". */
export function minorText(range: DisplayRange, key: 'p10' | 'p50' | 'p90', options: { abs?: boolean } = {}): string {
  return range.minor
    .map((m) => {
      const value = options.abs ? Math.abs(m[key]) : m[key]
      return `${m.approx ? '≈' : ''}${formatMoney(value / 100, m.currency)}`
    })
    .join(' · ')
}

/** Is the likely amount below zero in every displayed currency (a cost, not a saving)? */
export function isCost(range: DisplayRange): boolean {
  return range.minor.every((m) => m.p50 < 0)
}

/**
 * An exact USD amount for the CloudWatch charge (Q14): at least cents, and every decimal the API
 * sends, up to its six ("$0.0113", "$0.00028"). Four decimals rounded a small first build to "$0.0003".
 */
export function exactUsd(amount: Decimal | number): string {
  const n = Number(amount)
  const text = new Intl.NumberFormat('en', {
    style: 'currency',
    currency: 'USD',
    currencyDisplay: 'narrowSymbol',
    minimumFractionDigits: 2,
    maximumFractionDigits: 6,
  }).format(n)
  return text
}
