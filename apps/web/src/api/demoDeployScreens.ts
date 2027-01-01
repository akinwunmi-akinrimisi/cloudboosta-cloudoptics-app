// Sample data for the PR 10b screens of deployment advice (cost map S5b plan Tasks 33-35): each
// option's detail, the break-even curves, the in-app report and the "Traffic changed" badge. Kept
// apart from demoDeploy.ts (which calls into it) so that file only gains small edits. Nothing here is
// a price list: the figures are made up to show the screens.

import type { DemoApp } from './demoDeploy'
import type { BreakEvenView, DriftView, OptionDetail, PillarLine, Range, ReportCouldntSee, ReportView } from './deploy'

const READ_ON = '2026-12-18'
const CREATED = '2026-12-19T05:12:00Z'
const COST_GUIDE = 'https://docs.aws.amazon.com/wellarchitected/latest/cost-optimization-pillar/welcome.html'
// The sample workloads (demoDeploy.ts WORKLOADS).
const SHOP = 'w-shop-web'
const ORDERS = 'w-orders-fn'

const r = (p10: number, p50: number, p90: number): Range => ({ p10: p10.toFixed(2), p50: p50.toFixed(2), p90: p90.toFixed(2) })

const PILLAR_NAMES = ['Operational excellence', 'Security', 'Reliability', 'Performance efficiency', 'Cost optimisation', 'Sustainability']

function pillars(scores: number[], reasons: string[]): PillarLine[] {
  return PILLAR_NAMES.map((pillar, i) => ({
    pillar,
    effect: scores[i]! > 0 ? 'better' : scores[i]! < 0 ? 'worse' : 'same',
    reason: reasons[i]!,
  }))
}

// --- Option detail ------------------------------------------------------------------------------

const DECISION_GUIDE = 'https://docs.aws.amazon.com/decision-guides/latest/containers-on-aws-how-to-choose/choosing-aws-container-service.html'
const PERF_GUIDE = 'https://docs.aws.amazon.com/wellarchitected/latest/performance-efficiency-pillar/welcome.html'

export type DetailParts = Omit<OptionDetail, 'row' | 'moveId' | 'beforeYouMove' | 'migration'> & { dualRunDays: [number, number] }

const NO_DETAIL: DetailParts = {
  pillars: [],
  waIds: [],
  steps: [],
  iac: null,
  rollback: [],
  sources: [],
  vetoes: [],
  stranded: null,
  dualRunDays: [0, 0],
}

/** The move-level parts of an option's detail (Task 27 `OptionDetail`), by option. */
export function detailParts(optionId: string): DetailParts {
  switch (optionId) {
    case 'ecs_fargate':
      return {
        pillars: pillars(
          [1, 1, 0, 0, 1, 0],
          [
            'Fewer servers for your team to patch.',
            'Each task runs with only the access it needs.',
            'About the same: the load balancer still spreads traffic over several copies.',
            'About the same at your traffic.',
            'Likely lower at your traffic.',
            'About the same.',
          ],
        ),
        waIds: [
          { id: 'PERF02-BP01', title: 'Select the best compute options for your workload', url: PERF_GUIDE },
          { id: 'COST05', title: 'Select resources that match what the workload needs', url: COST_GUIDE },
          { id: 'COST06-BP01', title: 'Perform cost modelling', url: COST_GUIDE },
        ],
        steps: [
          'Build a container image from what runs on the servers today.',
          'Create the ECS service on Fargate next to the old servers, behind the same load balancer.',
          'Move traffic over in steps: a tenth, then half, then all of it.',
          'After the side-by-side week, scale the old scaling group to zero, then delete it.',
        ],
        iac:
          // A fact the report doesn't store reads "<couldn't check>" (the API's render_iac).
          "Resources:\n  ShopService:\n    Type: AWS::ECS::Service\n    Properties:\n      LaunchType: FARGATE\n      DesiredCount: 2\n      TaskDefinition: !Ref ShopTask\n      HealthCheckGracePeriodSeconds: <couldn't check>",
        rollback: [
          'Keep the old servers for the side-by-side period.',
          'If anything goes wrong, point the load balancer back at the old scaling group.',
        ],
        sources: [
          { title: 'Choosing an AWS container service', url: DECISION_GUIDE, readOn: READ_ON },
          { title: 'AWS Fargate pricing', url: 'https://aws.amazon.com/fargate/pricing/', readOn: READ_ON },
        ],
        vetoes: [
          { vetoId: 'V-LOCAL-STATE', outcome: 'passed', reason: 'You said a running copy can be replaced at any moment.' },
          { vetoId: 'V-FARGATE-SIZE', outcome: 'passed', reason: 'Each task fits within the largest Fargate size at today’s traffic.' },
        ],
        // The API has no source for commitments left unused yet (PR #192): always null for now.
        stranded: null,
        dualRunDays: [5, 10],
      }
    case 'lambda_event':
      return {
        ...NO_DETAIL,
        pillars: pillars(
          [1, 0, 0, -1, 1, 1],
          [
            'No servers or containers for your team to look after.',
            'About the same.',
            'About the same.',
            'Some requests would be slower while a new copy starts.',
            'Lower when traffic is quiet for long stretches.',
            'Nothing runs while there is no traffic.',
          ],
        ),
        vetoes: [
          {
            vetoId: 'V-LOCAL-STATE',
            outcome: 'blocked',
            reason: "Not possible here: a running copy can't be replaced at any moment without losing data (question 5).",
          },
        ],
      }
    case 'lambda_managed_instances':
      return {
        ...NO_DETAIL,
        pillars: pillars(
          [-1, 0, 0, 1, 1, 1],
          [
            'Your team looks after the instances’ settings as well as the functions.',
            'No change.',
            'No change.',
            'No slow first requests: instances stay running.',
            'Lower only when traffic is steady and high.',
            'Less idle capacity when traffic is steady.',
          ],
        ),
        steps: ['Create a capacity provider for the function.', 'Move the function to it and watch for errors.'],
        rollback: ['Move the function back to the default Lambda compute.'],
        sources: [{ title: 'Lambda Managed Instances', url: 'https://docs.aws.amazon.com/lambda/latest/dg/welcome.html', readOn: READ_ON }],
        vetoes: [{ vetoId: 'V-THREAD-SAFETY', outcome: 'caveat', reason: 'We can’t check whether your code is safe to run several requests at once.' }],
        dualRunDays: [2, 5],
      }
    case 'ecs_express_mode':
      return {
        pillars: pillars(
          [0, 0, 1, 0, -1, 0],
          [
            'About the same: Express Mode keeps the set-up simple.',
            'About the same.',
            'Keeps you on a service AWS is still building.',
            'About the same.',
            'Costs a little more at your traffic.',
            'About the same.',
          ],
        ),
        waIds: [
          { id: 'COST09-BP01', title: 'Perform an analysis on the workload demand', url: COST_GUIDE },
          { id: 'PERF02-BP01', title: 'Select the best compute options for your workload', url: PERF_GUIDE },
        ],
        steps: [
          'Create an ECS Express Mode service from the same container image.',
          'Send a small share of traffic to it with weighted DNS records.',
          'Move all traffic over, and keep App Runner for one or two days.',
        ],
        iac: null,
        rollback: ['Put the DNS weights back so App Runner takes all traffic again.'],
        sources: [
          { title: 'AWS App Runner availability change', url: 'https://docs.aws.amazon.com/apprunner/latest/dg/what-is-apprunner.html', readOn: READ_ON },
          { title: 'Amazon ECS', url: 'https://docs.aws.amazon.com/AmazonECS/latest/developerguide/Welcome.html', readOn: READ_ON },
        ],
        vetoes: [{ vetoId: 'V-NON-HTTP', outcome: 'passed', reason: 'The site is served over HTTPS.' }],
        stranded: null,
        dualRunDays: [1, 2],
      }
    case 's3_cloudfront':
      return {
        pillars: pillars(
          [0, 1, 0, 1, 1, 1],
          [
            'About the same.',
            'The files are served without opening the bucket to the internet.',
            'About the same.',
            'Files are served from places nearer your visitors.',
            'Data sent to visitors costs less through CloudFront.',
            'Less data travels the whole way from one Region.',
          ],
        ),
        waIds: [{ id: 'COST04', title: 'Decommission resources', url: COST_GUIDE }],
        steps: ['Create a CloudFront distribution with the bucket as its origin.', 'Point the site’s file links at the distribution.'],
        iac: null,
        rollback: ['Point the file links back at the bucket.'],
        sources: [{ title: 'Amazon CloudFront pricing', url: 'https://aws.amazon.com/cloudfront/pricing/', readOn: READ_ON }],
        vetoes: [],
        stranded: null,
        dualRunDays: [0, 1],
      }
    default:
      return NO_DETAIL
  }
}

/**
 * An option's detail with its own parts: `base` is demoDeploy.ts's detail (which also answers 404 for
 * an option that is not there or is still being checked, S47).
 */
export function withDetailParts(base: OptionDetail): OptionDetail {
  const { dualRunDays, ...parts } = detailParts(base.row.optionId)
  if (parts.pillars.length === 0) return base
  return {
    ...base,
    ...parts,
    migration: base.row.effortDays ? { effortDays: base.row.effortDays, dualRunDays } : null,
  }
}

// --- Break-even ---------------------------------------------------------------------------------

/** 41 traffic multipliers from a twentieth of today's traffic to twenty times it (ADR-024 §4.5). */
export const DEMO_K_GRID = Array.from({ length: 41 }, (_, i) => Number((0.05 * 400 ** (i / 40)).toFixed(4)))

/** Cost against traffic: straight lines (a fixed part plus a part that grows with traffic), with bands. */
function curves(present: [number, number], alt: [number, number]) {
  const band = (mid: number, k: number, spread: number) => {
    const w = spread * (1 + 0.3 * Math.abs(Math.log(k)))
    return r(mid * (1 - w), mid, mid * (1 + w))
  }
  return DEMO_K_GRID.map((k) => ({
    k,
    present: band(present[0] + present[1] * k, k, 0.06),
    alt: band(alt[0] + alt[1] * k, k, 0.09),
  }))
}

// Left out by the report's time box: the API sends no points.
const NOT_COMPUTED: BreakEvenView = {
  points: [],
  crossings: [],
  alwaysCheaper: null,
  vetoed: [],
  today: 1,
  range12w: null,
  range12wWeeks: null,
  range12wWhy: null,
  trend6m: null,
}

/** Cost against traffic for the present and for an option: where they cross, the option starts or stops winning. */
export function breakEvenFor(optionId: string): BreakEvenView {
  // The demo keeps no 12 weeks of readings: null, as the API sends under 28 days (ADR-024 §4.5.1).
  const shape = { today: 1, range12w: null, range12wWeeks: null, range12wWhy: null }
  if (optionId === 'ecs_fargate') {
    // Fargate is cheaper until about 2.4 times today's traffic; above twelve times it a task would be too big.
    return {
      ...shape,
      points: curves([380, 165], [75, 290]),
      crossings: [{ k: 2.44, altCheaperAbove: false }],
      alwaysCheaper: null,
      vetoed: [{ kLo: 12, kHi: 20, vetoId: 'V-FARGATE-SIZE', reason: 'a task would need more than the largest Fargate size' }],
      trend6m: 1.15,
    }
  }
  if (optionId === 'lambda_managed_instances') {
    return {
      ...shape,
      points: curves([30, 90], [140, 10]),
      crossings: [{ k: 1.38, altCheaperAbove: true }],
      alwaysCheaper: null,
      vetoed: [],
      trend6m: 1.05,
    }
  }
  if (optionId === 'ecs_express_mode') {
    return {
      ...shape,
      points: curves([20, 38], [45, 25]),
      crossings: [{ k: 1.92, altCheaperAbove: true }],
      alwaysCheaper: null,
      vetoed: [],
      trend6m: 0.95,
    }
  }
  // Blocked, or left out by the report's time box.
  return NOT_COMPUTED
}

// --- Report and drift ---------------------------------------------------------------------------

// The API's report text (apps/api costmap/report/copy.py, PR #192): template lines with evidence
// ids, Claude's wording for the summary and the why: sections where it passed the checks.
const RANGE_LEGEND = 'Each range shows a low, a likely and a high amount: our estimate is likely to fall between the low and the high.'
const PRICES = [
  'Prices for AmazonEC2-us-east-1 are from the AWS Price List, version 20261211093000.',
  'Prices for AmazonECS-us-east-1 are from the AWS Price List, version 20261209120000.',
  'Prices for AWSLambda-us-east-1 are from the AWS Price List, version 20261210080000.',
].join(' ')

/** "What we couldn't see" rows with their stable keys (deploy_couldnt_see.py TEXT, PR #192). */
const SHOP_UNSEEN: ReportCouldntSee[] = [
  { key: 'memory_use', item: 'Server memory use' },
  { key: 'request_limits', item: 'Largest request size and how long connections stay open' },
  { key: 'compute_optimizer', item: 'A second opinion from AWS Compute Optimizer' },
]
const ORDERS_UNSEEN: ReportCouldntSee[] = [
  { key: 'lambda_config', item: 'Lambda memory, runtime and timeout' },
  { key: 'lmi_limits', item: 'Lambda Managed Instances limits' },
]

/** The sample report of each application (Task 27 `ReportView`, Task 34 screen). */
export function reportFor(app: DemoApp): ReportView {
  const base = { reportId: `rep-${app}`, createdAt: CREATED, diagramLink: null }
  if (app === 'shop') {
    const fargate = 'why:P-web-service-1-ecs_fargate'
    return {
      ...base,
      sections: {
        summary:
          'Our model of how this application runs today differs from its bill by 2.1% [F-gate-eps]. For web service 1, we recommend moving to ECS on Fargate [P-web-service-1-ecs_fargate]. This could save likely $180.00, between $110.00 and $240.00 a month [P-web-service-1-ecs_fargate]. Two changes to how it runs today could save more [P-web-service-1-M14] [P-web-service-1-M18].',
        howItRuns:
          'web service 1: Today this part costs $640.00 a month [F-cost-web-service-1]. It handles about 4,210,000 requests a month [F-profile-web-service-1-requests]. It is about half as busy at weekends [F-profile-web-service-1-weekend].',
        tune: 'For web service 1, we recommend Scheduled scaling for the daily and weekly shape [P-web-service-1-M14]. This could save $40.00 to $95.00 a month, likely $70.00 [P-web-service-1-M14]. For web service 1, we recommend Right-size the minimum capacity [P-web-service-1-M18]. This could save $12.00 to $38.00 a month, likely $25.00 [P-web-service-1-M18].',
        otherWays:
          'Moving web service 1 to ECS on Fargate is likely to cost less, because it pays per task instead of keeping servers running through quiet hours [P-web-service-1-ecs_fargate]. This could save likely $180.00, between $110.00 and $240.00 a month [P-web-service-1-ecs_fargate]. The move stops being cheaper than today above 2.4 times today’s traffic [F-breakeven-web-service-1-ecs_fargate].\n\n' +
          "Cloudboosta reviewed moving web service 1 to ECS Express Mode and doesn't recommend it.",
        couldntSee: SHOP_UNSEEN.map((r) => r.item).join('\n'),
        appendix: `${PRICES} Your answer to busiest: weekday. Your answer to replaceable: yes.`,
      },
      narrativeSource: { summary: 'llm', [fargate]: 'llm' },
      modelId: 'claude-opus-5-5',
      wordingNote: null,
      couldntSee: SHOP_UNSEEN,
      rangeLegend: RANGE_LEGEND,
      legend: [
        { label: 'web service 1', name: 'shop-web' },
        { label: 'load balancer 1', name: 'shop-alb' },
      ],
    }
  }
  if (app === 'orders') {
    return {
      ...base,
      sections: {
        summary:
          'Our model of how this application runs today differs from its bill by 2.1% [F-gate-eps]. A recommendation for function 1 is being checked by Cloudboosta [P-function-1-ecs_fargate].',
        howItRuns:
          'function 1: Today this part costs $120.00 a month [F-cost-function-1]. It handles about 880,000 requests a month [F-profile-function-1-requests]. We have 19 days of its history: not enough to judge its trend yet [F-profile-function-1-days].',
        tune: 'For function 1, we recommend Lambda provisioned concurrency: right-size or schedule [P-function-1-M21].',
        otherWays: 'A recommendation for function 1 is being checked by Cloudboosta [P-function-1-ecs_fargate].',
        couldntSee: ORDERS_UNSEEN.map((r) => r.item).join('\n'),
        appendix: `${PRICES} Your answer to busiest: weekday.`,
      },
      narrativeSource: { summary: 'template' },
      modelId: null,
      wordingNote: 'Some wording is plain because it took too long',
      couldntSee: ORDERS_UNSEEN,
      rangeLegend: RANGE_LEGEND,
      legend: [{ label: 'function 1', name: 'orders-api' }],
    }
  }
  return {
    ...base,
    sections: {
      summary:
        'Our model of how this application runs today differs from its bill by 2.1% [F-gate-eps]. For legacy-site, we recommend moving to ECS Express Mode [P-legacy-site-ecs_express_mode]. AWS has closed App Runner to new customers, so this keeps you on a service AWS is still building [P-legacy-site-ecs_express_mode].',
      howItRuns: 'legacy-site: Today this part costs $58.00 a month [F-cost-legacy-site]. It handles about 61,000 requests a month [F-profile-legacy-site-requests].',
      tune: 'We have no change to recommend to how this application runs today.',
      otherWays: [
        'We recommend moving legacy-site to ECS Express Mode [P-legacy-site-ecs_express_mode]. It costs $12.00 more a month [P-legacy-site-ecs_express_mode]. The one-off cost of moving doesn’t pay back [P-legacy-site-ecs_express_mode].',
        'We recommend serving the files of legacy-site from S3 and CloudFront [P-legacy-site-s3_cloudfront]. This could save $6.00 to $22.00 a month, likely $14.00 [P-legacy-site-s3_cloudfront].',
      ].join('\n\n'),
      couldntSee: 'We could see everything we needed for this report.',
      appendix: `${PRICES} Your answer to replaceable: yes.`,
    },
    narrativeSource: { summary: 'llm', 'why:P-legacy-site-ecs_express_mode': 'llm', 'why:P-legacy-site-s3_cloudfront': 'template' },
    modelId: 'claude-opus-5-5',
    wordingNote: null,
    couldntSee: [],
    rangeLegend: RANGE_LEGEND,
    // Real names were sent to Claude for this sample (the admin turned it on): no legend rows.
    legend: [],
  }
}

/** Shop's traffic has grown since the report: a newly crossed option shows "Traffic changed". */
export function driftFor(app: DemoApp): DriftView {
  if (app === 'shop') {
    return { workloads: [{ workloadId: SHOP, optionId: 'ecs_fargate', state: 'crossed', sinceDate: '2026-12-16', marginPct: '12.4' }] }
  }
  if (app === 'orders') {
    // The option being checked by Cloudboosta has no margin until it is reviewed (S47).
    return {
      workloads: [
        { workloadId: ORDERS, optionId: 'ecs_fargate', state: 'watching', sinceDate: '2026-12-21', marginPct: null },
        { workloadId: ORDERS, optionId: 'lambda_managed_instances', state: 'watching', sinceDate: '2026-12-21', marginPct: '10.2' },
      ],
    }
  }
  return { workloads: [] }
}
