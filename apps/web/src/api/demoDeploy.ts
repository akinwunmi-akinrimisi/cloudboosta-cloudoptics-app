// Sample data for deployment advice (cost map S5b) in the public demo, and the source of truth for
// the screens until the API's captures exist (PR 3, 7, 8, 9). Three sample applications, each
// showing a different case:
//   - "Shop" (servers behind a load balancer): tune moves M14 and M18 are recommended, M17 can't
//     be checked until question 5 is answered, and option M24 is approved by Cloudboosta.
//   - "Orders API" (Lambda): option M26 is recommended but still being checked by Cloudboosta, so
//     it has no number (S47). Only 19 days of history: "not enough history".
//   - "Legacy site" (App Runner): M31 is shown although it costs more (a status-driven move), and
//     M32 (static content to S3 and CloudFront). Its access template is older than 2.3.0.
// Nothing here is a price list: the figures are made up to show the screens.

import type {
  BreakEvenView,
  BuildRequest,
  CloudWatchOptIn,
  DriftView,
  MoveCard,
  MovesView,
  OptionDetail,
  OptionRow,
  OptionsView,
  PillarLine,
  ProfileView,
  Range,
  ReportView,
  WorkloadProfile,
} from './deploy'
import { ApiError } from './types'

export type DemoApp = 'shop' | 'orders' | 'legacy'

/** Which sample application a group is: by its name, else the legacy site. */
export function demoAppFor(name: string): DemoApp {
  const n = name.toLowerCase()
  if (n.includes('shop')) return 'shop'
  if (n.includes('order')) return 'orders'
  return 'legacy'
}

/** What the demo remembers about deployment advice (kept with the demo's other state). */
export interface DemoDeployState {
  /** By connection id. */
  cloudwatch: Record<string, { acceptedAt: string | null; capMetrics: number }>
  /** `${groupId}|${workloadId}|${moveId}` → done. */
  done: Record<string, boolean>
  /** By group id. */
  builds: Record<string, BuildRequest[]>
}

export const emptyDeployState = (): DemoDeployState => ({ cloudwatch: {}, done: {}, builds: {} })

const READ_ON = '2026-12-18'
const CREATED = '2026-12-19T05:12:00Z'
const COST_GUIDE = 'https://docs.aws.amazon.com/wellarchitected/latest/cost-optimization-pillar/welcome.html'

const r = (p10: number, p50: number, p90: number): Range => ({ p10: p10.toFixed(2), p50: p50.toFixed(2), p90: p90.toFixed(2) })

const PILLAR_NAMES = ['Operational excellence', 'Security', 'Reliability', 'Performance efficiency', 'Cost optimisation', 'Sustainability']

function pillars(scores: number[], reasons: string[]): PillarLine[] {
  return PILLAR_NAMES.map((pillar, i) => ({
    pillar,
    effect: scores[i]! > 0 ? 'better' : scores[i]! < 0 ? 'worse' : 'same',
    reason: reasons[i]!,
  }))
}

// --- Profiles --------------------------------------------------------------------------------

/** A week of traffic as a share of its average: busy by day, quiet at night, quieter at weekends. */
function weekShape(weekend: number, night: number): number[] {
  const raw: number[] = []
  for (let day = 0; day < 7; day++) {
    for (let hour = 0; hour < 24; hour++) {
      const daytime = Math.max(0, Math.sin(((hour - 6) / 24) * 2 * Math.PI))
      raw.push((night + (1 - night) * daytime) * (day >= 5 ? weekend : 1))
    }
  }
  const mean = raw.reduce((a, b) => a + b, 0) / raw.length
  return raw.map((v) => Math.round((v / mean) * 1000) / 1000)
}

const FEATURES = {
  shop: {
    reqMonth: 4_210_000,
    rateP50M: 96.5,
    rateP95M: 410,
    rateMaxM: 1320,
    busyShare: 0.34,
    peakToMeanH: 2.6,
    zeroHourShare: 0,
    quietHourShare: 0.12,
    weekendRatio: 0.55,
  },
  orders: {
    reqMonth: 880_000,
    rateP50M: 4.2,
    rateP95M: 120,
    rateMaxM: 640,
    busyShare: 0.09,
    peakToMeanH: 6.1,
    zeroHourShare: 0.31,
    quietHourShare: 0.52,
    weekendRatio: 0.3,
  },
  legacy: {
    reqMonth: 61_000,
    rateP50M: 0.4,
    rateP95M: 3.5,
    rateMaxM: 18,
    busyShare: 0.62,
    peakToMeanH: 1.4,
    zeroHourShare: 0.02,
    quietHourShare: 0.1,
    weekendRatio: 0.9,
  },
} as const

const WORKLOADS: Record<DemoApp, { id: string; kind: string; label: string }> = {
  shop: { id: 'w-shop-web', kind: 'asg', label: 'shop-web' },
  orders: { id: 'w-orders-fn', kind: 'lambda', label: 'orders-api' },
  legacy: { id: 'w-legacy-site', kind: 'apprunner_svc', label: 'legacy-site' },
}

/** The names the demo screens use for each sample application. */
export const DEMO_APP_NAME: Record<DemoApp, string> = { shop: 'Shop', orders: 'Orders API', legacy: 'Legacy site' }

function workload(app: DemoApp): WorkloadProfile {
  const w = WORKLOADS[app]
  const base = {
    workloadId: w.id,
    kind: w.kind,
    label: DEMO_APP_NAME[app],
    features: { ...FEATURES[app], weekly: weekShape(FEATURES[app].weekendRatio, app === 'orders' ? 0.05 : 0.3) },
    tierDates: { H: '2026-12-19', D: '2026-12-19', F: '2026-12-14' },
    overLimit: false,
  }
  if (app === 'shop') {
    return {
      ...base,
      historyDays: 41,
      couldntCheck: [],
      scaling: [
        { label: 'Servers (minimum / maximum)', value: '4 / 12' },
        { label: 'Scaling policy', value: 'Step scaling' },
        { label: 'Scheduled changes', value: 'None' },
        { label: 'Start-up warmup', value: 'Not set' },
      ],
    }
  }
  if (app === 'orders') {
    return {
      ...base,
      historyDays: 19,
      couldntCheck: [
        {
          key: 'lambda_memory',
          item: 'Memory and timeout of the function',
          detail: 'Not read, because these settings can hold secrets. We worked out memory from your bill.',
          fix: null,
        },
      ],
      scaling: [{ label: 'Provisioned concurrency', value: 'None' }],
    }
  }
  return {
    ...base,
    historyDays: 63,
    couldntCheck: [
      {
        key: 'scaling_template_too_old',
        item: 'Scaling settings',
        detail: 'Cloudoptics access is older than 2.3.0, so we could not read how this service scales.',
        fix: 'update_access',
      },
    ],
  }
}

export function demoProfile(app: DemoApp, cap = 3240): ProfileView {
  return {
    workloads: [workload(app)],
    cloudwatch: { monthUsd: '0.0113', metricsThisMonth: 1080, capMetrics: cap, paused: false },
  }
}

export function demoCloudWatch(state: DemoDeployState['cloudwatch'][string] | undefined): CloudWatchOptIn {
  return {
    accepted: state?.acceptedAt != null,
    acceptedAt: state?.acceptedAt ?? null,
    firstBuildMetrics: 2800,
    monthlyMetrics: 1080,
    capMetrics: state?.capMetrics ?? 3240,
    ratePer1000Usd: '0.0100',
    firstBuildUsd: '0.0280',
    monthUsd: '0.0108',
    priceDate: '2026-12-11',
    couldntPrice: null,
  }
}

// --- Moves ------------------------------------------------------------------------------------

function m14(): MoveCard {
  return {
    itemId: 'M14',
    moveId: 'M14',
    title: 'Scheduled scaling for the daily and weekly shape',
    status: 'recommended',
    reason: 'Traffic follows a steady daily and weekly shape, so servers can be added before the busy hours and removed after.',
    fix: null,
    saving: r(40, 70, 95),
    oneOff: r(0, 0, 0),
    payback: { p10: '0', p50: '0', p90: '0' },
    effortDays: [0.5, 1, 2],
    confidence: 'high',
    pillars: pillars(
      [1, 0, 1, 1, 1, 1],
      [
        'A written schedule is easier to review than reactions to alarms.',
        'No change.',
        'Capacity is ready before the traffic arrives.',
        'Fewer slow moments while new servers start.',
        'Fewer idle servers overnight and at weekends.',
        'Less unused capacity running.',
      ],
    ),
    waIds: [{ id: 'COST06-BP03', title: 'Cost optimisation: match supply to demand', url: COST_GUIDE }],
    steps: [
      'Open the scaling group and list its current scheduled actions (there are none).',
      'Add one scheduled action for the start of the working day and one for the evening.',
      'Watch the first week of traffic and adjust the times.',
    ],
    iac:
      'Resources:\n  MorningScaleUp:\n    Type: AWS::AutoScaling::ScheduledAction\n    Properties:\n      AutoScalingGroupName: shop-web\n      MinSize: 6\n      Recurrence: "0 6 * * 1-5"',
    rollback: ['Delete the two scheduled actions. The scaling group goes back to the minimum it has today (4).'],
    sources: [
      {
        title: 'Scheduled scaling for Amazon EC2 Auto Scaling',
        url: 'https://docs.aws.amazon.com/autoscaling/ec2/userguide/ec2-auto-scaling-scheduled-scaling.html',
        readOn: READ_ON,
      },
    ],
    beforeYouMove: [],
    done: false,
    requested: false,
  }
}

function m18(): MoveCard {
  return {
    ...m14(),
    itemId: 'M18',
    moveId: 'M18',
    title: 'Right-size the minimum capacity',
    reason: 'The group never needs all 4 servers at its quietest hour.',
    saving: r(12, 25, 38),
    effortDays: [0.5, 0.5, 1],
    confidence: 'medium',
    payback: { p10: '0', p50: '0', p90: '0' },
    pillars: pillars(
      [0, 0, -1, 0, 1, 1],
      ['No change.', 'No change.', 'Less spare capacity if a server fails at night.', 'No change.', 'One server fewer overnight.', 'Less unused capacity running.'],
    ),
    steps: ['Lower the group minimum from 4 to 3.', 'Keep an eye on the first quiet night.'],
    iac: null,
    rollback: ['Put the minimum back to 4.'],
    sources: [
      {
        title: 'Set scaling limits for your Auto Scaling group',
        url: 'https://docs.aws.amazon.com/autoscaling/ec2/userguide/asg-capacity-limits.html',
        readOn: READ_ON,
      },
    ],
    beforeYouMove: ['Check that a single server can carry your quietest hour.'],
  }
}

function m17(): MoveCard {
  return {
    itemId: 'M17',
    moveId: 'M17',
    title: 'Mixed instances with Spot above an On-Demand base',
    status: 'couldnt_check',
    reason: "Spot servers can be taken away at short notice, so this needs to know whether a running copy can be replaced at any moment.",
    fix: 'answer_q5',
    saving: null,
    oneOff: null,
    payback: null,
    effortDays: null,
    confidence: null,
    pillars: [],
    waIds: [],
    steps: [],
    iac: null,
    rollback: [],
    sources: [],
    beforeYouMove: [],
    done: false,
    requested: false,
  }
}

function m21(): MoveCard {
  return {
    ...m17(),
    itemId: 'M21',
    moveId: 'M21',
    title: 'Lambda provisioned concurrency: right-size or schedule',
    status: 'listed',
    reason: 'This function does not use provisioned concurrency, so there is nothing to right-size.',
    fix: null,
  }
}

export function demoMoves(app: DemoApp, done: (moveId: string) => boolean, requested: (id: string) => boolean): MovesView {
  const w = WORKLOADS[app]
  const cards = app === 'shop' ? [m14(), m18(), m17()] : app === 'orders' ? [m21()] : []
  const moves = cards.map((c) => ({ ...c, done: done(c.moveId), requested: requested(c.moveId) }))
  return {
    reportId: `rep-${app}`,
    createdAt: CREATED,
    gate: { status: 'passed', epsPct: '2.1', message: 'Our model of this application is within 5% of your bill.' },
    workloads: [{ workloadId: w.id, label: DEMO_APP_NAME[app], moves }],
    totals:
      app === 'shop'
        ? { tuneSaving: r(50, 95, 130), presentMonthUsd: '640.00', afterTune: r(510, 545, 590) }
        : null,
  }
}

// --- Options ----------------------------------------------------------------------------------

const BLANK_ROW = {
  oneOff: null,
  payback: null,
  effortDays: null,
  confidence: null,
  beforeYouMove: [] as string[],
}

function options(app: DemoApp, requested: (id: string) => boolean): OptionRow[] {
  void requested
  if (app === 'shop') {
    return [
      {
        itemId: 'ecs_fargate',
        optionId: 'ecs_fargate',
        title: 'ECS on Fargate',
        moveId: 'M24',
        variant: null,
        status: 'recommended',
        review: 'approved',
        listMonthUsd: '640.00',
        effectiveMonthUsd: '545.00',
        saving: r(110, 180, 240),
        oneOff: r(900, 1400, 2100),
        payback: { p10: '4.5', p50: '7.8', p90: '12' },
        effortDays: [6, 10, 18],
        confidence: 'medium',
        reason: 'At your traffic, paying per task is likely to cost less than keeping servers running.',
        beforeYouMove: ['Check that nothing writes to the servers’ own disks.', 'Run both side by side for about a week.'],
      },
      {
        itemId: 'lambda_event',
        optionId: 'lambda_event',
        title: 'Lambda behind the load balancer',
        moveId: 'M25',
        variant: null,
        status: 'blocked',
        review: null,
        listMonthUsd: null,
        effectiveMonthUsd: null,
        saving: null,
        ...BLANK_ROW,
        reason: "Not possible here: a running copy can't be replaced at any moment without losing data (question 5).",
      },
      // PR #192's fix round: a recommendation Cloudboosta's review turned down. It stays
      // "recommended" in the plan, as the API sends it: the review withholds it. No numbers, plan
      // or wording, and its reason is the label.
      {
        itemId: 'ecs_express_mode',
        optionId: 'ecs_express_mode',
        title: 'ECS Express Mode',
        moveId: 'M24',
        variant: null,
        status: 'recommended',
        review: 'rejected',
        listMonthUsd: null,
        effectiveMonthUsd: null,
        saving: null,
        ...BLANK_ROW,
        reason: "Not recommended after Cloudboosta's review",
      },
    ]
  }
  if (app === 'orders') {
    return [
      {
        itemId: 'ecs_fargate',
        optionId: 'ecs_fargate',
        title: 'ECS on Fargate',
        moveId: 'M26',
        variant: null,
        status: 'recommended',
        review: 'pending',
        listMonthUsd: null,
        effectiveMonthUsd: null,
        saving: null,
        ...BLANK_ROW,
        reason: null,
      },
      // PR 10b: a listed row that costs more and doesn't pay back (sorts after the recommendation).
      {
        itemId: 'lambda_managed_instances',
        optionId: 'lambda_managed_instances',
        title: 'Lambda Managed Instances',
        moveId: 'M27',
        variant: null,
        status: 'listed',
        review: null,
        listMonthUsd: '150.00',
        effectiveMonthUsd: '150.00',
        saving: r(-45, -30, -12),
        oneOff: r(300, 500, 900),
        payback: { p10: null, p50: null, p90: null },
        effortDays: [2, 3, 6],
        confidence: 'medium',
        reason: "At today's traffic this costs more than how the app runs now.",
        beforeYouMove: ['Check that your function can safely handle several requests at once in one environment.'],
      },
    ]
  }
  return [
    {
      itemId: 'ecs_express_mode',
      optionId: 'ecs_express_mode',
      title: 'ECS Express Mode',
      moveId: 'M31',
      variant: null,
      status: 'recommended',
      review: 'approved',
      listMonthUsd: '58.00',
      effectiveMonthUsd: '58.00',
      saving: r(-30, -12, 4),
      oneOff: r(600, 900, 1500),
      payback: { p10: null, p50: null, p90: null },
      effortDays: [4, 6, 10],
      confidence: 'medium',
      reason: 'AWS has closed App Runner to new customers. Moving costs a little more, and keeps you on a service AWS is still building.',
      beforeYouMove: ['Plan the move before AWS retires the service you use today.'],
    },
    {
      itemId: 's3_cloudfront',
      optionId: 's3_cloudfront',
      title: 'Static files from S3 and CloudFront',
      moveId: 'M32',
      variant: null,
      status: 'recommended',
      review: 'approved',
      listMonthUsd: '58.00',
      effectiveMonthUsd: '58.00',
      saving: r(6, 14, 22),
      oneOff: r(100, 200, 400),
      payback: { p10: '4.5', p50: '14', p90: '28' },
      effortDays: [1, 2, 4],
      confidence: 'high',
      reason: 'Most of what the site serves is files that do not change.',
      beforeYouMove: [],
    },
  ]
}

export function demoOptions(app: DemoApp): OptionsView {
  const w = WORKLOADS[app]
  return {
    reportId: `rep-${app}`,
    gate: { status: 'passed', epsPct: '2.1', message: 'Our model of this application is within 5% of your bill.' },
    workloads: [
      {
        workloadId: w.id,
        label: DEMO_APP_NAME[app],
        tunedPresentMonthUsd: app === 'shop' ? '545.00' : app === 'orders' ? '120.00' : '58.00',
        options: options(app, () => false),
      },
    ],
    known: [
      { title: 'AWS Elastic Beanstalk', whyNot: 'Not assessed: it adds a management layer over services we already compare.' },
      { title: 'Amazon Lightsail', whyNot: 'Not assessed: it is built for small single-server sites, not an application like this.' },
      { title: 'Fargate Spot', whyNot: 'Not assessed: we have no confirmed source for its price.' },
    ],
  }
}

/**
 * The row the API shows in full (deploy_routes `_option_of`): the given variant, or the first; 404
 * "Workload not found" for another workload, "Option not found" for one not in the report or held
 * back by Cloudboosta's review (pending or rejected, S47).
 */
function shownRow(app: DemoApp, workloadId: string, optionId: string, variant: string | null): OptionRow {
  if (workloadId !== WORKLOADS[app].id) throw new ApiError(404, 'Workload not found')
  const row = options(app, () => false).find((o) => o.optionId === optionId && (variant === null || (o.variant ?? '') === variant))
  if (!row || row.review === 'pending' || row.review === 'rejected') throw new ApiError(404, 'Option not found')
  return row
}

/** The detail of one option (404 as the API: `shownRow`). */
export function demoOptionDetail(app: DemoApp, workloadId: string, optionId: string, variant: string | null): OptionDetail {
  const row = shownRow(app, workloadId, optionId, variant)
  const move = m14()
  return {
    row,
    moveId: row.moveId,
    pillars: pillars(
      [1, 1, 0, 0, 1, 0],
      [
        'Fewer servers for your team to patch.',
        'Each task runs with only the access it needs.',
        'About the same.',
        'About the same at your traffic.',
        'Likely lower at your traffic.',
        'About the same.',
      ],
    ),
    waIds: move.waIds,
    steps: ['Build the image from what runs on the servers today.', 'Start the service next to the old one.', 'Move traffic over in steps.'],
    iac: null,
    rollback: ['Keep the old servers for the dual-run period, then point traffic back to them if needed.'],
    sources: move.sources,
    beforeYouMove: row.beforeYouMove,
    vetoes: [{ vetoId: 'V-LOCAL-STATE', outcome: 'passed', reason: 'You said a running copy can be replaced at any moment.' }],
    stranded: null,
    migration: { effortDays: row.effortDays ?? [1, 2, 4], dualRunDays: [5, 10] },
  }
}

/** Cost against traffic for the present and for the option: it crosses where the option starts to win. */
export function demoBreakEven(app: DemoApp, workloadId: string, optionId: string, variant: string | null = null): BreakEvenView {
  shownRow(app, workloadId, optionId, variant)
  const ks = [0.25, 0.5, 1, 1.5, 2, 3, 4]
  const base = 545
  return {
    points: ks.map((k) => ({
      k,
      present: r(base * (0.8 + 0.2 * k) * 0.9, base * (0.8 + 0.2 * k), base * (0.8 + 0.2 * k) * 1.1),
      alt: r(300 * (0.5 + 0.5 * k) * 0.9, 300 * (0.5 + 0.5 * k), 300 * (0.5 + 0.5 * k) * 1.1),
    })),
    crossings: [],
    alwaysCheaper: 'alt',
    vetoed: [],
    today: 1,
    range12w: [0.8, 1.3],
    range12wWeeks: 12,
    range12wWhy: null,
    trend6m: 1.1,
  }
}

// --- Report, drift, build requests --------------------------------------------------------------

export function demoReport(app: DemoApp): ReportView {
  return {
    reportId: `rep-${app}`,
    createdAt: CREATED,
    sections: {
      summary: `${DEMO_APP_NAME[app]}: a sample summary for the demo.`,
      howItRuns: 'How it runs: a sample section for the demo.',
      tune: 'Tune what you have: a sample section for the demo.',
      otherWays: 'Other ways to run it: a sample section for the demo.',
      couldntSee: "What we couldn't see: a sample section for the demo.",
      appendix: 'Appendix: a sample section for the demo.',
    },
    narrativeSource: { summary: 'template' },
    modelId: null,
    wordingNote: null,
    couldntSee: [],
    rangeLegend: 'Ranges show low, likely and high. They are our estimate.',
    legend: [],
    diagramLink: null,
  }
}

export const demoDrift = (): DriftView => ({ workloads: [] })

export function demoBuildRequest(id: string, workloadId: string, itemId: string): BuildRequest {
  return { id, workloadId, itemId, status: 'open', requestedAt: new Date().toISOString(), changed: false }
}
