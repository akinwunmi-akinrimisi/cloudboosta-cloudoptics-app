// Plain words for the application screens (ADR-023 section 9). The server's own wording is
// shown as it comes for a refusal (409), since it says exactly what changed.

import type { GroupDetail, GroupMember, SplitRule } from '../../api/costmap'
import type { Confidence, DisplayRange, MoveStatus, PaybackRange, PillarEffect } from '../../api/deploy'
import { isCost, minorText } from '../../api/deploy'
import { ApiError } from '../../api/types'

/** Counts use the same locale as the money formatter (lib/currency.ts), so 1,234 reads like $1,234. */
export const num = (n: number) => n.toLocaleString('en')

export const plural = (n: number, one: string, many: string) => `${num(n)} ${n === 1 ? one : many}`

export function groupProblem(error: unknown): string {
  if (error instanceof ApiError) {
    if (error.status === 403) return 'You are not allowed to do this. Ask a workspace admin or member.'
    if (error.status === 404) return 'Cloudoptics could not find this group any more. Go back to Applications.'
    return error.message
  }
  return 'Something went wrong. Try again.'
}

const KIND: Record<string, string> = {
  alb: 'Load balancer',
  nlb: 'Load balancer',
  target_group: 'Target group',
  ec2_instance: 'Server (EC2)',
  ebs_volume: 'Disk (EBS)',
  elastic_ip: 'Elastic IP',
  asg: 'Scaling group',
  rds_instance: 'Database',
  rds_cluster: 'Database cluster',
  elasticache: 'Cache',
  dynamodb_table: 'DynamoDB table',
  lambda: 'Lambda function',
  ecs_service: 'ECS service',
  eks_cluster: 'EKS cluster',
  eks_nodegroup: 'EKS node group',
  sqs_queue: 'Queue (SQS)',
  sns_topic: 'Topic (SNS)',
  s3_bucket: 'Bucket (S3)',
  apigw_rest: 'API',
  apigw_http: 'API',
  cloudfront: 'CloudFront distribution',
  nat_gateway: 'NAT gateway',
  igw: 'Internet gateway',
  eigw: 'Egress-only internet gateway',
  vpce_gateway: 'Gateway endpoint',
  vpce_interface: 'Interface endpoint',
  tgw_attachment: 'Transit gateway attachment',
  vpc_peering: 'Peering connection',
  route53_zone: 'DNS zone',
}

export const kindLabel = (kind: string) => KIND[kind] ?? kind.replaceAll('_', ' ')

export const nodeName = (m: { name: string | null; shortId: string }) => m.name ?? m.shortId

/** Region / AZ / subnet type, or "couldn't check" when the route tables were not readable. */
export function where(m: GroupMember): string {
  const parts = [m.region ?? 'Global']
  if (m.az) parts.push(m.az)
  if (m.subnetType === 'unknown') parts.push("subnet type couldn't check")
  else if (m.subnetType) parts.push(`${m.subnetType} subnet`)
  return parts.join(' / ')
}

/** Where a suggestion came from, in one sentence. */
export function sourceLine(g: GroupDetail): string {
  const from = g.source
  switch (g.signal) {
    case 'stack':
      return `Suggested from your CloudFormation stack ${from ?? ''}`.trim()
    case 'tag':
      return from ? `Suggested from the tag ${from}` : 'Suggested from your tags'
    case 'awsApplication':
      return from ? `Suggested from your myApplications application ${from}` : 'Suggested from myApplications'
    case 'component':
      return from ? `Suggested from resources connected to ${from}` : 'Suggested from how your resources connect'
    case 'manual':
      return 'Made by you'
    case 'shared':
      return 'Used by more than one application. Cloudoptics keeps this group.'
  }
}

export const STATUS_LABEL: Record<GroupDetail['status'], string> = {
  suggested: 'To review',
  confirmed: 'Confirmed',
  rejected: 'Rejected',
}

// --- Costs (stage 3) --------------------------------------------------------------------------

/** The allocation rules' version the server uses (apps/api costmap/allocation.py). */
export const RULES_VERSION = 'a1'

/** The short name on the "How it's counted" button. */
export const RULE_LABEL: Record<SplitRule, string> = {
  own: 'Only this application',
  alb_requests: 'By requests',
  nat_enis: 'Estimate',
  even: 'Evenly',
  even_fallback: 'Evenly',
  aws_split: 'From AWS',
  custom: 'Set by your team',
  excluded_low_confidence: 'Possible use',
  unallocated: 'Not used by an application',
}

const isoDay = (iso: string) =>
  new Date(`${iso}T00:00:00Z`).toLocaleDateString('en-GB', { day: 'numeric', month: 'short', timeZone: 'UTC' })
const isoDayYear = (iso: string) =>
  new Date(`${iso}T00:00:00Z`).toLocaleDateString('en-GB', { day: 'numeric', month: 'short', year: 'numeric', timeZone: 'UTC' })
const sentence = (note: string) => `${note.charAt(0).toUpperCase()}${note.slice(1)}${note.endsWith('.') ? '' : '.'}`

export const SHARED_VPC_NAT =
  "If other AWS accounts send traffic through it (a shared VPC), the part we can't match to an application uses this estimate."

/** What the rule means, in one or two sentences, from the rule and the server's note. */
export function ruleText(rule: SplitRule | null, note: string | null): string {
  const n = note ?? ''
  switch (rule) {
    case 'own':
      return 'Only this application.'
    case 'alb_requests': {
      const dates = /(\d{4}-\d{2}-\d{2})\u2013(\d{4}-\d{2}-\d{2})/.exec(n)
      return dates
        ? `Split by requests to each target group, ${isoDay(dates[1]!)} to ${isoDayYear(dates[2]!)}.`
        : 'Split by requests to each target group.'
    }
    case 'nat_enis': {
      const count = /(\d+) of (\d+)/.exec(n)
      const here = count ? ` (${count[1]} of ${count[2]} here)` : ''
      return `Estimate: split by running network interfaces in subnets that use this NAT gateway${here}. ${SHARED_VPC_NAT}`
    }
    case 'aws_split':
      return n ? `From AWS split cost data. ${sentence(n)}` : 'From AWS split cost data.'
    case 'even': {
      const count = /between (\d+) applications/.exec(n)
      return count ? `Split evenly between ${count[1]} applications.` : 'Split evenly.'
    }
    case 'even_fallback':
      return n ? `Split evenly: ${n}${n.endsWith('.') ? '' : '.'}` : 'Split evenly.'
    case 'custom':
      return 'Set by your team.'
    case 'excluded_low_confidence':
      return 'Possible use, not counted.'
    case 'unallocated':
      return n ? `Kept in the Shared group: ${n}.` : 'Kept in the Shared group.'
    default:
      return n ? sentence(n) : 'Not counted yet.'
  }
}

export const OUT_OF_DATE =
  "Your split no longer matches the applications using this resource. We're using the default rule until you save a new one."

/** Usage groups (ADR-023 section 5) as the child line reads them. */
export const USAGE_GROUP: Record<string, string> = {
  compute: 'running time',
  storage: 'storage',
  data_processing: 'data processing',
  data_transfer: 'data transfer',
  requests: 'requests',
  other: 'other',
}

// --- Deployment advice (cost map S5b; ADR-024 §10, standard S45) -------------------------------
//
// Every customer string of the S5b screens lives here (and in the API's copy module). Plain words:
// "likely", "low", "high", "range"; "couldn't check", never "missing"; an estimate says "our
// estimate". `words.deploy.test.ts` and `npm run size` look for the words we never use on screen.

export const DEPLOY = {
  // Range words (S44)
  low: 'low',
  likely: 'likely',
  high: 'high',
  range: 'range',
  estimateDays: 'our estimate, engineer-days',
  couldntCheck: "couldn't check",
  notAnswered: 'Not answered yet',
  colMove: 'Move',
  colLow: 'Low',
  colLikely: 'Likely',
  colHigh: 'High',
  savingTableName: 'Saving by move, a month',
  savingTableCaption: 'Saving by move, a month: low, likely and high',
  dayRateSaved: 'Saved.',
  dayRateCleared: 'Cleared.',
  dayRateNeedAmount: 'Enter an amount above zero.',
  saveFailed: 'Could not save. Try again.',
  noPayback: "doesn't pay back",
  /** "All tune moves together: likely $95.00, between $50.00 and $130.00 a month". */
  totalLine: (saving: string) => `All tune moves together: ${saving}`,
  notInTotal: 'Not included in "All tune moves together".',
  notInTotalShort: 'not in the total',

  // Review gate (S47)
  beingChecked: 'Being checked by Cloudboosta',
  /** A recommendation Cloudboosta's review turned down: no numbers, plan or chart (PR #192). */
  notRecommended: "Not recommended after Cloudboosta's review",
  reviewed: 'Reviewed by Cloudboosta',

  // Advisory and build (AC8)
  advisory: 'Your team builds it from this plan',
  askToBuild: 'Ask Cloudboosta to build this',
  askToBuildNote: 'A separate paid project. Cloudoptics never changes anything in your account.',
  changedAfterAsking: 'This recommendation changed after you asked. Cloudboosta will contact you',

  // CloudWatch
  paused: "Paused: this month's CloudWatch read limit is reached",

  // Application page: the panels
  howItRunsTitle: 'How it runs',
  tuneTitle: 'Tune what you have',
  tuneIntro:
    "Changes to how you run it today. Each card is our estimate. Nothing here changes anything in your account.",
  clearAnswer: 'Clear answer',
  clearAnswerFor: (n: number) => `Clear answer to question ${n}`,
  moreQuestions: 'Moves that replace servers need question 5.',

  // Day rate (Settings)
  dayRateTitle: 'Team day rate',
  dayRateNote: 'We use this only to show payback. There is no default.',
  dayRateLink: "Add your team's day rate to see payback",
  dayRateAmount: 'Cost of one engineer-day',
  dayRateCurrency: 'Currency',
  dayRateClear: 'Clear',
  dayRateNone: 'Not set',
  dayRateSave: 'Save day rate',
  adminOnlyDayRate: 'Only an admin can change the team day rate.',

  // Mark as done
  markDone: 'Mark as done',
  markedDone: 'Done',
  markUndone: 'Mark as not done',
  viewerCannotMark: 'Only members and admins can mark a move as done.',
  doneNote: 'This only records that your team did it. Cloudoptics never changes anything in your account.',
} as const

// --- How it runs ---------------------------------------------------------------------------------

export const HOW = {
  notEnoughHistory: 'Not enough history yet: we need 28 days to judge how this runs.',
  weeklyShape: 'Weekly shape',
  weeklyIntro: 'Traffic by day and hour, compared with its average. Darker means busier.',
  tableToggle: 'Show every hour as a table',
  tableCaption: 'Traffic by day and hour, as a share of its average',
  hourHeader: 'Hour',
  axisHours: 'Hour of the day',
  busiestIs: (pct: number) => `The busiest hour is ${pct}% of the average.`,
  rateTitle: 'How busy it gets',
  rateUnit: 'requests a minute',
  typical: 'Typical',
  busy: 'Busy',
  busiestMinute: 'Busiest minute',
  quiet: 'Quiet hours',
  thisMonth: (usd: string, reads: string, cap: string) =>
    `This month: ${usd} for ${reads} reads, of a monthly limit of ${cap}. Our estimate, in US dollars, on your AWS bill.`,
  busyShareKnown: (words: string) => `It is ${words}.`,
  busyShareUnknown: (couldnt: string) => `Busy share: ${couldnt}.`,
  quietShare: (pct: number) => `Quiet hours: ${pct}% of hours.`,
  noTraffic: 'No traffic in the last 30 days.',
  scalingTitle: 'Scaling settings we read',
  noScaling: "We couldn't read the scaling settings.",
  couldntCheckTitle: "What we couldn't check",
  nothingCouldntCheck: 'Nothing to report.',
  overLimit: "Couldn't check: over the profiling limit. The most costly workloads are profiled first.",
  tiersTitle: 'How fresh the data is',
  chargeTitle: 'CloudWatch charge',
  chargeNone: 'Cloudoptics has not read CloudWatch for this application yet.',
  loading: 'Loading…',
} as const

export const DAYS = ['Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday', 'Sunday'] as const
export const DAY_SHORT = ['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun'] as const

/** Short day names for the drawing's axis. */
export const DAYS_SHORT = ['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun'] as const
export const AXIS_HOURS = [0, 6, 12, 18] as const

export const hourLabel = (h: number) => `${String(h).padStart(2, '0')}:00`

/** "busy about a third of the time", from 0 to 1. */
export function busyWords(share: number): string {
  const bands: [number, string][] = [
    [0.08, 'busy only a small part of the time'],
    [0.2, 'busy about a tenth of the time'],
    [0.29, 'busy about a quarter of the time'],
    [0.42, 'busy about a third of the time'],
    [0.58, 'busy about half of the time'],
    [0.7, 'busy about two thirds of the time'],
    [0.85, 'busy about three quarters of the time'],
  ]
  for (const [upTo, text] of bands) if (share < upTo) return text
  return 'busy nearly all of the time'
}

const TIER: Record<string, string> = { H: 'Hourly history', D: 'Daily update', F: 'Fine detail (by the minute)' }

export const tierLabel = (key: string) => TIER[key] ?? key

export function shortDay(iso: string): string {
  const day = iso.slice(0, 10)
  return new Date(`${day}T00:00:00Z`).toLocaleDateString('en-GB', { day: 'numeric', month: 'short', year: 'numeric', timeZone: 'UTC' })
}

export const historyShort = (days: number) => `${num(days)} ${days === 1 ? 'day' : 'days'} of history`

export const perMinute = (n: number) =>
  n >= 100 ? num(Math.round(n)) : n >= 1 ? n.toFixed(1).replace(/\.0$/, '') : n.toFixed(2)

export function weeklyDescription(weekly: number[]): string {
  let hi = 0
  let lo = 0
  weekly.forEach((v, i) => {
    if (v > weekly[hi]!) hi = i
    if (v < weekly[lo]!) lo = i
  })
  const at = (i: number) => `${DAYS[Math.floor(i / 24)]} ${hourLabel(i % 24)}`
  return `Weekly shape of the traffic. Busiest: ${at(hi)}. Quietest: ${at(lo)}. The table after it has every hour.`
}

// --- CloudWatch opt-in --------------------------------------------------------------------------

export const OPT_IN = {
  entry: 'Turn on traffic reading',
  entryOn: 'Traffic reading is on',
  title: 'Let Cloudoptics read your traffic',
  intro:
    "To show how each application runs, Cloudoptics reads traffic and CPU numbers from CloudWatch in your account. AWS charges for these reads, and the charge appears on your AWS bill, not ours.",
  // The estimate is an upper bound (review M2): "at most", never "about".
  firstBuild: 'First build (once), at most',
  month: 'Each month after that, at most',
  priceDate: 'Price read on',
  limit: 'Monthly read limit',
  limitHow:
    'If the limit is reached, reads pause until next month and the last picture stays. An admin can raise the limit here at any time.',
  raiseLabel: 'New monthly limit',
  raiseButton: 'Raise the limit',
  raiseNote: 'You can raise the limit, never lower it. The most is ten times the planned monthly reads.',
  checkbox: (monthUsd: string) => `I understand this adds at most ${monthUsd} a month to our AWS bill`,
  accept: 'Accept and turn on',
  cancel: 'Cancel',
  close: 'Done',
  adminOnly: 'Only an admin can turn this on',
  couldntRead: "We couldn't read the price, so this can't be turned on yet.",
  capInvalid: (above: string, most: string) => `Enter a whole number above ${above} and at most ${most}.`,
  needCheckbox: 'Tick the box to turn this on',
  accepted: (when: string) => `On since ${when}.`,
  reads: (n: number) => `${num(n)} reads`,
  dollars: 'US dollars',
  failed: 'Cloudoptics could not save this. Try again.',
  saved: 'Saved.',
} as const

// --- Tune what you have ------------------------------------------------------------------------

export const TUNE = {
  empty: 'No tune moves to show for this application yet.',
  loading: 'Loading…',
  pillarsTitle: 'Effect on the six pillars of a well-architected workload',
  pillarHeader: 'Pillar',
  effectHeader: 'Effect',
  reasonHeader: 'Why',
  stepsTitle: 'Steps',
  iacTitle: 'Template',
  copy: 'Copy',
  copied: 'Copied',
  copyFailed: "Couldn't copy. Select the text and copy it by hand.",
  rollbackTitle: 'How to go back',
  sourcesTitle: 'Where this comes from',
  waTitle: 'Well-Architected guidance',
  beforeTitle: 'Before you change anything',
  saving: 'Saving',
  savingLine: (text: string) => `Saving: ${text}.`,
  readOn: (day: string) => `Read on ${day}`,
  effort: 'Effort',
  payback: 'Payback',
  confidence: 'Confidence',
  details: 'Show the details',
  gateFailed: "We couldn't check our model against your bill for this application, so only bill-based moves are worked out.",
} as const

export const EFFECT_TEXT: Record<PillarEffect, string> = { better: 'Better', same: 'About the same', worse: 'Worse' }
export const EFFECT_MARK: Record<PillarEffect, string> = { better: '+', same: '=', worse: '−' }

export const CONFIDENCE_TEXT: Record<Confidence, string> = {
  high: 'High confidence',
  medium: 'Medium confidence',
  low: 'Low confidence',
}

export const MOVE_STATUS: Record<MoveStatus, string> = {
  recommended: 'Recommended',
  listed: 'Listed, not recommended',
  blocked: 'Not possible here',
  couldnt_check: "Couldn't check",
  couldnt_price: "Couldn't price",
}

export const FIX_TEXT = {
  update_access: 'Update Cloudoptics access to 2.3.0',
  answer_q5: 'Answer question 5',
  answer_q6: 'Answer question 6',
  raise_limit: 'Raise the monthly read limit',
  askToAnswer: (n: 5 | 6) => `Ask a member or an admin to answer question ${n}.`,
  day_rate: "Add your team's day rate",
} as const

/** "What we couldn't see" links for deployment advice (ADR-024 section 11; the API's `link`). */
export const COULDNT_SEE_LINK = {
  computeOptimizer: 'How to turn on Compute Optimizer',
  newTab: '(opens in a new tab)',
} as const

/** AWS's own page on opting in to Compute Optimizer (read 22 Dec 2026). */
export const COMPUTE_OPTIMIZER_URL = 'https://docs.aws.amazon.com/compute-optimizer/latest/ug/getting-started.html'

const months = (x: string) => {
  const n = Number(x)
  return n < 10 ? n.toFixed(1).replace(/\.0$/, '') : String(Math.round(n))
}

/** "pays back in about 5 months (between 3 and 9)"; "doesn't pay back" when it never does. */
export function paybackText(p: PaybackRange): string {
  if (p.p50 === null) return DEPLOY.noPayback
  const likely = `${months(p.p50)} ${months(p.p50) === '1' ? 'month' : 'months'}`
  const low = p.p10 === null ? null : months(p.p10)
  if (p.p90 === null) return `Likely pays back in about ${likely}. At the slow end it ${DEPLOY.noPayback}.`
  return low === months(p.p90)
    ? `Likely pays back in about ${likely}.`
    : `Likely pays back in about ${likely} (between ${low ?? '0'} and ${months(p.p90)} months).`
}

export function effortText(days: [number, number, number]): string {
  const [lo, likely, hi] = days
  const n = (x: number) => String(Number(x.toFixed(1)))
  return `${n(likely)} engineer-${n(likely) === '1' ? 'day' : 'days'} (between ${n(lo)} and ${n(hi)}), our estimate`
}

/**
 * A saving in words: "likely $70.00, between $40.00 and $95.00 a month"; a cost reads "costs $12.00
 * more a month" (S44). `range` comes from `rangeTable`, so its amounts are already ordered.
 */
export function savingText(range: DisplayRange): string {
  if (isCost(range)) {
    const worst = minorText(range, 'p10', { abs: true })
    const bestPositive = range.minor.every((m) => m.p90 >= 0)
    const best = bestPositive ? 'a saving of ' + minorText(range, 'p90') : `${minorText(range, 'p90', { abs: true })} more`
    return `costs ${minorText(range, 'p50', { abs: true })} more a month (between ${worst} more and ${best})`
  }
  const bound = (key: 'p10' | 'p90') =>
    range.minor.every((m) => m[key] < 0) ? `a cost of ${minorText(range, key, { abs: true })}` : minorText(range, key)
  return `likely ${minorText(range, 'p50')}, between ${bound('p10')} and ${bound('p90')} a month`
}

/** For the table: the three amounts as separate cells. */
export function rangeCells(range: DisplayRange): [string, string, string] {
  return [minorText(range, 'p10'), minorText(range, 'p50'), minorText(range, 'p90')]
}

export const deployProblem = (error: unknown): string =>
  error instanceof ApiError && error.status === 403
    ? 'You are not allowed to do this. Ask a workspace admin.'
    : error instanceof ApiError && error.status === 409
      ? error.message
      : 'Something went wrong. Try again.'

// --- Questions 5 and 6 (exact copy of plan Task 22) --------------------------------------------

export const EXTRA_QUESTIONS = [
  {
    key: 'replaceable',
    legend: 'Can any running copy of this app be replaced at any moment without losing data?',
    why: "Why we ask: Whether a server keeps data on its own disk or in memory can't be seen from settings or metrics. A wrong guess could lose data.",
  },
  {
    key: 'firstRequestDelay',
    legend: 'Can users wait about a second on the first request after a quiet spell?',
    why: 'Why we ask: Some ways of running an app take up to a second to wake up after a quiet spell. No metric shows whether your users can wait.',
  },
] as const

export const YES_NO_OPTIONS: ['yes' | 'no' | 'dont_know', string][] = [
  ['yes', 'Yes'],
  ['no', 'No'],
  ['dont_know', "Don't know"],
]
